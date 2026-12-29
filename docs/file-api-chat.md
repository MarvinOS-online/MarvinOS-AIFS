# File API Chat endpoints

Apps on a MarvinOS host can use Chat without the GTK Chat window running.
File API owns the conversation session, grounded Ask, Chat search, and an
optional launch of `marvinos-chat`.

The File API Unix-socket auth contract is in
[`file-api-local-integration.md`](file-api-local-integration.md). Model,
vision, and speech routes stay in [`file-api-capability.md`](file-api-capability.md).
The full File API document list is in [`file-api.md`](file-api.md).
The deep-thinking GPU handoff is described in
[`file-api-chat-deep-thinking.md`](file-api-chat-deep-thinking.md).
Office turns are described in [`file-api-office.md`](file-api-office.md).
Image, music, and code generation turns are described in
[`file-api-generate.md`](file-api-generate.md).
`/ask` remains available for older clients and for Files Ask. MarvinOS Chat
and the Web Console Chat view use `/chat/*`. When the desktop Chat window
hears the wake keyword, it sends the shared GPU session acquire described in
[`file-api-capability.md`](file-api-capability.md) and continues the spoken
turn while that grant arrives.

## Security

These routes use the same wrappers as Search and Ask.

### Local process

| Item | Value |
|---|---|
| Socket | `/run/marvinos/file-api.sock` |
| Token header | `x-marvinos-token` or `Authorization: Bearer` |
| Identity | Unix-socket `SO_PEERCRED` of the calling OS user |

Every `/chat/*` route requires the host-local API token and a desktop identity.
A session belongs to the calling uid. Another user cannot read or continue it.

Run the app as the logged-in desktop user. Do not call File API as root.

### Remote browser

File API does not listen on a LAN port. A remote browser uses the Web Console
on **8444**:

1. Sign in with Linux PAM (`POST /auth/login`).
2. Call `/api/file-api/chat/...` with the `marvinos_session` cookie.
3. The Web Console proxy forwards the request over the Unix socket with the
   local token and the PAM uid/username.

Unauthenticated Web Console requests return `401`. The browser never sees the
local API token.

### Launch

Launching the Chat window is limited to the logged-in graphical user. File API
asks the desktop agent on loopback to start or present `marvinos-chat`. Apps
call `POST /chat/launch`. They do not call the desktop agent themselves.

## Who may call it

Any local app running as the desktop user, with the token. The GTK Chat
program does not need to be open. Use `/chat/launch` only when the caller
wants the Chat window presented.

## Call Chat from another application

Another application on this host can ask Chat questions and keep a
conversation. It does not need the MarvinOS Chat window, and it does not
open Ollama.

1. Run as the logged-in desktop user. Read `/etc/marvinos/local-api.token`.
2. Call `unix:///run/marvinos/file-api.sock`. Send `x-marvinos-token`.
3. `GET /chat/health` to confirm the Chat routes are up.
4. For one question with no saved conversation, `POST /chat/ask`.
5. For a conversation, `POST /chat/sessions`, then
   `POST /chat/sessions/{id}/prepare` and
   `POST /chat/sessions/{id}/ask` or `/ask/stream`.
6. Read `answer` from the result. `sources` lists the files and websites
   used for that answer. A session turn also returns `session_id` and the
   updated `session`. Continue later turns on that `session_id`.

A remote browser uses the Web Console on 8444 and `/api/file-api/chat/...`.
It does not call the Unix socket.

While another app holds the GPU session, a Chat turn that needs the local
text model returns 429. Retry after the lease ends.

## Sessions

`POST /chat/sessions`

```json
{
  "restrict_path": null,
  "assistant_name": "Marvin",
  "mode": "auto",
  "scope": "local"
}
```

An empty body is accepted. Defaults are `mode: "auto"` and `scope: "local"`.
Optional `chat_model` chooses the Ollama model that answers this conversation.

Session response:

```json
{
  "id": "<session id>",
  "title": "New conversation",
  "history": [],
  "reuse_paths": [],
  "reuse_context": "",
  "restrict_path": null,
  "assistant_name": "Marvin",
  "mode": "auto",
  "scope": "local",
  "diagnose_unit": null,
  "last_search": null,
  "chat_model": "",
  "deep_thinking": false,
  "deep_thinking_model": "",
  "created_at": 0,
  "updated_at": 0
}
```

### Chat model

`GET /chat/tools` lists the models a conversation can use in `chat_models`.
That list holds installed Ollama chat models. Embedding, reranking, and vision
models are left out, along with the models assigned to RAG, ranking, indexing
summary, and vision. `default_chat_model` is the Chat model from Settings.

`POST /chat/sessions/{id}/model`

```json
{"model": "llama3.1:8b"}
```

Response:

```json
{"session_id": "<session id>", "chat_model": "llama3.1:8b"}
```

An empty `model` returns to the default. A model outside `chat_models` returns
400. Desktop clients use `Client.chat_set_model(session_id, model)`. While deep
thinking is on, the picker lists only the Magnitude models from `models`.

`GET /chat/sessions`

```json
{
  "sessions": [
    {
      "id": "<session id>",
      "title": "Where are the Acme invoices?",
      "updated_at": 0,
      "created_at": 0
    }
  ]
}
```

The list is newest first. After each turn, File API names the conversation
from the whole discussion so the title stays recognizable later. If that
naming step cannot run, the title falls back to the first user question,
trimmed. An empty session is titled `New conversation`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/chat/health` | Chat routes are available |
| `POST` | `/chat/sessions` | Create a conversation |
| `GET` | `/chat/sessions` | List this user’s conversations |
| `GET` | `/chat/sessions/{id}` | Read session state and the full transcript |
| `POST` | `/chat/sessions/{id}/utterance` | Append a user line without generating an answer |
| `POST` | `/chat/sessions/{id}/clear` | Clear history and reused sources |
| `DELETE` | `/chat/sessions/{id}` | Drop the session |
| `POST` | `/chat/sessions/{id}/prepare` | Acknowledge or ask a clarifying question |
| `POST` | `/chat/sessions/{id}/ask` | Answer and update the session |
| `POST` | `/chat/sessions/{id}/ask/stream` | Same turn as NDJSON progress events |
| `POST` | `/chat/sessions/{id}/model` | Choose the Chat model for this conversation |
| `GET` | `/chat/tools` | List Chat models and deep-thinking tools |
| `POST` | `/chat/sessions/{id}/tools` | Turn deep thinking on or off |
| `POST` | `/chat/prepare`, `/chat/ask`, `/chat/ask/stream` | One-shot turn, or continue `session_id` |
| `POST` | `/chat/search` | Search without writing an answer |
| `POST` | `/chat/launch` | Start or present the Chat window |

The server fills `history`, `reuse_paths`, and `reuse_context` from prior
turns. The stored transcript is the full conversation. Ask still sends only
the last 16 messages to the model. Callers send the new question, not the
whole conversation, unless they use one-shot `/chat/ask` without a session.

Sessions persist under `/var/lib/marvinos/chat-sessions/<uid>/` until the
user deletes them. Restarting File API or Chat keeps those conversations.
A session belongs to the calling uid. Another user cannot list, read, or
continue it.

`mode` may be `auto`, `filesystem`, `rag`, `both`, `web`, `rag-web`, or `host-diagnosis`.
`auto` lets the first Chat model choose a RAG search, a web search, or both.
Clear public questions, such as the history or adoption of Linux, go to the web.
A short factual question is searched. It is not treated as casual chat.
Casual conversation is allowed. A reaction or opinion such as “that sounds cold to me, does it sound cold to you?” is answered as chat, using the conversation so far, without starting a new search.
If the source is still unclear, Chat asks: `Do you wish me to search local files, the internet, or both?`
`web` searches the web only. `rag-web` searches files and the web together.
A web turn searches with the asked question, so an adoption question stays an adoption search.
Web pages contribute `visible_text` to the model context when it is present,
and `markdown` only if `visible_text` is empty. Default web search is a
rendered crawl, not a vision job, and a normal research call usually finishes
well under a minute. The File API still allows 900 seconds.
`scope` may be `local` or `fleet`.

## Turns

`POST /chat/sessions/{id}/prepare` acknowledges or asks a clarifying question
before retrieval.

`POST /chat/sessions/{id}/ask` runs the grounded Chat answer and updates the
session.

`POST /chat/sessions/{id}/ask/stream` is the same turn as NDJSON progress
events, then a result event. Chat and the Web Console use this stream.

`POST /chat/sessions/{id}/utterance` stores a user line and returns the
session. Chat uses this when the spoken conversation ends, so the last
thing the person said stays in the transcript without starting another answer.
A spoken reply to a clarifying question is checked the same way. A wrap-up
such as “No, that's all for now” ends the conversation and Chat goes back
to listening for the wake word.

```json
{"content": "That's all, thanks."}
```

Turn body:

```json
{
  "question": "Where are the Acme invoices?",
  "mode": "auto",
  "scope": "local",
  "limit": 12,
  "search_again": false,
  "assistant_name": "Marvin",
  "speaker_name": null,
  "restrict_path": null,
  "diagnose_unit": null,
  "retrieval_plan": null,
  "resume_prior": true,
  "deep_thinking": null
}
```

`question` is required. Other fields are optional. A missing `mode` or
`scope` keeps the session value. `limit` is 1–40 and defaults to 12.
`search_again: true` drops reused sources for that turn. `diagnose_unit`
switches the turn to `host-diagnosis`. `retrieval_plan` is the object
returned by prepare. `resume_prior` defaults to `true`. `deep_thinking`
left unset follows the conversation switch. `false` keeps that turn on the
resident Chat model. When the current session is still empty, File API compares the
new question with earlier conversations. If one is clearly the same topic,
the turn continues that earlier session and the unused empty session is
dropped. Say to start fresh, or send `resume_prior: false`, to stay in the
new conversation. If the model is unavailable, File API keeps the new
session.

Prepare response:

```json
{
  "action": "search",
  "question": "Where are the Acme invoices?",
  "acknowledgment": "I'll look through your files.",
  "clarify_question": "",
  "retrieval_plan": {"query": "Acme invoices"},
  "session_id": "<session id>",
  "session": {}
}
```

`action` is `search`, `clarify`, or `local`. Prepare always returns `session`
and `session_id`. That id can differ from the session the client opened when
the turn resumed an earlier conversation. Continue the following ask or
stream on the returned `session_id`. A `clarify` prepare also updates
session history.

If Ask, RAG, or file search finds an enormous pile of hits, File API does
not prune that pile down and answer from a leftover handful. The turn comes
back as `local_intent: "clarify"` with a friendly follow-up that says the
search returned too much and asks how to narrow it.

A successful ask result includes the Ask fields (`answer`, `results`,
`selected_paths`, `assembled_context`, …) plus:

- `sources`: citation rows chosen for that answer. A local file uses its host
  path. A website uses the page URL in `path` and `host_path`, and the page
  title in `filename`. Chat and the Web Console open a listed source as that
  file or website. If the answer names a source and says it has no relevant
  information, that source is left out of `sources`, `selected_paths`, and
  the stored conversation turn. Websites used for the answer stay listed even
  when the reply paraphrases the page title. A closing sentence that talks
  about the sources together does not drop the last listed source.
- `session`: updated session state
- `session_id`

Assistant turns in `session.history` keep the same `sources` list so a
reloaded conversation can still open those files and websites.

Chat turns yield indexing the same way `/ask` does.

One-shot apps that do not keep a session:

- `POST /chat/prepare`
- `POST /chat/ask`
- `POST /chat/ask/stream`

If the body includes `session_id`, those routes continue that session. If
`session_id` is omitted, the one-shot ask does not create a session.

Stream response type is `application/x-ndjson`. Each line is a JSON event.
Progress events have `type` such as `status`. The last event is
`{"type":"result","data":{...}}`.

Requests to create or edit a document, spreadsheet, or slide deck run as office
turns when MarvinOS Office is installed. See [`file-api-office.md`](file-api-office.md).

## Search

`POST /chat/search`

```json
{
  "query": "Acme invoices",
  "mode": "both",
  "scope": "local",
  "limit": 25,
  "rank": true,
  "build_context": true,
  "restrict_path": null,
  "session_id": "<optional>"
}
```

`mode` for search is `filesystem`, `rag`, or `both`. `limit` is 1–10,000,000,
the same ceiling Files uses when the result cap is off. `rank` defaults to
true. `show_all: true` skips the ranker and returns every matching hit.
`narrow` defaults to true: if the match count is enormous, Chat search
returns `needs_narrowing: true`, a `narrow_question`, and an empty result
list instead of a pruned page of hits. Set `narrow` to false, or
`show_all` to true, to return the hits the way Files Search does.
When `session_id` is set and `restrict_path` is omitted, search uses the
session `restrict_path`. The response is the same search payload as
`GET /search`, plus `match_count`.

Asking to see all the files from the last search, or to open the results,
is a Chat turn with `local_intent` `show_all` or `show_results`. That turn
re-runs the last search, skips ranking when the person asked for every
file, and returns the full `results` list. Desktop Chat then opens the
same symlink results folder Files creates.

A first request such as “open a folder that has all the pictures of trees”
is the same kind of turn. Chat searches that subject, returns every hit,
and opens the results folder. “Show me pictures of trees” and “all the
files that contain pictures of trees” use that same local results path.

If the person mentions files, pictures, photos, or the local file system
and does not ask for the web, Chat searches this computer. After Chat asks
to narrow a search, the next answer is combined with the original question
and searched again.

## Launch

`POST /chat/launch`

```json
{
  "ask_path": "/home/<user>/Documents",
  "diagnose_unit": "marvinos-web.service",
  "train_voice": false,
  "question": "What failed with marvinos-web.service?"
}
```

All fields are optional. Success:

```json
{
  "status": "launched",
  "command": "marvinos-chat"
}
```

File API asks the desktop agent to start or present `marvinos-chat`, optionally
with `--ask-path`, `--diagnose`, `--train-voice`, and `--ask`. The Chat
window is optional. Ask, search, and session routes work while Chat is closed.

`GET /chat/health` returns `{"ok": true, "ask": true, "launch": true}`.

## Timeouts

| Call | Suggested timeout |
|---|---|
| Health, session list/create/read/utterance/clear/delete, model, tools | 15s |
| Launch | 15s |
| Prepare | 120s |
| Search | 90s |
| Ask or ask/stream | 600s |
| Image, music, or code generation | 600s |

## Desktop helper

`desktop/gnome/net.py` `Client` already sends the token and identity. Prefer
these methods over raw HTTP:

- `chat_health()`
- `chat_session_create(...)`
- `chat_session_list()`
- `chat_session_get(session_id)`
- `chat_session_utterance(session_id, content)`
- `chat_session_clear(session_id)`
- `chat_session_delete(session_id)`
- `chat_tools(session_id="")`
- `chat_set_model(session_id, model)`
- `chat_set_deep_thinking(session_id, enabled, model=None)`
- `chat_search(...)`
- `chat_launch(...)`

Desktop clients prefix File API paths with `/file-api/`. A direct Unix-socket
client uses the File API paths below (`/chat/ask`, `/chat/sessions`, …).

Ask prepare and stream stay on `Client.request` / `Client.iter_lines` against
`/file-api/chat/sessions/{id}/...`.

## curl

```bash
TOKEN="$(tr -d ' \t\r\n' </etc/marvinos/local-api.token)"
SOCK=/run/marvinos/file-api.sock

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{}' \
  'http://localhost/chat/sessions'

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"What invoices mention Acme?"}' \
  'http://localhost/chat/ask'

curl -sS --unix-socket "$SOCK" \
  -H "x-marvinos-token: $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"What failed with the Web Console?"}' \
  'http://localhost/chat/launch'
```

## Python (desktop Client)

```python
import json

from config import load as load_config
from net import Client

client = Client.from_config(load_config())
session = client.chat_session_create(mode="both", scope="local")
prepared = client.request(
    "POST",
    f"/file-api/chat/sessions/{session['id']}/prepare",
    json_body={"question": "Where are the Acme invoices?"},
    timeout=180,
) or {}
session_id = prepared.get("session_id") or session["id"]
for line in client.iter_lines(
    "POST",
    f"/file-api/chat/sessions/{session_id}/ask/stream",
    json_body={
        "question": "Where are the Acme invoices?",
        "retrieval_plan": prepared.get("retrieval_plan"),
    },
    timeout=600,
    accept="application/x-ndjson",
):
    event = json.loads(line)
    if event.get("type") == "result":
        print(event["data"]["answer"])
```

Use `POST /chat/ask` when the caller does not need a session.

## Errors

| Status | When |
|---|---|
| 400 | Missing question, or invalid launch text |
| 401 | Missing local token or desktop identity |
| 403 | Launch requested for a user who is not the graphical desktop user |
| 404 | Unknown session for this user |
| 429 | The GPU session is held by another app, or a deep-thinking turn is already running |
| 502 | Ask failed, or the desktop agent is unreachable |
| 503 | No graphical session is available to launch Chat |

## Do not

- Require the GTK Chat window to be open for Ask, search, or session work
- Call the desktop agent `/launch-chat` from an app; use `/chat/launch`
- Call these routes from another machine
- Put the local API token in a browser, URL, or shared config
- Use `/llm/chat` when the user is asking about their files
- Add a listen port for this API
