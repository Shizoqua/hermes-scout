"""The standalone ``hermes-scout`` command against a local stub embeddings server."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_documents import make_pptx
from test_engine import toy_embed

from hermes_scout import cli, documents


@pytest.fixture
def server():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body["input"])
            data = [{"index": i, "embedding": vec} for i, vec in enumerate(toy_embed(body["input"]))]
            raw = json.dumps({"data": data}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield {"url": f"http://127.0.0.1:{httpd.server_port}/v1", "calls": calls}
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


@pytest.fixture
def notes(tmp_path):
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "retries.md").write_text("The client backs off and retries after a 429 rate limit.", encoding="utf-8")
    (folder / "pasta.md").write_text("Boil pasta in salted water.", encoding="utf-8")
    return folder


def _run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_search_prints_ranked_passages(server, notes, tmp_path, capsys):
    code, out, _ = _run(
        capsys,
        "search",
        "how are rate limit retries handled",
        str(notes),
        "--base-url",
        server["url"],
        "--index",
        str(tmp_path / "i.db"),
    )
    assert code == 0
    first, second = (line for line in out.splitlines() if not line.startswith(" "))
    assert first.endswith("retries.md:1-1") and second.endswith("pasta.md:1-1")


def test_json_output_and_incremental_index(server, notes, tmp_path, capsys):
    args = [
        "search",
        "rate limit",
        str(notes),
        "--base-url",
        server["url"],
        "--index",
        str(tmp_path / "i.db"),
        "--json",
    ]
    _run(capsys, *args)
    code, out, _ = _run(capsys, *args)
    result = json.loads(out)
    assert code == 0
    assert result["index"]["indexed_files"] == 0 and result["index"]["reused_files"] == 2
    assert result["results"][0]["path"] == "retries.md"


def test_json_result_format_is_stable(server, notes, tmp_path, capsys):
    """Other tools read `search --json` (LeakDiff's Scout adapter among them): keep each result's
    fields and their shapes unchanged, with and without diversity."""
    base = ["search", "rate limit", str(notes), "--base-url", server["url"], "--index", str(tmp_path / "i.db")]
    for extra in ([], ["--diversity", "0.5"]):
        code, out, _ = _run(capsys, *base, *extra, "--json")
        assert code == 0
        results = json.loads(out)["results"]
        assert results
        for item in results:
            assert set(item) == {"path", "lines", "score", "text"}
            assert isinstance(item["path"], str) and "\\" not in item["path"]
            assert re.fullmatch(r"\d+-\d+", item["lines"])
            assert item["score"] is None or isinstance(item["score"], float)
            assert isinstance(item["text"], str)


def test_index_command_reports_counts(server, notes, tmp_path, capsys):
    code, out, _ = _run(capsys, "index", str(notes), "--base-url", server["url"], "--index", str(tmp_path / "i.db"))
    assert code == 0
    assert "Indexed 2 new or changed files" in out


def test_unreachable_server_is_a_clear_error(notes, tmp_path, capsys):
    code, _, err = _run(
        capsys, "search", "x", str(notes), "--base-url", "http://127.0.0.1:9/v1", "--index", str(tmp_path / "i.db")
    )
    assert code == 1
    assert "cannot reach the embeddings server" in err


def test_missing_folder_is_rejected(tmp_path, capsys):
    code, _, err = _run(capsys, "search", "x", str(tmp_path / "nope"), "--index", str(tmp_path / "i.db"))
    assert code == 2
    assert "not a folder" in err


def test_default_index_honours_xdg_cache_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert cli.default_index_path() == tmp_path / "hermes-scout" / "index.db"


def test_glob_and_no_gitignore_flags(server, notes, tmp_path, capsys):
    (notes / ".gitignore").write_text("pasta.md\n", encoding="utf-8")
    index = str(tmp_path / "index.db")
    common = ("--base-url", server["url"], "--index", index, "--json")
    _, out, _ = _run(capsys, "search", "pasta", str(notes), *common)
    assert [r["path"] for r in json.loads(out)["results"]] == ["retries.md"]
    _, out, _ = _run(capsys, "search", "pasta", str(notes), "--no-gitignore", "-g", "pasta*", *common)
    assert [r["path"] for r in json.loads(out)["results"]] == ["pasta.md"]


def test_search_ranking_flag(server, notes, tmp_path, capsys):
    index = str(tmp_path / "index.db")
    code, out, _ = _run(
        capsys, "search", "pasta", str(notes), "--ranking", "keyword", "--base-url", server["url"], "--index", index
    )
    assert code == 0 and "pasta.md" in out and "retries.md" not in out and "  -  " in out


def test_search_diversity_flag(server, notes, tmp_path, capsys):
    common = ("--base-url", server["url"], "--index", str(tmp_path / "index.db"), "--json")
    code, out, _ = _run(capsys, "search", "rate limit", str(notes), "--diversity", "0.5", *common)
    assert code == 0 and json.loads(out)["results"][0]["path"] == "retries.md"
    for bad in ("1.5", "lots"):
        with pytest.raises(SystemExit) as exit_info:
            cli.main(["search", "x", str(notes), "--diversity", bad, *common])
        assert exit_info.value.code == 2
        assert "--diversity" in capsys.readouterr().err


def test_similar_command(server, notes, tmp_path, capsys, monkeypatch):
    common = ("--in", str(notes), "--base-url", server["url"], "--index", str(tmp_path / "index.db"))
    code, out, _ = _run(capsys, "similar", "retries.md", *common, "--json")
    assert code == 0
    payload = json.loads(out)
    assert payload["source"] == {"file": "retries.md", "lines": None}
    assert [r["path"] for r in payload["results"]] == ["pasta.md"]
    monkeypatch.chdir(notes)
    code, out, _ = _run(capsys, "similar", "retries.md", *common, "--lines", "1-1")
    assert code == 0 and "pasta.md" in out
    code, out, _ = _run(capsys, "similar", "--text", "salted water", *common)
    assert code == 0 and "pasta.md" in out


@pytest.mark.parametrize(
    "argv,message",
    [
        (("similar",), "either a FILE or --text"),
        (("similar", "retries.md", "--lines", "a-b"), "--lines must look like"),
        (("similar", "missing.md"), "is not in the index"),
        (("similar", "/etc/hostname"), "is not inside"),
    ],
)
def test_similar_command_errors(server, notes, tmp_path, capsys, argv, message):
    common = ("--in", str(notes), "--base-url", server["url"], "--index", str(tmp_path / "index.db"))
    code, _, err = _run(capsys, *argv, *common)
    assert code == 2 and message in err


def test_without_fts5_the_command_line_notes_the_fallback(server, notes, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli.engine, "has_keyword_index", lambda conn: False)
    common = ("--base-url", server["url"], "--index", str(tmp_path / "index.db"))
    code, out, err = _run(capsys, "search", "pasta", str(notes), *common, "--json")
    assert code == 0 and "note: Keyword search is not available" in err
    payload = json.loads(out)
    assert payload["ranking"] == "semantic" and payload["note"] == cli.engine.NO_KEYWORD_NOTE


def test_doctor_status_and_clear(server, notes, tmp_path, capsys):
    index = str(tmp_path / "i.db")
    code, out, _ = _run(capsys, "doctor", "--base-url", server["url"], "--index", index)
    assert code == 0 and "All checks passed." in out
    code, out, _ = _run(capsys, "status", "--index", index)
    assert code == 0 and "No folders indexed yet" in out
    _run(capsys, "index", str(notes), "--base-url", server["url"], "--index", index)
    code, out, _ = _run(capsys, "status", "--index", index)
    assert "2 files" in out
    code, out, _ = _run(capsys, "clear", str(notes), "--index", index)
    assert code == 0 and "(2 files)" in out
    code, _, err = _run(capsys, "clear", "--index", index)
    assert code == 2 and "FOLDER or --all" in err


def test_doctor_fails_when_the_server_is_down(tmp_path, capsys):
    code, out, _ = _run(capsys, "doctor", "--base-url", "http://127.0.0.1:9/v1", "--index", str(tmp_path / "i.db"))
    assert code == 1 and "FAIL  Embeddings" in out


# --- 0.6.0 regressions: these fail on 27a4635 -------------------------------------------------


def _long_note(folder):
    lines = [f"Line {n}: the nightly backup copies the database to cold storage." for n in range(40)]
    (folder / "long.md").write_text("\n".join(lines), encoding="utf-8")


def _index_json(capsys, server, folder, db, *extra):
    code, out, _ = _run(
        capsys, "search", "backup", str(folder), "--base-url", server["url"], "--index", str(db), "--json", *extra
    )
    assert code == 0
    return json.loads(out)


def test_changing_chunk_size_rebuilds_the_index(server, notes, tmp_path, capsys):
    """Issue 1: an index built with 3000-character chunks must not be reused for 400."""
    _long_note(notes)
    db = tmp_path / "i.db"
    big = _index_json(capsys, server, notes, db, "--chunk-chars", "3000")["index"]["chunks"]
    small = _index_json(capsys, server, notes, db, "--chunk-chars", "400")
    assert small["index"]["chunks"] > big
    assert all(len(r["text"]) <= 400 + 40 for r in small["results"])  # room for a location marker


def _cli(capsys, loopback, db, *argv):
    code, out, err = _run(capsys, *argv, "--base-url", loopback["url"], "--index", str(db))
    return code, out, err


def test_keyword_search_on_a_warm_index_makes_no_requests(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    assert _cli(capsys, loopback, db, "index", str(notes))[0] == 0
    before = len(loopback["requests"])
    code, out, _ = _cli(capsys, loopback, db, "search", "rate limit", str(notes), "--ranking", "keyword", "--json")
    assert code == 0 and json.loads(out)["results"][0]["path"] == "retries.md"
    assert len(loopback["requests"]) == before  # no digest lookup, no embedding

    loopback["stop"]()
    (notes / "pasta.md").write_text("Boil pasta in salted water, then drain.", encoding="utf-8")
    code, out, _ = _cli(capsys, loopback, db, "search", "rate limit", str(notes), "--ranking", "keyword", "--json")
    payload = json.loads(out)
    assert code == 0 and payload["results"][0]["path"] == "retries.md"
    assert "1 file changed since" in payload["note"]


def test_keyword_search_without_an_index_still_builds_one(loopback, notes, tmp_path, capsys):
    code, out, _ = _cli(capsys, loopback, tmp_path / "i.db", "search", "pasta", str(notes), "--ranking", "keyword")
    assert code == 0 and "pasta.md" in out and loopback["sent"]()


def test_a_new_model_digest_rebuilds_and_doctor_shows_it(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes))
    code, out, _ = _cli(capsys, loopback, db, "index", str(notes))
    assert "Indexed 0 new or changed files, reused 2" in out
    loopback["digest"] = "sha256:" + "b" * 64
    code, out, _ = _cli(capsys, loopback, db, "index", str(notes))
    assert "Indexed 2 new or changed files" in out and "model digest changed" in out
    code, out, _ = _cli(capsys, loopback, db, "doctor")
    assert code == 0 and "digest sha256:bbbbbbbbbbbb" in out


def test_model_revision_flag_and_environment_pick_a_separate_partition(loopback, notes, tmp_path, capsys, monkeypatch):
    db = tmp_path / "i.db"
    plain = json.loads(_cli(capsys, loopback, db, "search", "pasta", str(notes), "--json")[1])["index_id"]
    flag = json.loads(_cli(capsys, loopback, db, "search", "pasta", str(notes), "--json", "--model-revision", "r2")[1])[
        "index_id"
    ]
    monkeypatch.setenv("SCOUT_MODEL_REVISION", "r2")
    env = json.loads(_cli(capsys, loopback, db, "search", "pasta", str(notes), "--json")[1])["index_id"]
    assert plain != flag == env


def test_doctor_lists_partitions_the_current_settings_do_not_use(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes), "--chunk-chars", "3000")
    _cli(capsys, loopback, db, "index", str(notes))
    code, out, _ = _cli(capsys, loopback, db, "doctor")
    assert code == 0 and "1 partition(s) not used by the current settings" in out and "chunk 3000" in out


# --- 0.6.0 task B and folded items ------------------------------------------------------------


def test_index_and_doctor_say_when_the_digest_was_not_checked(server, notes, tmp_path, capsys):
    db = str(tmp_path / "i.db")  # this server has no /api/tags
    code, out, _ = _run(capsys, "index", str(notes), "--base-url", server["url"], "--index", db)
    assert code == 0 and "digest not checked" in out
    code, out, _ = _run(capsys, "doctor", "--base-url", server["url"], "--index", db)
    assert code == 0 and "digest not checked" in out


def test_login_details_in_the_address_are_ignored_with_a_warning(loopback, notes, tmp_path, capsys):
    url = loopback["url"].replace("http://", "http://user:s3cret@")
    code, out, err = _run(capsys, "index", str(notes), "--base-url", url, "--index", str(tmp_path / "i.db"))
    assert code == 0 and "Indexed 2 new or changed files" in out
    assert "login details" in err and "ignored" in err and "s3cret" not in out + err
    assert loopback["sent"]() and set(loopback["auth"]) == {None}  # requests went out, without them


# --- 0.6.0 scope policy: only `index --scope` changes the stored scope --------------------------


def _chunk_paths(db):
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        return sorted({row[0] for row in conn.execute("SELECT path FROM chunks")})
    finally:
        conn.close()


def _spy_opened(monkeypatch):
    from hermes_scout import engine

    opened = []
    for name in ("_is_text", "read_file"):
        original = getattr(engine, name)
        monkeypatch.setattr(engine, name, lambda path, _o=original: opened.append(path.name) or _o(path))
    return opened


def test_scope_keeps_out_of_scope_files_from_the_embedding_server(loopback, notes, tmp_path, capsys):
    """Issue 2: on 27a4635 only --glob existed and it filtered results after indexing, so secret.py
    was read and embedded. The folder's stored scope (index --scope) keeps it from the server."""
    (notes / "secret.py").write_text("API_TOKEN = 'do-not-send-this'", encoding="utf-8")
    db = tmp_path / "i.db"
    assert _cli(capsys, loopback, db, "index", str(notes), "--scope", "*.md")[0] == 0
    assert _cli(capsys, loopback, db, "search", "token", str(notes))[0] == 0  # no --scope: the stored one applies
    assert loopback["sent"]() and not any("do-not-send-this" in t for t in loopback["sent"]())
    assert _chunk_paths(db) == ["pasta.md", "retries.md"]


def test_a_search_scope_narrows_results_but_never_changes_the_index(loopback, notes, tmp_path, capsys, monkeypatch):
    (notes / "secret.py").write_text("API_TOKEN = 'zq-search-scope'", encoding="utf-8")
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes))  # no stored scope: everything indexed
    before = _chunk_paths(db)
    code, out, _ = _cli(capsys, loopback, db, "search", "API_TOKEN", str(notes), "--scope", "*.md", "--json")
    payload = json.loads(out)
    assert code == 0 and all(r["path"].endswith(".md") for r in payload["results"])
    assert payload["index"]["removed_files"] == 0 and _chunk_paths(db) == before == [
        "pasta.md",
        "retries.md",
        "secret.py",
    ]
    code, out, _ = _cli(capsys, loopback, db, "doctor")
    assert "Scope: no folder has a stored scope" in out


def test_a_wider_search_scope_never_indexes_beyond_the_stored_scope(loopback, notes, tmp_path, capsys, monkeypatch):
    (notes / "secret.py").write_text("API_TOKEN = 'zq-wider-scope'", encoding="utf-8")
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes), "--scope", "*.md")
    opened = _spy_opened(monkeypatch)
    for scope in ("*.py", "*"):
        code, out, _ = _cli(capsys, loopback, db, "search", "API_TOKEN", str(notes), "--scope", scope, "--json")
        payload = json.loads(out)
        assert code == 0 and all(r["path"] != "secret.py" for r in payload["results"])
        assert payload["index"]["indexed_files"] == 0 and payload["scope"] == ["*.md"]
    assert "secret.py" not in opened and not any("zq-wider-scope" in t for t in loopback["sent"]())
    assert _chunk_paths(db) == ["pasta.md", "retries.md"]
    code, out, _ = _cli(capsys, loopback, db, "doctor")
    assert f"Scope: {notes.resolve()}: *.md" in out


def test_narrowing_filters_at_once_and_widening_needs_an_index_run(loopback, notes, tmp_path, capsys):
    (notes / "secret.py").write_text("API_TOKEN = 'zq-widen'", encoding="utf-8")
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes))
    # Narrow the stored scope; a warm keyword search (no refresh) already hides secret.py.
    import sqlite3

    from hermes_scout import engine

    conn = sqlite3.connect(db)
    engine.set_stored_scope(conn, notes.resolve(), ["*.md"])
    conn.close()
    code, out, _ = _cli(capsys, loopback, db, "search", "API_TOKEN", str(notes), "--ranking", "keyword", "--json")
    assert code == 0 and json.loads(out)["results"] == []
    assert "secret.py" in _chunk_paths(db)  # removed from the searchable index on the next index run
    _cli(capsys, loopback, db, "index", str(notes))
    assert "secret.py" not in _chunk_paths(db)
    # Widen: nothing new appears until it has been indexed under the wider scope.
    code, out, _ = _cli(capsys, loopback, db, "index", str(notes), "--clear-scope")
    assert code == 0 and "secret.py" in _chunk_paths(db)
    code, out, _ = _cli(capsys, loopback, db, "search", "API_TOKEN", str(notes), "--ranking", "keyword", "--json")
    assert [r["path"] for r in json.loads(out)["results"]] == ["secret.py"]


def test_similar_respects_the_stored_scope_and_the_narrowing_argument(loopback, notes, tmp_path, capsys):
    (notes / "retry-notes.py").write_text("# retry after a 429 rate limit with backoff", encoding="utf-8")
    (notes / "more.txt").write_text("rate limits and retries, again", encoding="utf-8")
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes), "--scope", "*.md", "--scope", "*.txt")
    code, out, _ = _cli(capsys, loopback, db, "similar", "--text", "rate limit retries", "--in", str(notes), "--json")
    paths = {r["path"] for r in json.loads(out)["results"]}
    assert code == 0 and "retry-notes.py" not in paths and "more.txt" in paths
    code, out, _ = _cli(
        capsys, loopback, db, "similar", "--text", "rate limit", "--in", str(notes), "--scope", "*.md", "--json"
    )
    assert {r["path"] for r in json.loads(out)["results"]} <= {"retries.md", "pasta.md"}
    assert _chunk_paths(db) == ["more.txt", "pasta.md", "retries.md"]


def test_scope_patterns_with_dot_slash_or_backslashes_keep_their_files(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    code, out, _ = _cli(capsys, loopback, db, "index", str(notes), "--scope", "./*.md")
    assert code == 0 and _chunk_paths(db) == ["pasta.md", "retries.md"]


# --- 0.6.0 credentials in base_url: unsupported, warned about, never shown or stored ------------


def test_login_details_never_appear_in_any_output_or_the_database(loopback, notes, tmp_path, capsys):
    user, password = "zq-user-7731", "zq-pass-9902"
    url = loopback["url"].replace("http://", f"http://{user}:{password}@")
    db = tmp_path / "i.db"
    seen = []
    commands = [
        ["index", str(notes)],
        ["search", "rate limit", str(notes), "--json"],
        ["similar", "--text", "pasta", "--in", str(notes), "--json"],
        ["doctor"],
        ["status"],
    ]
    for argv in commands:
        code, out, err = _run(capsys, *argv, "--base-url", url, "--index", str(db))
        assert code == 0, (argv, err)
        seen.append(out + err)
    assert all("login details" in text for text in seen[:4])  # every command that uses the server warns
    unreachable = url.replace(str(loopback["url"].split(":")[2].split("/")[0]), "9")
    code, out, err = _run(capsys, "search", "x", str(notes), "--base-url", unreachable, "--index", str(db))
    seen.append(out + err)
    assert code == 1 and "cannot reach" in err
    raw = db.read_bytes()
    for secret in (user, password):
        assert all(secret not in text for text in seen) and secret.encode() not in raw
    assert set(loopback["auth"]) == {None}


# --- a document result's preview line says what the passage says, not only where it is ----------


def test_document_preview_shows_the_text_after_its_location_marker(loopback, notes, tmp_path, capsys):
    # Slide two spans several passages, so a passage starts right under its own [slide 2] marker.
    make_pptx(notes / "deck.pptx", [["filler words " * 10], ["the restore drill is on slide two. " * 5]])
    code, out, _ = _cli(
        capsys,
        loopback,
        tmp_path / "i.db",
        "search",
        "restore drill",
        str(notes),
        "--ranking",
        "keyword",
        "--chunk-chars",
        "120",
    )
    previews = [line.strip() for line in out.splitlines() if line.startswith("      ")]
    assert code == 0 and previews
    # Before the fix each of these was the bare marker, saying where the passage is but not what it says.
    assert not [p for p in previews if documents.LOCATION.fullmatch(p)]
    assert any("the restore drill is on slide two" in p for p in previews)


def test_preview_keeps_the_first_line_of_a_passage_without_a_marker():
    assert cli._preview("first line\nsecond line") == "first line"
    assert cli._preview("\n\n  spaced  \nnext") == "spaced"
    assert cli._preview("") == ""
    assert cli._preview("[page 4]") == "[page 4]"  # a passage that is only its marker


# --- the max_files cap is reported instead of quietly shrinking the index (#46) ------------------


def test_index_says_when_the_max_files_cap_was_reached(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    code, out, err = _cli(capsys, loopback, db, "index", str(notes), "--max-files", "1")
    assert code == 0
    assert "more files than --max-files allows (1)" in err and "Raise --max-files" in err
    assert "Indexed 1 new or changed files" in out


def test_index_is_quiet_when_every_file_fits(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    code, _, err = _cli(capsys, loopback, db, "index", str(notes), "--max-files", "2")
    assert code == 0 and "--max-files" not in err


def test_search_warns_before_returning_results_from_a_capped_folder(loopback, notes, tmp_path, capsys):
    db = tmp_path / "i.db"
    code, _, err = _cli(capsys, loopback, db, "search", "pasta", str(notes), "--max-files", "1")
    assert code == 0 and "more files than --max-files allows (1)" in err
