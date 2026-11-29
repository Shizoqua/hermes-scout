"""The standalone ``hermes-scout`` command against a local stub embeddings server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_engine import toy_embed

from hermes_scout import cli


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


def test_scope_keeps_out_of_scope_files_from_the_embedding_server(server, notes, tmp_path, capsys):
    """Issue 2: on 27a4635 only --glob exists and it filters results after indexing, so secret.py
    was read and embedded. --scope limits what is indexed: an out-of-scope file is never sent."""
    (notes / "secret.py").write_text("API_TOKEN = 'do-not-send-this'", encoding="utf-8")
    _index_json(capsys, server, notes, tmp_path / "i.db", "--scope", "*.md")
    sent = [text for batch in server["calls"] for text in batch]
    assert sent and not any("do-not-send-this" in text for text in sent)


# --- 0.6.0 task A ---------------------------------------------------------------------------------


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


def test_scope_files_are_never_opened_and_warm_keyword_results_respect_it(
    loopback, notes, tmp_path, capsys, monkeypatch
):
    from hermes_scout import engine

    (notes / "secret.py").write_text("API_TOKEN = 'do-not-send-this'", encoding="utf-8")
    db = tmp_path / "i.db"
    assert _cli(capsys, loopback, db, "index", str(notes))[0] == 0  # whole folder, secret.py included
    opened = []
    for name in ("_is_text", "read_file"):
        original = getattr(engine, name)
        monkeypatch.setattr(engine, name, lambda path, _o=original: opened.append(path.name) or _o(path))
    before = len(loopback["requests"])
    code, out, _ = _cli(
        capsys, loopback, db, "search", "API_TOKEN", str(notes), "--ranking", "keyword", "--scope", "*.md", "--json"
    )
    payload = json.loads(out)
    assert code == 0 and all(r["path"] != "secret.py" for r in payload["results"])
    assert len(loopback["requests"]) == before and "secret.py" not in opened
    _cli(capsys, loopback, db, "index", str(notes), "--scope", "*.md")  # narrowing removes its chunks
    import sqlite3

    check = sqlite3.connect(db)
    rows = check.execute("SELECT path FROM chunks").fetchall()
    check.close()
    assert rows and ("secret.py",) not in rows and "secret.py" not in opened


def test_index_and_doctor_say_when_the_digest_was_not_checked(server, notes, tmp_path, capsys):
    db = str(tmp_path / "i.db")  # this server has no /api/tags
    code, out, _ = _run(capsys, "index", str(notes), "--base-url", server["url"], "--index", db)
    assert code == 0 and "digest not checked" in out
    code, out, _ = _run(capsys, "doctor", "--base-url", server["url"], "--index", db)
    assert code == 0 and "digest not checked" in out


def test_credentials_in_the_server_address_never_reach_output_or_the_index(loopback, notes, tmp_path, capsys):
    secret_url = loopback["url"].replace("http://", "http://user:s3cret@")
    db = tmp_path / "i.db"
    outputs = []
    for argv in (["index", str(notes)], ["doctor"], ["search", "pasta", str(notes), "--json"]):
        code, out, err = _run(capsys, *argv, "--base-url", secret_url, "--index", str(db))
        outputs.append(out + err)
    assert all("s3cret" not in text for text in outputs)
    assert b"s3cret" not in db.read_bytes()


def test_login_details_in_the_address_are_ignored_with_a_warning(loopback, notes, tmp_path, capsys):
    url = loopback["url"].replace("http://", "http://user:s3cret@")
    code, out, err = _run(capsys, "index", str(notes), "--base-url", url, "--index", str(tmp_path / "i.db"))
    assert code == 0 and "Indexed 2 new or changed files" in out
    assert "login details" in err and "ignored" in err and "s3cret" not in out + err
    assert loopback["sent"]() and set(loopback["auth"]) == {None}  # requests went out, without them


def test_similar_respects_scope_and_doctor_shows_it(loopback, notes, tmp_path, capsys):
    (notes / "retry-notes.py").write_text("# retry after a 429 rate limit with backoff", encoding="utf-8")
    db = tmp_path / "i.db"
    _cli(capsys, loopback, db, "index", str(notes))
    code, out, _ = _cli(
        capsys, loopback, db, "similar", "--text", "rate limit retries", "--in", str(notes), "--scope", "*.md", "--json"
    )
    assert code == 0 and {r["path"] for r in json.loads(out)["results"]} <= {"retries.md", "pasta.md"}
    code, out, _ = _cli(capsys, loopback, db, "doctor", "--scope", "*.md", "--scope", "docs/")
    assert "Scope: only *.md, docs/" in out
    code, out, _ = _cli(capsys, loopback, db, "doctor")
    assert "Scope: every eligible file" in out
