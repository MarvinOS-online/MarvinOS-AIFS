MarvinOS Local AI Stack

A fully self-hosted, GPU-capable AI stack for local experimentation, secure
internal use, offline environments, and MarvinOS development.

The local runtime is **native systemd** (not Docker). Persistent data lives
under `/opt/MarvinOS_Data` (or a linked lab data dir) so rebuilds keep models
and indexes.

Intended for Home / Lab Use Only — not hardened for public internet production.

Features

- Fully local LLM inference (no cloud dependency)
- GPU-accelerated when NVIDIA is available
- GNOME Chat + Files desktop clients
- Local OpenAI-compatible TTS and Whisper ASR
- Retrieval-Augmented Generation (RAG) over indexed files
- Local document ingestion + semantic search
- Optional remote Ollama workers for offloading heavy jobs

Core stack (localhost)

- Ollama — LLM runtime + embeddings
- Qdrant — vector database
- Whisper — speech recognition
- Piper / openedai-speech — TTS
- File Intelligence services — indexer, RAG, vision, ranker, context builder, file API
- Desktop agent — open indexed files via xdg-open

Remote workers

Docker is used only for **remote** GPU worker environments (see
`Docker Extras/LLMWorker`). Those machines expose Ollama over HTTPS so this
host can offer indexing / vision / RAG work to them. There is no local Docker
compose bring-up path.

Models

`marvinos-setup` pulls exactly the Ollama models listed in
`native/env/ollama-models.txt`. Nothing else is downloaded automatically.

| Model | Role | Set by |
|---|---|---|
| `qwen2.5:1.5b` | Indexing summaries, fact cards, result ranking | `SUMMARY_MODEL`, `RANKING_MODEL` |
| `qwen2.5:3b` | Ask/chat answers | `ANSWER_MODEL` (empty = use `SUMMARY_MODEL`) |
| `qwen3-embedding:0.6b` | Semantic embeddings | `EMBEDDING_MODEL` |
| `qwen3-vl:4b` | Image/video descriptions and entities | `VISION_MODEL` |

Non-Ollama models:

- Whisper `small` (speech-to-text): `MARVINOS_WHISPER_MODEL`
- Piper voice (text-to-speech): `MARVINOS_PIPER_MODEL`

Rules:

- Code defaults only name models the installer pulls. A missing model is an
  error, not a silent download.
- To change a model, update `native/env/ollama-models.txt` and the matching
  variable in `/etc/marvinos/system.env`, then run `sudo marvinos-setup`.

Setup

```bash
sudo ./setup.sh
# or after installing the desktop package:
sudo marvinos-setup
```

Force CPU Whisper when there is no usable NVIDIA GPU:

```bash
sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup
```

Desktop apps talk to:

- File API:  unix:///run/marvinos/file-api.sock (`curl --unix-socket /run/marvinos/file-api.sock http://localhost/health`)
- Whisper:   http://127.0.0.1:9000
- TTS:       http://127.0.0.1:8000
- Ollama:    http://127.0.0.1:11434 (+ optional extra local GPU ports)

Wipe indexes and rescan:

```bash
sudo ./purge-index.sh
```

Debian package

```bash
./packaging/marvinos-desktop/build-deb.sh
sudo dpkg -i dist/marvinos-desktop_*_amd64.deb
sudo marvinos-setup
```

Intended use cases

- Local AI experimentation
- Secure internal LLM access
- GPU-accelerated inference
- Offline RAG knowledge bases
- Air-gapped / lab deployments
- MarvinOS desktop development
