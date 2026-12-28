"""hermes-scout: find passages in local files by meaning, using embeddings.

Hermes wiring only. The search itself lives in ``engine`` (chunking, index, ranking) and the HTTP
client in ``embeddings``; both are standard library only.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import checks, embeddings, engine, patterns, schemas

logger = logging.getLogger(__name__)

__version__ = "0.7.0"

PLUGIN_ID = "hermes-scout"
API_KEY_ENV = "SCOUT_API_KEY"
DEFAULTS: dict[str, Any] = {
    "base_url": embeddings.DEFAULT_BASE_URL,
    "embedding_model": embeddings.DEFAULT_MODEL,
    "model_revision": "",
    "scope": "",
    "top_k": 5,
    "chunk_chars": 1200,
    "max_files": 2000,
    "max_file_kb": 1000,
    "respect_gitignore": True,
    "read_documents": True,
    "ranking": "hybrid",
    "diversity": 0.0,
}
# One indexing pass at a time: two concurrent first searches of a big folder would embed it twice.
_INDEX_LOCK = threading.Lock()
# Model digests by (normalised base_url, model), kept a few minutes so a normal search does not add
# a request every call; new weights are still noticed shortly after they are pulled.
DIGEST_TTL_SECONDS = 300.0
_DIGEST_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}


def _setting(ctx: Any, key: str) -> Any:
    value = ctx.get_config(key, default=DEFAULTS[key])
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() not in ("false", "no", "off", "0", "")
        return default if value is None else bool(value)
    if isinstance(default, float):  # a 0..1 fraction; out-of-range values are clamped
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return min(1.0, max(0.0, number)) if math.isfinite(number) else default
    if isinstance(default, int):
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return default
    return str(value).strip() or default


def _resolve_root(raw: Any) -> Path:
    from agent.runtime_cwd import resolve_agent_cwd

    base = resolve_agent_cwd()
    path = Path(str(raw)).expanduser() if raw else base
    return (path if path.is_absolute() else base / path).resolve()


def _read_blocked(path: Path) -> str | None:
    from agent.file_safety import get_read_block_error

    error: str | None = get_read_block_error(str(path))
    return error


def _index_path() -> Path:
    from plugins.plugin_storage import plugin_data_dir

    return Path(plugin_data_dir(PLUGIN_ID)) / "index.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_index_path(), timeout=30)
    engine.ensure_schema(conn)
    return conn


class _Endpoint:
    """The embeddings server from the settings: how to embed, and the index identity it implies."""

    def __init__(self, ctx: Any) -> None:
        from agent.secret_scope import get_secret

        configured = _setting(ctx, "base_url")
        self.base_url, self.model = embeddings.without_login(configured), _setting(ctx, "embedding_model")
        self.login_ignored = self.base_url != configured
        if self.login_ignored:
            logger.warning("hermes-scout: %s", embeddings.LOGIN_IGNORED)
        self.identity = engine.IndexIdentity(
            self.model, self.base_url, _setting(ctx, "chunk_chars"), _setting(ctx, "model_revision") or None
        )
        self.api_key = get_secret(API_KEY_ENV)
        self.opener = None
        if self.api_key:
            from hermes_cli.urllib_security import open_credentialed_url

            self.opener = open_credentialed_url

    def embed(self, texts: list[str]) -> list[list[float]]:
        return embeddings.embed_texts(
            texts, base_url=self.base_url, model=self.model, api_key=self.api_key, opener=self.opener
        )

    def digest(self) -> str | None:
        """The model digest the server reports, cached for ``DIGEST_TTL_SECONDS``."""
        key = (engine.normalize_base_url(self.base_url), self.model)
        now = time.monotonic()
        cached = _DIGEST_CACHE.get(key)
        if cached and now - cached[0] < DIGEST_TTL_SECONDS:
            return cached[1]
        found = embeddings.model_digest(self.base_url, self.model, api_key=self.api_key, opener=self.opener)
        _DIGEST_CACHE[key] = (now, found)
        return found


Prepared = tuple[Path, _Endpoint, patterns.PathFilter, sqlite3.Connection, dict[str, Any]]


def _prepare(ctx: Any, args: dict[str, Any], *, keyword_only: bool = False) -> Prepared | dict[str, Any]:
    """Resolve and check the folder, refresh its index and open it: what both tools start with.
    Returns an error dict instead when the folder is unusable.

    With ``keyword_only``, a folder already indexed with the current settings is used as stored,
    without any network request (no digest lookup, no embedding of changed files); the stats then
    say how many files changed since."""
    root = _resolve_root(args.get("path"))
    if not root.is_dir():
        return {"error": f"not a folder: {root}"}
    if blocked := _read_blocked(root):
        return {"error": blocked}
    endpoint = _Endpoint(ctx)
    conn = _connect()
    try:
        scope_or_error = _folder_scope(conn, root, patterns.PathFilter(_setting(ctx, "scope")).globs)
        if isinstance(scope_or_error, str):
            conn.close()
            return {"error": scope_or_error}
        scope = patterns.PathFilter(scope_or_error)
        cap = _setting(ctx, "max_files")
        files, capped = engine.collect_files(
            root,
            max_files=cap,
            max_file_bytes=_setting(ctx, "max_file_kb") * 1024,
            is_blocked=_read_blocked,
            respect_gitignore=_setting(ctx, "respect_gitignore"),
            read_documents=_setting(ctx, "read_documents"),
            scope=scope,
        )
    except BaseException:
        conn.close()
        raise
    identity = endpoint.identity
    try:
        if keyword_only and engine.has_keyword_index(conn) and engine.has_partition(conn, root, identity.id):
            stats = engine.stats_without_refresh(conn, root, identity.id, files)
        else:
            digest = endpoint.digest()
            with _INDEX_LOCK:
                stats = engine.update_index(conn, root, identity, endpoint.embed, files, digest=digest, scope=scope)
    except BaseException:
        conn.close()
        raise
    glob = patterns.PathFilter(args.get("glob"))
    narrowed = patterns.PathFilter(args.get("scope"))
    if scope:
        stats["scope"] = scope.globs
    if narrowed:
        stats["result_scope"] = narrowed.globs
    if capped:
        stats["capped_at"] = cap
    return root, endpoint, patterns.all_of(scope, narrowed, glob), conn, stats


def _folder_scope(conn: sqlite3.Connection, root: Path, setting: list[str]) -> list[str] | str:
    """The folder's one stored scope, reconciled with the plugin's ``scope`` setting, or an error.

    A folder has one stored scope in the index file, which the command line (``index --scope``) and
    this setting share, so neither silently undoes the other's index runs:

    * setting empty: the folder's stored scope applies (one the setting wrote earlier is removed);
    * setting set: it is written as the folder's stored scope, unless the command line set a
      different one; then nothing is indexed and the error says how to settle it.

    A ``scope`` tool argument is not involved: it only narrows one call's results."""
    record = engine.scope_record(conn, root)
    if not setting:
        if record and record[1] == "plugin":
            engine.set_stored_scope(conn, root, [], source="plugin")
            return []
        return record[0] if record else []
    if record and record[1] == "cli" and record[0] != setting:
        return (
            f"{root} has a stored scope ({', '.join(record[0])}, {engine.SCOPE_SOURCES['cli']}) that differs "
            f"from the plugin's scope setting ({', '.join(setting)}); nothing was indexed. Make them match, "
            f"or remove the folder's stored scope with `hermes-scout index {root} --clear-scope`."
        )
    if record != (setting, "plugin"):
        engine.set_stored_scope(conn, root, setting, source="plugin")
    return setting


def _top_k(ctx: Any, args: dict[str, Any]) -> int:
    return min(20, max(1, int(args.get("top_k") or _setting(ctx, "top_k"))))


def _search(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"error": "query is required"}
    if args.get("ranking"):
        ranking = str(args["ranking"]).strip().lower()
        if ranking not in engine.RANKINGS:
            return {"error": f"ranking must be one of {', '.join(engine.RANKINGS)}"}
    else:  # the setting; an unknown value there falls back to the default instead of failing every search
        ranking = str(_setting(ctx, "ranking")).strip().lower()
        if ranking not in engine.RANKINGS:
            ranking = DEFAULTS["ranking"]
    top_k = _top_k(ctx, args)
    prepared = _prepare(ctx, args, keyword_only=ranking == "keyword")
    if isinstance(prepared, dict):
        return prepared
    root, endpoint, path_filter, conn, stats = prepared
    index_id = endpoint.identity.id
    try:
        ranking, note = engine.effective_ranking(conn, ranking)
        vector = endpoint.embed([query])[0] if ranking != "keyword" else None
        results = engine.search(
            conn,
            root,
            index_id,
            vector,
            top_k,
            path_filter,
            query=query,
            ranking=ranking,
            diversity=_setting(ctx, "diversity"),
        )
    finally:
        conn.close()
    out = {
        "query": query,
        "ranking": ranking,
        "root": str(root),
        "model": endpoint.model,
        "index_id": index_id,
        "results": results,
        "index": stats,
    }
    note = " ".join(n for n in (note, engine.stale_note(stats.get("changed_files", 0))) if n)
    if note:
        out["note"] = note
    _report_filters(out, args, stats, endpoint)
    return out


def _parse_lines(raw: Any) -> tuple[int, int] | None:
    """``"10-40"`` or ``"12"`` as an inclusive line range; ``None`` for no range."""
    text = str(raw or "").strip()
    if not text:
        return None
    first, _, last = text.partition("-")
    problem = f"lines must look like '10-40', got {text!r}"
    try:
        start, end = int(first), int(last or first)
    except ValueError:
        raise ValueError(problem) from None
    if start < 1 or end < start:
        raise ValueError(problem)
    return start, end


def _similar(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    file_arg = str(args.get("file") or "").strip()
    text = str(args.get("text") or "").strip()
    if bool(file_arg) == bool(text):
        return {"error": "give either file (a file in the folder) or text (a passage), not both"}
    try:
        lines = _parse_lines(args.get("lines"))
    except ValueError as err:
        return {"error": str(err)}
    top_k = _top_k(ctx, args)
    prepared = _prepare(ctx, args)
    if isinstance(prepared, dict):
        return prepared
    root, endpoint, path_filter, conn, stats = prepared
    index_id = endpoint.identity.id
    try:
        rel = None
        if file_arg:
            target = Path(file_arg).expanduser()
            target = (target if target.is_absolute() else root / target).resolve()
            try:
                rel = target.relative_to(root).as_posix()
            except ValueError:
                return {"error": f"file is not inside the folder {root}: {file_arg}"}
            vector = engine.file_vector(conn, root, index_id, rel, lines)
            if vector is None:
                return {
                    "error": f"{rel} is not in the index (check its extension, size and .gitignore, and the line range)"
                }
        else:
            vector = endpoint.embed([text])[0]
        results = engine.similar(conn, root, index_id, vector, top_k, path_filter, exclude_path=rel)
    finally:
        conn.close()
    out: dict[str, Any] = {
        "root": str(root),
        "model": endpoint.model,
        "index_id": index_id,
        "results": results,
        "index": stats,
    }
    out["source"] = {"file": rel, "lines": args.get("lines") or None} if rel else {"text": text}
    _report_filters(out, args, stats, endpoint)
    return out


def _report_filters(out: dict[str, Any], args: dict[str, Any], stats: dict[str, Any], endpoint: _Endpoint) -> None:
    """Say which result glob and which indexing scope the answer used, whether the folder was only
    partly indexed, and warn about ignored login details."""
    if glob := patterns.PathFilter(args.get("glob")):
        out["glob"] = glob.globs
    for key in ("scope", "result_scope"):
        if key in stats:
            out[key] = stats.pop(key)
    if note := engine.capped_note(stats.pop("capped_at", 0), "the max_files setting"):
        out["note"] = " ".join(n for n in (note, out.get("note")) if n)
    if endpoint.login_ignored:
        out["note"] = " ".join(n for n in (out.get("note"), embeddings.LOGIN_IGNORED.capitalize() + ".") if n)


def _make_handler(ctx: Any, name: str, run: Callable[[Any, dict[str, Any]], dict[str, Any]]) -> Callable[..., str]:
    def handler(args: dict[str, Any], **_kwargs: Any) -> str:
        try:
            return json.dumps(run(ctx, args or {}), ensure_ascii=False)
        except embeddings.EmbeddingError as err:
            return json.dumps({"error": str(err)})
        except (OSError, ValueError, sqlite3.Error) as err:
            logger.warning("%s failed", name, exc_info=True)
            return json.dumps({"error": f"{name} failed: {err}"})

    return handler


COMMAND_HELP = """/scout status: list the indexed folders
/scout doctor: check the embeddings server, the model and keyword search
/scout index [folder]: build or refresh a folder's index now (default: the working directory)
/scout clear [folder|all]: forget a folder's index, or every index"""


def _command(ctx: Any, raw_args: str) -> str:
    """``/scout``: status, health checks and index upkeep without asking the model."""
    action, _, rest = (raw_args or "").strip().partition(" ")
    action, rest = action.lower(), rest.strip()
    try:
        if action == "status":
            conn = _connect()
            try:
                return checks.format_status(conn)
            finally:
                conn.close()
        if action == "doctor":
            endpoint = _Endpoint(ctx)
            conn = _connect()
            try:
                found = checks.run_checks(
                    base_url=endpoint.base_url,
                    model=endpoint.model,
                    embed=endpoint.embed,
                    conn=conn,
                    index_path=_index_path(),
                    identity=endpoint.identity,
                    digest=endpoint.digest(),
                    scope=patterns.PathFilter(_setting(ctx, "scope")).globs,
                )
            finally:
                conn.close()
            return checks.format_checks(found)
        if action == "index":
            prepared = _prepare(ctx, {"path": rest or None})
            if isinstance(prepared, dict):
                return f"error: {prepared['error']}"
            root, *_, conn, stats = prepared
            conn.close()
            line = (
                f"{root}: indexed {stats['indexed_files']} new or changed files, reused {stats['reused_files']}, "
                f"removed {stats['removed_files']}; {stats['chunks']} chunks in the index."
            )
            if note := engine.capped_note(stats.get("capped_at", 0), "the max_files setting"):
                line += f" {note}"
            if stats.get("rebuild_reason"):
                line += f" Rebuilt: {stats['rebuild_reason']}."
            if stats.get("legacy_removed_files"):
                line += f" Removed {stats['legacy_removed_files']} files indexed by a version before 0.6.0."
            if stats.get("scope_removed_files"):
                line += (
                    f" Removed {stats['scope_removed_files']} files outside the stored scope from the searchable index."
                )
            if not stats.get("digest_checked"):
                line += " Model digest not checked (the server reported none); the index was kept."
            return line
        if action == "clear":
            if not rest:
                return "Say which index to forget: /scout clear <folder>, or /scout clear all"
            target: Path | None = None if rest.lower() == "all" else _resolve_root(rest)
            conn = _connect()
            try:
                with _INDEX_LOCK:
                    forgotten = engine.clear_index(conn, target)
            finally:
                conn.close()
            where = "every folder" if target is None else str(target)
            return f"Forgot the index of {where} ({forgotten} files). The next search indexes it again."
    except embeddings.EmbeddingError as err:
        return f"error: {err}"
    except (OSError, ValueError, sqlite3.Error) as err:
        logger.warning("/scout %s failed", action, exc_info=True)
        return f"error: /scout {action} failed: {err}"
    return COMMAND_HELP


_SKILL_MD = Path(__file__).parent / "skills" / "scout" / "SKILL.md"


def _register_skill(ctx: Any) -> None:
    """The bundled skill, on Hermes versions that support plugin skills; never fatal."""
    if not hasattr(ctx, "register_skill") or not _SKILL_MD.is_file():
        return
    try:
        ctx.register_skill("scout", _SKILL_MD, description="When to search local files with the scout tools")
    except Exception:  # a skill must never take the tools down
        logger.debug("hermes-scout skill not registered", exc_info=True)


def register(ctx: Any) -> None:
    ctx.register_tool(
        name="scout_search",
        toolset="hermes_scout",
        schema=schemas.SCOUT_SEARCH,
        handler=_make_handler(ctx, "scout_search", _search),
        description="Search local files by meaning and keywords",
        emoji="🔎",
    )
    ctx.register_tool(
        name="scout_similar",
        toolset="hermes_scout",
        schema=schemas.SCOUT_SIMILAR,
        handler=_make_handler(ctx, "scout_similar", _similar),
        description="Find files related to a file or passage",
        emoji="🧭",
    )
    if hasattr(ctx, "register_command"):
        ctx.register_command(
            "scout",
            handler=lambda raw_args="": _command(ctx, raw_args),
            description="hermes-scout index status, health checks and upkeep",
            args_hint="[status|doctor|index [folder]|clear <folder|all>]",
        )
    _register_skill(ctx)
