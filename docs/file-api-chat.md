# File API Chat endpoints

Apps on a MarvinOS host can use Chat without the GTK Chat window running.
File API owns the conversation session, grounded Ask, Chat search, and an
optional launch of `marvinos-chat`.

The File API Unix-socket auth contract is in
[`file-api-local-integration.md`](file-api-local-integration.md). Model,
vision, and speech routes stay in [`file-api-capability.md`](file-api-capability.md).
The full File API document list is in [`file-api.md`](file-api.md).
`/ask` remains available for older clients and for Files Ask. MarvinOS Chat
and the Web Console Chat view use `/chat/*`.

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
  "created_at": 0,
  "updated_at": 0
}
```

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
| `GET` | `/chat/sessions` | List this user’s conversations |
| `GET` | `/chat/sessions/{id}` | Read session state and the full transcript |
| `POST` | `/chat/sessions/{id}/utterance` | Append a user line without generating an answer |
| `POST` | `/chat/sessions/{id}/clear` | Clear history and reused sources |
| `DELETE` | `/chat/sessions/{id}` | Drop the session |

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
  "search_again": false,
  "assistant_name": "Marvin",
  "speaker_name": null,
  "restrict_path": null,
  "diagnose_unit": null,
  "retrieval_plan": null,
  "resume_prior": true
}
```

`question` is required. Other fields are optional. A missing `mode` or
`scope` keeps the session value. `search_again: true` drops reused sources
for that turn. `diagnose_unit` switches the turn to `host-diagnosis`.
`retrieval_plan` is the object returned by prepare. `resume_prior` defaults
to `true`. When the current session is still empty, File API compares the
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

`mode` for search is `filesystem`, `rag`, or `both`. `limit` is 1–200.
When `session_id` is set and `restrict_path` is omitted, search uses the
session `restrict_path`. The response is the same search payload as
`GET /search`, plus `match_count`. If that count is enormous, Chat search
returns `needs_narrowing: true`, a `narrow_question`, and an empty result
list instead of a pruned page of hits.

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
| Health, session list/create/read/utterance/clear/delete | 15s |
| Launch | 15s |
| Prepare | 120s |
| Search | 90s |
| Ask or ask/stream | 600s |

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
| 502 | Ask failed, or the desktop agent is unreachable |
| 503 | No graphical session is available to launch Chat |

## Do not

- Require the GTK Chat window to be open for Ask, search, or session work
- Call the desktop agent `/launch-chat` from an app; use `/chat/launch`
- Call these routes from another machine
- Put the local API token in a browser, URL, or shared config
- Use `/llm/chat` when the user is asking about their files
- Add a listen port for this API
