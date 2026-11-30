"""Install each built distribution in a fresh virtual environment and check it works.

    python scripts/check_install.py dist/

For the wheel and the sdist in DIST, each in its own new venv: install it, run
``hermes-scout --version`` and ``hermes-scout doctor`` against a loopback embeddings server on
127.0.0.1 (no model, no network), and, for the sdist, unpack it and run its own tests against the
installed package (``SCOUT_TEST_INSTALLED=1``). Prints every command and its output. Standard
library only; used by the ``package`` job in .github/workflows/tests.yml.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import venv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _Loopback(BaseHTTPRequestHandler):
    """Ollama-shaped stand-in: fixed small vectors and one model in /api/tags."""

    def _send(self, payload: object) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path != "/api/tags":
            self.send_error(404)
            return
        model = {"name": "nomic-embed-text:latest", "model": "nomic-embed-text:latest", "digest": "loopback"}
        self._send({"models": [model]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        data = [{"index": i, "embedding": [1.0, float(len(t) % 7), 0.5]} for i, t in enumerate(body["input"])]
        self._send({"data": data})

    def log_message(self, *args: object) -> None:
        pass


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    print(f"$ {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    output = (result.stdout + result.stderr).strip()
    if output:
        print(output, flush=True)
    if result.returncode:
        raise SystemExit(f"failed with exit code {result.returncode}: {' '.join(cmd)}")


def _bin(env_dir: Path, name: str) -> str:
    folder = env_dir / ("Scripts" if os.name == "nt" else "bin")
    return str(folder / (name + (".exe" if os.name == "nt" else "")))


def check(artifact: Path, base_url: str, work: Path) -> None:
    print(f"\n=== {artifact.name} ===", flush=True)
    env_dir = work / ("venv-" + ("sdist" if artifact.suffix == ".gz" else "wheel"))
    venv.create(env_dir, with_pip=True, clear=True)
    python = _bin(env_dir, "python")
    _run([python, "-m", "pip", "install", "--quiet", str(artifact)])
    _run([_bin(env_dir, "hermes-scout"), "--version"])
    index = work / f"{env_dir.name}.db"
    _run([_bin(env_dir, "hermes-scout"), "doctor", "--base-url", base_url, "--index", str(index)])
    if artifact.suffix != ".gz":
        return
    with tarfile.open(artifact) as archive:
        archive.extractall(work, filter="data")
    [source] = [p for p in work.iterdir() if p.is_dir() and p.name.startswith("hermes_scout-")]
    _run(
        [
            python,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--require-hashes",
            "-r",
            str(ROOT / ".github/requirements/test.txt"),
        ]
    )
    env = os.environ | {"SCOUT_TEST_INSTALLED": "1"}
    # Keep pytest's temporary folders inside this run's own folder: the shared
    # %TEMP%\pytest-of-<user> folder can be left unwritable by an earlier run or another tool.
    basetemp = env_dir.parent / f"pytest-{env_dir.name}"
    _run(
        [_bin(env_dir, "pytest"), "tests", "-q", "-s", "-p", "no:cacheprovider", f"--basetemp={basetemp}"],
        cwd=source,
        env=env,
    )


def main(argv: list[str]) -> int:
    dist = Path(argv[1] if len(argv) > 1 else "dist")
    artifacts = sorted(dist.glob("*.whl")) + sorted(dist.glob("*.tar.gz"))
    if len(artifacts) != 2:
        print(f"expected one wheel and one sdist in {dist}, found {[a.name for a in artifacts]}", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Loopback)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for artifact in artifacts:
                check(artifact.resolve(), base_url, Path(tmp))
    finally:
        server.shutdown()
    print("\nBoth distributions installed and passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
