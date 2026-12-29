# Local File API integration

How a **local application on the same MarvinOS host** can do what the MarvinOS
Files app does: search, Ask, file detail, drive health, filesystem health,
pause indexing, ops insights, failed queue, rebuilds, duplicates, directory
setup, Connection / GPU / peers, Chat sessions and Chat launch in
[`file-api-chat.md`](file-api-chat.md), the model / vision / speech
capability routes in [`file-api-capability.md`](file-api-capability.md),
and people/object naming in [`file-api-vision.md`](file-api-vision.md).
The full File API document list is in [`file-api.md`](file-api.md).

Files (`desktop/gnome/files_app.py`) and the Web Console are clients of the
File API (`services/file_api/main.py`). Apps should call that API. Do not scrape
GTK widgets or talk to indexer SQLite directly.

This guide is for a **local process on the same MarvinOS machine**. It describes
the existing Unix-socket API. It does not add a new protocol, SDK, or
remote-app login.

## Connect securely

### Transport

Use the Unix socket:

| Item | Value |
|---|---|
| Socket | `/run/marvinos/file-api.sock` |
| URL form used by Files | `unix:///run/marvinos/file-api.sock` |
| Socket mode | `0660` `root:marvinos` |
| Runtime dir | `/run/marvinos` (`0750` `root:marvinos`) |

The calling OS user must be able to open the socket. Setup grants group
`marvinos` plus POSIX ACLs on the socket and token to desktop users.
Interactive logins refresh those grants through PAM via
`native/bin/grant-desktop-on-login.sh`. Users are resolved through NSS, so a
directory account published by the host identity stack can receive the same
grant after login.

The native File API process binds the Unix socket only
(`native/bin/run-file-api.sh`). Treat that socket as the application contract.

### Token

Every non-public request must send the host-local API token.

| Item | Value |
|---|---|
| Canonical file | `/etc/marvinos/local-api.token` |
| Also accepted | `$MARVINOS_LOCAL_API_TOKEN`, `$MARVINOS_LOCAL_API_TOKEN_FILE`, `$INDEXER_CONFIG_DIR/local-api.token`, `/opt/MarvinOS_Data/indexer/config/local-api.token` |
| Header | `x-marvinos-token: <token>` |
| Alternate | `Authorization: Bearer <token>` |
| File mode | `0640` `root:marvinos`, plus a POSIX ACL read grant for the desktop user |

Read the token from the file at runtime. Do not hardcode it, log it, put it in
world-readable config, or put it in URLs except the media GET exception below.

Query parameter `marvinos_token` is accepted **only** on:

- `GET /files/{id}/content`
- `GET /files/{id}/text`
- `GET /files/by-path`

Those exist so `<img>` / media tags can load bytes. Mutations and `/ops/*`
reject query tokens.

Public unauthenticated paths:

- `GET /health`
- `GET /config/public`

### Identity

On the Unix socket the kernel supplies `SO_PEERCRED`. File API uses that uid
as the caller. Ordinary local processes cannot become another user by sending
`X-MarvinOS-Uid` / `X-MarvinOS-User`. Those headers are honored only for the
Web Console service proxy (`User=marvinos`) after PAM session login.

Root peercred is rejected for user identity. Run the local app as the logged-in
desktop user, not as root. File payloads are filtered to paths that OS user can
read.

### Admin ops

These routes require all of:

1. Valid local token
2. Unix-socket identity for the calling OS user
3. Membership in `sudo`, `marvinos-admin`, `wheel`, or `admin`
4. Token-file owner match or POSIX ACL read grant for that username
   (`token_readable_by_user`)

Drive-health and ops-insight routes skip the generic identity gate, then still
return `403` unless the peercred principal is an authorized admin. `/ops/*`
requires identity first (`401` if missing) and admin second (`403`).

Admin routes:

- every path under `/ops/`
- `GET /system/ops-insights`
- `GET /system/ops-log-health`
- `POST /system/ops-log-health/clear`
- `GET /system/logs`
- `GET /system/drive-health`
- `POST /system/drive-health/silence`
- `POST /system/drive-health/silence-all`

`GET /status`, `GET /system/load`, and `GET /system/worker-activity` still need
the token, but they do not require a user principal.

### Status codes

| Code | Meaning |
|---|---|
| 401 | Missing/wrong token, or OS identity required and missing |
| 403 | Caller is not admin, token ACL mismatch, or file path not readable |
| 404 | Unknown file, log, or drive warning |
| 422 | Request validation failed |
| 503 | Token file missing; re-run `sudo marvinos-setup` |

### curl

```bash
TOKEN="$(tr -d ' \t\r\n' </etc/marvinos/local-api.token)"
SOCK=/run/marvinos/file-api.sock

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  'http://localhost/status'
```

### Python (stdlib)

```python
#!/usr/bin/env python3
"""Minimal File API client over the MarvinOS Unix socket."""

from __future__ import annotations

import http.client
import json
import os
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

SOCK = "/run/marvinos/file-api.sock"


def load_token() -> str:
    env = (os.environ.get("MARVINOS_LOCAL_API_TOKEN") or "").strip()
    if env:
        return env
    paths: list[Path] = []
    env_file = (os.environ.get("MARVINOS_LOCAL_API_TOKEN_FILE") or "").strip()
    if env_file:
        paths.append(Path(env_file))
    cfg = (os.environ.get("INDEXER_CONFIG_DIR") or "").strip()
    if cfg:
        paths.append(Path(cfg) / "local-api.token")
    paths.extend(
        (
            Path("/etc/marvinos/local-api.token"),
            Path("/opt/MarvinOS_Data/indexer/config/local-api.token"),
        )
    )
    for path in paths:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    raise SystemExit("local API token not readable")


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 30.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._sock_path)
        self.sock = sock


def api(
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    token = load_token()
    url = path
    if query:
        url = f"{path}?{urlencode(query, doseq=True)}"
    headers = {
        "x-marvinos-token": token,
        "Accept": "application/json",
    }
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = UnixHTTPConnection(SOCK, timeout=timeout)
    try:
        conn.request(method, url, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    if resp.status >= 400:
        raise RuntimeError(f"HTTP {resp.status}: {raw.decode('utf-8', 'replace')}")
    if not raw:
        return None
    ctype = resp.getheader("Content-Type") or ""
    if "json" in ctype or raw[:1] in (b"{", b"["):
        return json.loads(raw.decode("utf-8"))
    return raw
```

Files uses the same socket + token pattern in `desktop/gnome/net.py`. Desktop
clients prefix paths with `/file-api/`; the client strips that prefix before
the Unix-socket request. A direct socket client uses the File API paths below
(`/status`, `/ops/indexing`, …). Desktop clients also send `X-MarvinOS-Uid` /
`X-MarvinOS-User`; File API ignores those headers for ordinary local callers.

## Privilege tiers

| Tier | Who | What |
|---|---|---|
| Public | Anyone who can open the socket | `/health`, `/config/public` |
| Token | `marvinos` group + token | Status, load, workers; search/Ask/Chat/file reads, `/chat/*`, `/llm/*`, `/web/*`, `/sanitize/*`, `/whisper/*`, and `/tts/*` for that OS user |
| Admin | Token + admin group + token ACL | Pause, rebuild, failed queue, drive health, ops, exclusions, GPUs, peers |

Search, Ask, open, and file reads stay scoped to files the calling user can
read. `GET /duplicates` currently requires identity but returns indexed
duplicate groups from the database without the per-path filter used by search.

## Files UI map

| Files control | Method and path | Privilege |
|---|---|---|
| Status line | `GET /status` | Token |
| Load meters | `GET /system/load` | Token |
| Active workers | `GET /system/worker-activity` | Token |
| Search | `GET /search` | Token + identity |
| Ask prepare / clarify | `POST /ask/prepare` | Token + identity |
| Ask | `POST /ask` or `POST /ask/stream` | Token + identity |
| Chat health | `GET /chat/health` | Token + identity |
| Chat session | `GET /chat/sessions`, `POST /chat/sessions`, `GET /chat/sessions/{id}`, `POST /chat/sessions/{id}/utterance`, `POST /chat/sessions/{id}/clear`, `DELETE /chat/sessions/{id}` | Token + identity |
| Chat prepare / ask / stream | `/chat/sessions/{id}/prepare`, `/ask`, `/ask/stream` | Token + identity |
| Chat one-shot ask | `POST /chat/prepare`, `POST /chat/ask`, or `POST /chat/ask/stream` | Token + identity |
| Chat search | `POST /chat/search` | Token + identity |
| Chat model and tools | `GET /chat/tools`, `POST /chat/sessions/{id}/model`, `POST /chat/sessions/{id}/tools` | Token + identity |
| Launch Chat window | `POST /chat/launch` | Token + identity |
| Chat deep thinking | `POST /chat/mcp`, `GET /chat/tools`, `POST /chat/sessions/{id}/deep-thinking`, `/deep-thinking/stream` | Token + identity. See [`file-api-chat-deep-thinking.md`](file-api-chat-deep-thinking.md) |
| File metadata | `GET /files/{id}` | Token + identity + path ACL |
| Thumbnail / bytes | `GET /files/{id}/content` | Token + identity + path ACL |
| Lookup by path | `GET /files/by-path?path=` | Token + identity + path ACL |
| Extracted text | `GET /files/{id}/text` | Token + identity + path ACL |
| Similar files | `GET /files/{id}/similar-entities` | Token + identity + path ACL |
| Open on host | `POST /open` | Token + identity + path ACL |
| Show containing folder | `POST /reveal` | Token + identity + path ACL |
| Reprocess one file | `POST /ops/reprocess` | Admin |
| List standard Ollama models, role assignments, and the DeepThink list | `GET /ops/models` | Admin |
| Set the default DeepThink model | `POST /ops/models/deepthink-default` | Admin |
| Query the standard Ollama models that fit on the GPU | `GET /ops/models/library` | Admin |
| Install a model from the library list | `POST /ops/models/library/install` | Admin |
| Pull an Ollama model here and on the fleet | `POST /ops/models/pull` | Admin |
| Assign a model to chat, RAG, vision, summary, or ranking | `POST /ops/models/apply` | Admin |
| Pause / resume indexing | `POST /ops/indexing` | Admin |
| Failed queue | `GET /ops/failed-queue` | Admin |
| Failed queue retry | `POST /ops/failed-queue/reprocess` | Admin |
| Failed queue ack | `POST /ops/failed-queue/acknowledge` | Admin |
| Failed queue unack | `POST /ops/failed-queue/unacknowledge` | Admin |
| Drive health | `GET /system/drive-health` | Admin |
| Filesystem health scan status | `GET /ops/fs-health-scan` | Admin |
| Start filesystem health scan | `POST /ops/fs-health-scan` | Admin |
| Snapshot overview | `GET /ops/snapshots` | Admin |
| Create snapshot | `POST /ops/snapshots` | Admin |
| Delete snapshot | `DELETE /ops/snapshots/{id}` | Admin |
| Prune snapshots | `POST /ops/snapshots/prune` | Admin |
| Snapshot schedule | `GET/POST /ops/snapshots/config` | Admin |
| Restore snapshot | `POST /ops/snapshots/{id}/restore` | Admin |
| Silence one warning | `POST /system/drive-health/silence` | Admin |
| Silence all warnings | `POST /system/drive-health/silence-all` | Admin |
| Ops insights | `GET /system/ops-insights` | Admin |
| Service log tail | `GET /system/logs` | Admin |
| Ops log traffic light | `GET /system/ops-log-health` | Admin |
| Clear ops log health | `POST /system/ops-log-health/clear` | Admin |
| Rebuild index | `POST /ops/rebuild` | Admin |
| Duplicates | `GET /duplicates` | Token + identity |
| Directory setup (API) | `GET/POST /ops/exclusions` | Admin |
| Largest vision queues | `GET /ops/vision-queue-dirs` | Admin |
| Restart indexers | `POST /ops/indexer-services` | Admin |
| Local GPUs | `GET/POST /ops/ollama-gpus` | Admin |
| Ollama endpoints | `GET/POST /ops/ollama-endpoints` | Admin |
| Peer / fleet | `/ops/peer/*`, `/ops/fleet/*` | Admin |
| Voice prefs | Local desktop config (`desktop.json`); speech HTTP goes through File API | Token + identity |
| Model health | `GET /llm/health` | Token + identity |
| Chat / generate / embed | `POST /llm/chat`, `/llm/generate`, `/llm/embed` | Token + identity |
| Vision / look at a file | `POST /llm/vision`, `POST /llm/look` | Token + identity; look also path ACL |
| Transcribe | `POST /whisper/asr` | Token + identity |
| Speak | `GET /tts/v1/voices`, `POST /tts/v1/audio/speech` | Token + identity |
| Web research | `GET /web/health`, `POST /web/research` | Token + identity |
| Sanitize text | `GET /sanitize/health`, `POST /sanitize` | Token + identity |
| Similar by path or id | `POST /search/by-entities` | Token + identity + path ACL |

Desktop Directory setup currently writes `exclusions.json` in the indexer
config dir, then `POST /ops/indexer-services` `{action: restart}`. Desktop
Connection save writes `ollama_endpoints.json` / `ollama_gpus.json` locally,
then `POST /ops/ollama-gpus` `{restart_indexers: true}`. Local apps should use
the File API instead of those config files:

- directory exclusions: `GET/POST /ops/exclusions` (`restart_indexers` defaults
  true)
- GPU / Ollama roles and remotes: `GET/POST /ops/ollama-endpoints` (optional
  `gpus[]`, `apply_and_restart` defaults true)

`POST /ops/ollama-gpus` only applies the already-saved GPU JSON. Web Console
already uses the `/ops/exclusions` and `/ops/ollama-endpoints` routes.

## Workflows

Timeouts below match Files unless noted. SMART, Ask, rebuild, and indexer
restarts can take tens of seconds to minutes.

### Live status

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/status'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/system/load'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/system/worker-activity'
```

`GET /status` includes index counts, queue depth, `indexing_paused`,
`indexing_yielded`, `indexing_held`, and `failed_queue_unacked` /
`failed_queue_acked` used by the Files header. Most of the payload is cached
for about 10 seconds; the three indexing flags are refreshed on every read.

- `indexing_paused`: the user Pause indexing control
- `indexing_yielded`: a Search/Ask GPU request is holding indexers, or the
  short idle grace after that request is still running
- `indexing_held`: `indexing_paused`, `indexing_yielded`, or an active GPU session
- `gpu_session_active`: a local app currently holds the shared Ollama GPU lease

Status, load, and worker-activity polls do not yield indexing.

### Search

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  --get 'http://localhost/search' \
  --data-urlencode 'q=invoice' \
  --data-urlencode 'mode=both' \
  --data-urlencode 'scope=local' \
  --data-urlencode 'rank=true' \
  --data-urlencode 'limit=20' \
  --data-urlencode 'build_context=false'
```

Query parameters:

- `q` (required)
- `mode`: `filesystem` \| `rag` \| `both` (default `filesystem`)
- `limit`: 1 … 10_000_000 (Files default result cap is 25)
- `rank`: boolean, default true
- `build_context`: boolean, default false (Files builds context on demand)
- `scope`: `local` \| `fleet`

Files search timeouts: 90s for `limit <= 100`, 180s for `limit <= 1000`,
otherwise 900s.

`mode=rag` or `mode=both` uses the GPU to embed the query (and Both may also
run the LLM ranker). Those searches automatically yield indexing: FS / RAG /
vision workers stop claiming new jobs, units stay running, and the Pause
button stays unchanged. Filesystem-only search does not yield. Apps do not
call a separate pause endpoint for this.

Response: `query`, `mode`, `results[]` (`id`, `path`, `host_path`, `filename`,
scores, snippet, …), `selected_paths`, optional `context`.

Python:

```python
hits = api(
    "GET",
    "/search",
    query={
        "q": "invoice",
        "mode": "both",
        "scope": "local",
        "rank": "true",
        "limit": 20,
        "build_context": "false",
    },
    timeout=90,
)
for row in hits.get("results") or []:
    print(row.get("id"), row.get("path"))
```

### Ask

Non-streaming:

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"What invoices mention Acme?","mode":"both","limit":12,"scope":"local"}' \
  'http://localhost/ask'
```

Streaming (Files Ask UI): `POST /ask/stream` with the same JSON body. Response
is NDJSON (`application/x-ndjson`): progress events, then a final result
event. Use a long timeout (Files uses 600s).

Ask always yields indexing for the duration of the request, then keeps a
3-second grace so a follow-up Ask does not immediately contend with a newly
claimed indexer job. In-flight indexer GPU work is not cancelled; File API
waits up to 8 seconds for those jobs to finish before starting the interactive
call. If File API dies mid-Ask, the crash-safe lease expires in about 20
seconds and indexers resume.

Useful body fields: `question`, `mode` (default `both`), `limit` (1–40,
default 12), `reuse_paths`, `reuse_context`, `history` (`[{role, content}]`),
`search_again`, `assistant_name`, `scope`.

Files Ask uses `/ask`. Chat, the Web Console Chat view, and other apps that
want conversation state use `/chat/*`. Those routes keep history and reused
sources on File API, so the GTK Chat window does not need to be running.

### Chat

Create a session, prepare, then ask. Chat and the Web Console use the stream:

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"mode":"both","scope":"local"}' \
  'http://localhost/chat/sessions'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"What invoices mention Acme?"}' \
  'http://localhost/chat/sessions/<session-id>/prepare'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"What invoices mention Acme?"}' \
  'http://localhost/chat/sessions/<session-id>/ask/stream'
```

One-shot apps can call `POST /chat/ask` without a session. `POST /chat/search`
is Chat search. `POST /chat/launch` starts or presents `marvinos-chat`.
Request and response bodies, session lifetime, curl, and the desktop `Client`
helpers are in [`file-api-chat.md`](file-api-chat.md).

Remote browsers use the Web Console PAM session and `/api/file-api/chat/...`.

### File detail

```bash
# metadata
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/files/123'

# extracted text
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/files/123/text?max_chars=20000'

# similar visual entities
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/files/123/similar-entities?limit=25'

# open with the desktop handler
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"path":"/home/<user>/Documents/example.pdf"}' \
  'http://localhost/open'
```

`GET /files/{id}/content` returns raw bytes. Prefer the header token. Query
token `marvinos_token` is allowed on `GET /files/{id}/content`,
`GET /files/{id}/text`, and `GET /files/by-path`.

`GET /files/by-path?path=` returns the enriched index record for that path.
Pass `include_deleted=true` to include a record that was removed from the
active index, and `include_text=true` to include extracted text
(`max_chars` defaults to 20000).

`GET /files/{id}/similar-entities` also accepts `kind=person|object`.
`POST /search/by-entities` is the same lookup with JSON
`{file_id|path, kind, limit}`.

Admin reprocess of one path:

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"path":"/home/<user>/Documents/example.pdf"}' \
  'http://localhost/ops/reprocess'
```

Other `POST /ops/reprocess` modes: `leak_cleanup`, `fact_card_refresh`,
`vision_refresh` (optional `path`). `prompt_name` requeues files whose stored
prompt version is stale. Files detail uses `{path}` only.

### Pause / resume indexing

Pause sets `indexing_paused` and stops the FS, RAG, and vision indexer units.
Resume clears the flag and starts them again. The queue can still fill while
paused. Files polls `GET /status` for `indexing_paused`.

Interactive yield is separate from this control. GPU Search and Ask set
`indexing_yielded` without stopping units and without changing
`indexing_paused`. Manual Resume does not need to run after Ask; the yield
lease ends on its own. If indexing was already paused by the user, ending a
yield leaves it paused.

A GPU session lease is also separate from Pause indexing. Chat sends that
acquire when it hears the wake keyword and continues the spoken turn while
File API grants the lease. The shared routes are `GET /gpu/session` and
`POST /gpu/session`. See [`file-api-capability.md`](file-api-capability.md).

```bash
# pause
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"paused":true}' \
  'http://localhost/ops/indexing'

# resume
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"paused":false}' \
  'http://localhost/ops/indexing'
```

Python:

```python
print(api("POST", "/ops/indexing", body={"paused": True}, timeout=200))
print(api("POST", "/ops/indexing", body={"paused": False}, timeout=200))
```

Response includes `status`, `indexing_paused`, `action`, and per-unit states.

`POST /ops/indexer-services` accepts `action`: `status` \| `start` \| `stop` \|
`restart`, and `unpause` (default true). Files uses restart after GPU apply
and directory-setup save.

### Failed queue

```bash
# active failures; counts.active / counts.acked are full-universe totals
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/failed-queue?limit=2000'

# acknowledged view
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/failed-queue?limit=2000&only_acked=true'
```

Query: `limit` (1–10000, default 500), `include_acked`, `only_acked`.

Each item has `source` (`job` \| `file_processing` \| `file_rag`), `job_id`,
`file_id`, `path`, `error`, `acknowledged`.

Retry selected items or everything:

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"all":false,"items":[{"source":"job","job_id":42,"path":"/home/<user>/a.txt"}]}' \
  'http://localhost/ops/failed-queue/reprocess'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"all":true,"items":[]}' \
  'http://localhost/ops/failed-queue/reprocess'
```

Acknowledge (hide from the active list; does not delete the failure):

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"all":true,"items":[]}' \
  'http://localhost/ops/failed-queue/acknowledge'
```

Ack-all writes a watermark so counts stay correct even when the list is
larger than one page. Restore with `POST /ops/failed-queue/unacknowledge`
using the same `{all, items}` body. Reprocess clears acks for matched items.

### Filesystem health and `/home` RAG catch-up

`GET /ops/fs-health-scan` returns the current or last scan. `POST` starts a
background scan if one is not already running. The scan checks mounted
filesystems of type ext4, btrfs, xfs, f2fs, or bcachefs, then walks `/home`
for indexable files that are missing from RAG or previously failed and were
ignored. Those files are requeued even after the normal failure limit.

Response fields: `status` (`idle` \| `running` \| `done`), `phase`,
`progress`, `summary`, `output`, `filesystems[]`, and `catchup`. The last
finished report is also stored at
`/var/lib/marvinos/indexer/fs-health-scan.json`.

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -X POST 'http://localhost/ops/fs-health-scan'
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/fs-health-scan'
```

On first indexer start, MarvinOS also scans `/home` once so newly planted
help files enter RAG. Later boots rely on inotify. The marker is
`/var/lib/marvinos/home-initial-scan.done`.

### Local btrfs snapshots

`GET /ops/snapshots` returns capability, schedule, space, generations, and
the current create/restore operation. `POST /ops/snapshots` starts a
generation: `/boot` and ESP archives, partition table, boot sectors, EFI boot
variables, disk identity, and a LUKS header backup, then read-only snapshots of
`@` and `@home`. Restore verifies checksums, takes a safety snapshot, and returns
`reboot_required`. Non-btrfs roots report `capability.supported = false`.

Live-media rescue does not use File API. Run `sudo marvinos-snapshot-rescue`
from the ISO (or another rescue environment). It discovers the installed LUKS
or btrfs disk, prompts for the passphrase on the live desktop when a graphical
session is available, lists `@marvinos-snapshots/<id>/`, and restores the chosen
generation onto the installed `@`, `@home`, `/boot`, and ESP. The passphrase is
sent to `cryptsetup` exactly as typed, without a trailing newline.
`--list --json`, `--restore ID --yes`, and `--device` are available
for automation. Rescue never writes the live `/boot`.

### Drive health

Disks that expose no SMART data (typical USB flash sticks) are omitted.
USB enclosures that answer SMART still appear.

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/system/drive-health?refresh=true'
```

Use a timeout of at least 60s. Files header polling omits `refresh` and may
receive a cache of up to 90 seconds; the Drive health dialog uses `refresh=1`.
Response: `generated_at`, `smartctl`, `worst_assessment`
(`passed` \| `warning` \| `unavailable` \| `failing`), `drives[]`. If no
SMART-capable disk is found, `worst_assessment` is `unavailable` and `drives`
is empty.

Each drive includes `name`, `path`, `model`, `serial`, `assessment`,
`problems[]`. A silenceable problem has `severity: warning`, `silenceable:
true`, `problem_id`, and `count`. ATA attribute ids look like `attr:199`.

Silence one warning at the current counter (it re-arms if the count rises):

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"serial":"S123","name":"sda","model":"ST4000","problem_id":"attr:199","count":12}' \
  'http://localhost/system/drive-health/silence'
```

Unmute with the same identity fields and `"unmute": true`. Silence every
current silenceable warning:

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -X POST 'http://localhost/system/drive-health/silence-all'
```

Only non-critical warning counters can be silenced. Failing assessments stay
visible. A runtime-bad-block count is a warning while SMART still passes, so
it can be cleared until that counter rises.

### Ops insights

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/system/ops-insights'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/system/ops-log-health'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/system/logs?name=vision_indexer&lines=300'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -X POST 'http://localhost/system/ops-log-health/clear'
```

Ops insights is the Files dialog snapshot: queues, GPUs, Ollama endpoints,
bottlenecks. Log `name` is the service log stem (`indexer`, `rag_indexer`,
`vision_indexer`, …). Clear acknowledges current WARNING/ERROR tails so only
newer lines re-arm the button.

### Rebuild, duplicates, directory setup

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"mode":"both"}' \
  'http://localhost/ops/rebuild'
```

`mode`: `fsi` \| `rag` \| `both` (API default `fsi` if omitted). Files always
sends an explicit mode.

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/duplicates?limit=100'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/exclusions'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"paths":["/home/<user>/Archive"],"restart_indexers":true}' \
  'http://localhost/ops/exclusions'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/vision-queue-dirs?depth=5&limit=12'
```

`GET /duplicates` `limit` is 1–500. `GET /ops/vision-queue-dirs` clamps
`depth` to 1–12 and `limit` to 1–100 (API default `limit=20`).

### Connection: GPUs, endpoints, peers

```bash
curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/ollama-gpus'

curl -sS --unix-socket "$SOCK" -H "x-marvinos-token: $TOKEN" \
  'http://localhost/ops/ollama-endpoints'
```

`POST /ops/ollama-endpoints` body: `local` `{text,rag,vision}`, `local_name`,
`extras[]`, optional `gpus[]`, `apply_and_restart` (default true). That is the
app-facing save+apply path. `POST /ops/ollama-gpus` `{restart_indexers: true}`
re-applies the GPU JSON already on disk; desktop Connection uses that after
writing the files itself.

`extras[]` items use `url`, optional `name`, and `text` / `rag` / `vision`
booleans. GPU entries need `index` and `uuid` plus role flags.

Peer / fleet (admin):

| Action | Path |
|---|---|
| Status | `GET /ops/peer/status` |
| Use fleet GPU | `POST /ops/peer/link/use` `{target, use_gpu}` |
| Stop using fleet GPU | `POST /ops/peer/unlink` `{target}` |
| Fleet init | `POST /ops/fleet/init` `{name, host, url, port, force}` |
| Fleet invite | `POST /ops/fleet/invite` `{name, host, port, ttl}` |
| Fleet join preview | `POST /ops/fleet/join/preview` `{provider}` |
| Fleet join | `POST /ops/fleet/join` `{provider, code, fingerprint, trust_first_use}` |
| Fleet revoke | `POST /ops/fleet/revoke` `{target}` |
| Fleet sync | `POST /ops/fleet/sync` (empty body) |

`GET /ops/llmworker/deploy.zip` downloads the remote LLMWorker bundle.

Join preview reads the other host’s `/peer/health` and returns `hostname`, `fqdn`, and `cert_sha256`. Join reports thin or thick from this host’s mode and fills a thick host’s own gateway URL automatically.

### Models, vision, and speech

Local apps call File API for the token engine and for Whisper/TTS. Do not open
Ollama, `:9000`, or `:8000` from the app. Request and response bodies, curl,
and the desktop `Client` helpers are in
[`file-api-capability.md`](file-api-capability.md).

Remote browsers use the Web Console PAM session and `/api/file-api/llm/...`,
`/api/file-api/whisper/...`, `/api/file-api/tts/...`, `/api/file-api/web/...`,
`/api/file-api/sanitize/...`, and `/api/file-api/chat/...`. The Web Console
adds the local token and PAM identity. File API stays on the Unix socket.

`/ask` is still the grounded file-question API. Chat, the Web Console Chat
view, and other apps that want conversation state use `/chat/*`. Those routes
work while the GTK Chat window is closed. `/chat/launch` starts or presents
that window. How to call them: [`file-api-chat.md`](file-api-chat.md).
`/llm/chat` is the shared model API for apps such as Voice Grammar.
`/llm/look` describes one readable indexed file.

## Errors and retries

- Retry `503` only after setup has written the token file.
- `401` means a missing/wrong token, or a required OS identity is missing
  (including root peercred, which File API treats as no user identity).
- `403` on `/ops` or drive health means the OS user is not an authorized admin
  or is not granted the token ACL.
- `403` on file routes means that user cannot read the path.
- `404` on `GET /files/by-path` means that path has no matching index record.- Drive health, Ask, search with ranking, and indexer stop/start need long
  timeouts (60s–900s).
- `GET /status` is cached for about 10 seconds.
- Drive health without `refresh` may be cached for up to 90 seconds.

## Do not

- Use TCP loopback as the app interface
- Call File API as root
- Spoof `X-MarvinOS-Uid` / `X-MarvinOS-User` from a normal local process
- Share `/etc/marvinos/local-api.token` with untrusted apps or other users
- Put the token in query strings except the three media GET paths
- Write indexer config files when an `/ops` route already exists
- Call File API from another machine; this document covers local processes only
- Open Ollama, Whisper, or TTS from an app when a File API capability route exists
- Call `/llm/*`, `/whisper/*`, or `/tts/*` without the local token and desktop identity

## Source files

- File API routes and auth middleware: `services/file_api/main.py`
- Capability routes: `services/file_api/capability_api.py`
- Chat routes: `services/file_api/chat_api.py`
- Chat how-to: `docs/file-api-chat.md`
- Token engine adapter: `services/common/marvinos_common/token_engine.py`
- Capability how-to: `docs/file-api-capability.md`
- File API document list: `docs/file-api.md`
- Token helpers: `services/common/marvinos_common/local_auth.py`
- Admin / path ACL: `services/common/marvinos_common/access.py`
- Socket peercred: `services/common/marvinos_common/peercred.py`
- Files client: `desktop/gnome/files_app.py`, `desktop/gnome/net.py`
