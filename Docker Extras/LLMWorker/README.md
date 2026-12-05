# MarvinOS LLMWorker

Lean GPU Ollama stack: **always-on** `ollama` + `nginx`; **one-shot** model pull + integrity verify (exit 0 when OK). No host bind mounts for models or certs—named Docker volumes only. Configs are baked into images.

## Bring-up

```bash
cp -n .env.example .env
# Put fleet CA at seed/clients/ca.crt before build (deploy zip does this)
sudo docker compose build && sudo docker compose up -d
```

| Service | Role |
|---------|------|
| `ollama` | Always on; models in volume `ollama-models` |
| `nginx` | Always on; mTLS gateway on `:11443`; certs in `llmworker-certs` |
| `pull-llm-ollama-models` | One-shot: pull missing models, exit 0 |
| `integrity-verify` | One-shot: verify signed manifest, write attestation, exit 0/1 |

Nginx continuously re-checks baked file hashes; on failure it stops proxying.

## Fleet

```bash
sudo marvinos-peer llmworker init-ca
sudo marvinos-peer llmworker export-ca > seed/clients/ca.crt
sudo marvinos-peer llmworker issue-client --name "$(hostname -s)"
```

Register in MarvinOS Files/Web Connection as a remote Ollama URL: `https://<host>:11443`.

## Download pack

**Files → Connection… → Download LLM worker deploy pack…** (Web Console same button).
