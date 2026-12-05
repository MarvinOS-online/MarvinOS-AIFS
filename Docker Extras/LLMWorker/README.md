# MarvinOS LLMWorker

GPU Ollama behind an HTTPS nginx gateway with **fleet mTLS** and a **continuous integrity watchdog**.

## Quick deploy (from MarvinOS UI)

On a MarvinOS host: **Files → Connection… → Download LLM worker deploy pack…** (same button in the Web Console Connection modal). Unzip on the GPU host and follow `DEPLOY.md`.

## Security model

1. **mTLS** — nginx requires a client certificate issued by the MarvinOS LLMWorker CA (`ssl_verify_client`). `/healthz` stays reachable without a client cert for liveness.
2. **Integrity** — `integrity-watchdog` verifies a signed manifest of entrypoint/nginx scripts every minute. On failure it writes `status=insecure` and nginx stops proxying. Fleet clients poll `/fleet/attestation` before routing work.
3. **Honest bound** — this detects swapped bind-mounted configs/scripts. A host root who replaces the whole stack (including the watchdog) can still lie. TPM attestation is out of scope.

## Fleet enrollment (MarvinOS admin host)

```bash
sudo marvinos-peer llmworker init-ca
sudo marvinos-peer llmworker export-ca > /path/to/worker/certs/clients/ca.crt
# On each MarvinOS node that should call the worker:
sudo marvinos-peer llmworker issue-client --name "$(hostname -s)"
```

Add `https://<worker-host>:11443` as a remote Ollama endpoint in Connection prefs.

## Start on the worker host

```bash
cp -n .env.example .env
# Set LLMWORKER_PUBLISH and LLMWORKER_TLS_SANS to this host’s IP/DNS
sudo docker compose up -d
```

Requirements: Docker with the NVIDIA Container Toolkit. Place the fleet CA at `certs/clients/ca.crt` before start (nginx refuses to listen without it).

## Integrity signing

```bash
openssl genpkey -algorithm mldsa87 -out integrity-signing.key   # or ED25519 for labs
./scripts/sign-integrity-manifest.sh . integrity-signing.key
```

Keep `integrity-signing.key` off the worker. Only `integrity/pubkey.pem`, `manifest.json`, and `manifest.sig` are mounted read-only.

## Endpoints

| Path | Client cert | Purpose |
|------|-------------|---------|
| `/healthz` | optional | Liveness |
| `/fleet/attestation` | required | `{"status":"ok\|insecure",...}` |
| `/api/*` (Ollama) | required | Model API |
