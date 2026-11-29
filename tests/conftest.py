"""Make the ``hermes_scout`` package importable from a source checkout.

With ``SCOUT_TEST_INSTALLED=1`` the tests use the installed package instead (scripts/check_install.py
runs the sdist's tests that way, against the package built from it)."""

import os
import sys
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[1]
if os.environ.get("SCOUT_TEST_INSTALLED") != "1":
    sys.path.insert(0, str(_SOURCE))
else:
    import hermes_scout

    _where = Path(hermes_scout.__file__).resolve()
    assert not _where.is_relative_to(_SOURCE), f"testing the source tree, not the installed package: {_where}"
    print(f"testing the installed package at {_where.parent}")


# --- shared by test_cli.py and test_plugin.py --------------------------------------------------

import json  # noqa: E402
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

import pytest  # noqa: E402


def _toy_embed(texts):
    from test_engine import toy_embed

    return toy_embed(texts)


@pytest.fixture
def loopback():
    """An Ollama-like server on 127.0.0.1: POST /v1/embeddings and GET /api/tags. Every request is
    logged as (method, path, texts) so a test can prove what reached it, or that nothing did."""
    state = {"requests": [], "digest": "sha256:" + "a" * 64, "model": "nomic-embed-text:latest"}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, payload):
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            state["requests"].append(("GET", self.path, []))
            state.setdefault("auth", []).append(self.headers.get("Authorization"))
            if self.path != "/api/tags":
                self.send_error(404)
                return
            self._send({"models": [{"name": state["model"], "model": state["model"], "digest": state["digest"]}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append(("POST", self.path, list(body["input"])))
            state.setdefault("auth", []).append(self.headers.get("Authorization"))
            self._send({"data": [{"index": i, "embedding": v} for i, v in enumerate(_toy_embed(body["input"]))]})

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def stop():
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        state["stopped"] = True

    state["url"] = f"http://127.0.0.1:{httpd.server_port}/v1"
    state["stop"] = stop
    state["sent"] = lambda: [t for method, _, texts in state["requests"] if method == "POST" for t in texts]
    yield state
    if not state.get("stopped"):
        stop()
