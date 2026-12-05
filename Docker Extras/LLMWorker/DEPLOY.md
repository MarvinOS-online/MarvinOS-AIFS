# Deploy MarvinOS LLMWorker

1. Unzip this pack on the GPU host (Docker + NVIDIA Container Toolkit required).
2. Copy the fleet CA cert to `certs/clients/ca.crt` (included if the pack was built on a host with `marvinos-peer llmworker init-ca`).
3. Edit `.env` from `.env.example`: set `LLMWORKER_PUBLISH` and `LLMWORKER_TLS_SANS` to this host’s IP/DNS.
4. Place model weights under `OLLAMA_MODELS_HOST` (or let the pull job fill them).
5. Sign integrity (on an admin machine) if `integrity/manifest.sig` is missing:
   `./scripts/sign-integrity-manifest.sh . /path/to/integrity-signing.key`
6. Start:

```bash
cp -n .env.example .env
sudo docker compose up -d
```

7. On each MarvinOS fleet node that should use this worker:

```bash
sudo marvinos-peer llmworker issue-client --name "$(hostname -s)"
```

Then add `https://<host>:11443` as a remote Ollama endpoint (mTLS + attestation on).

Health (no client cert): `curl -k https://<host>:11443/healthz`  
Attestation (mTLS): `curl --cert … --key … --cacert … https://<host>:11443/fleet/attestation`
