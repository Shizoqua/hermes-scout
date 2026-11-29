"""Make the ``hermes_scout`` package importable from a source checkout."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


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
            if self.path != "/api/tags":
                self.send_error(404)
                return
            self._send({"models": [{"name": state["model"], "model": state["model"], "digest": state["digest"]}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append(("POST", self.path, list(body["input"])))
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
