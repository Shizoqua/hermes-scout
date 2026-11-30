"""The OpenAI-compatible client against a local HTTP server. No outside network."""

import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_scout import embeddings


@pytest.fixture
def server():
    state = {"requests": [], "reply": None, "status": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append({"path": self.path, "body": body, "headers": dict(self.headers)})
            reply = state["reply"](body) if callable(state["reply"]) else state["reply"]
            raw = json.dumps(reply).encode()
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state["base_url"] = f"http://127.0.0.1:{httpd.server_port}/v1"
    yield state
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=5)


def compat_reply(body, reverse=False):
    data = [{"object": "embedding", "index": i, "embedding": [float(i), 1.0]} for i in range(len(body["input"]))]
    return {"object": "list", "data": list(reversed(data)) if reverse else data, "model": body["model"]}


def test_vectors_come_back_in_input_order_even_when_the_server_shuffles(server):
    server["reply"] = lambda body: compat_reply(body, reverse=True)
    vectors = embeddings.embed_texts(["a", "b", "c"], base_url=server["base_url"], model="m")
    assert vectors == [[0.0, 1.0], [1.0, 1.0], [2.0, 1.0]]
    [request] = server["requests"]
    assert request["path"] == "/v1/embeddings"
    assert request["body"] == {"model": "m", "input": ["a", "b", "c"]}


def test_api_key_is_sent_only_when_configured(server):
    server["reply"] = compat_reply
    embeddings.embed_texts(["a"], base_url=server["base_url"], model="m")
    embeddings.embed_texts(["a"], base_url=server["base_url"], model="m", api_key="test-key")
    first, second = (r["headers"] for r in server["requests"])
    assert "Authorization" not in first
    assert second["Authorization"] == "Bearer test-key"


def test_http_error_names_the_status_and_the_server_message(server):
    server["status"] = 404
    server["reply"] = {"error": {"message": "model 'm' not found"}}
    with pytest.raises(embeddings.EmbeddingError, match=r"HTTP 404: model 'm' not found.*ollama pull m"):
        embeddings.embed_texts(["a"], base_url=server["base_url"], model="m")


def test_wrong_number_of_embeddings_is_an_error(server):
    server["reply"] = {"data": [{"index": 0, "embedding": [1.0]}]}
    with pytest.raises(embeddings.EmbeddingError, match="1 embeddings for 2 inputs"):
        embeddings.embed_texts(["a", "b"], base_url=server["base_url"], model="m")


@pytest.mark.parametrize("vector", [[], ["x"], [True], [float("nan")]])
def test_malformed_embedding_is_an_error(server, vector):
    server["reply"] = {"data": [{"index": 0, "embedding": vector}]}
    with pytest.raises(embeddings.EmbeddingError, match="malformed"):
        embeddings.embed_texts(["a"], base_url=server["base_url"], model="m")


def test_unreachable_server_explains_how_to_fix_it():
    expected = r"cannot reach the embeddings server at http://127\.0\.0\.1:9/v1.*ollama pull m"
    with pytest.raises(embeddings.EmbeddingError, match=expected):
        embeddings.embed_texts(["a"], base_url="http://127.0.0.1:9/v1", model="m", timeout=2)


def test_no_texts_makes_no_request():
    assert embeddings.embed_texts([], base_url="http://127.0.0.1:9/v1", model="m") == []


@pytest.fixture
def redirect_pair():
    """Two local servers. ``source`` answers every POST with a 302 to ``state['target']`` and, like
    ``destination``, answers a GET with one embedding while recording the headers it received."""
    seen = []
    state = {"seen": seen}

    def answer(handler):
        seen.append((handler.server.server_port, {k.lower(): v for k, v in handler.headers.items()}))
        raw = json.dumps({"data": [{"index": 0, "embedding": [1.0, 0.0]}]}).encode()
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    class Source(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(302)
            self.send_header("Location", state["target"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            answer(self)

        def log_message(self, *args):
            pass

    class Destination(Source):
        pass

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), handler) for handler in (Source, Destination)]
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
    for thread in threads:
        thread.start()
    state["source"] = f"http://127.0.0.1:{servers[0].server_port}/v1"
    state["same_origin"] = f"http://127.0.0.1:{servers[0].server_port}/v2/embeddings"
    state["other_origin"] = f"http://127.0.0.1:{servers[1].server_port}/v1/embeddings"
    yield state
    for server in servers:
        server.shutdown()
        server.server_close()
    for thread in threads:
        thread.join(timeout=5)


@pytest.mark.parametrize("target,keeps_key", [("other_origin", False), ("same_origin", True)])
def test_api_key_follows_redirects_only_within_the_same_origin(redirect_pair, target, keeps_key):
    redirect_pair["target"] = redirect_pair[target]
    vectors = embeddings.embed_texts(["a"], base_url=redirect_pair["source"], model="m", api_key="test-key")
    assert vectors == [[1.0, 0.0]]
    [(_, headers)] = redirect_pair["seen"]
    assert ("authorization" in headers) is keeps_key


# --- 0.6.0: model digest from Ollama's /api/tags ------------------------------------------------


def _tags_opener(payload, seen=None):
    import io

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout):
        if seen is not None:
            seen.append((request.get_method(), request.full_url, timeout))
        if isinstance(payload, Exception):
            raise payload
        return Response(json.dumps(payload).encode())

    return opener


def test_model_digest_reads_ollama_tags_with_and_without_latest():
    seen = []
    tags = {"models": [{"name": "nomic-embed-text:latest", "model": "nomic-embed-text:latest", "digest": "sha256:abc"}]}
    digest = embeddings.model_digest("http://localhost:11434/v1/", "nomic-embed-text", opener=_tags_opener(tags, seen))
    assert digest == "sha256:abc"
    assert seen == [("GET", "http://localhost:11434/api/tags", 5.0)]
    assert embeddings.model_digest("http://x/v1", "nomic-embed-text:latest", opener=_tags_opener(tags)) == "sha256:abc"
    assert embeddings.model_digest("http://x/v1", "other", opener=_tags_opener(tags)) is None


@pytest.mark.parametrize(
    "payload",
    [
        urllib.error.URLError("refused"),
        TimeoutError("slow"),
        {"models": "nope"},
        ["not", "a", "dict"],
        {"models": [{"name": "nomic-embed-text", "digest": 7}, "junk"]},
    ],
)
def test_model_digest_is_none_on_any_failure(payload):
    assert embeddings.model_digest("http://x/v1", "nomic-embed-text", opener=_tags_opener(payload)) is None


def test_model_digest_without_v1_and_with_a_key():
    seen = []

    def opener(request, timeout):
        seen.append((request.full_url, request.get_header("Authorization")))
        raise urllib.error.URLError("refused")

    assert embeddings.model_digest("http://host:8080/api-base", "m", api_key="k", opener=opener) is None
    assert seen and set(seen) == {
        ("http://host:8080/api-base/api/tags", "Bearer k")
    }  # a refused connection is tried twice


def test_model_digest_tries_again_after_a_timeout():
    """A busy machine: the first lookup times out, the second answers. Without the retry the index
    would be saved as "digest not checked" and rebuilt in full on the next run."""
    tags = {"models": [{"name": "nomic-embed-text:latest", "digest": "sha256:abc"}]}
    answers = [TimeoutError("slow"), tags]
    calls = []

    def opener(request, timeout):
        calls.append(timeout)
        return _tags_opener(answers.pop(0))(request, timeout)

    assert embeddings.model_digest("http://x/v1", "nomic-embed-text", opener=opener) == "sha256:abc"
    assert len(calls) == 2


def test_model_digest_does_not_retry_an_http_error():
    """A server without /api/tags answers 404: asking again would only slow every command down."""
    calls = []

    def opener(request, timeout):
        calls.append(timeout)
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    assert embeddings.model_digest("http://x/v1", "nomic-embed-text", opener=opener) is None
    assert len(calls) == 1
