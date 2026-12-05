# Deploy MarvinOS LLMWorker (lean compose)

1. Unzip this pack on the GPU host (Docker + NVIDIA Container Toolkit).
2. Ensure `seed/clients/ca.crt` is the fleet CA (`sudo marvinos-peer llmworker export-ca`). The deploy zip from MarvinOS includes it when the CA exists.
3. Copy `.env.example` → `.env` and set `LLMWORKER_PUBLISH` / `LLMWORKER_TLS_SANS` for this host.
4. Build and start (models + certs live in **named Docker volumes**, not host binds):

```bash
cp -n .env.example .env
sudo docker compose build
sudo docker compose up -d
```

One-shot jobs (exit 0 when done):

- `pull-llm-ollama-models` — pulls missing models into volume `ollama-models`
- `integrity-verify` — verifies baked hashes; nginx waits for success

5. On each MarvinOS node:

```bash
sudo marvinos-peer llmworker issue-client --name "$(hostname -s)"
```

Then in **Files → Connection… → Remote Ollama servers**, add:

`https://<this-host>:11443`

Enable mTLS / attestation (defaults on for `:11443`).
