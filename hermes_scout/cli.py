"""Command line for using hermes-scout without Hermes.

    hermes-scout search "where do we handle rate limits" ~/notes
    hermes-scout search "backup schedule" ~/notes --glob "*.md"
    hermes-scout similar notes/backups.md --in ~/notes
    hermes-scout index ~/notes
    hermes-scout doctor
    hermes-scout status
    hermes-scout clear ~/notes

Settings come from flags, then the environment (SCOUT_BASE_URL, SCOUT_MODEL, SCOUT_MODEL_REVISION,
SCOUT_API_KEY), then the defaults (a local Ollama server with nomic-embed-text).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import __version__, checks, documents, embeddings, engine, patterns


def default_index_path() -> Path:
    """Per-user cache location: ``$XDG_CACHE_HOME``, ``%LOCALAPPDATA%`` on Windows, else ``~/.cache``."""
    base = os.environ.get("XDG_CACHE_HOME") or (os.environ.get("LOCALAPPDATA") if os.name == "nt" else None)
    return (Path(base) if base else Path.home() / ".cache") / "hermes-scout" / "index.db"


_RESULT_SCOPE_HELP = (
    "only show results from matching files, within the folder's stored scope (repeatable). It never "
    "changes what is indexed; use `hermes-scout index FOLDER --scope` for that"
)


def _fraction(text: str) -> float:
    """argparse type for a number from 0 to 1."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError(f"must be between 0 and 1, got {text}")
    return value


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--base-url",
        default=os.environ.get("SCOUT_BASE_URL", embeddings.DEFAULT_BASE_URL),
        help="OpenAI-compatible embeddings base URL (default: %(default)s)",
    )
    common.add_argument(
        "--model",
        default=os.environ.get("SCOUT_MODEL", embeddings.DEFAULT_MODEL),
        help="embedding model name (default: %(default)s)",
    )
    common.add_argument(
        "--model-revision",
        default=os.environ.get("SCOUT_MODEL_REVISION") or None,
        help="any label for the model's weights; change it to rebuild the index when a server without "
        "digests (not Ollama) gets new weights under the same name",
    )
    common.add_argument("--index", type=Path, default=None, help=f"index database (default: {default_index_path()})")
    common.add_argument("--chunk-chars", type=int, default=1200, help="chunk size in characters (default: 1200)")
    common.add_argument("--max-files", type=int, default=2000, help="files indexed per folder (default: 2000)")
    common.add_argument("--max-file-kb", type=int, default=1000, help="skip larger files (default: 1000)")
    common.add_argument("--no-gitignore", action="store_true", help="also index files that .gitignore files ignore")
    common.add_argument(
        "--no-documents", action="store_true", help="skip documents (PDF, Word, Excel, PowerPoint, OpenDocument)"
    )

    parser = argparse.ArgumentParser(
        prog="hermes-scout", description="Search local files by meaning, using embeddings."
    )
    parser.add_argument("--version", action="version", version=f"hermes-scout {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", parents=[common], help="search a folder by meaning")
    search.add_argument("query", help="what to look for, in natural language")
    search.add_argument("path", nargs="?", default=".", help="folder to search (default: current folder)")
    search.add_argument("-k", "--top-k", type=int, default=5, help="passages to show (default: 5)")
    search.add_argument(
        "-g",
        "--glob",
        action="append",
        default=[],
        help="only show results from matching files, e.g. '*.md', 'docs/' or 'src/**/*.py' (repeatable)",
    )
    search.add_argument("--scope", action="append", default=[], help=_RESULT_SCOPE_HELP)
    search.add_argument(
        "--ranking",
        choices=engine.RANKINGS,
        default="hybrid",
        help="hybrid: meaning, exact words first for code names (default); semantic: meaning; keyword: words",
    )
    search.add_argument(
        "--diversity",
        type=_fraction,
        default=0.0,
        help="0 to 1: how strongly to spread results over different passages instead of near-duplicates "
        "(default: 0, off; ignored by --ranking keyword)",
    )
    search.add_argument("--json", action="store_true", help="print the result as JSON")

    similar = sub.add_parser("similar", parents=[common], help="find files related to a file or a passage")
    similar.add_argument("file", nargs="?", help="a file in the folder to find related files for")
    similar.add_argument("--text", help="a passage to find related files for, instead of a file")
    similar.add_argument("--lines", help="only use this part of the file, e.g. 10-40")
    similar.add_argument("--in", dest="path", default=".", help="folder to look in (default: current folder)")
    similar.add_argument("-k", "--top-k", type=int, default=5, help="related files to show (default: 5)")
    similar.add_argument(
        "-g", "--glob", action="append", default=[], help="only show results from matching files (repeatable)"
    )
    similar.add_argument("--scope", action="append", default=[], help=_RESULT_SCOPE_HELP)
    similar.add_argument("--json", action="store_true", help="print the result as JSON")

    index = sub.add_parser("index", parents=[common], help="build or refresh the index for a folder")
    index.add_argument("path", nargs="?", default=".", help="folder to index (default: current folder)")
    stored = index.add_mutually_exclusive_group()
    stored.add_argument(
        "--scope",
        action="append",
        default=[],
        help="set the folder's stored scope: from now on only matching files, e.g. '*.md' or 'docs/', are "
        "indexed (repeatable). Other files are never opened, stored or sent to the embeddings server, and "
        "their passages leave the searchable index in this run",
    )
    stored.add_argument(
        "--clear-scope", action="store_true", help="remove the folder's stored scope: index every eligible file"
    )

    sub.add_parser("doctor", parents=[common], help="check the embeddings server, the model and keyword search")
    sub.add_parser("status", parents=[common], help="list the indexed folders")
    clear = sub.add_parser("clear", parents=[common], help="forget a folder's index (or every index with --all)")
    clear.add_argument("path", nargs="?", help="folder whose index to forget")
    clear.add_argument("--all", action="store_true", help="forget every folder's index")
    return parser


def _identity(args: argparse.Namespace) -> engine.IndexIdentity:
    """The settings that name this run's index partition (see ``engine.IndexIdentity``)."""
    return engine.IndexIdentity(args.model, args.base_url, max(1, args.chunk_chars), args.model_revision)


def _maintenance(args: argparse.Namespace, embed: engine.Embedder, api_key: str | None) -> int:
    """``doctor``, ``status`` and ``clear``: commands about the index rather than one folder's search."""
    index_path = args.index or default_index_path()
    if args.command == "clear" and bool(args.path) == bool(args.all):
        print("error: give a FOLDER or --all", file=sys.stderr)
        return 2
    conn = _open_index(index_path)
    try:
        if args.command == "doctor":
            found = checks.run_checks(
                base_url=args.base_url,
                model=args.model,
                embed=embed,
                conn=conn,
                index_path=index_path,
                identity=_identity(args),
                digest=embeddings.model_digest(args.base_url, args.model, api_key=api_key),
                folder_scopes=True,
            )
            print(checks.format_checks(found))
            return 0 if all(c.ok for c in found) else 1
        if args.command == "status":
            print(checks.format_status(conn))
            return 0
        root = None if args.all else Path(args.path).expanduser().resolve()
        forgotten = engine.clear_index(conn, root)
        print(f"Forgot the index of {'every folder' if root is None else root} ({forgotten} files).")
        return 0
    finally:
        conn.close()


def _open_index(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    engine.ensure_schema(conn)
    return conn


def _preview(text: str) -> str:
    """The one line shown under a result. A passage from a document starts with its ``[page N]``,
    ``[slide N]`` or ``[sheet Name]`` marker, so the line that follows is kept with it: on its own the
    marker says where the passage is but nothing about what it says."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and documents.LOCATION.match(lines[0]):
        return " ".join(lines[:2])
    return lines[0] if lines else ""


def _print_results(results: list[dict[str, Any]]) -> None:
    if not results:
        print("No matching passages.")
        return
    for result in results:
        score = "  -  " if result["score"] is None else f"{result['score']:.2f}"
        print(f"{score}  {result['path']}:{result['lines']}")
        print(f"      {_preview(result['text'])[:100]}")


def _similar(
    args: argparse.Namespace, conn: sqlite3.Connection, root: Path, index_id: str, embed: engine.Embedder
) -> Any:
    """Results for ``similar``, or an error message (str) when the input is unusable."""
    if bool(args.file) == bool(args.text):
        return "give either a FILE or --text, not both"
    path_filter = patterns.all_of(
        patterns.PathFilter(engine.stored_scope(conn, root)),
        patterns.PathFilter(args.scope),
        patterns.PathFilter(args.glob),
    )
    top_k = max(1, args.top_k)
    if args.text:
        return engine.similar(conn, root, index_id, embed([args.text])[0], top_k, path_filter)
    target = Path(args.file).expanduser()
    target = (target if target.is_absolute() else Path.cwd() / target).resolve()
    if not target.is_relative_to(root):
        target = (root / args.file).resolve()  # also accept a path relative to the folder
    if not target.is_relative_to(root):
        return f"{args.file} is not inside {root}"
    rel = target.relative_to(root).as_posix()
    lines = None
    if args.lines:
        first, _, last = args.lines.partition("-")
        try:
            lines = (int(first), int(last or first))
        except ValueError:
            return f"--lines must look like 10-40, got {args.lines!r}"
    vector = engine.file_vector(conn, root, index_id, rel, lines)
    if vector is None:
        return f"{rel} is not in the index (check its extension, size and .gitignore, and --lines)"
    return engine.similar(conn, root, index_id, vector, top_k, path_filter, exclude_path=rel)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    api_key = os.environ.get("SCOUT_API_KEY") or None
    if embeddings.without_login(args.base_url) != args.base_url:
        print(f"warning: {embeddings.LOGIN_IGNORED}", file=sys.stderr)
        args.base_url = embeddings.without_login(args.base_url)

    def embed(texts: list[str]) -> list[list[float]]:
        return embeddings.embed_texts(texts, base_url=args.base_url, model=args.model, api_key=api_key)

    if args.command in ("doctor", "status", "clear"):
        return _maintenance(args, embed, api_key)
    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        print(f"error: not a folder: {root}", file=sys.stderr)
        return 2

    identity = _identity(args)
    conn = _open_index(args.index or default_index_path())
    stale: str | None = None
    try:
        # Only `index --scope` / `--clear-scope` change the folder's stored scope. A search's --scope
        # narrows its own results and never changes what is indexed.
        if args.command == "index" and (args.scope or args.clear_scope):
            wanted = patterns.PathFilter(args.scope).globs
            previous = engine.scope_record(conn, root)
            if previous and previous[0] != wanted:
                what = "removes" if not wanted else f"{', '.join(wanted)} replaces"
                print(
                    f"note: {what} the stored scope {', '.join(previous[0])} "
                    f"({engine.SCOPE_SOURCES[previous[1]]}) for {root}",
                    file=sys.stderr,
                )
            engine.set_stored_scope(conn, root, wanted)
        scope = patterns.PathFilter(engine.stored_scope(conn, root))
        cap = max(1, args.max_files)
        files, capped = engine.collect_files(
            root,
            max_files=cap,
            max_file_bytes=max(1, args.max_file_kb) * 1024,
            respect_gitignore=not args.no_gitignore,
            read_documents=not args.no_documents,
            scope=scope,
        )
        if capped:
            print(
                f"note: {root} holds more than --max-files ({cap}) files to index. Only the first {cap} "
                "are searched, and any beyond that leave the index. Raise --max-files to cover them.",
                file=sys.stderr,
            )
        warm_keyword = (
            args.command == "search"
            and engine.effective_ranking(conn, args.ranking)[0] == "keyword"
            and engine.has_partition(conn, root, identity.id)
        )
        if warm_keyword:  # no network at all: no digest lookup, no embedding of changed files
            stats = engine.stats_without_refresh(conn, root, identity.id, files)
            stale = engine.stale_note(stats["changed_files"])
        else:
            digest = embeddings.model_digest(args.base_url, args.model, api_key=api_key)
            stats = engine.update_index(conn, root, identity, embed, files, digest=digest, scope=scope)
        if args.command == "index":
            print(_index_summary(stats))
            return 0
        if args.command == "similar":
            results = _similar(args, conn, root, identity.id, embed)
            if isinstance(results, str):
                print(f"error: {results}", file=sys.stderr)
                return 2
            head: dict[str, Any] = {
                "source": {"file": args.file, "lines": args.lines} if args.file else {"text": args.text}
            }
        else:
            ranking, note = engine.effective_ranking(conn, args.ranking)
            if note:
                print(f"note: {note}", file=sys.stderr)
            vector = embed([args.query])[0] if ranking != "keyword" else None
            results = engine.search(
                conn,
                root,
                identity.id,
                vector,
                max(1, args.top_k),
                patterns.all_of(scope, patterns.PathFilter(args.scope), patterns.PathFilter(args.glob)),
                query=args.query,
                ranking=ranking,
                diversity=args.diversity,
            )
            head = {"query": args.query, "ranking": ranking}
            note = " ".join(n for n in (note, stale) if n) or None
            if stale:
                print(f"note: {stale}", file=sys.stderr)
            if note:
                head["note"] = note
    except embeddings.EmbeddingError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        payload = {
            **head,
            "root": str(root),
            "model": args.model,
            "index_id": identity.id,
            **({"scope": scope.globs} if scope else {}),
            **(
                {"result_scope": patterns.PathFilter(args.scope).globs}
                if args.command != "index" and args.scope
                else {}
            ),
            "results": results,
            "index": stats,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_results(results)
    return 0


def _index_summary(stats: dict[str, Any]) -> str:
    """One line for ``index``, saying why the partition was rebuilt or legacy rows removed."""
    line = (
        f"Indexed {stats['indexed_files']} new or changed files, reused {stats['reused_files']}, "
        f"removed {stats['removed_files']}; {stats['chunks']} chunks in the index."
    )
    if stats.get("rebuild_reason"):
        line += f" Rebuilt: {stats['rebuild_reason']}."
    if stats.get("legacy_removed_files"):
        line += f" Removed {stats['legacy_removed_files']} files indexed by a version before 0.6.0."
    if stats.get("scope_removed_files"):
        line += f" Removed {stats['scope_removed_files']} files outside the stored scope from the searchable index."
    if not stats.get("digest_checked"):
        line += " Model digest not checked (the server reported none); the index was kept."
    return line


if __name__ == "__main__":
    raise SystemExit(main())
