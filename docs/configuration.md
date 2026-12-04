# Configuration

## Plugin settings

| Setting | Default | Meaning |
|---|---|---|
| `base_url` | `http://localhost:11434/v1` | OpenAI-compatible base URL; calls `<base_url>/embeddings` |
| `embedding_model` | `nomic-embed-text` | Model name the endpoint serves |
| `model_revision` | not set | Any label for the model's weights; change it to rebuild when a server other than Ollama gets new weights under the same name |
| `api_key` | not set | Only for hosted endpoints; stored by Hermes as `SCOUT_API_KEY` |
| `top_k` | `5` | Passages returned per search |
| `chunk_chars` | `1200` | Chunk size in characters; a new value rebuilds the folder's index |
| `scope` | not set | The stored scope: only index files matching these comma-separated patterns (e.g. `*.md,docs/`); other files are never read or sent to the embeddings server |
| `max_files` | `2000` | Files indexed per folder |
| `max_file_kb` | `1000` | Larger files are skipped |
| `respect_gitignore` | `true` | Skip files and folders that `.gitignore` files in the searched folder ignore |
| `read_documents` | `true` | Also index the text of PDF, Word, Excel, PowerPoint and OpenDocument files up to 20 MB |
| `ranking` | `hybrid` | `hybrid`: meaning for questions, exact words first for code names like `ERR_4291`; `semantic`: meaning only; `keyword`: exact words only |
| `diversity` | `0` | 0 to 1. Above 0, results are re-ranked with MMR (maximal marginal relevance) so near-duplicate passages do not crowd out different ones; higher spreads them more. Not used by `keyword` ranking |

The command line takes the same values as flags; see [Command line](cli.md#options).

## Size limits

Two separate limits decide which files are read:

| Kind of file | Limit | Setting |
|---|---|---|
| Text and code (`.md`, `.py`, `.json`, ...) | 1,000 KB by default | `max_file_kb` (`--max-file-kb`) |
| Documents (PDF, Word, Excel, PowerPoint, OpenDocument) | 20 MB, fixed | none |

`max_file_kb` does not apply to documents, and the 20 MB limit does not apply to text files. Larger
files are skipped, not cut short. `max_files` (2,000 by default) caps how many files of either kind
are indexed per folder.

## Where a document passage comes from

A passage from a document starts with a marker line that says where it is, even when the marker
is far above the passage in the document:

| Format | Marker |
|---|---|
| PDF | `[page N]` |
| PowerPoint (`.pptx`), OpenDocument presentation (`.odp`) | `[slide N]` |
| Excel (`.xlsx`), OpenDocument spreadsheet (`.ods`) | `[sheet Name]` |
| Word (`.docx`), OpenDocument text (`.odt`) | none: these files do not record where pages break |

Line numbers in results count lines of the extracted text, not lines of the original document.

## What is indexed: the stored scope

A folder's **stored scope** is the one policy that decides what is indexed. It is kept in the index
file, one per folder, together with who set it. Only two things set it:

| Where | How to set it | How to remove it |
|---|---|---|
| Command line | `hermes-scout index FOLDER --scope '*.md' --scope 'docs/'` | `hermes-scout index FOLDER --clear-scope` |
| Hermes plugin | the `scope` setting, written as the stored scope of each folder the plugin indexes | empty the setting (removes the scopes it wrote) |

The command line and the plugin never undo each other's index runs on the same index file (for
example, with `--index` pointing at the plugin's file):

- With the `scope` setting empty, the plugin follows the folder's stored scope.
- A command-line search without `index --scope` follows the stored scope, whoever set it.
- `index --scope` replaces a scope the plugin wrote, and says so.
- If the folder's stored scope was set by the command line and differs from the plugin's `scope`
  setting, the plugin refuses to index that folder and says how to settle it. `doctor` shows each
  folder's stored scope, who set it, and any such conflict.

Patterns are matched against paths relative to the folder. `./docs/` means `docs/`, and Windows
backslashes (`docs\*.md`) mean `/`. **Matching is case-sensitive on every operating system**,
including Windows and macOS, where file names usually are not: `*.md` does not match `NOTES.MD`, so
list both spellings (`--scope '*.md' --scope '*.MD'`) if your files use both. The same holds for
`glob` and for `--scope` on `search` and `similar`.

- **Before reading.** The scope is checked on a file's path before the file is opened, so a file
  outside it is never read, stored or sent to the embeddings server. Symlinks are never followed.
- **Narrowing** takes effect in results at once: no result comes from a file outside the stored
  scope. The excluded files' entries (chunks, keyword rows, and rows left by versions before 0.6.0)
  are removed from the searchable index on the next index run, meaning the next `index`, or any
  search other than a keyword-only search of a folder already indexed with the current settings.
  They are removed from every index of the folder, including indexes kept for other settings, so
  widening the scope later cannot bring back an old copy: those files are read and embedded again.
- **Widening** needs an index run before the newly included files can appear: a file that has not
  been indexed under the current scope is never in results.

### Narrowing one search: `--scope` on `search` and `similar`, `glob`

`--scope` on `search` and `similar`, the tools' `scope` argument, and `--glob` / `glob` only narrow
that call's results, within the stored scope. They never delete, re-index or widen anything, and
never change the stored scope: asking for `*.py` when the stored scope is `*.md` returns nothing,
and reads no `.py` file.

## What removal leaves on disk

Removing entries is a **logical deletion from the searchable index**: the rows are deleted and no
search can return them. The text can still remain in the SQLite file until it is cleared, in free
pages and in the keyword index's (FTS5) segments. This applies to:

- files that leave the stored scope;
- files that were deleted or changed;
- partitions rebuilt after a settings or digest change;
- rows from versions before 0.6.0.

hermes-scout does not turn on SQLite's `secure_delete`, and runs VACUUM only on `clear`.

`hermes-scout clear FOLDER` (or `/scout clear`) removes the folder's text from the file: it deletes
the rows, merges the keyword index so its segments drop the deleted entries (FTS5 `optimize`), and
rebuilds the file with VACUUM. Tests check that a distinctive string is gone from the file's bytes
afterwards. `clear` keeps the folder's stored scope, because that is a policy, not indexed content.

hermes-scout cannot reach copies outside the file, such as backups, a filesystem's snapshots, or
blocks an SSD has not yet erased. To remove everything, delete the index file itself (its location
is shown by `doctor`).

## When the index is rebuilt

Each folder's index is stored per set of settings: the model name, `base_url`, `chunk_chars`, the
chunker version and `model_revision`. Change any of them and the next search builds a fresh index
for the new settings. The index for the old settings is kept, with its text, until you clear the
folder (`hermes-scout clear FOLDER` or `/scout clear FOLDER`); `doctor` lists it.

New weights under the same model name are caught two ways:

- **Ollama** reports a digest for each model (`/api/tags`). hermes-scout records it and rebuilds the
  index when it changes; `doctor` shows the digest it sees.
- **Other servers** report no digest. Set `model_revision` (or `--model-revision`, or
  `SCOUT_MODEL_REVISION`) to any new label after changing the weights.

The plugin keeps the digest it looked up for 5 minutes, so after you re-pull a model with
`ollama pull`, the plugin may take up to 5 minutes to notice and rebuild. The command line checks on
every command. When the lookup fails, or the server reports no digest, `index` and `doctor` say
"digest not checked" and the index is kept. An index built while no digest was known is rebuilt the first time a digest is
known, because its vectors may come from other weights than the ones now reported ("Rebuilt: model
digest first checked"). The lookup waits up to 5 seconds and tries once more after a
timeout or dropped connection, so a busy moment does not cost a full re-index. A keyword-only search of an index already built never looks the digest up.

Login details in `base_url` (`http://user:password@host/...`) are ignored: hermes-scout removes them
before sending any request, prints a warning (without the password), and never stores, shows or logs
them. For a server that needs a key, set `api_key` (`SCOUT_API_KEY`).

A keyword-only search (`ranking: keyword`) of a folder already indexed with the current settings
makes no network request: it searches the stored index as it is and notes how many files changed
since. Any other search brings the index up to date first.

Indexes made by versions before 0.6.0 are removed from the searchable index the first time their
folder is indexed by 0.6.0, so each folder is embedded once more after upgrading. Their text can
remain in the file until you clear the folder (see [What removal leaves on disk](#what-removal-leaves-on-disk)).

## Embedding servers

| Server | `base_url` | Example model |
|---|---|---|
| [Ollama](https://ollama.com) (default) | `http://localhost:11434/v1` | `nomic-embed-text`, `mxbai-embed-large` |
| [LM Studio](https://lmstudio.ai) | `http://localhost:1234/v1` | the embedding model you loaded |
| [llama.cpp server](https://github.com/ggml-org/llama.cpp) (`--embeddings`) | `http://localhost:8080/v1` | the loaded model |
| [vLLM](https://github.com/vllm-project/vllm) | `http://localhost:8000/v1` | e.g. `BAAI/bge-m3` |
| Hosted OpenAI-compatible APIs | the provider's `/v1` URL | the provider's embedding model (set an API key) |

!!! warning "Hosted endpoints see your text"
    If `base_url` points at a hosted API, that service receives the text of the files you search.
