"""Health checks and index status, shared by the ``/scout`` command and ``hermes-scout doctor``.

Standard library only; no Hermes imports, so the command line can use it on its own.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import embeddings, engine


@dataclass(frozen=True)
class Check:
    ok: bool
    label: str
    detail: str


def run_checks(
    *,
    base_url: str,
    model: str,
    embed: Callable[[list[str]], list[list[float]]],
    conn: sqlite3.Connection,
    index_path: Path | None = None,
    identity: engine.IndexIdentity | None = None,
    digest: str | None = None,
    scope: list[str] | None = None,
    folder_scopes: bool = False,
) -> list[Check]:
    """Everything a search needs: the embeddings server and model, keyword search, the index.

    With ``identity``, also the model digest the server reports (``digest``: what a rebuild is
    decided on) and the stored partitions the current settings do not use."""
    checks: list[Check] = []
    try:
        [vector] = embed(["hermes-scout health check"])
        # A diagnostic only, never an index key: the same weights give the same fingerprint.
        probe = hashlib.sha256(",".join(f"{v:.3f}" for v in vector).encode()).hexdigest()[:12]
        checks.append(
            Check(
                True,
                "Embeddings",
                f"{embeddings.display_url(base_url)} answered with {len(vector)}-number vectors from {model} "
                f"(probe fingerprint {probe})",
            )
        )
    except embeddings.EmbeddingError as err:
        checks.append(Check(False, "Embeddings", str(err)))
    if identity is not None:
        if digest:
            detail = f"{model} digest {digest[:19]}, reported by the server; a new digest rebuilds the index"
        else:
            detail = (
                f"digest not checked: the server gave none for {model} (only Ollama reports one, and the "
                "lookup gives up on any error); set model_revision (--model-revision) when its weights change"
            )
        checks.append(Check(True, "Model", detail))

    records = engine.scope_records(conn)
    stored = "; ".join(
        f"{root}: {', '.join(globs)} ({engine.SCOPE_SOURCES[source]})"
        for root, (globs, source) in sorted(records.items())
    )
    if scope is not None:  # the plugin: its `scope` setting, written as each folder's stored scope
        if scope:
            detail = f"setting: only {', '.join(scope)}; other files are never read or sent to the embeddings server"
        else:
            detail = "setting: empty (each folder's stored scope applies; with none, every eligible file)"
        if stored:
            detail += f". Stored per folder: {stored}"
        conflicts = [root for root, (globs, source) in records.items() if scope and source == "cli" and globs != scope]
        if conflicts:
            detail += (
                f". {len(conflicts)} folder(s) have a stored scope that differs from the scope setting, so the "
                "plugin will not index them until they match: " + ", ".join(sorted(conflicts))
            )
        checks.append(Check(not conflicts, "Scope", detail))
    if folder_scopes:  # the command line: each folder's stored scope and who set it
        if stored:
            detail = stored + " (other files in these folders are never read or sent to the embeddings server)"
        else:
            detail = "no folder has a stored scope; every eligible file is indexed (set one with index --scope)"
        checks.append(Check(True, "Scope", detail))

    if engine.has_keyword_index(conn):
        checks.append(Check(True, "Keyword search", "SQLite full-text search (FTS5) is available"))
    else:
        checks.append(Check(False, "Keyword search", engine.NO_KEYWORD_NOTE))

    folders = engine.index_overview(conn)
    where = f" at {index_path}" if index_path else ""
    size = ""
    if index_path is not None and index_path.exists():
        size = f", {index_path.stat().st_size / 1_048_576:.1f} MB"
    detail = f"{len({f['root'] for f in folders})} folder(s) indexed{where}{size}"
    if identity is not None and (others := engine.other_partitions(conn, None, identity.id)):
        listed = "; ".join(f"{p['root']} ({_describe(p)})" for p in others)
        detail += (
            f". {len(others)} partition(s) not used by the current settings: {listed}. They keep their text "
            "until you clear the folder (hermes-scout clear FOLDER, or /scout clear FOLDER)"
        )
    checks.append(Check(True, "Index", detail))
    return checks


def _describe(partition: dict[str, object]) -> str:
    if partition["legacy"]:
        return f"{partition['model']}, from before 0.6.0, deleted when the folder is next indexed"
    parts = [str(partition["model"]), f"chunk {partition['chunk_chars']}"]
    if partition["model_revision"]:
        parts.append(f"revision {partition['model_revision']}")
    if partition["digest"]:
        parts.append(f"digest {str(partition['digest'])[:19]}")
    return ", ".join(parts)


def format_checks(checks: list[Check]) -> str:
    lines = [f"{'OK  ' if c.ok else 'FAIL'}  {c.label}: {c.detail}" for c in checks]
    failed = sum(not c.ok for c in checks)
    lines.append("All checks passed." if not failed else f"{failed} check(s) failed; see above for how to fix them.")
    return "\n".join(lines)


def format_status(conn: sqlite3.Connection) -> str:
    folders = engine.index_overview(conn)
    if not folders:
        return "No folders indexed yet. The first search of a folder indexes it."
    lines = [f"{len({f['root'] for f in folders})} folder(s) indexed:"]
    lines += [f"  {f['root']}  ({_describe(f)}): {f['files']} files, {f['chunks']} chunks" for f in folders]
    return "\n".join(lines)
