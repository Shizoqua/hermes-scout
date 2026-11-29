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
| `max_files` | `2000` | Files indexed per folder |
| `max_file_kb` | `1000` | Larger files are skipped |
| `respect_gitignore` | `true` | Skip files and folders that `.gitignore` files in the searched folder ignore |
| `read_documents` | `true` | Also index the text of PDF, Word, Excel, PowerPoint and OpenDocument files up to 20 MB |
| `ranking` | `hybrid` | `hybrid`: meaning for questions, exact words first for code names like `ERR_4291`; `semantic`: meaning only; `keyword`: exact words only |

The command line takes the same values as flags; see [Command line](cli.md#options).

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

A keyword-only search (`ranking: keyword`) of a folder already indexed with the current settings
makes no network request: it searches the stored index as it is and notes how many files changed
since. Any other search brings the index up to date first.

Indexes made by versions before 0.6.0 are deleted, text included, the first time their folder is
indexed by 0.6.0, so each folder is embedded once more after upgrading.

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
