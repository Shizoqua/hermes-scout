"""Chunking, incremental indexing and cosine ranking. Standard library only.

The embedder is injected (``Embedder``: a list of texts in, one vector per text out), so this module
has no network or Hermes dependency and is tested on its own.
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import sqlite3
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import documents, patterns

Embedder = Callable[[list[str]], list[list[float]]]
BlockCheck = Callable[[Path], "str | None"]

DEFAULT_EXTENSIONS = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".org",
        ".tex",
        ".adoc",
        ".py",
        ".ipynb",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".java",
        ".kt",
        ".scala",
        ".go",
        ".rs",
        ".rb",
        ".php",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".swift",
        ".sh",
        ".sql",
        ".r",
        ".jl",
        ".html",
        ".css",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
    }
)
# Dependency, build and VCS folders: large, generated, and never what a person means by "my files".
SKIP_DIRS = frozenset(
    {
        "node_modules",
        "__pycache__",
        "venv",
        "env",
        "dist",
        "build",
        "target",
        "site-packages",
    }
)
_SNIFF_BYTES = 4096

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    root TEXT NOT NULL, model TEXT NOT NULL, path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
    PRIMARY KEY (root, model, path)
);
CREATE TABLE IF NOT EXISTS chunks (
    root TEXT NOT NULL, model TEXT NOT NULL, path TEXT NOT NULL,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
    text TEXT NOT NULL, vec BLOB NOT NULL, norm REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_by_file ON chunks (root, model, path);
CREATE TABLE IF NOT EXISTS scopes (root TEXT PRIMARY KEY, globs TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'cli');
CREATE TABLE IF NOT EXISTS partitions (
    root TEXT NOT NULL, index_id TEXT NOT NULL, model TEXT NOT NULL, base_url TEXT NOT NULL,
    chunk_chars INTEGER NOT NULL, chunker_version INTEGER NOT NULL, model_revision TEXT,
    model_digest TEXT,
    PRIMARY KEY (root, index_id)
);
"""

# Bump when chunk_text or with_locations changes what is stored, so existing indexes are rebuilt.
CHUNKER_VERSION = 1


def normalize_base_url(url: str) -> str:
    """``url`` in one spelling: scheme and host lower-cased; credentials, query, fragment, trailing
    slashes and the default port (80 for http, 443 for https) removed. Unparseable ports are dropped."""
    parts = urllib.parse.urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"  # IPv6
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and (scheme, port) not in (("http", 80), ("https", 443)):
        host = f"{host}:{port}"
    return urllib.parse.urlunsplit((scheme, host, parts.path.rstrip("/"), "", ""))


@dataclass(frozen=True)
class IndexIdentity:
    """Everything, known without the network, that decides what an index partition holds. Two runs
    share a partition only when all of it matches; anything else gets a partition of its own."""

    model: str
    base_url: str
    chunk_chars: int
    model_revision: str | None = None

    @property
    def id(self) -> str:
        """``<model>@<12 hex digits>``: readable, and different whenever any setting differs."""
        key = [self.model, normalize_base_url(self.base_url), self.chunk_chars, CHUNKER_VERSION, self.model_revision]
        digest = hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()[:12]
        return f"{self.model}@{digest}"


# Keyword index for hybrid search: SQLite's built-in full-text search, keyed by the chunk's rowid.
# Python's sqlite3 ships with FTS5 on every mainstream platform; without it, search falls back to
# meaning alone.
_FTS_TABLE = "chunks_fts"
RANKINGS = ("hybrid", "semantic", "keyword")
NO_KEYWORD_NOTE = (
    "Keyword search is not available in this Python's SQLite (no FTS5), so results are ranked by meaning only."
)
# Hybrid ranking routes by query: questions in words are ranked by meaning, which the benchmark
# measured as the most accurate for them; queries made only of code-like names (ERR_4291, pg_dump,
# getUserById), which embedding models often blur, merge both rankings by score with keywords at
# 0.75 and meaning at 0.25 (relative score fusion).
_CODE_MEANING_WEIGHT = 0.25
_CODE_TERM = re.compile(r"\d|_|-|[a-z][A-Z]|^[A-Z]{2,}$")
_KEYWORD_CANDIDATES = 200
# With diversity on, MMR picks the top_k results from this many times top_k of the best candidates.
_MMR_POOL_FACTOR = 4
_WORD = re.compile(r"\w+", re.UNICODE)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    if "source" not in {row[1] for row in conn.execute("PRAGMA table_info(scopes)")}:
        conn.execute("ALTER TABLE scopes ADD COLUMN source TEXT NOT NULL DEFAULT 'cli'")  # a pre-release index
    try:
        with conn:
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {_FTS_TABLE} USING fts5(text, tokenize='porter unicode61')"
            )
            # Rebuild the keyword rows when they do not line up with the chunks: an index built before
            # keyword search existed, or one whose rowids were renumbered (for example by VACUUM).
            chunks = conn.execute("SELECT COUNT(*), COALESCE(SUM(rowid), 0) FROM chunks").fetchone()
            keyword = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(rowid), 0) FROM {_FTS_TABLE}").fetchone()
            if chunks != keyword:
                conn.execute(f"DELETE FROM {_FTS_TABLE}")
                conn.execute(f"INSERT INTO {_FTS_TABLE} (rowid, text) SELECT rowid, text FROM chunks")
    except sqlite3.OperationalError:
        pass  # no FTS5 in this SQLite build: search uses meaning alone


def has_keyword_index(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_FTS_TABLE,)).fetchone()
    return row is not None


def index_overview(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """One entry per index partition (folder and settings): file and chunk counts, largest first.
    ``legacy`` marks a partition from before 0.6.0, which has no settings record; it is deleted the
    next time its folder is indexed."""
    rows = conn.execute(
        "SELECT f.root, f.model, COUNT(*),"
        " (SELECT COUNT(*) FROM chunks c WHERE c.root = f.root AND c.model = f.model),"
        " p.model, p.chunk_chars, p.model_revision, p.model_digest, p.index_id IS NULL"
        " FROM files f LEFT JOIN partitions p ON p.root = f.root AND p.index_id = f.model"
        " GROUP BY f.root, f.model ORDER BY 4 DESC, 1"
    ).fetchall()
    return [
        {
            "root": root,
            "index_id": index_id,
            "model": model or index_id,
            "files": files,
            "chunks": chunks,
            "chunk_chars": chunk_chars,
            "model_revision": revision,
            "digest": digest,
            "legacy": bool(legacy),
        }
        for root, index_id, files, chunks, model, chunk_chars, revision, digest, legacy in rows
    ]


def other_partitions(conn: sqlite3.Connection, root: Path | None, current_id: str) -> list[dict[str, Any]]:
    """Partitions (of ``root``, or of every folder when ``root`` is None) that ``current_id`` does not
    use. They keep their text until the folder is cleared; legacy ones go when the folder is next indexed."""
    return [p for p in index_overview(conn) if p["index_id"] != current_id and (root is None or p["root"] == str(root))]


SCOPE_SOURCES = {"cli": "set by hermes-scout index --scope", "plugin": "set by the plugin's scope setting"}


def stored_scope(conn: sqlite3.Connection, root: Path) -> list[str]:
    """The folder's stored indexing scope; empty means every eligible file. It is the one policy that
    decides what is indexed (see ``scope_record`` for who set it); a search's own scope only narrows
    its results."""
    record = scope_record(conn, root)
    return record[0] if record else []


def scope_record(conn: sqlite3.Connection, root: Path) -> tuple[list[str], str] | None:
    """The folder's stored scope and who set it: ``"cli"`` (``index --scope``) or ``"plugin"`` (the
    plugin's ``scope`` setting); ``None`` when there is none."""
    row = conn.execute("SELECT globs, source FROM scopes WHERE root = ?", (str(root),)).fetchone()
    return ([str(g) for g in json.loads(row[0])], str(row[1])) if row else None


def set_stored_scope(conn: sqlite3.Connection, root: Path, globs: list[str], source: str = "cli") -> None:
    """Replace the folder's stored scope, recording who set it; an empty list removes it. The next
    index run applies it."""
    if source not in SCOPE_SOURCES:
        raise ValueError(f"source must be one of {', '.join(SCOPE_SOURCES)}")
    with conn:
        if globs:
            conn.execute(
                "INSERT OR REPLACE INTO scopes (root, globs, source) VALUES (?, ?, ?)",
                (str(root), json.dumps(globs), source),
            )
        else:
            conn.execute("DELETE FROM scopes WHERE root = ?", (str(root),))


def scope_records(conn: sqlite3.Connection) -> dict[str, tuple[list[str], str]]:
    """Every folder's stored scope and who set it."""
    return {
        str(root): ([str(g) for g in json.loads(globs)], str(source))
        for root, globs, source in conn.execute("SELECT root, globs, source FROM scopes")
    }


def stored_scopes(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every folder's stored scope."""
    return {
        str(root): [str(g) for g in json.loads(globs)] for root, globs in conn.execute("SELECT root, globs FROM scopes")
    }


def has_partition(conn: sqlite3.Connection, root: Path, index_id: str) -> bool:
    """True when ``root`` has been indexed with exactly these settings (``IndexIdentity.id``)."""
    row = conn.execute("SELECT 1 FROM partitions WHERE root = ? AND index_id = ?", (str(root), index_id)).fetchone()
    return row is not None


def clear_index(conn: sqlite3.Connection, root: Path | None = None) -> int:
    """Forget the index of ``root`` (every model), or of every folder when ``root`` is None.
    Returns the number of files forgotten. The next search of a folder indexes it again.

    The text is removed from the database file too: the keyword index is merged (FTS5 ``optimize``,
    which drops deleted entries from its segments) and the file is rebuilt with VACUUM. A stored
    scope is kept: it is a policy, not indexed content."""
    where, params = ("WHERE root = ?", (str(root),)) if root is not None else ("", ())
    with conn:
        forgotten = conn.execute(f"SELECT COUNT(*) FROM files {where}", params).fetchone()[0]
        if has_keyword_index(conn):
            conn.execute(f"DELETE FROM {_FTS_TABLE} WHERE rowid IN (SELECT rowid FROM chunks {where})", params)
        conn.execute(f"DELETE FROM chunks {where}", params)
        conn.execute(f"DELETE FROM files {where}", params)
        conn.execute(f"DELETE FROM partitions {where}", params)
        if has_keyword_index(conn):
            conn.execute(f"INSERT INTO {_FTS_TABLE} ({_FTS_TABLE}) VALUES ('optimize')")
    conn.execute("VACUUM")
    ensure_schema(conn)  # VACUUM may renumber chunk rowids; this re-aligns the keyword index
    return int(forgotten)


def _delete_chunks(conn: sqlite3.Connection, key: str, index_id: str, rel: str, fts: bool) -> None:
    where = "root = ? AND model = ? AND path = ?"
    if fts:
        conn.execute(
            f"DELETE FROM {_FTS_TABLE} WHERE rowid IN (SELECT rowid FROM chunks WHERE {where})", (key, index_id, rel)
        )
    conn.execute(f"DELETE FROM chunks WHERE {where}", (key, index_id, rel))


def _delete_partition_rows(conn: sqlite3.Connection, where: str, params: tuple[str, ...], fts: bool) -> int:
    """Delete the chunks, keyword rows and file records matching ``where``; the number of files."""
    files = int(conn.execute(f"SELECT COUNT(*) FROM files WHERE {where}", params).fetchone()[0])
    if fts:
        conn.execute(f"DELETE FROM {_FTS_TABLE} WHERE rowid IN (SELECT rowid FROM chunks WHERE {where})", params)
    conn.execute(f"DELETE FROM chunks WHERE {where}", params)
    conn.execute(f"DELETE FROM files WHERE {where}", params)
    return files


def open_partition(
    conn: sqlite3.Connection,
    root: Path,
    identity: IndexIdentity,
    digest: str | None = None,
) -> dict[str, Any]:
    """Get ``root``'s partition for ``identity`` ready to index, in one transaction:

    * delete the folder's legacy (pre-0.6.0) rows, which have no settings record;
    * empty the partition when the server reports a model ``digest`` different from the one it was
      built with, when it holds files but was built while no digest was known (its vectors may
      come from other weights), or when it was built with another chunker or chunk size;
    * record the settings and the digest (an unknown digest keeps the stored one).

    Returns what happened, for the caller to report."""
    key, fts = str(root), has_keyword_index(conn)
    legacy_where = "root = ? AND model NOT IN (SELECT index_id FROM partitions WHERE root = ?)"
    with conn:
        legacy = _delete_partition_rows(conn, legacy_where, (key, key), fts)
        row = conn.execute(
            "SELECT model_digest, chunk_chars, chunker_version FROM partitions WHERE root = ? AND index_id = ?",
            (key, identity.id),
        ).fetchone()
        previous = row[0] if row else None
        reason = None
        populated = row is not None and (
            conn.execute("SELECT 1 FROM files WHERE root = ? AND model = ? LIMIT 1", (key, identity.id)).fetchone()
            is not None
        )
        if row and digest and previous and digest != previous:
            reason = "model digest changed"
        elif populated and digest and not previous:
            # Built while the server reported no digest: its vectors may come from other weights
            # than the ones now reported, so they cannot be trusted alongside new ones.
            reason = "model digest first checked"
        elif row and (row[1], row[2]) != (identity.chunk_chars, CHUNKER_VERSION):
            reason = "chunk settings changed"
        if reason:
            _delete_partition_rows(conn, "root = ? AND model = ?", (key, identity.id), fts)
        conn.execute(
            "INSERT OR REPLACE INTO partitions (root, index_id, model, base_url, chunk_chars, chunker_version,"
            " model_revision, model_digest) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                identity.id,
                identity.model,
                normalize_base_url(identity.base_url),
                identity.chunk_chars,
                CHUNKER_VERSION,
                identity.model_revision,
                digest or previous,
            ),
        )
    return {"legacy_removed_files": legacy, "rebuild_reason": reason, "previous_digest": previous, "digest": digest}


def remove_out_of_scope(conn: sqlite3.Connection, root: Path, scope: patterns.PathFilter | None) -> int:
    """Remove from the searchable index every file of ``root`` outside ``scope``, in every partition
    of the folder (not only the one in use), with its chunks and keyword rows. Returns the number of
    file records removed. This is a logical deletion: the text can stay in the database file's free
    pages until ``clear_index`` rebuilds it. Without a scope, nothing is removed."""
    if not scope:
        return 0
    key, fts = str(root), has_keyword_index(conn)
    excluded = [
        (str(model), str(path))
        for model, path in conn.execute("SELECT model, path FROM files WHERE root = ?", (key,))
        if not scope.matches(str(path))
    ]
    with conn:
        for model, path in excluded:
            _delete_chunks(conn, key, model, path, fts)
            conn.execute("DELETE FROM files WHERE root = ? AND model = ? AND path = ?", (key, model, path))
    return len(excluded)


def stats_without_refresh(conn: sqlite3.Connection, root: Path, index_id: str, files: list[Path]) -> dict[str, Any]:
    """What a search reports when it uses the stored partition as it is, without refreshing it."""
    chunks = conn.execute("SELECT COUNT(*) FROM chunks WHERE root = ? AND model = ?", (str(root), index_id)).fetchone()
    return {"refreshed": 0, "changed_files": changes_since_index(conn, root, index_id, files), "chunks": chunks[0]}


def capped_note(cap: int, limit: str) -> str | None:
    """A note for a walk that ``limit`` stopped at ``cap`` files; ``None`` when it ran to the end."""
    if not cap:
        return None
    return (
        f"This folder holds more files than {limit} allows ({cap}), so only the first {cap} are "
        f"indexed; the rest are not searched and leave the index. Raise {limit} to cover them."
    )


def stale_note(changed: int) -> str | None:
    """A note for a search that used the stored index although ``changed`` files differ from it."""
    if not changed:
        return None
    files = "1 file changed" if changed == 1 else f"{changed} files changed"
    return (
        f"{files} since the folder was last indexed; keyword search used the stored index without "
        "contacting the embeddings server. Any other search, or an index refresh, brings it up to date."
    )


def changes_since_index(conn: sqlite3.Connection, root: Path, index_id: str, files: list[Path]) -> int:
    """How many of ``files`` are new or changed, plus indexed files now gone, compared with the
    stored partition. Only file metadata is read; nothing is opened or embedded."""
    known = {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            "SELECT path, mtime_ns, size FROM files WHERE root = ? AND model = ?", (str(root), index_id)
        )
    }
    changed = 0
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            st = path.stat()
        except OSError:
            continue
        if known.pop(rel, None) != (st.st_mtime_ns, st.st_size):
            changed += 1
    return changed + len(known)


def chunk_text(text: str, max_chars: int = 1200, overlap_lines: int = 2) -> list[tuple[int, int, str]]:
    """``(start_line, end_line, text)`` chunks of whole lines, each at most ``max_chars``.

    Consecutive chunks share up to ``overlap_lines`` lines, so a passage that straddles a boundary
    is still found whole in one of them. The overlap shrinks when lines are long, so no text is
    embedded twice over. A line longer than ``max_chars`` is split into pieces (at a space where it
    can be), and every piece keeps that line's number.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    # (line number, text) pieces, each at most max_chars long.
    pieces: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        pieces.extend((number, part) for part in _split_line(line, max_chars))
    chunks: list[tuple[int, int, str]] = []
    start = 0
    while start < len(pieces):
        end, size = start, 0
        while end < len(pieces) and (end == start or size + len(pieces[end][1]) + 1 <= max_chars):
            size += len(pieces[end][1]) + 1
            end += 1
        body = "\n".join(part for _, part in pieces[start:end]).strip()
        if body:
            chunks.append((pieces[start][0], pieces[end - 1][0], body))
        if end >= len(pieces):
            break
        # Overlap at most a third of the chunk's pieces and a quarter of its size.
        overlap = min(overlap_lines, (end - start) // 3)
        while overlap and sum(len(part) + 1 for _, part in pieces[end - overlap : end]) > max_chars // 4:
            overlap -= 1
        start = end - overlap
    return chunks


def with_locations(chunks: list[tuple[int, int, str]], text: str) -> list[tuple[int, int, str]]:
    """Start each document chunk with the ``[page N]``, ``[slide N]`` or ``[sheet Name]`` line it falls
    under, when the chunk does not already begin with it, so every result says where it came from.
    Line numbers are unchanged: they still count lines of the extracted text."""
    markers: list[tuple[int, str]] = [
        (number, line) for number, line in enumerate(text.splitlines(), start=1) if documents.LOCATION.match(line)
    ]
    out = []
    for start, end, body in chunks:
        current = next((line for number, line in reversed(markers) if number <= start), None)
        if current and not documents.LOCATION.match(body.split("\n", 1)[0]):
            body = f"{current}\n{body}"
        out.append((start, end, body))
    return out


def _split_line(line: str, max_chars: int) -> list[str]:
    """``line`` cut into pieces of at most ``max_chars``, at the last space before the limit when
    there is one."""
    parts: list[str] = []
    while len(line) > max_chars:
        cut = line.rfind(" ", 1, max_chars + 1)
        if cut <= 0:
            cut = max_chars
        parts.append(line[:cut])
        line = line[cut:].lstrip(" ")
    parts.append(line)
    return parts


def _is_text(path: Path) -> bool:
    with path.open("rb") as fh:
        return b"\0" not in fh.read(_SNIFF_BYTES)


def read_file(path: Path) -> str:
    """The text to index for ``path``: the extracted text of a document such as a PDF (empty when it
    cannot be read, so a broken document is skipped rather than failing the search), else the file."""
    if path.suffix.lower() in documents.DOCUMENT_EXTENSIONS:
        try:
            return documents.extract_text(path)
        except documents.DocumentError:
            return ""
    return path.read_text(encoding="utf-8", errors="replace")


def iter_files(
    root: Path,
    *,
    extensions: frozenset[str] = DEFAULT_EXTENSIONS,
    max_file_bytes: int = 1_000_000,
    max_files: int = 2000,
    is_blocked: BlockCheck | None = None,
    respect_gitignore: bool = True,
    read_documents: bool = True,
    scope: patterns.PathFilter | None = None,
) -> Iterator[Path]:
    """Text files under ``root`` worth indexing, in a stable order, at most ``max_files``. With
    ``read_documents``, documents (``documents.DOCUMENT_EXTENSIONS``: PDF, Word, Excel, PowerPoint and
    OpenDocument) up to ``documents.MAX_DOCUMENT_BYTES`` are included.

    Hidden entries (dot-names), dependency/build folders, symlinks, binary and oversized files and
    any path ``is_blocked`` refuses are skipped, and so is anything a ``.gitignore`` file in the
    folder tree ignores (unless ``respect_gitignore`` is false).

    ``scope`` (globs relative to ``root``) limits what is indexed at all. It is checked on the path
    alone, before a file is opened, sniffed or measured, so a file outside it is never read, stored
    or sent to the embeddings server.
    """
    count = 0
    rules_by_dir: dict[str, list[patterns.Rule]] = {str(root): []}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        prefix = "" if rel_dir == "." else rel_dir + "/"
        rules = rules_by_dir.pop(dirpath, [])
        if respect_gitignore:
            rules = rules + patterns.load_gitignore(Path(dirpath), prefix.rstrip("/"))
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d not in SKIP_DIRS and not patterns.is_ignored(rules, prefix + d, True)
        )
        for d in dirnames:
            rules_by_dir[os.path.join(dirpath, d)] = rules
        for name in sorted(filenames):
            path = Path(dirpath) / name
            suffix = path.suffix.lower()
            is_document = read_documents and suffix in documents.DOCUMENT_EXTENSIONS
            if name.startswith(".") or not (is_document or suffix in extensions) or path.is_symlink():
                continue
            if patterns.is_ignored(rules, prefix + name, False):
                continue
            if scope and not scope.matches(prefix + name):
                continue
            try:
                if is_document:
                    if path.stat().st_size > documents.MAX_DOCUMENT_BYTES:
                        continue
                elif path.stat().st_size > max_file_bytes or not _is_text(path):
                    continue
            except OSError:
                continue
            if is_blocked is not None and is_blocked(path):
                continue
            yield path
            count += 1
            if count >= max_files:
                return


def collect_files(
    root: Path,
    *,
    extensions: frozenset[str] = DEFAULT_EXTENSIONS,
    max_file_bytes: int = 1_000_000,
    max_files: int = 2000,
    is_blocked: BlockCheck | None = None,
    respect_gitignore: bool = True,
    read_documents: bool = True,
    scope: patterns.PathFilter | None = None,
) -> tuple[list[Path], bool]:
    """The files to index under ``root``, and whether ``max_files`` stopped the walk before the end.

    ``iter_files`` stops at the cap without saying so, and ``update_index`` removes every indexed
    file it is not given, so a folder that grows past the cap loses its last files from the index
    with nothing to show for it. This asks for one file more than the cap: the extra file is never
    returned, it only tells the caller there was more to find.
    """
    found = list(
        iter_files(
            root,
            extensions=extensions,
            max_file_bytes=max_file_bytes,
            max_files=max_files + 1,
            is_blocked=is_blocked,
            respect_gitignore=respect_gitignore,
            read_documents=read_documents,
            scope=scope,
        )
    )
    return found[:max_files], len(found) > max_files


def _pack(vector: list[float]) -> tuple[bytes, float]:
    norm = math.sqrt(sum(v * v for v in vector))
    return array.array("f", vector).tobytes(), norm


def _embed_all(embedder: Embedder, texts: list[str], batch_size: int) -> list[list[float]]:
    vectors: list[list[float]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        out = embedder(batch)
        if len(out) != len(batch):
            raise ValueError(f"embedder returned {len(out)} vectors for {len(batch)} texts")
        vectors.extend(out)
    return vectors


def update_index(
    conn: sqlite3.Connection,
    root: Path,
    identity: IndexIdentity | str,
    embedder: Embedder,
    files: list[Path],
    *,
    max_chars: int = 1200,
    batch_size: int = 32,
    digest: str | None = None,
    scope: patterns.PathFilter | None = None,
) -> dict[str, Any]:
    """Bring ``root``'s partition for ``identity`` in line with ``files``: embed new or changed files,
    keep unchanged ones, drop files that are gone. Returns counts for the caller to report.

    ``identity`` is normally an ``IndexIdentity`` (its chunk size wins over ``max_chars``). A plain
    string is a partition id chosen by the caller, chunked at ``max_chars``: for scripts and tests.
    ``digest`` is the model digest the server reported, if any (see ``open_partition``). ``scope``
    is the folder's stored scope: files outside it are removed from every partition of the folder
    (see ``remove_out_of_scope``), so a later widening cannot bring back stale entries."""
    if isinstance(identity, str):
        identity = _RawIdentity(identity, "", max_chars)
    model = identity.id
    opened = open_partition(conn, root, identity, digest)
    scope_removed = remove_out_of_scope(conn, root, scope)
    max_chars = identity.chunk_chars
    key = str(root)
    known = {
        row[0]: (row[1], row[2])
        for row in conn.execute("SELECT path, mtime_ns, size FROM files WHERE root = ? AND model = ?", (key, model))
    }
    stats: dict[str, Any] = {
        "indexed_files": 0,
        "reused_files": 0,
        "removed_files": 0,
        "rebuilt": int(opened["rebuild_reason"] is not None),
        "legacy_removed_files": opened["legacy_removed_files"],
        "scope_removed_files": scope_removed,
        "digest_checked": int(digest is not None),
    }
    if opened["rebuild_reason"]:
        stats["rebuild_reason"] = opened["rebuild_reason"]
    fts = has_keyword_index(conn)
    seen: set[str] = set()
    for path in files:
        rel = path.relative_to(root).as_posix()
        seen.add(rel)
        try:
            st = path.stat()
        except OSError:
            continue
        if known.get(rel) == (st.st_mtime_ns, st.st_size):
            stats["reused_files"] += 1
            continue
        text = read_file(path)
        chunks = chunk_text(text, max_chars=max_chars)
        if path.suffix.lower() in documents.DOCUMENT_EXTENSIONS:
            chunks = with_locations(chunks, text)
        vectors = _embed_all(embedder, [text for _, _, text in chunks], batch_size) if chunks else []
        with conn:
            _delete_chunks(conn, key, model, rel, fts)
            conn.executemany(
                "INSERT INTO chunks (root, model, path, start_line, end_line, text, vec, norm)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (key, model, rel, start, end, text, *_pack(vec))
                    for (start, end, text), vec in zip(chunks, vectors, strict=True)
                ],
            )
            if fts:
                conn.execute(
                    f"INSERT INTO {_FTS_TABLE} (rowid, text)"
                    " SELECT rowid, text FROM chunks WHERE root = ? AND model = ? AND path = ?",
                    (key, model, rel),
                )
            conn.execute(
                "INSERT OR REPLACE INTO files (root, model, path, mtime_ns, size) VALUES (?, ?, ?, ?, ?)",
                (key, model, rel, st.st_mtime_ns, st.st_size),
            )
        stats["indexed_files"] += 1
    gone = [rel for rel in known if rel not in seen]
    with conn:
        for rel in gone:
            _delete_chunks(conn, key, model, rel, fts)
            conn.execute("DELETE FROM files WHERE root = ? AND model = ? AND path = ?", (key, model, rel))
    stats["removed_files"] = len(gone)
    stats["chunks"] = conn.execute("SELECT COUNT(*) FROM chunks WHERE root = ? AND model = ?", (key, model)).fetchone()[
        0
    ]
    return stats


@dataclass(frozen=True)
class _RawIdentity(IndexIdentity):
    """An ``IndexIdentity`` whose id is the given string itself (``update_index`` with a str)."""

    @property
    def id(self) -> str:
        return self.model


Row = tuple[int, str, int, int, str]  # rowid, path, start line, end line, text


def _vector_scores(
    conn: sqlite3.Connection,
    root: Path,
    index_id: str,
    query_vector: list[float],
    path_filter: patterns.PathFilter | None,
    exclude_path: str | None = None,
) -> list[tuple[float, Row]]:
    """Cosine similarity of every indexed chunk to ``query_vector``, best first."""
    q_norm = math.sqrt(sum(v * v for v in query_vector))
    if q_norm == 0:
        return []
    scored: list[tuple[float, Row]] = []
    for rowid, path, start, end, text, blob, norm in conn.execute(
        "SELECT rowid, path, start_line, end_line, text, vec, norm FROM chunks WHERE root = ? AND model = ?",
        (str(root), index_id),
    ):
        if norm == 0 or path == exclude_path or (path_filter and not path_filter.matches(path)):
            continue
        vec = array.array("f")
        vec.frombytes(blob)
        if len(vec) != len(query_vector):
            continue  # indexed with another embedding size under the same model name; re-indexing fixes it
        score = sum(a * b for a, b in zip(query_vector, vec, strict=True)) / (q_norm * norm)
        scored.append((score, (rowid, path, start, end, text)))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


# English function words: they appear in almost every passage, so matching them ranks passages by
# chance. Left out of the keyword query unless the query has nothing else.
_STOP_WORDS_TEXT = """
    a about above after again against all am an and any are as at be because been before being below
    between both but by can could did do does doing down during each few for from further had has have
    having he her here hers herself him himself his how i if in into is it its itself just me more most
    my myself no nor not now of off on once only or other our ours ourselves out over own same she
    should so some such than that the their theirs them themselves then there these they this those
    through to too under until up very was we were what when where which while who whom why will with
    would you your yours yourself yourselves us get got gets make makes made use used using one ones
    something someone anything anyone
"""
STOP_WORDS = frozenset(_STOP_WORDS_TEXT.split())


def keyword_query(text: str) -> str:
    """An FTS5 query matching any meaningful word of ``text``: function words such as "how" or "the"
    are dropped unless nothing else is left. Every word is quoted, so no input is FTS5 syntax."""
    words = list(dict.fromkeys(w.lower() for w in _WORD.findall(text) if len(w) > 1))
    words = [w for w in words if w not in STOP_WORDS] or words
    return " OR ".join('"' + w.replace('"', '""') + '"' for w in words[:32])


def looks_like_code(query: str) -> bool:
    """True for a query of one to three names that look like code rather than prose: each has a digit,
    an underscore or hyphen, an inner capital (camelCase) or is all capitals."""
    terms = query.split()
    return 0 < len(terms) <= 3 and all(_CODE_TERM.search(term) for term in terms)


def _keyword_ranking(
    conn: sqlite3.Connection, root: Path, index_id: str, query: str, path_filter: patterns.PathFilter | None
) -> list[tuple[float, Row]]:
    """Chunks matching ``query``'s words with their BM25 relevance (higher is better), best first, at
    most ``_KEYWORD_CANDIDATES``. ``path_filter`` is applied inside the query, before the limit, so
    stronger matches outside it cannot crowd out the matches inside it."""
    match = keyword_query(query)
    if not match or not has_keyword_index(conn):
        return []
    where = f"{_FTS_TABLE} MATCH ? AND c.root = ? AND c.model = ?"
    if path_filter:
        conn.create_function("scout_path_matches", 1, path_filter.matches, deterministic=True)
        where += " AND scout_path_matches(c.path)"
    rows = conn.execute(
        f"SELECT -bm25({_FTS_TABLE}), c.rowid, c.path, c.start_line, c.end_line, c.text FROM {_FTS_TABLE} f"
        f" JOIN chunks c ON c.rowid = f.rowid WHERE {where} ORDER BY bm25({_FTS_TABLE}) LIMIT ?",
        (match, str(root), index_id, _KEYWORD_CANDIDATES),
    )
    return [(float(score), (rowid, path, start, end, text)) for score, rowid, path, start, end, text in rows]


def _result(row: Row, score: float | None) -> dict[str, Any]:
    _, path, start, end, text = row
    return {"path": path, "lines": f"{start}-{end}", "score": None if score is None else round(score, 4), "text": text}


def effective_ranking(conn: sqlite3.Connection, ranking: str) -> tuple[str, str | None]:
    """The ranking a search can actually use, and a note for the user when it differs: without a
    keyword index (no FTS5 in this SQLite build), every ranking falls back to ``semantic``."""
    if ranking not in RANKINGS:
        raise ValueError(f"ranking must be one of {', '.join(RANKINGS)}")
    if ranking != "semantic" and not has_keyword_index(conn):
        return "semantic", NO_KEYWORD_NOTE
    return ranking, None


def search(
    conn: sqlite3.Connection,
    root: Path,
    index_id: str,
    query_vector: list[float] | None,
    top_k: int = 5,
    path_filter: patterns.PathFilter | None = None,
    *,
    query: str = "",
    ranking: str = "hybrid",
    diversity: float = 0.0,
) -> list[dict[str, Any]]:
    """The ``top_k`` best chunks for a query, best first, limited to files ``path_filter`` matches.

    ``semantic`` ranks by cosine similarity to ``query_vector``; ``keyword`` ranks the chunks that
    contain ``query``'s words by BM25; ``hybrid`` (the default) ranks questions by meaning and, for
    queries made only of code-like names (see ``looks_like_code``), merges both rankings with
    keywords leading (see ``fuse_scores``), so an exact name or error code comes first even when the
    embedding model blurs it. ``score`` is always the cosine similarity when there is a query vector.

    ``diversity`` (0 to 1) re-ranks ``semantic`` and ``hybrid`` results with ``mmr`` so near-duplicate
    chunks do not crowd each other out; 0, the default, keeps the ranking above unchanged. ``keyword``
    ranking ignores it.
    """
    if ranking not in RANKINGS:
        raise ValueError(f"ranking must be one of {', '.join(RANKINGS)}")
    if not 0.0 <= diversity <= 1.0:
        raise ValueError("diversity must be between 0 and 1")
    if top_k < 1:
        return []
    vector = (
        _vector_scores(conn, root, index_id, query_vector, path_filter) if query_vector and ranking != "keyword" else []
    )
    cosine = {row[0]: score for score, row in vector}
    if ranking == "semantic" or (ranking == "hybrid" and not looks_like_code(query)):
        rows = {row[0]: row for _, row in vector}
        relevance = [(score, row[0]) for score, row in vector]
    else:
        keyword = _keyword_ranking(conn, root, index_id, query, path_filter)
        if ranking == "keyword":
            return [_result(row, cosine.get(row[0])) for _, row in keyword[:top_k]]
        rows = {row[0]: row for _, row in keyword} | {row[0]: row for _, row in vector}
        relevance = fused_scores(
            [(score, row[0]) for score, row in vector],
            [(score, row[0]) for score, row in keyword],
            _CODE_MEANING_WEIGHT,
        )
    if diversity > 0:
        pool = relevance[: top_k * _MMR_POOL_FACTOR]
        best = mmr(pool, _chunk_vectors(conn, [rowid for _, rowid in pool]), top_k, diversity)
    else:
        best = [rowid for _, rowid in relevance[:top_k]]
    return [_result(rows[rowid], cosine.get(rowid)) for rowid in best]


def fused_scores(
    meaning: list[tuple[float, int]], keyword: list[tuple[float, int]], meaning_weight: float
) -> list[tuple[float, int]]:
    """Relative score fusion: scale each list's scores to 0..1 (best is 1, worst is 0; all 1 when they
    are equal), weight meaning by ``meaning_weight`` and keywords by the rest, add the two for each id
    (0 for a list it is missing from) and return ``(fused score, id)`` best first. Ties keep the
    meaning order."""
    fused: dict[int, float] = {}
    for ranked, weight in ((meaning, meaning_weight), (keyword, 1.0 - meaning_weight)):
        if not ranked:
            continue
        high, low = max(score for score, _ in ranked), min(score for score, _ in ranked)
        for score, item in ranked:
            scaled = (score - low) / (high - low) if high > low else 1.0
            fused[item] = fused.get(item, 0.0) + weight * scaled
    return sorted(((score, item) for item, score in fused.items()), key=lambda pair: pair[0], reverse=True)


def fuse_scores(meaning: list[tuple[float, int]], keyword: list[tuple[float, int]], meaning_weight: float) -> list[int]:
    """The ids of ``fused_scores``, best first."""
    return [item for _, item in fused_scores(meaning, keyword, meaning_weight)]


def _chunk_vectors(conn: sqlite3.Connection, rowids: list[int]) -> dict[int, tuple[array.array[float], float]]:
    """The stored vector and norm of each chunk in ``rowids`` (a small candidate pool)."""
    out: dict[int, tuple[array.array[float], float]] = {}
    if not rowids:
        return out
    marks = ",".join("?" * len(rowids))
    for rowid, blob, norm in conn.execute(f"SELECT rowid, vec, norm FROM chunks WHERE rowid IN ({marks})", rowids):
        vec = array.array("f")
        vec.frombytes(blob)
        out[rowid] = (vec, norm)
    return out


def _cosine(a: tuple[Sequence[float], float] | None, b: tuple[Sequence[float], float] | None) -> float:
    """Cosine similarity of two ``(vector, norm)`` pairs; 0 when either is missing, empty or of another size."""
    if a is None or b is None or not a[1] or not b[1] or len(a[0]) != len(b[0]):
        return 0.0
    return sum(x * y for x, y in zip(a[0], b[0], strict=True)) / (a[1] * b[1])


def mmr(
    relevance: list[tuple[float, int]],
    vectors: Mapping[int, tuple[Sequence[float], float]],
    top_k: int,
    diversity: float,
) -> list[int]:
    """Maximal Marginal Relevance (Carbonell and Goldstein, 1998): pick ``top_k`` ids from
    ``relevance`` (``(relevance, id)``, best first), each time taking the one that maximises
    ``(1 - diversity) * relevance - diversity * (highest similarity to an id already picked)``.

    ``vectors`` maps ids to ``(vector, norm)``; an id without one counts as unlike every other. With
    ``diversity`` 0 this is the ``relevance`` order; ties go to the earlier, more relevant id.
    """
    weight = 1.0 - diversity
    remaining = list(relevance)
    closest = dict.fromkeys((item for _, item in remaining), 0.0)
    picked: list[int] = []
    while remaining and len(picked) < top_k:
        best = max(
            range(len(remaining)),
            key=lambda i: (weight * remaining[i][0] - diversity * closest[remaining[i][1]], -i),
        )
        _, chosen = remaining.pop(best)
        picked.append(chosen)
        for _, item in remaining:
            closest[item] = max(closest[item], _cosine(vectors.get(chosen), vectors.get(item)))
    return picked


def file_vector(
    conn: sqlite3.Connection, root: Path, index_id: str, rel_path: str, lines: tuple[int, int] | None = None
) -> list[float] | None:
    """The mean direction of a file's indexed chunks (only those overlapping ``lines`` when given),
    or ``None`` when the file, or that part of it, is not in the index."""
    total: list[float] = []
    count = 0
    for start, end, blob, norm in conn.execute(
        "SELECT start_line, end_line, vec, norm FROM chunks WHERE root = ? AND model = ? AND path = ?",
        (str(root), index_id, rel_path),
    ):
        if norm == 0 or (lines and (end < lines[0] or start > lines[1])):
            continue
        vec = array.array("f")
        vec.frombytes(blob)
        if not total:
            total = [0.0] * len(vec)
        if len(vec) != len(total):
            continue
        for i, v in enumerate(vec):
            total[i] += v / norm
        count += 1
    return [v / count for v in total] if count else None


def similar(
    conn: sqlite3.Connection,
    root: Path,
    index_id: str,
    vector: list[float],
    top_k: int = 5,
    path_filter: patterns.PathFilter | None = None,
    *,
    exclude_path: str | None = None,
) -> list[dict[str, Any]]:
    """Other files most similar to ``vector``: each file's best chunk, best first. ``exclude_path``
    leaves out the file the vector came from."""
    if top_k < 1:
        return []
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for score, row in _vector_scores(conn, root, index_id, vector, path_filter, exclude_path):
        if row[1] in seen:
            continue
        seen.add(row[1])
        results.append(_result(row, score))
        if len(results) >= top_k:
            break
    return results
