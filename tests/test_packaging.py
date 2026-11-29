"""The source distribution carries everything its own tests read."""

import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _sdist_includes():
    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    return config["tool"]["flit"]["sdist"]["include"]


def _included(rel, includes):
    return any(rel == inc.rstrip("/") or rel.startswith(inc.rstrip("/") + "/") for inc in includes)


def test_the_sdist_includes_the_files_the_tests_read():
    includes = _sdist_includes()
    for rel in [
        "tests/test_benchmark.py",
        "scripts/benchmark.py",
        "benchmarks/questions.json",
        "benchmarks/corpus",
        "CITATION.cff",
    ]:
        assert (REPO / rel).exists(), rel
        assert _included(rel, includes), f"{rel} is read by the tests but not in the sdist"


def test_every_copy_of_the_version_agrees():
    import re

    from hermes_scout import __version__, embeddings

    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    manifest = (REPO / "hermes_scout" / "plugin.yaml").read_text(encoding="utf-8")
    citation = (REPO / "CITATION.cff").read_text(encoding="utf-8")
    found = {
        "pyproject.toml": config["project"]["version"],
        "plugin.yaml": re.search(r"^version: (\S+)$", manifest, re.M).group(1),
        "CITATION.cff": re.search(r"^version: (\S+)$", citation, re.M).group(1),
        "User-Agent": embeddings.USER_AGENT.split("/")[1],
    }
    assert found == dict.fromkeys(found, __version__)
