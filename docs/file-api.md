# File API documentation

Apps on a MarvinOS host talk to File API on the Unix socket
`unix:///run/marvinos/file-api.sock`. Do not add a listen port. Do not call
File API from another machine. Remote browsers sign in to the Web Console on
**8444** and call `/api/file-api/...`.

Start with the auth contract, then the route family you need.

| Document | What it covers |
|---|---|
| [`file-api-local-integration.md`](file-api-local-integration.md) | Socket, token, identity, search, Ask, files, admin ops, and the Chat route map |
| [`file-api-chat.md`](file-api-chat.md) | Chat sessions, grounded turns, Chat search, and optional Chat launch |
| [`file-api-capability.md`](file-api-capability.md) | Models (`/llm/*`), vision look, web research, sanitizer, Whisper, and TTS |
| [`file-api-vision.md`](file-api-vision.md) | People and object clusters, crops, overlaps, names, photo folders, merges, and group delete |

## Which route family to call

| Need | Use |
|---|---|
| Search files the calling user can read | `GET /search` |
| Grounded file question without Chat conversation state | `POST /ask`, `/ask/prepare`, `/ask/stream` |
| Chat conversation, history, and reused sources, even if the GTK Chat window is closed | `/chat/*` |
| Start or present MarvinOS Chat | `POST /chat/launch` |
| Text, embedding, or vision model without a file-grounded Chat answer | `/llm/chat`, `/llm/generate`, `/llm/embed`, `/llm/vision` |
| Describe one readable indexed file | `POST /llm/look` |
| Transcribe or speak | `/whisper/*`, `/tts/*` |
| Search the web and read the top pages | `GET /web/health`, `POST /web/research` |
| Remove instruction-like lines from a text blob | `GET /sanitize/health`, `POST /sanitize` |
| List and name unknown people or objects from photos | `/vision/clusters`, `/vision/overlaps`, `/vision/crops/{id}`, `/vision/merge`, `/vision/clusters/{id}/split`, `/vision/clusters/{id}/trash` |

MarvinOS Chat and the Web Console Chat view use `/chat/*`. Files Ask still uses
`/ask`. Grammar rewrite and other non-file prompts use `/llm/chat`.

Auth for every non-public File API route is the host-local API token plus the
calling OS user identity. Public paths are only `GET /health` and
`GET /config/public`.
