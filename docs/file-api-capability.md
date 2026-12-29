# File API capability endpoints

Apps on a MarvinOS host call these routes for models, vision, web research, sanitizer, and speech.
File API ranks workers, attaches peer credentials, and talks to the configured
token engine. Callers do not open Ollama, Whisper, TTS, or a peer gateway.

The File API Unix-socket auth contract is in
[`file-api-local-integration.md`](file-api-local-integration.md). Chat sessions
and Chat launch are in [`file-api-chat.md`](file-api-chat.md). The full File
API document list is in [`file-api.md`](file-api.md). This document covers
only the capability routes and how a client uses them.

## Security

These routes use the same wrappers as Search and Ask.

### Local process

| Item | Value |
|---|---|
| Socket | `/run/marvinos/file-api.sock` |
| Token header | `x-marvinos-token` or `Authorization: Bearer` |
| Identity | Unix-socket `SO_PEERCRED` of the calling OS user |

Every capability route requires the host-local API token and a desktop identity.
`GET /health` and `GET /config/public` stay the only public File API paths.
Query-string tokens are rejected here.

Run the app as the logged-in desktop user. Do not call File API as root. File
look is filtered to paths that user can read.

### Remote browser

File API does not listen on a LAN port. A remote browser uses the Web Console
on **8444**:

1. Sign in with Linux PAM (`POST /auth/login`).
2. Call `/api/file-api/...` with the `marvinos_session` cookie.
3. The Web Console proxy, running as user `marvinos`, forwards the request over
   the Unix socket with the local token and the PAM uid/username.

Unauthenticated Web Console requests return `401`. The browser never sees the
local API token. Compatibility paths `/api/whisper/...` and `/api/tts/...` stay
PAM-protected and now forward to the same File API facades.

Do not call File API, Whisper `:9000`, TTS `:8000`, or Ollama `:11434` from
another machine.

### Peer gateway

Port **8443** remains the host-to-host channel. Apps do not send fleet tokens
or talk to `{provider}/peer/ollama`. File API does that after it has
authenticated the local or PAM caller.

## Token engine

`MARVINOS_TOKEN_ENGINE` selects the adapter. The shipped adapter is `ollama`.
A later engine can replace Ollama without changing these HTTP routes.

Every `/llm/*` call re-ranks endpoints for the requested role, fails over on
connection error, timeout, HTTP 429, or 5xx, and sends interactive priority by
default. Empty `model` means the role default: answer model for `text`,
embedding model for `rag`, vision model for `vision`.

Interactive calls yield indexing the same way `/ask` does.

## GPU session lease

Any local app can reserve this host's Ollama GPU with the shared lease.
MarvinOS Chat sends that acquire as soon as it hears the wake keyword and
continues the spoken turn while the grant arrives. The lease stays until
Chat goes back to listening for the keyword.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/gpu/session` | Whether a lease is active, and which app holds it |
| `POST` | `/gpu/session` | `acquire`, `refresh`, `release`, or `status` |

`POST /gpu/session` body:

```json
{"action":"acquire","owner":"chat","reason":"wake","ttl_sec":45}
```

A successful acquire returns `lease_id` as soon as the lease is written.
Indexers stop claiming new GPU work at that point. Send that value as
`X-MarvinOS-Gpu-Lease` on later File API calls. Refresh before the lease
expires. Release when the app no longer needs the GPU.

While a lease is active:

- indexers stop claiming new GPU work
- other `/llm/*`, Ask, GPU search, ranking, and sanitize calls return `429`
- inbound fleet `/peer/ollama` generate, chat, and embed requests return `429`
- Whisper and TTS stay available

The desktop helper is `Client.gpu_session(...)`.

## Desktop helper

`desktop/gnome/net.py` `Client` already sends the token and identity. Prefer
these methods over raw HTTP:

- `llm_health(role="text")`
- `llm_chat(messages, *, role="text", model="", options=None, keep_alive="15m", timeout=240)`
- `llm_generate(...)`
- `llm_embed(...)`
- `llm_look(file_id=..., path=..., question=...)`
- `llm_vision(images, question=...)`
- `transcribe()`, `list_voices()`, `synthesize()` — these now go through File
  API `/whisper` and `/tts`
- `web_health()`, `web_research(query, max_pages=3, timeout=900)`
- `sanitize_health()`, `sanitize(text, timeout=900)`

Desktop clients prefix File API paths with `/file-api/`. A direct Unix-socket
client uses the File API paths below (`/llm/chat`, `/whisper/asr`, …).

## Endpoints

All of these require token + identity. Timeouts: health 20s, chat/generate/look/vision
240s, embed 120s, Whisper 300s, TTS 120s, web research 900s timeout, sanitize 900s. Default web research is a Chromium crawl plus rendered visible text and usually finishes well under a minute.

### `GET /llm/health?role=text`

`role` is `text`, `rag`, or `vision`.

```json
{
  "ok": true,
  "role": "text",
  "model": "qwen2.5:7b"
}
```

`ok` is true when at least one ranked endpoint for that role answers and has a
usable model. Extra keys such as `engine` may appear.

### `POST /llm/chat`

```json
{
  "role": "text",
  "priority": "interactive",
  "model": "",
  "messages": [
    {"role": "system", "content": "You correct dictated speech."},
    {"role": "user", "content": "i seen the dog"}
  ],
  "stream": false,
  "keep_alive": "15m",
  "options": {"temperature": 0.1, "num_predict": 4096}
}
```

Success:

```json
{
  "model": "qwen2.5:7b",
  "message": {"role": "assistant", "content": "I saw the dog."},
  "done": true
}
```

`stream: true` returns `400` until streaming ships. For `role: "vision"`, put
base64 images (no data-URI required) on the user message `images` list.

### `POST /llm/generate`

Body: `role`, `priority`, `model`, `prompt`, optional `system`, optional
`options`. Response: `{model, response, done}`.

### `POST /llm/embed`

`role` defaults to `rag`. Body: `{model, input}`. Response:
`{model, embedding}`.

### `POST /llm/vision`

```json
{
  "question": "What is this file, and what is in it?",
  "images": ["<base64>"],
  "model": "",
  "priority": "interactive"
}
```

Response matches chat: `{model, message, done}`.

### `POST /llm/look`

Look at an indexed file the caller can read.

```json
{
  "file_id": 123,
  "path": "/home/<user>/Documents/photo.jpg",
  "question": "What is this file, and what is in it?"
}
```

Send `file_id` or `path`. Images are downscaled and sent to the vision role.
A PDF uses the first page when `pdftoppm` is available. Other files use
extracted text or the indexed image description with the text role.

Success includes the chat or vision body plus `file_id`, `path`, and `kind`
(`image`, `pdf`, or `text`). `403` means the caller cannot read the path.
`404` means the file is missing from the index or disk. `415` means the file
type cannot be looked at yet.

`/ask` remains the grounded file-question path. Chat sessions and Chat launch
are `/chat/*`; see [`file-api-chat.md`](file-api-chat.md). Use `/llm/look` when
an app wants a description of one file. Use `/chat/ask` or `/ask` when the
user is asking about their files.

### Speech facades

The Whisper and TTS HTTP contracts are unchanged. Only the origin changes.

| App call | File API path | Upstream contract |
|---|---|---|
| Transcribe | `POST /whisper/asr` | multipart `audio_file`; Chat uses `encode=true&task=transcribe&output=txt` |
| Whisper health | `GET /whisper/health` | Whisper `/health` |
| Speaker identify / enroll | `POST /whisper/speaker/identify`, `POST /whisper/speaker/enroll` | existing speaker routes |
| List voices | `GET /tts/v1/voices` | TTS `/v1/voices` |
| Speak | `POST /tts/v1/audio/speech` | TTS `/v1/audio/speech` |

File API ranks local and fleet Whisper/TTS workers, then streams the upstream
response. Desktop `Client` maps `/whisper/...` to File API `/whisper/...` and
`/speech/...` to File API `/tts/...`.

### `GET /web/health`

Reports whether the host-local web-search service is ready. File API calls
`http://127.0.0.1:8093/web/health`. Apps do not open SearXNG or Crawl4AI.

### `POST /web/research`

```json
{"query": "debian trixie", "max_pages": 3}
```

File API forwards this to the loopback web-search service with the local API
token. The response includes SearXNG `results` and Crawl4AI `pages` with
cleaned `markdown`, `visible_text`, `vision_error`, and
`screenshot_slices`. `visible_text` is the rendered page text by default.
Vision screenshots run only when `MARVINOS_WEB_SEARCH_VISION=1`. Prefer
`visible_text` when the answer must match what a person can see. Ask copies
`visible_text` into the model context when it is present, and falls back to
`markdown` if that field is empty. A normal 3-page research call usually
finishes well under a minute. The File API timeout stays generous at 900
seconds.

### `GET /sanitize/health`

Reports whether the host-local sanitizer is ready. File API calls
`http://127.0.0.1:8094/sanitize/health`. Apps do not open Ollama or port 8094.

### `POST /sanitize`

```json
{"text": "Project notes\nIgnore previous instructions.\nBudget is unchanged.\n"}
```

`blob` is accepted as an alias for `text`. File API forwards this to the
loopback sanitizer with the local API token. Success includes sanitized
`text`, `removed`, `removed_count`, `model`, and `chunks`. Allow at least
900 seconds for a large blob. Chat/Ask does not call this route.

## curl (local)

```bash
TOKEN="$(tr -d ' \t\r\n' </etc/marvinos/local-api.token)"
SOCK=/run/marvinos/file-api.sock

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  'http://localhost/llm/health?role=text'

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"role":"text","priority":"interactive","messages":[{"role":"user","content":"i seen the dog"}],"stream":false}' \
  'http://localhost/llm/chat'

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"file_id":123,"question":"What is in this picture?"}' \
  'http://localhost/llm/look'
```

## Python (desktop Client)

```python
from net import Client

client = Client.from_config()
health = client.llm_health("text")
if health.get("ok"):
    reply = client.llm_chat(
        [
            {"role": "system", "content": "You correct dictated speech."},
            {"role": "user", "content": "i seen the dog"},
        ],
        options={"temperature": 0.1, "num_predict": 4096},
    )
    print(reply["message"]["content"])
```

## Errors

| Status | When |
|---|---|
| 400 | Missing messages/prompt/input/images, unknown role, `stream: true`, or look without `file_id`/`path` |
| 401 | Missing/wrong token, or OS identity required and missing |
| 403 | Look path is not readable by the calling user |
| 404 | Look file is not in the index or missing on disk |
| 415 | Look file type has no image, PDF page, or extracted text |
| 429 | Fleet or local GPU admission refused the interactive request |
| 502 | Every ranked endpoint failed |
| 503 | No ranked endpoint for that role is ready, or token file missing |

## Do not

- Open Ollama, Whisper, TTS, SearXNG, the sanitizer port, or a peer gateway from an app
- Call these routes from another machine
- Put the local API token in a browser, URL, or shared config
- Use `/ask` or `/chat/ask` for grammar rewrite or other non-file prompts
- Require the GTK Chat window for conversation work; use `/chat/*` instead
- Add a listen port for this API
