"""The Hermes wiring in __init__.py, run against stand-ins for the Hermes helpers it imports."""

import json
import sys
import types
from pathlib import Path

import pytest
from test_engine import toy_embed


class FakeCtx:
    def __init__(self, settings=None):
        self.settings = settings or {}
        self.tools = []
        self.commands = {}
        self.skills = []

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands[name] = handler

    def register_skill(self, name, path, description=""):
        self.skills.append((name, Path(path)))


def _module(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    """The plugin package with Hermes's helpers replaced: the working directory is ``tmp_path/work``,
    plugin data goes to ``tmp_path/data``, ``.env`` files are read-blocked and no secret is set."""
    work, data = tmp_path / "work", tmp_path / "data"
    work.mkdir()
    for package in ("agent", "plugins", "hermes_cli"):
        _module(monkeypatch, package)
    _module(monkeypatch, "agent.runtime_cwd", resolve_agent_cwd=lambda: work)
    _module(
        monkeypatch,
        "agent.file_safety",
        get_read_block_error=lambda path: "blocked by Hermes" if path.endswith(".env") else None,
    )
    _module(monkeypatch, "agent.secret_scope", get_secret=lambda name, default=None: None)

    def plugin_data_dir(name):
        data.mkdir(exist_ok=True)
        return data

    _module(monkeypatch, "plugins.plugin_storage", plugin_data_dir=plugin_data_dir)

    import hermes_scout as module

    calls = []

    def fake_embed(texts, **kwargs):
        calls.append((texts, kwargs))
        return toy_embed(texts)

    monkeypatch.setattr(module.embeddings, "embed_texts", fake_embed)
    module.work, module.calls = work, calls
    return module


def _call(plugin, args, settings=None, tool="scout_search"):
    ctx = FakeCtx(settings)
    plugin.register(ctx)
    [found] = [t for t in ctx.tools if t["name"] == tool]
    return json.loads(found["handler"](args))


def test_registers_exactly_the_declared_tools(plugin):
    ctx = FakeCtx()
    plugin.register(ctx)
    assert [(t["name"], t["schema"]["name"], t["toolset"]) for t in ctx.tools] == [
        ("scout_search", "scout_search", "hermes_scout"),
        ("scout_similar", "scout_similar", "hermes_scout"),
    ]
    manifest = (Path(plugin.__file__).parent / "plugin.yaml").read_text(encoding="utf-8")
    assert "  - scout_search\n  - scout_similar\n" in manifest
    assert ctx.tools[0]["schema"]["parameters"]["required"] == ["query"]


def test_search_resolves_relative_paths_and_ranks_results(plugin):
    notes = plugin.work / "notes"
    notes.mkdir()
    (notes / "retries.md").write_text("The client backs off and retries after a 429 rate limit.", encoding="utf-8")
    (notes / "pasta.md").write_text("Boil pasta in salted water.", encoding="utf-8")

    out = _call(plugin, {"query": "how are rate limit retries handled", "path": "notes", "top_k": 1})
    assert out["root"] == str(notes.resolve())
    assert [r["path"] for r in out["results"]] == ["retries.md"]
    assert out["index"]["indexed_files"] == 2


def test_settings_reach_the_embeddings_client(plugin):
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    settings = {"base_url": "http://127.0.0.1:1234/v1", "embedding_model": "my-embedder"}
    out = _call(plugin, {"query": "alpha"}, settings)
    assert out["model"] == "my-embedder"
    _, kwargs = plugin.calls[-1]
    assert (kwargs["base_url"], kwargs["model"], kwargs["api_key"]) == ("http://127.0.0.1:1234/v1", "my-embedder", None)


def test_blocked_files_are_never_embedded(plugin):
    (plugin.work / "notes.txt").write_text("public notes", encoding="utf-8")
    (plugin.work / "secrets.env").write_text("KEY=value", encoding="utf-8")
    _call(plugin, {"query": "notes"})
    embedded = [text for texts, _ in plugin.calls for text in texts]
    assert "KEY=value" not in embedded and "public notes" in embedded


def test_invalid_numeric_settings_fall_back_to_defaults(plugin):
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    out = _call(plugin, {"query": "alpha"}, {"top_k": "lots", "max_files": None})
    assert len(out["results"]) == 1


@pytest.mark.parametrize(
    "args,message",
    [
        ({}, "query is required"),
        ({"query": "x", "path": "missing-folder"}, "not a folder"),
    ],
)
def test_bad_arguments_return_an_error(plugin, args, message):
    assert message in _call(plugin, args)["error"]


def test_embedding_errors_come_back_as_a_tool_error(plugin, monkeypatch):
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")

    def unreachable(texts, **kwargs):
        raise plugin.embeddings.EmbeddingError("cannot reach the embeddings server at http://x")

    monkeypatch.setattr(plugin.embeddings, "embed_texts", unreachable)
    assert _call(plugin, {"query": "alpha"}) == {"error": "cannot reach the embeddings server at http://x"}


def test_glob_filters_results_and_gitignore_is_respected(plugin):
    (plugin.work / ".gitignore").write_text("private/\n", encoding="utf-8")
    for folder in ("docs", "src", "private"):
        (plugin.work / folder).mkdir()
    (plugin.work / "docs" / "a.md").write_text("alpha notes", encoding="utf-8")
    (plugin.work / "src" / "a.py").write_text("alpha code", encoding="utf-8")
    (plugin.work / "private" / "a.md").write_text("alpha private", encoding="utf-8")
    out = _call(plugin, {"query": "alpha", "glob": "*.md"})
    assert [r["path"] for r in out["results"]] == ["docs/a.md"] and out["glob"] == ["*.md"]
    out = _call(plugin, {"query": "alpha", "glob": "*.md"}, {"respect_gitignore": "false"})
    assert sorted(r["path"] for r in out["results"]) == ["docs/a.md", "private/a.md"]


def _notes(plugin):
    folder = plugin.work / "notes"
    folder.mkdir()
    (folder / "retries.md").write_text("The client retries after a 429 rate limit.", encoding="utf-8")
    (folder / "limits.md").write_text("Rate limit windows reset every minute.", encoding="utf-8")
    (folder / "pasta.md").write_text("Boil pasta in salted water.", encoding="utf-8")
    return folder


@pytest.mark.parametrize(
    "setting,expected",
    [(None, 0.0), ("0.4", 0.4), (0.7, 0.7), ("5", 1.0), ("-1", 0.0), ("lots", 0.0), ("nan", 0.0)],
)
def test_diversity_setting_reaches_the_search_and_is_clamped(plugin, monkeypatch, setting, expected):
    _notes(plugin)
    seen = []
    real_search = plugin.engine.search

    def spy(*args, **kwargs):
        seen.append(kwargs["diversity"])
        return real_search(*args, **kwargs)

    monkeypatch.setattr(plugin.engine, "search", spy)
    settings = {} if setting is None else {"diversity": setting}
    out = _call(plugin, {"query": "rate limit", "path": "notes"}, settings)
    assert out["results"] and seen == [expected]


def test_search_rankings(plugin):
    _notes(plugin)
    out = _call(plugin, {"query": "pasta", "path": "notes", "ranking": "keyword"})
    assert out["ranking"] == "keyword" and [r["path"] for r in out["results"]] == ["pasta.md"]
    out = _call(plugin, {"query": "rate limit", "path": "notes"})
    assert out["ranking"] == "hybrid" and out["results"][0]["path"] in {"retries.md", "limits.md"}
    assert "ranking must be one of" in _call(plugin, {"query": "x", "ranking": "fuzzy"})["error"]


def test_similar_from_a_file_skips_the_file_itself(plugin):
    _notes(plugin)
    out = _call(plugin, {"file": "retries.md", "path": "notes", "top_k": 2}, tool="scout_similar")
    assert out["source"] == {"file": "retries.md", "lines": None}
    assert [r["path"] for r in out["results"]] == ["limits.md", "pasta.md"]
    out = _call(plugin, {"file": "retries.md", "lines": "1-1", "path": "notes"}, tool="scout_similar")
    assert out["source"]["lines"] == "1-1" and "retries.md" not in [r["path"] for r in out["results"]]


def test_similar_from_text(plugin):
    _notes(plugin)
    out = _call(plugin, {"text": "salted pasta water", "path": "notes", "top_k": 1}, tool="scout_similar")
    assert out["source"] == {"text": "salted pasta water"} and out["results"][0]["path"] == "pasta.md"


@pytest.mark.parametrize(
    "args,message",
    [
        ({}, "give either file"),
        ({"file": "a.md", "text": "x"}, "give either file"),
        ({"file": "retries.md", "lines": "9-2"}, "lines must look like"),
        ({"file": "retries.md", "lines": "x"}, "lines must look like"),
        ({"file": "../outside.md"}, "not inside the folder"),
        ({"file": "missing.md"}, "is not in the index"),
        ({"file": "retries.md", "path": "missing-folder"}, "not a folder"),
    ],
)
def test_similar_rejects_bad_input(plugin, args, message):
    _notes(plugin)
    out = _call(plugin, {"path": "notes", **args}, tool="scout_similar")
    assert message in out["error"]


def test_ranking_setting_is_the_default_and_bad_values_fall_back(plugin):
    _notes(plugin)
    out = _call(plugin, {"query": "pasta", "path": "notes"}, {"ranking": "keyword"})
    assert out["ranking"] == "keyword" and [r["path"] for r in out["results"]] == ["pasta.md"]
    out = _call(plugin, {"query": "pasta", "path": "notes", "ranking": "semantic"}, {"ranking": "keyword"})
    assert out["ranking"] == "semantic"
    assert _call(plugin, {"query": "pasta", "path": "notes"}, {"ranking": "nonsense"})["ranking"] == "hybrid"


def test_without_fts5_search_notes_the_fallback(plugin, monkeypatch):
    _notes(plugin)
    monkeypatch.setattr(plugin.engine, "has_keyword_index", lambda conn: False)
    out = _call(plugin, {"query": "pasta", "path": "notes", "ranking": "keyword"})
    assert out["ranking"] == "semantic" and out["note"] == plugin.engine.NO_KEYWORD_NOTE
    assert out["results"]


def _scout(plugin, raw_args):
    ctx = FakeCtx()
    plugin.register(ctx)
    return ctx.commands["scout"](raw_args)


def test_registers_the_scout_command_and_skill(plugin):
    ctx = FakeCtx()
    plugin.register(ctx)
    assert set(ctx.commands) == {"scout"}
    [(name, path)] = ctx.skills
    assert name == "scout" and path.name == "SKILL.md" and path.is_file()
    assert path.read_text(encoding="utf-8").startswith("---\nname: scout\n")


def test_older_hermes_without_commands_or_skills_still_gets_the_tools(plugin):
    class OldCtx:
        def __init__(self):
            self.tools = []

        def get_config(self, key, default=None):
            return default

        def register_tool(self, **kwargs):
            self.tools.append(kwargs)

    ctx = OldCtx()
    plugin.register(ctx)
    assert len(ctx.tools) == 2


def test_scout_command_index_status_and_clear(plugin):
    (plugin.work / "a.md").write_text("alpha notes", encoding="utf-8")
    assert "No folders indexed yet" in _scout(plugin, "status")
    assert "indexed 1 new or changed files" in _scout(plugin, "index")
    status = _scout(plugin, "status")
    assert str(plugin.work.resolve()) in status and "1 files" in status
    assert "Say which index" in _scout(plugin, "clear")
    assert "(1 files)" in _scout(plugin, f"clear {plugin.work}")
    assert "No folders indexed yet" in _scout(plugin, "status")
    _scout(plugin, "index")
    assert "every folder" in _scout(plugin, "clear all")


def test_scout_command_doctor(plugin, monkeypatch):
    report = _scout(plugin, "doctor")
    assert "OK    Embeddings" in report and "All checks passed." in report

    def unreachable(texts, **kwargs):
        raise plugin.embeddings.EmbeddingError("cannot reach the embeddings server at http://x")

    monkeypatch.setattr(plugin.embeddings, "embed_texts", unreachable)
    report = _scout(plugin, "doctor")
    assert "FAIL  Embeddings: cannot reach" in report and "1 check(s) failed" in report


def test_scout_command_help_and_errors(plugin):
    assert _scout(plugin, "") == plugin.COMMAND_HELP
    assert _scout(plugin, "nonsense") == plugin.COMMAND_HELP
    assert _scout(plugin, "index missing-folder").startswith("error: not a folder")


# --- 0.6.0 task A ---------------------------------------------------------------------------------


@pytest.fixture
def digests(plugin, monkeypatch):
    """Record every model-digest lookup the plugin makes, and choose its answer."""
    state = {"calls": [], "digest": "sha256:" + "a" * 64}

    def fake_digest(base_url, model, **kwargs):
        state["calls"].append((base_url, model))
        return state["digest"]

    monkeypatch.setattr(plugin.embeddings, "model_digest", fake_digest)
    plugin._DIGEST_CACHE.clear()
    yield state
    plugin._DIGEST_CACHE.clear()


def test_keyword_search_on_a_warm_index_makes_no_requests(plugin, digests):
    (plugin.work / "a.md").write_text("rate limit retries", encoding="utf-8")
    (plugin.work / "b.md").write_text("pasta water", encoding="utf-8")
    _call(plugin, {"query": "rate limit"})
    plugin.calls.clear()
    digests["calls"].clear()
    out = _call(plugin, {"query": "rate limit", "ranking": "keyword"})
    assert out["results"][0]["path"] == "a.md" and "note" not in out
    assert plugin.calls == [] and digests["calls"] == []
    (plugin.work / "b.md").write_text("pasta water, salted", encoding="utf-8")
    out = _call(plugin, {"query": "rate limit", "ranking": "keyword"})
    assert "1 file changed since" in out["note"] and plugin.calls == [] and digests["calls"] == []


def test_the_digest_lookup_is_cached_between_searches(plugin, digests):
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    _call(plugin, {"query": "alpha"})
    _call(plugin, {"query": "alpha"})
    assert len(digests["calls"]) == 1


def test_a_new_digest_rebuilds_after_the_cache_expires(plugin, digests, monkeypatch):
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    assert _call(plugin, {"query": "alpha"})["index"]["indexed_files"] == 1
    digests["digest"] = "sha256:" + "b" * 64
    plugin._DIGEST_CACHE.clear()  # as if the cache entry had expired
    out = _call(plugin, {"query": "alpha"})
    assert out["index"]["indexed_files"] == 1 and out["index"]["rebuilt"] == 1


def test_model_revision_setting_picks_a_separate_partition(plugin, digests):
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    plain = _call(plugin, {"query": "alpha"})["index_id"]
    revised = _call(plugin, {"query": "alpha"}, settings={"model_revision": "r2"})["index_id"]
    assert plain != revised and plain.startswith("nomic-embed-text@")


def test_scout_doctor_shows_the_model_digest(plugin, digests):
    assert "digest sha256:aaaaaaaaaaaa" in _scout(plugin, "doctor")


# --- 0.6.0 task B and folded items ------------------------------------------------------------

from hermes_scout import embeddings as _embeddings  # noqa: E402

REAL_EMBED_TEXTS = _embeddings.embed_texts  # saved at import, before any fixture stubs it


def _secret_folder(plugin):
    (plugin.work / "plan.md").write_text("the backup plan runs nightly", encoding="utf-8")
    (plugin.work / "secret.py").write_text("API_TOKEN = 'do-not-send-this'", encoding="utf-8")


def _sent(plugin):
    return [text for texts, _ in plugin.calls for text in texts]


def test_scope_setting_keeps_files_from_the_embedding_server(plugin, digests):
    _secret_folder(plugin)
    out = _call(plugin, {"query": "backup"}, settings={"scope": "*.md"})
    assert [r["path"] for r in out["results"]] == ["plan.md"]
    assert _sent(plugin) and all("do-not-send-this" not in t for t in _sent(plugin))


def test_cli_and_plugin_build_the_same_index_for_the_same_settings(plugin, loopback, tmp_path, capsys):
    import sqlite3

    from hermes_scout import cli

    _secret_folder(plugin)
    settings = {"base_url": loopback["url"], "scope": "*.md"}
    plugin_id = _call(plugin, {"query": "backup"}, settings=settings)["index_id"]
    cli_db = tmp_path / "cli.db"
    argv = ["index", str(plugin.work), "--base-url", loopback["url"], "--scope", "*.md", "--index", str(cli_db)]
    assert cli.main(argv) == 0
    capsys.readouterr()

    def rows(db):
        query = "SELECT model, path, start_line, end_line, text, vec FROM chunks ORDER BY path, start_line"
        check = sqlite3.connect(db)
        try:
            return check.execute(query).fetchall()
        finally:
            check.close()

    cli_rows, plugin_rows = rows(cli_db), rows(tmp_path / "data" / "index.db")
    assert cli_rows == plugin_rows and cli_rows and {r[0] for r in cli_rows} == {plugin_id}


def test_plugin_says_when_the_digest_was_not_checked(plugin, digests):
    digests["digest"] = None
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    assert "digest not checked" in _scout(plugin, "index")
    assert "digest not checked" in _scout(plugin, "doctor")


def _plugin_chunk_paths(plugin):
    import sqlite3

    conn = sqlite3.connect(plugin.work.parent / "data" / "index.db")
    try:
        return sorted({row[0] for row in conn.execute("SELECT path FROM chunks")})
    finally:
        conn.close()


def test_a_scope_argument_narrows_results_but_never_changes_the_index(plugin, digests):
    _secret_folder(plugin)
    _call(plugin, {"query": "plan"})  # no scope setting: everything indexed
    before = _plugin_chunk_paths(plugin)
    out = _call(plugin, {"query": "token", "scope": "*.md"})
    assert [r["path"] for r in out["results"]] == ["plan.md"] and out["result_scope"] == ["*.md"]
    assert out["index"]["removed_files"] == 0 and _plugin_chunk_paths(plugin) == before == ["plan.md", "secret.py"]
    assert "scope" not in out  # no stored scope


def test_a_wider_scope_argument_never_indexes_beyond_the_setting(plugin, digests):
    _secret_folder(plugin)
    settings = {"scope": "*.md"}
    _call(plugin, {"query": "plan"}, settings=settings)
    plugin.calls.clear()
    for scope in ("*.py", "*"):
        out = _call(plugin, {"query": "token", "scope": scope}, settings=settings)
        assert all(r["path"] != "secret.py" for r in out["results"]) and out["scope"] == ["*.md"]
        assert out["index"]["indexed_files"] == 0
    assert plugin.calls == [] or all("do-not-send-this" not in t for t in _sent(plugin))
    assert _plugin_chunk_paths(plugin) == ["plan.md"]


def test_plugin_similar_respects_the_setting_and_the_argument_and_doctor_shows_the_setting(plugin, digests):
    _secret_folder(plugin)
    (plugin.work / "more.txt").write_text("more about the backup plan", encoding="utf-8")
    settings = {"scope": "*.md,*.txt"}
    out = _call(plugin, {"text": "API token backup"}, settings=settings, tool="scout_similar")
    assert {r["path"] for r in out["results"]} == {"plan.md", "more.txt"}
    out = _call(plugin, {"text": "API token backup", "scope": "*.md"}, settings=settings, tool="scout_similar")
    assert [r["path"] for r in out["results"]] == ["plan.md"]
    assert _plugin_chunk_paths(plugin) == ["more.txt", "plan.md"]
    ctx = FakeCtx(settings)
    plugin.register(ctx)
    assert "Scope: setting: only *.md, *.txt" in ctx.commands["scout"]("doctor")


def test_plugin_never_shows_logs_or_stores_login_details(plugin, monkeypatch, caplog, loopback):
    user, password = "zq-user-7731", "zq-pass-9902"
    (plugin.work / "a.md").write_text("alpha", encoding="utf-8")
    caplog.set_level("DEBUG")
    monkeypatch.setattr(plugin.embeddings, "embed_texts", REAL_EMBED_TEXTS)  # the real HTTP client
    plugin._DIGEST_CACHE.clear()
    url = loopback["url"].replace("http://", f"http://{user}:{password}@")
    good = _call(plugin, {"query": "alpha"}, settings={"base_url": url})
    assert good["results"] and "login details" in good["note"]
    down = _call(plugin, {"query": "alpha"}, settings={"base_url": f"http://{user}:{password}@127.0.0.1:9/v1"})
    assert "cannot reach" in down["error"]
    ctx = FakeCtx({"base_url": url})
    plugin.register(ctx)
    texts = [json.dumps(good), json.dumps(down), ctx.commands["scout"]("doctor"), ctx.commands["scout"]("status")]
    texts.append(caplog.text)
    assert "login details" in caplog.text
    raw = (plugin.work.parent / "data" / "index.db").read_bytes()
    for secret in (user, password):
        assert all(secret not in text for text in texts) and secret.encode() not in raw
    assert set(loopback["auth"]) == {None}


# --- 0.6.0: one stored scope per folder, shared by the command line and the plugin -------------


def _shared(plugin, loopback, capsys, *argv):
    """Run the command line on the plugin's own index file and loopback server."""
    from hermes_scout import cli

    db = plugin.work.parent / "data" / "index.db"
    db.parent.mkdir(exist_ok=True)
    code = cli.main([*argv, "--base-url", loopback["url"], "--index", str(db)])
    out = capsys.readouterr()
    return code, out.out + out.err


def test_a_plugin_scope_never_undoes_a_cli_scope_on_the_same_index(plugin, digests, loopback, capsys):
    _secret_folder(plugin)
    settings = {"base_url": loopback["url"]}
    code, out = _shared(plugin, loopback, capsys, "index", str(plugin.work), "--scope", "*.py")
    assert code == 0 and _plugin_chunk_paths(plugin) == ["secret.py"]
    plugin.calls.clear()  # the command line shares the stubbed embeddings client
    refused = _call(plugin, {"query": "plan"}, settings=settings | {"scope": "*.md"})
    assert (
        "stored scope" in refused["error"] and "*.py" in refused["error"] and "hermes-scout index" in refused["error"]
    )
    assert _plugin_chunk_paths(plugin) == ["secret.py"] and plugin.calls == []
    follows = _call(plugin, {"query": "token"}, settings=settings)  # no setting: the folder's stored scope applies
    assert follows["scope"] == ["*.py"] and follows["index"]["removed_files"] == 0
    assert _plugin_chunk_paths(plugin) == ["secret.py"]


def test_a_cli_run_follows_and_reports_the_plugin_scope(plugin, digests, loopback, capsys):
    _secret_folder(plugin)
    settings = {"base_url": loopback["url"], "scope": "*.md"}
    _call(plugin, {"query": "plan"}, settings=settings)
    assert _plugin_chunk_paths(plugin) == ["plan.md"]
    code, out = _shared(plugin, loopback, capsys, "search", "token", str(plugin.work), "--json")
    payload = json.loads(out[out.index("{") :])
    assert code == 0 and payload["scope"] == ["*.md"] and payload["index"]["removed_files"] == 0
    code, out = _shared(plugin, loopback, capsys, "doctor")
    assert "*.md (set by the plugin's scope setting)" in out
    code, out = _shared(plugin, loopback, capsys, "index", str(plugin.work), "--scope", "*.py")
    assert code == 0 and "replaces the stored scope *.md (set by the plugin's scope setting)" in out
    refused = _call(plugin, {"query": "plan"}, settings=settings)
    assert "error" in refused and _plugin_chunk_paths(plugin) == ["secret.py"]
    report = _scout_with(plugin, settings, "doctor")
    assert "*.py (set by hermes-scout index --scope)" in report and "differs from the scope setting" in report


def test_emptying_the_plugin_setting_removes_the_scope_it_wrote(plugin, digests, loopback):
    _secret_folder(plugin)
    _call(plugin, {"query": "plan"}, settings={"scope": "*.md"})
    assert _plugin_chunk_paths(plugin) == ["plan.md"]
    out = _call(plugin, {"query": "plan"}, settings={"scope": ""})
    assert "scope" not in out and _plugin_chunk_paths(plugin) == ["plan.md", "secret.py"]


def _scout_with(plugin, settings, raw_args):
    ctx = FakeCtx(settings)
    plugin.register(ctx)
    return ctx.commands["scout"](raw_args)


# --- the plugin says when max_files left a folder only partly indexed (#46) ---------------------


def test_search_notes_when_max_files_left_the_folder_partly_indexed(plugin):
    _notes(plugin)
    out = _call(plugin, {"query": "pasta", "path": "notes"}, settings={"max_files": 1})
    assert "the max_files setting allows (1)" in out["note"]
    assert "capped_at" not in out["index"]  # the note carries it; the JSON shape is unchanged


def test_search_says_nothing_when_every_file_fits(plugin):
    _notes(plugin)
    out = _call(plugin, {"query": "pasta", "path": "notes"}, settings={"max_files": 50})
    assert "max_files" not in (out.get("note") or "")


def test_similar_notes_the_cap_too(plugin):
    _notes(plugin)
    args = {"text": "salted pasta water", "path": "notes"}
    out = _call(plugin, args, settings={"max_files": 1}, tool="scout_similar")
    assert "the max_files setting allows (1)" in (out.get("note") or "")


def test_scout_index_reports_the_cap(plugin):
    _notes(plugin)
    ctx = FakeCtx({"max_files": 1})
    plugin.register(ctx)
    line = ctx.commands["scout"]("index notes")
    assert "the max_files setting allows (1)" in line
