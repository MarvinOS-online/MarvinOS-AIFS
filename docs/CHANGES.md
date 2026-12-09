# MarvinOS stack notes

Local Docker Compose bring-up has been removed. The host runs a **native
systemd** stack via `marvinos-setup` / `native/bin/setup-native.sh`.

Docker remains only under `Docker Extras/LLMWorker` for **remote** Ollama GPU
workers that this host can offer jobs to.

## Model defaults

- Removed the `llama3.2` fallback for `SUMMARY_MODEL` and `RANKING_MODEL`
  in `services/common/marvinos_common/config.py`. Both now default to
  `qwen2.5:1.5b`, which `marvinos-setup` provisions.
- No code path pulls a model automatically. The installer's canonical list is
  `native/env/ollama-models.txt`.
- The model table is documented in `readme.MD` under "Models".

## Historical note

Earlier revisions used Compose (Open WebUI, Nginx ingress, SearXNG, containerized
File Intelligence). Those paths and Dockerfiles are gone; desktop clients talk
to localhost multi-port APIs only.
