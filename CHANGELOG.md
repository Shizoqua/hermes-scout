# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.7.1] - 2026-12-28

### Fixed

- Indexing a folder that holds more files than `max_files` (default 2000) now says so. Before, the
  walk stopped at the cap without a word, and `update_index` then removed the files beyond it as
  though they had been deleted, so a folder that grew past the cap was searched only in part with
  nothing to show it. The command line prints a note on `index`, `search` and `similar`; the plugin
  adds the same note to `scout_search`, `scout_similar` and `/scout index`, so the agent can see
  that a folder was only partly searched. A new `engine.collect_files` returns the files together
  with whether the cap stopped the walk, and `engine.capped_note` gives both paths the same
  wording; `iter_files` is unchanged (#46, #47).

## [0.7.0] - 2026-12-28

### Added

- Result diversity: a `diversity` setting and `--diversity` flag on `search` (0 to 1, default 0,
  off). Above 0, `semantic` and `hybrid` results are re-ranked with maximal marginal relevance
  (MMR) over the best `4 × top_k` candidates, so near-duplicate chunks no longer crowd out
  different passages. Scores are unchanged: still each passage's similarity to the query.
  `keyword` ranking ignores it (#37, #38).

### Fixed

- In the command line, a result from a PDF, Word, Excel, PowerPoint or OpenDocument file showed
  only its `[page N]`, `[slide N]` or `[sheet Name]` line under the file path, because that marker
  is the passage's first line. The preview now keeps the marker and the line after it, so it says
  both where the passage is and what it says (#45).

## [0.6.0] - 2026-11-29

**Upgrading:** each folder is embedded once more the first time 0.6.0 indexes it. Indexes made by
earlier versions are removed from the searchable index at that moment, because they do not record
the settings they were built with; run `clear` to remove their text from the index file as well.

### Fixed

- An index is no longer reused after a setting that changes its content. Each folder's index is now
  stored per model name, embeddings server address, chunk size, chunker version and the new
  `model_revision`. Before, changing `chunk_chars` from 3000 to 400 kept the old 3000-character
  chunks, and the same model name on another server reused the first server's vectors.
- New model weights under the same name rebuild the index: the digest Ollama reports in
  `/api/tags` is recorded and checked. Other servers report none; set `model_revision` (or
  `--model-revision`, `SCOUT_MODEL_REVISION`) after changing their weights. `index` and `doctor` say
  "digest not checked" when no digest was available, and the index is kept. The plugin caches the
  digest for 5 minutes, so it may notice a re-pulled model up to 5 minutes later.
  An index built while no digest was known is rebuilt the first time one is known, so vectors from
  different weights are never mixed. The lookup waits up to 5 seconds and retries once after a timeout or
  dropped connection, so a slow moment does not trigger that rebuild.
- A keyword search filtered to some files (`glob`) no longer misses their matches when more than
  1,000 stronger matches sit in other files: the filter is applied before the candidate limit.
- Login details in the server address (`http://user:password@host/...`) broke every request and
  were printed, password included, in error messages. They are now removed before any request,
  with a warning that does not show them, and are never stored, shown or logged. Use an API key
  for servers that need one.
- `clear` now removes a folder's text from the index file. Before, the text stayed in the keyword
  index's segments even after VACUUM; `clear` now merges that index (FTS5 `optimize`) first, and a
  test checks the file's bytes.
- Patterns written as `./docs/` or with Windows backslashes (`docs\*.md`) matched nothing; they now
  mean `docs/` and `docs/*.md`.
- The source distribution includes everything its tests read (`scripts/benchmark.py`,
  `benchmarks/`, `CITATION.cff`), so the tests run from the unpacked sdist.

### Added

- A stored scope limits what is indexed: `hermes-scout index FOLDER --scope '*.md'` (kept per
  folder; `--clear-scope` removes it) or the plugin's `scope` setting, which is written as the
  stored scope of each folder it indexes. Each folder has one stored scope, recording who set it, so
  the command line and the plugin never undo each other on the same index file: if they disagree,
  the plugin refuses to index that folder and `doctor` shows the conflict. Patterns are
  case-sensitive on every operating system. It is checked on the file's
  path before the file is opened, so files outside it are never read, stored or sent to the
  embeddings server. Narrowing it filters results at once and removes the excluded entries from the
  searchable index on the next index run, in every index of the folder (indexes kept for other
  settings included); widening needs an index run before new files appear.
- `--scope` on `search` and `similar`, and the tools' `scope` argument, narrow that call's results
  only, within the stored scope; like `glob`, they never delete, re-index or change the stored
  scope.
- A keyword-only search of a folder already indexed with the current settings makes no network
  request (no digest lookup, no embedding) and notes how many files changed since.
- `doctor` shows the model digest, the stored scope, a probe fingerprint (a diagnostic only), and
  indexes kept for other settings, which keep their text until the folder is cleared. `index` says
  why an index was rebuilt.
- Results from `--json` and the tools include `index_id`, the stored index they came from.
- A `package` CI job, on Linux, Windows and macOS, builds the sdist and wheel, installs each in a
  fresh environment, runs `hermes-scout --version` and `doctor` against a loopback server, and runs
  the sdist's tests against the installed package (`scripts/check_install.py`), with their own
  pytest temporary folder.
- The benchmark workflow records the model digest after pulling it and fails if it differs from
  the pinned one (`nomic-embed-text:latest`, `0a109f422b47...`).

### Changed

- The `chunk_chars` description said a new value applies to files indexed afterwards; a new value
  now rebuilds the folder's index.

### Documentation

- New sections: the stored scope and which operations change it, what removal leaves on disk
  (logical deletion; text can stay in the file until `clear`; no `secure_delete`), when the index is
  rebuilt, the two size
  limits (20 MB for documents, `max_file_kb` for text and code), and the location marker each
  document format gets (Word and OpenDocument text have none).
- The README explains that for code-like queries hybrid results are ordered by a fused score, while
  the score shown is the cosine similarity. The citation abstract describes hybrid ranking.
- The architecture picture shows one SQLite file with a partition per folder and settings. The
  keyword-search card no longer says the question "shares no words" with the answer: none of its
  words left after filler-word removal appear in it.
- The screenshots are labelled illustrative: they are drawn from real output, not screen captures.
- A development log for this release is in `docs/dev-notes/0.6.0.md`.

### Planned

- A `compact` step (FTS5 `optimize` and VACUUM without clearing an index) may come later, to remove
  logically deleted text from the index file without re-embedding.

## [0.5.0] - 2026-11-24

### Added

- Excel (`.xlsx`), PowerPoint (`.pptx`) and OpenDocument (`.odt`, `.ods`, `.odp`) files are indexed
  by their text, still with the standard library only: each sheet starts with a `[sheet Name]` line
  (rows as tab-separated cells) and each slide with a `[slide N]` line. Speaker notes and older
  `.doc`, `.xls` and `.ppt` files are not read.
- Every passage from a document now starts with the `[page N]`, `[slide N]` or `[sheet Name]` line it
  falls under, so a result says where it came from even when that line is far above it. Documents
  indexed by 0.4 get this when they change, or after `/scout clear`.

### Changed

- The tool description, the built-in skill and the docs say which documents are read, that a
  result's `lines` count lines of the extracted text for documents, and to cite the page, slide or
  sheet instead.
- The install command in the docs is `hermes plugins install Shizoqua/hermes-scout/hermes_scout`,
  which works today and installs only the plugin folder.

### Documentation

- The privacy notes say that, inside Hermes, the passages a search returns are read by the model
  Hermes uses, as any file Hermes opens is.
- Example output in the README and docs is real output from the recorded demo; a made-up example
  and the outdated description of hybrid ranking (which said both rankings are always merged) are
  gone.

- A real demo recorded with `nomic-embed-text` by a new `demo` workflow (raw recording in
  `docs/demo.cast`), replacing the illustration; problem and solution cards and an architecture
  picture from real output; and a landing page for the docs site.
- One look for every picture in the README: black background, grey rounded panels and gradient
  icon tiles. The architecture picture shows how your folder becomes a searchable index.
  Screenshots have bigger text and tighter framing.
- A new docs home page that does not repeat the README: a one-line hero with tabbed install
  commands, a "Try it" playground that plays back real results (with a switch to compare keyword
  search), three steps to a first search, examples for Hermes and the terminal, animated benchmark
  bars and an honest "Good for, and not for".
- A "What's inside" table and a "Repository layout" section in the README; the architecture picture
  is near the top.

### Security

- CI installs its tools (ruff, mypy, pytest, MkDocs, build) from hash-locked requirement files, and
  Dependabot keeps them current.
- The document readers (PDF, Word, Excel, PowerPoint, OpenDocument) are fuzzed with Atheris every
  week and on every change to them.

### Fixed

- The hash-locked CI files carry the command that rebuilds them, so Dependabot keeps each tool
  within its range (pytest 8) and keeps the Windows-only packages the tests need.
- The line-range parser for `scout_similar` no longer assigns a value it never reads.

## [0.4.0] - 2026-11-23

### Added

- PDF and Word (`.docx`) files are indexed by their text, extracted locally with the standard
  library, with a `[page N]` line before each PDF page. Files up to 20 MB; scanned or encrypted
  PDFs are skipped. A `read_documents` setting and a `--no-documents` flag turn it off.
- `/scout` command in Hermes: `doctor` checks the embeddings server, the model and keyword search
  and names the fix for anything that fails; `status` lists indexed folders; `index [folder]` builds
  an index ahead of time; `clear <folder|all>` forgets an index.
- `hermes-scout doctor`, `status` and `clear` on the command line, with the same checks.
- A bundled `scout` skill that tells the agent when to search by meaning and how to cite results.
- A retrieval benchmark: a synthetic project, 30 questions with known answers and
  `scripts/benchmark.py`, which reports hit@1, hit@5 and MRR for each ranking mode. A `benchmark`
  workflow runs it against a real model in a pinned Ollama container.

### Changed

- Hybrid ranking ignores filler words such as "how" and "the" in the keyword half.
- Hybrid ranking picks by query: questions in words are ranked by meaning, which the new benchmark
  measured as the most accurate for them; queries made only of code-like names such as `ERR_4291`
  merge both rankings by score (relative score fusion) with keywords at 75%, so exact names still
  come first when the embedding model blurs them.

### Fixed

- The command line no longer sends `SCOUT_API_KEY` to another site when a hosted embeddings server
  redirects there; the key now follows redirects only within the same origin, as it already did
  inside Hermes.
- The "cannot reach the embeddings server" hint names `--base-url` for command line users.

### Documentation

- README: what's new, example questions, what hermes-scout is and is not, screenshots of real
  output, and a PRIVACY.md that answers what is read, stored and sent.
- Added a README guide to choosing hybrid, semantic or keyword ranking, with CLI examples.
- Improved issue forms to distinguish Hermes plugin from standalone CLI reports and request clearer examples.
- Expanded README troubleshooting tips for missing results, indexing limits and Ollama model checks.
- Clarified first-run setup checks for both Hermes and CLI users, with example filtered and keyword searches in the README.

## [0.3.0] - 2026-11-23

### Added

- Hybrid search: results are ranked by meaning and by exact words together (SQLite full-text
  search with BM25, merged by reciprocal rank fusion with k=60), so names, error codes and
  identifiers are found as well as paraphrases. A new `ranking` setting, the tool's `ranking`
  argument and the command line's `--ranking` choose `hybrid` (default), `semantic` or `keyword`.
  Existing indexes gain their keyword index on first use, without re-embedding anything. Without
  FTS5 in Python's SQLite, search falls back to meaning only and adds a one-line note.
- `scout_similar` tool and `hermes-scout similar` command: the files most related to a file, part of
  a file (`lines`) or a passage (`text`), one result per file.
- A logo, also used as the docs site's favicon.
- Strict type checking with mypy in CI.
- An OpenSSF Scorecard workflow and badge.

## [0.2.0] - 2026-11-22

### Added

- Files and folders that `.gitignore` files ignore are left out of the index, the way git does it:
  nested `.gitignore` files, anchored and folder-only patterns, `**` and `!` re-includes. Turn it
  off with the new `respect_gitignore` setting or `--no-gitignore`.
- Search filters: the tool's `glob` argument and the command line's `-g`/`--glob` limit a search to
  files such as `*.md`, `docs/` or `src/**/*.py`, without re-indexing.
- Tests run on macOS and Windows as well as Linux (77 tests).

## [0.1.1] - 2026-11-22

### Changed

- The Hermes tool is now called `scout_search` (toolset `hermes_scout`), so it no longer clashes
  with another plugin's `semantic_search` tool.

### Fixed

- Lines longer than the chunk size are split into pieces instead of cut off, so the rest of a long
  line (a one-line paragraph, minified JSON) is searchable too.
- Chunks overlap less when lines are long, so text is no longer embedded twice.

### Added

- A README inside the plugin folder, shown on the plugin's Hermes Marketplace page.

## [0.1.0] - 2026-11-22

### Added

- `semantic_search` tool: search a folder of local text files by meaning.
- Line-aligned, overlapping chunking with a configurable chunk size.
- Embeddings from any OpenAI-compatible `/embeddings` endpoint, local Ollama by default.
- Incremental SQLite index in the plugin's data folder, keyed by folder and embedding model.
- Cosine-similarity ranking with file path, line range and score in every result.
- Settings form (`base_url`, `embedding_model`, `api_key`, `top_k`, `chunk_chars`, `max_files`,
  `max_file_kb`).
- Skips hidden, dependency, binary and oversized files and every path Hermes's file tools refuse.
- `hermes-scout` command line tool (`search` and `index`), installable from PyPI.
- Documentation site built with MkDocs Material.
- Tests for the engine, the HTTP client, the command line and the Hermes wiring (34 tests, over 90%
  coverage), run in CI on Python 3.11 to 3.14 with ruff lint and CodeQL analysis.

[Unreleased]: https://github.com/Shizoqua/hermes-scout/compare/v0.7.1...HEAD
[0.7.1]: https://github.com/Shizoqua/hermes-scout/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/Shizoqua/hermes-scout/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/Shizoqua/hermes-scout/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Shizoqua/hermes-scout/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/Shizoqua/hermes-scout/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Shizoqua/hermes-scout/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Shizoqua/hermes-scout/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/Shizoqua/hermes-scout/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Shizoqua/hermes-scout/releases/tag/v0.1.0
