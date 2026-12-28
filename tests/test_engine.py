"""Chunking, file selection, incremental indexing and ranking, with a deterministic toy embedder."""

import hashlib
import os
import re
import sqlite3
from pathlib import Path

import pytest

from hermes_scout import engine, patterns

DIM = 64


def toy_embed(texts):
    """Bag of words hashed into DIM buckets: texts sharing words score high, unrelated ones near 0."""
    out = []
    for text in texts:
        vec = [0.0] * DIM
        for word in re.findall(r"[a-z]+", text.lower()):
            vec[int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM] += 1.0
        out.append(vec)
    return out


class CountingEmbedder:
    def __init__(self):
        self.texts = []

    def __call__(self, texts):
        self.texts.extend(texts)
        return toy_embed(texts)


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    engine.ensure_schema(connection)
    yield connection
    connection.close()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ── chunking ────────────────────────────────────────────────────────────────


def test_chunks_cover_every_line_within_the_size_cap_and_overlap():
    text = "\n".join(f"line number {i:03d}" for i in range(1, 101))
    chunks = engine.chunk_text(text, max_chars=200, overlap_lines=2)
    assert all(len(body) <= 200 for _, _, body in chunks)
    covered = set()
    for start, end, _ in chunks:
        covered.update(range(start, end + 1))
    assert covered == set(range(1, 101))
    for (_, prev_end, _), (next_start, _, _) in zip(chunks, chunks[1:], strict=False):
        assert next_start == prev_end - 1  # two shared lines


def test_an_overlong_line_is_split_and_nothing_is_lost():
    words = [f"word{i:04d}" for i in range(400)]
    text = "intro\n" + " ".join(words) + "\noutro"
    chunks = engine.chunk_text(text, max_chars=200)
    assert all(len(body) <= 200 for _, _, body in chunks)
    found = " ".join(body for _, _, body in chunks).split()
    assert set(words) <= set(found) and {"intro", "outro"} <= set(found)
    # Pieces of the long line all report line 2.
    assert {(s, e) for s, e, body in chunks if "word0200" in body} <= {(2, 2), (1, 2), (2, 3)}


def test_a_line_without_spaces_is_cut_at_the_limit():
    chunks = engine.chunk_text("x" * 450, max_chars=100)
    assert [len(body) for _, _, body in chunks] == [100, 100, 100, 100, 50]
    assert all((s, e) == (1, 1) for s, e, _ in chunks)


def test_long_lines_are_not_embedded_twice():
    text = "\n".join(chr(97 + i) * 590 for i in range(10))
    chunks = engine.chunk_text(text, max_chars=1200)
    assert sum(len(body) for _, _, body in chunks) <= len(text) * 1.25
    covered = set()
    for start, end, _ in chunks:
        covered.update(range(start, end + 1))
    assert covered == set(range(1, 11))


def test_blank_text_has_no_chunks():
    assert engine.chunk_text("\n\n   \n") == []


# ── file selection ──────────────────────────────────────────────────────────


def test_iter_files_skips_hidden_dependency_binary_oversized_and_blocked(tmp_path):
    keep = write(tmp_path / "notes" / "plan.md", "roadmap")
    write(tmp_path / ".git" / "config.md", "hidden dir")
    write(tmp_path / ".secret.md", "hidden file")
    write(tmp_path / "node_modules" / "pkg" / "readme.md", "dependency")
    write(tmp_path / "photo.png", "not a text extension")
    (tmp_path / "data.txt").write_bytes(b"bin\0ary")
    write(tmp_path / "big.txt", "y" * 3000)
    write(tmp_path / "private" / "keys.txt", "blocked by the host")

    found = list(
        engine.iter_files(
            tmp_path, max_file_bytes=2000, is_blocked=lambda p: "blocked" if p.parent.name == "private" else None
        )
    )
    assert found == [keep]


def test_iter_files_stops_at_max_files(tmp_path):
    for i in range(5):
        write(tmp_path / f"f{i}.txt", "content")
    assert len(list(engine.iter_files(tmp_path, max_files=3))) == 3


def test_collect_files_says_when_the_cap_stopped_the_walk(tmp_path):
    for i in range(5):
        write(tmp_path / f"f{i}.txt", "content")
    files, capped = engine.collect_files(tmp_path, max_files=3)
    assert [f.name for f in files] == ["f0.txt", "f1.txt", "f2.txt"] and capped
    files, capped = engine.collect_files(tmp_path, max_files=5)  # exactly the cap is not "more"
    assert len(files) == 5 and not capped
    files, capped = engine.collect_files(tmp_path, max_files=9)
    assert len(files) == 5 and not capped


def test_collect_files_never_returns_the_file_it_peeked_at(tmp_path):
    for i in range(5):
        write(tmp_path / f"f{i}.txt", "content")
    conn = sqlite3.connect(":memory:")
    engine.ensure_schema(conn)
    files, _ = engine.collect_files(tmp_path, max_files=3)
    engine.update_index(conn, tmp_path, "toy", toy_embed, files)
    assert sorted(r[0] for r in conn.execute("SELECT path FROM files")) == ["f0.txt", "f1.txt", "f2.txt"]
    conn.close()


# ── indexing and search ─────────────────────────────────────────────────────


def test_search_ranks_the_matching_file_first(tmp_path, conn):
    write(tmp_path / "retry.md", "When the server answers 429 the client backs off with jitter before it retries.")
    write(tmp_path / "pasta.md", "Boil the pasta in salted water and add garlic and olive oil.")
    write(tmp_path / "garden.md", "Water the tomatoes in the morning and prune the basil.")
    files = list(engine.iter_files(tmp_path))
    engine.update_index(conn, tmp_path, "toy", toy_embed, files)

    results = engine.search(conn, tmp_path, "toy", toy_embed(["how does the client retry after 429"])[0], top_k=2)
    assert [r["path"] for r in results][0] == "retry.md"
    assert results[0]["lines"] == "1-1"
    assert results[0]["score"] >= results[1]["score"]


def test_reindex_embeds_only_changed_files_and_drops_deleted_ones(tmp_path, conn):
    a = write(tmp_path / "a.md", "alpha topic")
    b = write(tmp_path / "b.md", "beta topic")
    embedder = CountingEmbedder()
    first = engine.update_index(conn, tmp_path, "toy", embedder, list(engine.iter_files(tmp_path)))
    assert (first["indexed_files"], first["reused_files"], first["chunks"]) == (2, 0, 2)

    embedder.texts.clear()
    a.write_text("alpha topic, revised", encoding="utf-8")
    os.utime(a, ns=(a.stat().st_atime_ns, a.stat().st_mtime_ns + 1_000_000_000))
    b.unlink()
    second = engine.update_index(conn, tmp_path, "toy", embedder, list(engine.iter_files(tmp_path)))
    assert (second["indexed_files"], second["reused_files"], second["removed_files"], second["chunks"]) == (1, 0, 1, 1)
    assert embedder.texts == ["alpha topic, revised"]

    embedder.texts.clear()
    third = engine.update_index(conn, tmp_path, "toy", embedder, list(engine.iter_files(tmp_path)))
    assert (third["indexed_files"], third["reused_files"]) == (0, 1)
    assert embedder.texts == []


def test_indexes_for_different_models_do_not_mix(tmp_path, conn):
    write(tmp_path / "a.md", "alpha topic")
    files = list(engine.iter_files(tmp_path))
    engine.update_index(conn, tmp_path, "model-one", toy_embed, files)
    assert engine.search(conn, tmp_path, "model-two", toy_embed(["alpha"])[0]) == []
    assert len(engine.search(conn, tmp_path, "model-one", toy_embed(["alpha"])[0])) == 1


def test_embedder_returning_the_wrong_count_fails_loudly(tmp_path, conn):
    write(tmp_path / "a.md", "alpha topic")
    with pytest.raises(ValueError, match="1 texts"):
        engine.update_index(conn, tmp_path, "toy", lambda texts: [], list(engine.iter_files(tmp_path)))


def test_zero_query_vector_returns_nothing(tmp_path, conn):
    write(tmp_path / "a.md", "alpha topic")
    engine.update_index(conn, tmp_path, "toy", toy_embed, list(engine.iter_files(tmp_path)))
    assert engine.search(conn, tmp_path, "toy", [0.0] * DIM) == []


# ── .gitignore and filters ──────────────────────────────────────────────────


def test_iter_files_respects_gitignore_files_at_every_level(tmp_path):
    write(tmp_path / ".gitignore", "*.log.md\ngenerated/\n!important.log.md\n")
    keep = write(tmp_path / "notes.md", "keep")
    write(tmp_path / "debug.log.md", "ignored by pattern")
    important = write(tmp_path / "important.log.md", "re-included")
    write(tmp_path / "generated" / "api.md", "ignored folder")
    write(tmp_path / "sub" / ".gitignore", "draft.md\n")
    write(tmp_path / "sub" / "draft.md", "ignored below sub")
    sub_keep = write(tmp_path / "sub" / "final.md", "keep")
    other_draft = write(tmp_path / "other" / "draft.md", "not under sub")
    found = set(engine.iter_files(tmp_path))
    assert found == {keep, important, sub_keep, other_draft}


def test_iter_files_can_ignore_gitignore(tmp_path):
    write(tmp_path / ".gitignore", "*.md\n")
    note = write(tmp_path / "a.md", "text")
    assert list(engine.iter_files(tmp_path)) == []
    assert list(engine.iter_files(tmp_path, respect_gitignore=False)) == [note]


def test_search_path_filter_limits_results(tmp_path, conn):
    files = [
        write(tmp_path / "docs" / "retries.md", "retries back off after a rate limit"),
        write(tmp_path / "src" / "retries.py", "retries back off after a rate limit"),
    ]
    engine.update_index(conn, tmp_path, "toy", toy_embed, files)
    query = toy_embed(["rate limit retries"])[0]
    assert len(engine.search(conn, tmp_path, "toy", query)) == 2
    only_docs = engine.search(conn, tmp_path, "toy", query, path_filter=engine.patterns.PathFilter("docs/"))
    assert [r["path"] for r in only_docs] == ["docs/retries.md"]


# ── hybrid search and find similar ──────────────────────────────────────────


def _rule_embed(texts):
    """Meaning that ignores identifiers: anything about backoff (and the bare identifier query) points
    one way, everything else mostly another."""
    return [[1.0, 0.0] if ("backoff" in t or t == "ERR_4291") else [0.6, 0.8] for t in texts]


@pytest.fixture
def mixed(tmp_path, conn):
    files = [
        write(tmp_path / "backoff.md", "The client uses exponential backoff between retries."),
        write(tmp_path / "errors.md", "The server raises ERR_4291 when the quota is exhausted."),
        write(tmp_path / "pasta.md", "Boil pasta in salted water."),
    ]
    engine.update_index(conn, tmp_path, "rule", _rule_embed, files)
    return tmp_path


def test_hybrid_puts_an_exact_identifier_match_first(mixed, conn):
    vec = _rule_embed(["ERR_4291"])[0]
    semantic = engine.search(conn, mixed, "rule", vec, 3, query="ERR_4291", ranking="semantic")
    assert semantic[0]["path"] == "backoff.md"
    hybrid = engine.search(conn, mixed, "rule", vec, 3, query="ERR_4291")
    assert hybrid[0]["path"] == "errors.md"
    assert hybrid[0]["score"] is not None  # the score stays the cosine similarity


def test_keyword_mode_needs_no_query_vector_and_only_returns_matches(mixed, conn):
    results = engine.search(conn, mixed, "rule", None, 5, query="pasta water", ranking="keyword")
    assert [(r["path"], r["score"]) for r in results] == [("pasta.md", None)]
    assert engine.search(conn, mixed, "rule", None, 5, query="???", ranking="keyword") == []


def test_keyword_search_stems_words(mixed, conn):
    results = engine.search(conn, mixed, "rule", None, 5, query="retry", ranking="keyword")
    assert [r["path"] for r in results] == ["backoff.md"]


def test_hybrid_ranks_a_question_in_words_by_meaning(mixed, conn):
    vec = _rule_embed(["how does the client back off"])[0]
    query = "where is the quota exhausted error raised"
    semantic = engine.search(conn, mixed, "rule", vec, 3, query=query, ranking="semantic")
    assert engine.search(conn, mixed, "rule", vec, 3, query=query) == semantic


def test_hybrid_without_query_text_is_semantic(mixed, conn):
    vec = _rule_embed(["ERR_4291"])[0]
    assert engine.search(conn, mixed, "rule", vec, 1)[0]["path"] == "backoff.md"


def test_unknown_mode_is_rejected(mixed, conn):
    with pytest.raises(ValueError, match="ranking must be one of"):
        engine.search(conn, mixed, "rule", None, 1, query="x", ranking="fuzzy")


def test_keyword_query_quotes_every_word():
    assert engine.keyword_query('say "hi" OR NEAR x') == '"say" OR "hi" OR "near"'
    assert engine.keyword_query("a ! ?") == ""


def test_keyword_query_drops_function_words_unless_nothing_else_is_left():
    assert engine.keyword_query("how do we handle the rate limits") == '"handle" OR "rate" OR "limits"'
    assert engine.keyword_query("E4021") == '"e4021"'
    assert engine.keyword_query("what is this") == '"what" OR "is" OR "this"'


def test_keyword_index_follows_changes_and_deletions(mixed, conn):
    (mixed / "pasta.md").write_text("Toast bread instead.", encoding="utf-8")
    (mixed / "errors.md").unlink()
    engine.update_index(conn, mixed, "rule", _rule_embed, sorted(mixed.glob("*.md")))
    find = lambda q: [r["path"] for r in engine.search(conn, mixed, "rule", None, 5, query=q, ranking="keyword")]  # noqa: E731
    assert find("pasta") == [] and find("toast") == ["pasta.md"] and find("ERR_4291") == []
    chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == chunks


def test_an_index_from_before_keyword_search_gets_its_keyword_rows(tmp_path):
    old = sqlite3.connect(":memory:")
    old.executescript(engine._SCHEMA)  # the 0.2 schema: no keyword table
    files = [write(tmp_path / "a.md", "quarterly budget review")]
    engine.update_index(old, tmp_path, "toy", toy_embed, files)
    assert not engine.has_keyword_index(old)
    assert engine.search(old, tmp_path, "toy", None, 5, query="budget", ranking="keyword") == []
    engine.ensure_schema(old)
    results = engine.search(old, tmp_path, "toy", None, 5, query="budget", ranking="keyword")
    assert [r["path"] for r in results] == ["a.md"]
    old.close()


def test_mismatched_keyword_rows_are_rebuilt(mixed, conn):
    conn.execute("DELETE FROM chunks_fts")
    engine.ensure_schema(conn)
    assert [r["path"] for r in engine.search(conn, mixed, "rule", None, 5, query="pasta", ranking="keyword")] == [
        "pasta.md"
    ]


def test_similar_returns_other_files_once_each(tmp_path, conn):
    files = [
        write(tmp_path / "rates.md", "rate limit retries\n\n" + "rate limit retry backoff\n" * 40),
        write(tmp_path / "client.md", "the client retries after a rate limit"),
        write(tmp_path / "limits.md", "rate limit notes\n" + "rate limit window\n" * 80),
        write(tmp_path / "pasta.md", "boil pasta in salted water"),
    ]
    engine.update_index(conn, tmp_path, "toy", toy_embed, files, max_chars=200)
    vec = engine.file_vector(conn, tmp_path, "toy", "rates.md")
    results = engine.similar(conn, tmp_path, "toy", vec, 5, exclude_path="rates.md")
    paths = [r["path"] for r in results]
    assert "rates.md" not in paths and len(paths) == len(set(paths)) == 3
    assert paths[-1] == "pasta.md"
    assert engine.similar(conn, tmp_path, "toy", vec, 0) == []


def test_file_vector_respects_line_ranges_and_missing_files(tmp_path, conn):
    files = [write(tmp_path / "a.md", "\n".join(f"line {i}" for i in range(200)))]
    engine.update_index(conn, tmp_path, "toy", toy_embed, files, max_chars=100)
    assert engine.file_vector(conn, tmp_path, "toy", "a.md", (1, 5)) is not None
    assert engine.file_vector(conn, tmp_path, "toy", "a.md", (5000, 6000)) is None
    assert engine.file_vector(conn, tmp_path, "toy", "missing.md") is None


# ── ranking: RRF, fallbacks and upgrades ────────────────────────────────────


def test_bm25_finds_an_exact_identifier_the_vector_search_misses(mixed, conn):
    vec = _rule_embed(["ERR_4291"])[0]
    [top_meaning] = engine.search(conn, mixed, "rule", vec, 1, query="ERR_4291", ranking="semantic")
    [top_words] = engine.search(conn, mixed, "rule", None, 1, query="ERR_4291", ranking="keyword")
    assert top_meaning["path"] != "errors.md" and top_words["path"] == "errors.md"


class _NoFTS5(sqlite3.Connection):
    """A connection whose SQLite build lacks FTS5, like some minimal Python builds."""

    def execute(self, sql, *args):
        if "fts5" in sql.lower():
            raise sqlite3.OperationalError("no such module: fts5")
        return super().execute(sql, *args)


def test_without_fts5_every_ranking_falls_back_to_meaning_with_a_note(tmp_path):
    conn = sqlite3.connect(":memory:", factory=_NoFTS5)
    engine.ensure_schema(conn)  # must not raise
    assert not engine.has_keyword_index(conn)
    files = [write(tmp_path / "a.md", "budget review"), write(tmp_path / "b.md", "pasta water")]
    engine.update_index(conn, tmp_path, "toy", toy_embed, files)
    for ranking in ("hybrid", "keyword"):
        assert engine.effective_ranking(conn, ranking) == ("semantic", engine.NO_KEYWORD_NOTE)
    assert engine.effective_ranking(conn, "semantic") == ("semantic", None)
    results = engine.search(conn, tmp_path, "toy", toy_embed(["budget"])[0], 1, query="budget")
    assert results[0]["path"] == "a.md"
    with pytest.raises(ValueError, match="ranking must be one of"):
        engine.effective_ranking(conn, "fuzzy")
    conn.close()


def test_an_old_index_upgrades_without_re_embedding(tmp_path):
    old = sqlite3.connect(":memory:")
    old.executescript(engine._SCHEMA)  # the 0.2 schema: vectors only
    files = [write(tmp_path / "a.md", "quarterly budget review"), write(tmp_path / "b.md", "pasta water")]
    engine.update_index(old, tmp_path, "toy", toy_embed, files)

    def must_not_embed(texts):
        raise AssertionError(f"re-embedded {texts!r}")

    engine.ensure_schema(old)
    stats = engine.update_index(old, tmp_path, "toy", must_not_embed, files)
    assert stats["indexed_files"] == 0 and stats["reused_files"] == 2
    results = engine.search(old, tmp_path, "toy", None, 5, query="budget", ranking="keyword")
    assert [r["path"] for r in results] == ["a.md"]
    old.close()


def test_index_overview_and_clear(tmp_path):
    conn = sqlite3.connect(":memory:")
    engine.ensure_schema(conn)
    roots = []
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        (root / "a.md").write_text("alpha beta", encoding="utf-8")
        (root / "b.md").write_text("gamma delta", encoding="utf-8")
        engine.update_index(conn, root, "m", toy_embed, sorted(root.iterdir()))
        roots.append(root)
    overview = engine.index_overview(conn)
    assert sorted(f["root"] for f in overview) == sorted(str(r) for r in roots)
    assert all(f["files"] == 2 and f["chunks"] == 2 for f in overview)

    assert engine.clear_index(conn, roots[0]) == 2
    assert [f["root"] for f in engine.index_overview(conn)] == [str(roots[1])]
    vector = toy_embed(["gamma"])[0]
    hits = engine.search(conn, roots[1], "m", vector, 5, query="gamma", ranking="hybrid")
    assert hits[0]["path"] == "b.md"  # the keyword index still lines up after the clear

    assert engine.clear_index(conn) == 2
    assert engine.index_overview(conn) == []
    conn.close()


def test_fuse_scores_scales_each_list_and_weights_meaning():
    meaning = [(0.9, 1), (0.5, 2), (0.1, 3)]
    keyword = [(8.0, 3), (2.0, 2)]
    # 1: 0.75 * 1.0 = 0.75; 2: 0.75 * 0.5 + 0.25 * 0 = 0.375; 3: 0 + 0.25 * 1.0 = 0.25
    assert engine.fuse_scores(meaning, keyword, 0.75) == [1, 2, 3]
    # With meaning weighted lightly the keyword leader wins.
    assert engine.fuse_scores(meaning, keyword, 0.2)[0] == 3


def test_fuse_scores_lets_keywords_break_a_near_tie_in_meaning():
    meaning = [(0.80, 1), (0.79, 2), (0.10, 3)]
    keyword = [(5.0, 2)]
    assert engine.fuse_scores(meaning, keyword, 0.75)[0] == 2


def test_fuse_scores_handles_empty_and_flat_lists():
    assert engine.fuse_scores([], [], 0.75) == []
    assert engine.fuse_scores([(0.4, 7)], [], 0.75) == [7]
    assert engine.fuse_scores([(0.3, 1), (0.3, 2)], [(1.0, 2)], 0.75) == [2, 1]


# ── result diversity (MMR) ──────────────────────────────────────────────────


def _vectors(**named):
    """``{id: (vector, norm)}`` from ids written as ``_1=[...]``."""
    out = {}
    for key, vec in named.items():
        out[int(key.lstrip("_"))] = (vec, sum(v * v for v in vec) ** 0.5)
    return out


def test_mmr_without_diversity_keeps_the_relevance_order():
    relevance = [(0.9, 1), (0.89, 2), (0.5, 3)]
    vectors = _vectors(_1=[1.0, 0.0], _2=[1.0, 0.0], _3=[0.0, 1.0])
    assert engine.mmr(relevance, vectors, 3, 0.0) == [1, 2, 3]
    assert engine.mmr(relevance, vectors, 2, 0.0) == [1, 2]


def test_mmr_moves_a_near_duplicate_below_a_different_passage():
    relevance = [(0.9, 1), (0.89, 2), (0.5, 3)]
    vectors = _vectors(_1=[1.0, 0.0], _2=[0.99, 0.01], _3=[0.0, 1.0])
    assert engine.mmr(relevance, vectors, 2, 0.5) == [1, 3]
    assert engine.mmr(relevance, vectors, 3, 0.5) == [1, 3, 2]


def test_mmr_ties_go_to_the_more_relevant_id_and_missing_vectors_count_as_unlike():
    assert engine.mmr([(0.5, 1), (0.5, 2)], {}, 2, 0.5) == [1, 2]
    # 2 has no vector, so it is not penalised for resembling 1; 3 is a duplicate of 1.
    relevance = [(0.9, 1), (0.6, 3), (0.6, 2)]
    assert engine.mmr(relevance, _vectors(_1=[1.0, 0.0], _3=[1.0, 0.0]), 2, 0.5) == [1, 2]
    assert engine.mmr([], {}, 3, 0.5) == []


def test_mmr_with_full_diversity_still_starts_with_the_best_result():
    relevance = [(0.9, 1), (0.8, 2), (0.1, 3)]
    vectors = _vectors(_1=[1.0, 0.0], _2=[1.0, 0.0], _3=[0.0, 1.0])
    assert engine.mmr(relevance, vectors, 2, 1.0) == [1, 3]


def _duplicates(folder, conn):
    write(folder / "a.md", "backup the database nightly to storage")
    write(folder / "b.md", "backup the database nightly to storage")
    write(folder / "c.md", "backup restore drill every quarter")
    write(folder / "d.md", "boil the pasta in salted water")
    engine.update_index(conn, folder, "toy", toy_embed, list(engine.iter_files(folder)))


def test_search_diversity_spreads_results_over_different_passages(tmp_path, conn):
    _duplicates(tmp_path, conn)
    query = toy_embed(["backup database nightly"])[0]
    plain = engine.search(conn, tmp_path, "toy", query, top_k=2)
    assert {r["path"] for r in plain} == {"a.md", "b.md"}
    assert engine.search(conn, tmp_path, "toy", query, top_k=2, diversity=0.0) == plain
    diverse = engine.search(conn, tmp_path, "toy", query, top_k=2, diversity=0.5)
    assert diverse[0] == plain[0] and diverse[1]["path"] == "c.md"
    # The score is still the passage's similarity to the query.
    assert diverse[1]["score"] == next(
        r["score"] for r in engine.search(conn, tmp_path, "toy", query, top_k=4) if r["path"] == "c.md"
    )


def test_search_diversity_applies_to_hybrid_code_queries_and_not_to_keyword(tmp_path, conn):
    write(tmp_path / "a.md", "ERR_4291 quota exhausted")
    write(tmp_path / "b.md", "ERR_4291 quota exhausted")
    # Longer, so it ranks below the duplicates both by meaning and by keywords.
    write(tmp_path / "c.md", "ERR_4291 can also show up in the logs when an access token expired and must be renewed")
    engine.update_index(conn, tmp_path, "toy", toy_embed, list(engine.iter_files(tmp_path)))
    query = toy_embed(["ERR_4291"])[0]
    plain = engine.search(conn, tmp_path, "toy", query, top_k=2, query="ERR_4291")
    assert {r["path"] for r in plain} == {"a.md", "b.md"}
    # Fused relevance is scaled so the weakest candidate scores 0, so a low diversity still prefers the
    # exact duplicate here; a high one gives the slot to the different passage.
    assert engine.search(conn, tmp_path, "toy", query, top_k=2, query="ERR_4291", diversity=0.3) == plain
    diverse = engine.search(conn, tmp_path, "toy", query, top_k=2, query="ERR_4291", diversity=0.8)
    assert {r["path"] for r in diverse} == {plain[0]["path"], "c.md"}
    keyword = engine.search(conn, tmp_path, "toy", None, top_k=2, query="ERR_4291", ranking="keyword")
    assert keyword == engine.search(
        conn, tmp_path, "toy", None, top_k=2, query="ERR_4291", ranking="keyword", diversity=0.5
    )


@pytest.mark.parametrize("diversity", [-0.1, 1.5])
def test_search_rejects_diversity_outside_0_to_1(tmp_path, conn, diversity):
    with pytest.raises(ValueError, match="diversity must be between 0 and 1"):
        engine.search(conn, tmp_path, "toy", [1.0], diversity=diversity)


@pytest.mark.parametrize(
    "query,expected",
    [
        ("ERR_4291", True),
        ("pg_dump", True),
        ("getUserById", True),
        ("sync-dead-letter", True),
        ("E4090 DuplicateInvoice", True),
        ("HTTP", True),
        ("tsvector", False),
        ("how do retries back off", False),
        ("a b c d", False),
        ("", False),
    ],
)
def test_looks_like_code(query, expected):
    assert engine.looks_like_code(query) is expected


def test_keyword_results_inside_the_glob_survive_many_better_matches_outside_it(tmp_path, conn):
    """Issue 3: more than the keyword candidate limit of stronger matches outside the result glob
    must not push the only matching file inside it out of the results."""
    for n in range(1100):
        write(tmp_path / "logs" / f"run{n:04}.txt", "E4021 E4021 E4021")
    write(tmp_path / "docs" / "errors.md", "E4021 means the card was declined. " + "Details follow. " * 40)
    files = list(engine.iter_files(tmp_path, max_files=5000))
    engine.update_index(conn, tmp_path, "m", toy_embed, files)
    found = engine.search(
        conn, tmp_path, "m", None, 5, patterns.PathFilter(["docs/"]), query="E4021", ranking="keyword"
    )
    assert [r["path"] for r in found] == ["docs/errors.md"]


# --- 0.6.0 task A: index identity -------------------------------------------------------------


def ident(**overrides):
    fields = {"model": "toy", "base_url": "http://localhost:11434/v1", "chunk_chars": 1200} | overrides
    return engine.IndexIdentity(**fields)


def _long(path, lines=40):
    return write(path, "\n".join(f"Line {n}: the nightly backup copies the database." for n in range(lines)))


def test_index_id_ignores_url_spelling_but_not_settings():
    same = [
        "http://localhost:11434/v1",
        "http://localhost:11434/v1/",
        "HTTP://LocalHost:11434/v1",
        "http://user:secret@localhost:11434/v1?key=x#frag",
    ]
    assert len({ident(base_url=url).id for url in same}) == 1
    assert ident(base_url="https://example.com:443/v1").id == ident(base_url="https://example.com/v1").id
    assert ident(base_url="http://example.com:80/v1").id == ident(base_url="http://example.com/v1").id
    assert ident().id.startswith("toy@") and "secret" not in engine.normalize_base_url(same[3])
    different = [
        ident(base_url="http://localhost:11435/v1"),
        ident(chunk_chars=400),
        ident(model="other"),
        ident(model_revision="2026-11"),
    ]
    assert len({ident().id} | {d.id for d in different}) == 5


def test_chunk_size_change_rebuilds_and_keeps_the_other_partition(tmp_path, conn):
    files = [_long(tmp_path / "long.md")]
    big = engine.update_index(conn, tmp_path, ident(chunk_chars=3000), toy_embed, files)
    small = engine.update_index(conn, tmp_path, ident(chunk_chars=400), toy_embed, files)
    assert small["indexed_files"] == 1 and small["reused_files"] == 0
    assert small["chunks"] > big["chunks"]
    texts = [r[0] for r in conn.execute("SELECT text FROM chunks WHERE model = ?", (ident(chunk_chars=400).id,))]
    assert texts and all(len(t) <= 400 for t in texts)
    assert [p["index_id"] for p in engine.other_partitions(conn, tmp_path, ident(chunk_chars=400).id)] == [
        ident(chunk_chars=3000).id
    ]


def test_same_model_name_on_another_endpoint_is_not_reused(tmp_path, conn):
    files = [write(tmp_path / "a.md", "alpha"), write(tmp_path / "b.md", "beta")]
    engine.update_index(conn, tmp_path, ident(), toy_embed, files)
    embedder = CountingEmbedder()
    stats = engine.update_index(conn, tmp_path, ident(base_url="http://gpu-box:11434/v1"), embedder, files)
    assert stats["indexed_files"] == 2 and stats["reused_files"] == 0 and embedder.texts


def test_changed_digest_rebuilds_and_an_unknown_digest_keeps_the_index(tmp_path, conn):
    files = [write(tmp_path / "a.md", "alpha"), write(tmp_path / "b.md", "beta")]
    engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest="sha256:aaa")
    same = engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest="sha256:aaa")
    unknown = engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest=None)
    assert same["reused_files"] == unknown["reused_files"] == 2 and same["rebuilt"] == unknown["rebuilt"] == 0
    changed = engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest="sha256:bbb")
    assert changed["indexed_files"] == 2 and changed["rebuilt"] == 1
    [partition] = [p for p in engine.index_overview(conn) if p["index_id"] == ident().id]
    assert partition["digest"] == "sha256:bbb" and partition["chunks"] == 2


def test_an_interrupted_index_resumes_without_duplicate_chunks(tmp_path, conn):
    files = [write(tmp_path / f"{n}.md", f"note number {n}") for n in range(5)]
    calls = []

    def flaky(texts):
        calls.append(texts)
        if len(calls) > 2:
            raise RuntimeError("embedding server went away")
        return toy_embed(texts)

    with pytest.raises(RuntimeError):
        engine.update_index(conn, tmp_path, ident(), flaky, files)
    stats = engine.update_index(conn, tmp_path, ident(), toy_embed, files)
    assert stats["reused_files"] == 2 and stats["indexed_files"] == 3 and stats["chunks"] == 5
    rows = conn.execute("SELECT path, start_line, end_line FROM chunks").fetchall()
    assert len(rows) == len(set(rows)) == 5
    assert conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0] == 5


def test_a_restart_reuses_unchanged_files(tmp_path):
    db = tmp_path / "index.db"
    root = tmp_path / "notes"
    files = [write(root / "a.md", "alpha"), write(root / "b.md", "beta")]
    first = sqlite3.connect(db)
    engine.ensure_schema(first)
    engine.update_index(first, root, ident(), toy_embed, files, digest="sha256:aaa")
    first.close()

    def must_not_embed(texts):
        raise AssertionError(f"re-embedded {texts!r}")

    again = sqlite3.connect(db)
    engine.ensure_schema(again)
    stats = engine.update_index(again, root, ident(), must_not_embed, files, digest="sha256:aaa")
    assert stats["reused_files"] == 2 and stats["indexed_files"] == 0
    again.close()


def test_legacy_partition_text_is_removed_when_the_folder_is_first_indexed(tmp_path, conn):
    one, two = tmp_path / "one", tmp_path / "two"
    old_one = [write(one / "a.md", "legacy zebra text")]
    old_two = [write(two / "a.md", "legacy zebra text")]
    for root, files in ((one, old_one), (two, old_two)):
        engine.update_index(conn, root, "nomic-embed-text", toy_embed, files)
    conn.execute("DELETE FROM partitions")  # what a v0.5.0 index looks like: rows with no partition record
    assert engine.index_overview(conn)[0]["legacy"]

    stats = engine.update_index(conn, one, ident(), toy_embed, [write(one / "b.md", "fresh notes")])
    assert stats["legacy_removed_files"] == 1
    legacy = conn.execute("SELECT root FROM chunks WHERE model = 'nomic-embed-text'").fetchall()
    assert legacy == [(str(two),)]  # the other folder is left alone until it is indexed
    zebra = conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'zebra'").fetchone()[0]
    assert zebra == 1
    assert {p["index_id"] for p in engine.index_overview(conn) if p["root"] == str(one)} == {ident().id}


def test_has_partition(tmp_path, conn):
    assert not engine.has_partition(conn, tmp_path, ident().id)
    engine.update_index(conn, tmp_path, ident(), toy_embed, [write(tmp_path / "a.md", "alpha")])
    assert engine.has_partition(conn, tmp_path, ident().id)


def test_changes_since_index_counts_without_reading(tmp_path, conn):
    files = [write(tmp_path / "a.md", "alpha"), write(tmp_path / "b.md", "beta")]
    engine.update_index(conn, tmp_path, ident(), toy_embed, files)
    write(tmp_path / "a.md", "alpha, edited")
    write(tmp_path / "c.md", "new")
    (tmp_path / "b.md").unlink()
    files = list(engine.iter_files(tmp_path))
    assert engine.changes_since_index(conn, tmp_path, ident().id, files) == 3


# --- 0.6.0 task B: indexing scope, applied before any file is opened ------------------------------


@pytest.fixture
def opened(monkeypatch):
    """Every path whose content hermes-scout opens: the binary sniff, the read and document extraction."""
    from hermes_scout import documents

    seen = []
    for module, name in ((engine, "_is_text"), (engine, "read_file"), (documents, "extract_text")):
        original = getattr(module, name)

        def spy(path, *args, _original=original, **kwargs):
            seen.append(Path(path).name)
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(module, name, spy)
    return seen


def _scoped_folder(root):
    write(root / "notes" / "plan.md", "the backup plan runs nightly")
    write(root / "src" / "secret.py", "API_TOKEN = 'do-not-send-this'")
    write(root / "src" / "keep.md", "kept notes")
    return root


def test_scope_is_applied_before_any_file_is_opened(tmp_path, conn, opened):
    root = _scoped_folder(tmp_path)
    embedder = CountingEmbedder()
    files = list(engine.iter_files(root, scope=patterns.PathFilter(["*.md"])))
    assert sorted(p.name for p in files) == ["keep.md", "plan.md"]
    engine.update_index(conn, root, ident(), embedder, files)
    assert "secret.py" not in opened and all("do-not-send-this" not in t for t in embedder.texts)
    stored = conn.execute("SELECT path FROM files UNION SELECT path FROM chunks").fetchall()
    assert ("src/secret.py",) not in stored


def test_scope_folders_and_no_scope(tmp_path):
    root = _scoped_folder(tmp_path)
    assert [p.name for p in engine.iter_files(root, scope=patterns.PathFilter(["notes/"]))] == ["plan.md"]
    assert len(list(engine.iter_files(root, scope=patterns.PathFilter([])))) == 3


def test_narrowing_scope_removes_the_files_chunks_from_the_partition(tmp_path, conn):
    root = _scoped_folder(tmp_path)
    engine.update_index(conn, root, ident(), toy_embed, list(engine.iter_files(root)))
    narrowed = engine.update_index(
        conn, root, ident(), toy_embed, list(engine.iter_files(root, scope=patterns.PathFilter(["*.md"])))
    )
    assert narrowed["removed_files"] == 1 and narrowed["indexed_files"] == 0
    rows = conn.execute("SELECT text FROM chunks").fetchall()
    assert rows and all("do-not-send-this" not in text for (text,) in rows)
    assert conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'API_TOKEN'").fetchone()[0] == 0


def test_a_scoped_first_index_removes_legacy_text_of_out_of_scope_files(tmp_path, conn):
    root = _scoped_folder(tmp_path)
    engine.update_index(conn, root, "nomic-embed-text", toy_embed, list(engine.iter_files(root)))
    conn.execute("DELETE FROM partitions")  # a v0.5.0 index of the whole folder
    files = list(engine.iter_files(root, scope=patterns.PathFilter(["*.md"])))
    stats = engine.update_index(conn, root, ident(), toy_embed, files)
    assert stats["legacy_removed_files"] == 3
    assert conn.execute("SELECT COUNT(*) FROM chunks WHERE text LIKE '%do-not-send-this%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'API_TOKEN'").fetchone()[0] == 0


def test_all_filters_must_match():
    both = patterns.all_of(patterns.PathFilter(["*.md"]), patterns.PathFilter(["notes/"]))
    assert both.matches("notes/a.md") and not both.matches("src/a.md") and not both.matches("notes/a.py")
    assert bool(both) and not patterns.all_of(patterns.PathFilter([]), None)
    assert patterns.all_of(None, None).matches("anything")


# --- 0.6.0 items folded into task B -------------------------------------------------------------


def test_only_the_default_port_of_each_scheme_is_dropped_and_path_case_is_kept():
    assert engine.normalize_base_url("http://host:443/v1") == "http://host:443/v1"
    assert engine.normalize_base_url("https://host:80/v1") == "https://host:80/v1"
    assert engine.normalize_base_url("HTTPS://Host:443/V1/Embed/") == "https://host/V1/Embed"
    assert engine.normalize_base_url("http://HOST:80/Api") == "http://host/Api"


# --- 0.6.0 items folded into task C -------------------------------------------------------------


def test_the_sql_keyword_filter_selects_the_same_files_as_path_filter(tmp_path, conn):
    paths = ["a.md", "A.MD", "docs/b.md", "docs/deep/c.md", "src/x.py", "src/deep/y.PY", "notes.txt", "docs/z.txt"]
    files = [write(tmp_path / p, "zebra stripes") for p in paths]
    engine.update_index(conn, tmp_path, ident(), toy_embed, files)
    stored = {r[0] for r in conn.execute("SELECT path FROM files")}
    assert stored == set(paths)
    for pattern in [
        "*.md",
        "*.MD",
        "docs/*",
        "docs/**",
        "docs/",
        "**/*.py",
        "src/**/*.PY",
        "*",
        "d*/b.md",
        "?.md",
        "./docs/",
        "./*.md",
        "docs\\*.md",
        "src\\**\\*.PY",
    ]:
        wanted = {p for p in stored if patterns.PathFilter([pattern]).matches(p)}
        found = engine.search(
            conn, tmp_path, ident().id, None, 50, patterns.PathFilter([pattern]), query="zebra", ranking="keyword"
        )
        assert {r["path"] for r in found} == wanted, pattern


def test_symlinks_inside_scope_are_never_followed(tmp_path, opened):
    root, outside = tmp_path / "root", tmp_path / "outside"
    write(outside / "secret.md", "outside the root")
    write(root / "docs" / "plan.md", "inside")
    write(root / "private" / "hidden.md", "outside the scope")
    links = {
        root / "docs" / "to-outside.md": outside / "secret.md",
        root / "docs" / "to-private.md": root / "private" / "hidden.md",
        root / "docs" / "outside-dir": outside,
        root / "docs" / "private-dir": root / "private",
    }
    for link, target in links.items():
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError:
            pytest.skip("this system cannot create symlinks")
    found = [p.relative_to(root).as_posix() for p in engine.iter_files(root, scope=patterns.PathFilter(["docs/"]))]
    assert found == ["docs/plan.md"]
    assert set(opened) <= {"plan.md"}


# --- 0.6.0 scope policy, on-disk removal and pattern spellings -----------------------------------


def test_clear_removes_the_text_from_the_database_file(tmp_path):
    db = tmp_path / "index.db"
    root, other = tmp_path / "f", tmp_path / "g"
    write(root / "s.py", "TOKEN = 'zqsecretvalue4417'")
    write(other / "x.md", "another folder keeps the keyword index in use")
    conn = sqlite3.connect(db)
    engine.ensure_schema(conn)
    engine.update_index(conn, other, ident(), toy_embed, list(engine.iter_files(other)))
    engine.update_index(conn, root, ident(), toy_embed, list(engine.iter_files(root)))
    assert b"zqsecretvalue4417" in db.read_bytes()
    engine.clear_index(conn, root)
    conn.close()
    assert b"zqsecretvalue4417" not in db.read_bytes()


def test_narrowing_is_a_logical_delete_until_clear(tmp_path):
    db = tmp_path / "index.db"
    root = _scoped_folder(tmp_path / "root")
    conn = sqlite3.connect(db)
    engine.ensure_schema(conn)
    engine.update_index(conn, root, ident(), toy_embed, list(engine.iter_files(root)))
    engine.update_index(
        conn, root, ident(), toy_embed, list(engine.iter_files(root, scope=patterns.PathFilter(["*.md"])))
    )
    searchable = conn.execute("SELECT COUNT(*) FROM chunks WHERE text LIKE '%do-not-send-this%'").fetchone()[0]
    keyword = conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'API_TOKEN'").fetchone()[0]
    assert searchable == keyword == 0  # gone from the searchable index (the bytes may remain until clear)
    engine.clear_index(conn, root)
    conn.close()
    assert b"do-not-send-this" not in db.read_bytes()


def test_the_stored_scope_is_per_folder_and_survives_clear(tmp_path, conn):
    one, two = tmp_path / "one", tmp_path / "two"
    assert engine.stored_scope(conn, one) == []
    engine.set_stored_scope(conn, one, ["*.md", "docs/"])
    assert engine.stored_scope(conn, one) == ["*.md", "docs/"] and engine.stored_scope(conn, two) == []
    assert engine.stored_scopes(conn) == {str(one): ["*.md", "docs/"]}
    engine.clear_index(conn, one)
    assert engine.stored_scope(conn, one) == ["*.md", "docs/"]  # a privacy policy, not index content
    engine.set_stored_scope(conn, one, [])
    assert engine.stored_scopes(conn) == {}


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("./docs/", "docs/a.md", True),
        ("./*.md", "a.md", True),
        ("./*.md", "docs/a.md", True),
        ("docs\\*.md", "docs/a.md", True),
        ("docs\\**\\*.md", "docs/deep/a.md", True),
        (".\\docs\\", "docs/deep/a.md", True),
        ("./docs/", "src/a.md", False),
    ],
)
def test_leading_dot_slash_and_windows_separators_mean_the_same_pattern(pattern, path, expected):
    assert patterns.PathFilter([pattern]).matches(path) is expected


def test_symlinks_are_never_stored_or_sent(tmp_path, conn):
    root, outside = tmp_path / "root", tmp_path / "outside"
    write(outside / "secret.md", "zq-outside-root-text")
    write(root / "docs" / "plan.md", "inside")
    write(root / "private" / "hidden.md", "zq-outside-scope-text")
    try:
        (root / "docs" / "a.md").symlink_to(outside / "secret.md")
        (root / "docs" / "b.md").symlink_to(root / "private" / "hidden.md")
        (root / "docs" / "c").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system cannot create symlinks")
    embedder = CountingEmbedder()
    files = list(engine.iter_files(root, scope=patterns.PathFilter(["docs/"])))
    engine.update_index(conn, root, ident(), embedder, files)
    stored = " ".join(r[0] for r in conn.execute("SELECT text FROM chunks"))
    assert "zq-outside" not in stored and all("zq-outside" not in t for t in embedder.texts)
    assert [r[0] for r in conn.execute("SELECT path FROM files")] == ["docs/plan.md"]


def test_the_stored_scope_records_who_set_it(tmp_path, conn):
    engine.set_stored_scope(conn, tmp_path, ["*.md"], source="plugin")
    assert engine.scope_record(conn, tmp_path) == (["*.md"], "plugin")
    engine.set_stored_scope(conn, tmp_path, ["*.py"])
    assert engine.scope_record(conn, tmp_path) == (["*.py"], "cli")
    engine.set_stored_scope(conn, tmp_path, [])
    assert engine.scope_record(conn, tmp_path) is None


# --- 0.6.0 review fixes ----------------------------------------------------------------------


def _shifted_embed(texts):
    """Vectors from "other weights": the toy vectors with every bucket moved by one."""
    return [vec[1:] + vec[:1] for vec in toy_embed(texts)]


def test_a_partition_built_without_a_digest_is_rebuilt_when_one_is_first_known(tmp_path, conn):
    files = [write(tmp_path / "a.md", "alpha backup"), write(tmp_path / "b.md", "beta restore")]
    engine.update_index(conn, tmp_path, ident(), _shifted_embed, files, digest=None)
    first = engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest="sha256:aaa")
    assert first["rebuilt"] == 1 and first["rebuild_reason"] == "model digest first checked"
    assert first["indexed_files"] == 2 and first["reused_files"] == 0
    stored = {
        path: list(engine.array.array("f", blob))
        for path, blob in conn.execute("SELECT path, vec FROM chunks WHERE model = ?", (ident().id,))
    }
    expected = dict(zip(["a.md", "b.md"], toy_embed(["alpha backup", "beta restore"]), strict=True))
    assert stored == {path: pytest.approx(vec) for path, vec in expected.items()}  # no vectors from the old weights
    [partition] = [p for p in engine.index_overview(conn) if p["index_id"] == ident().id]
    assert partition["digest"] == "sha256:aaa"
    again = engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest="sha256:aaa")
    assert again["rebuilt"] == 0 and again["reused_files"] == 2


def test_a_first_known_digest_on_an_empty_partition_is_just_recorded(tmp_path, conn):
    files = [write(tmp_path / "a.md", "alpha")]
    engine.update_index(conn, tmp_path, ident(), toy_embed, [], digest=None)
    stats = engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest="sha256:aaa")
    assert stats["rebuilt"] == 0 and stats["indexed_files"] == 1


def test_a_partition_built_without_a_digest_still_serves_a_warm_keyword_search(tmp_path, conn):
    files = [write(tmp_path / "a.md", "E4021 means the card was declined")]
    engine.update_index(conn, tmp_path, ident(), toy_embed, files, digest=None)
    stats = engine.stats_without_refresh(conn, tmp_path, ident().id, files)
    found = engine.search(conn, tmp_path, ident().id, None, 5, query="E4021", ranking="keyword")
    assert stats["changed_files"] == 0 and [r["path"] for r in found] == ["a.md"]


def test_narrowing_scope_removes_entries_from_every_partition_and_widening_reembeds(tmp_path, conn):
    root = _scoped_folder(tmp_path)
    everything = list(engine.iter_files(root))
    big, small = ident(chunk_chars=3000), ident(chunk_chars=400)
    engine.update_index(conn, root, big, toy_embed, everything)
    engine.update_index(conn, root, small, toy_embed, everything)
    secret_rows = "SELECT COUNT(*) FROM chunks WHERE text LIKE '%do-not-send-this%'"
    assert conn.execute(secret_rows).fetchone()[0] >= 2

    scope = patterns.PathFilter(["*.md"])
    narrowed = engine.update_index(conn, root, big, toy_embed, list(engine.iter_files(root, scope=scope)), scope=scope)
    assert narrowed["scope_removed_files"] == 2  # src/secret.py in both partitions
    assert conn.execute(secret_rows).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files WHERE path = 'src/secret.py'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH 'API_TOKEN'").fetchone()[0] == 0

    embedder = CountingEmbedder()
    widened = engine.update_index(conn, root, small, embedder, everything)
    assert widened["indexed_files"] == 1 and any("do-not-send-this" in t for t in embedder.texts)
