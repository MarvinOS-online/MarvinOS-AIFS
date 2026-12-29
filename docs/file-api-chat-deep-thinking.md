# Chat deep-thinking MCP hook

Turn on **Deep thinking** above a conversation in MarvinOS Chat or the Web
Console Chat view. The switch belongs to that conversation.

## Choosing DeepThink models

A DeepThink model is a Magnitude model that is too large to sit whole on
this computer's GPU. Magnitude's own assessment decides this: a model it
streams from system memory qualifies, and a model it holds whole on the GPU
does not. Models that fit on the GPU belong to Ollama and are not offered for
deep thinking.

The first time someone turns on **Deep thinking**, Chat lists the DeepThink
models Magnitude recommends for this computer, with each one's size and
estimated speed. Check the ones to keep on the DeepThink list and choose
**Download and install**. **Edit list** beside the DeepThink model picker
reopens that list later. If Magnitude is missing, the chooser offers
**Install Magnitude** first. The models MarvinOS ships with stay as they are.

- `GET /chat/deep-thinking/catalog` returns `models` with `name` (the
  Magnitude model ID), `label`, `size`, `size_label`, `description`,
  `context`, `tokens_per_second`, `intelligence`, `installed`, and
  `selected`, plus `engine_installed`, `vram_bytes`, and `disk_free_bytes`.
- `POST /ops/deep-thinking/engine` installs the Magnitude CLI under
  `/var/lib/marvinos/magnitude` for the `marvinos` account.
- `POST /ops/deep-thinking/models` with `{"models": ["hf:..."]}` sets the
  list and downloads missing models in the background.
- `GET /chat/deep-thinking/install` reports `state` (`idle`, `running`,
  `done`, or `failed`) and per-model `items` with `progress`.
- `GET /chat/tools` includes `deep_setup` with `supported`, `needed`, and
  `installing`.
- `GET /ops/models` includes `deepthink` with `supported`,
  `engine_installed`, `configured`, `installing`, `models`, and `default`.
  Its `models` list holds the standard Ollama models; one too large for the
  GPU is marked `too_large`.
- `POST /ops/models/deepthink-default` with `{"model": "hf:..."}` sets the
  DeepThink model new conversations use.

The Models page in MarvinOS Settings shows standard models and DeepThink
models in separate sections. **Choose DeepThink models** opens the same
chooser, and **Default DeepThink model** sets the default.

The `/ops/` routes need administrator access. The list is stored in
`/var/lib/marvinos/deep-thinking-list.json`.

Chat’s resident answer model is the small Ollama model assigned to Chat,
currently Qwen 2.5 7B. Some questions need a larger local model and a long
think. Those turns can hand the GPU to Magnitude for one call, then give it
back. The handoff is an MCP tool. It is for workloads that are too
complicated for the 7B-class resident models.

Do not add a listen port. Do not stop `ollama.service` or
`marvinos-ollama-gpu@11435.service`. Unload models by name, then reload them.
Callers never open Ollama or Magnitude themselves.

Measured on this host’s RTX 3090, with Magnitude 0.3.55 and Qwen3.5 9B
UD-Q8_K_XL:

| Step | Observed time |
|---|---|
| Unload one resident model (`keep_alive: 0`) | about 14 ms for the HTTP reply |
| Wait until that VRAM is actually free | about 1.3 s, and once about 10 s |
| Magnitude 9B load, first time after download | about 109 s |
| Magnitude 9B load, later load | about 65 s |
| Short Magnitude answer after the model is ready | about 1.2 s, then about 0.1 s on a later short call |
| Stop the Magnitude model | about 1 s |
| Reload Qwen 2.5 7B, Qwen 2.5 1.5B, and Qwen3-VL 4B | about 4 s |
| Resident Chat answer after that restore | about 37 ms |

A full deep-thinking turn is therefore about 70 to 120 seconds before the
large model starts writing, plus the answer itself. Passive VRAM pressure
does not replace the unload. With the three Ollama models still resident,
Magnitude refused the 9B: it needed 12.2 GB of VRAM and 6.5 GB was free.
The Ollama endpoints stayed healthy and kept answering from the resident
models.

## Why a tool, and when the tool is loaded

MCP lets Chat discover a tool, show that it is running, and route a mid-turn
call to it. The resident 7B stays the default for ordinary Chat.

Two loading policies were considered:

| Policy | What happens | Cost |
|---|---|---|
| Always-on | The deep-thinking tool schema is offered on every Chat turn | The schema and its instructions burn context on every turn, including greetings and short file questions |
| Per conversation | The tool is loaded only for a conversation that has asked for deep thinking, or after the person confirms a deep-thinking turn | Ordinary turns keep the small context. The first deep-thinking turn pays discovery and a confirmation |

Use per-conversation loading. Do not put this tool on every turn. Always-on
loading spends context on every request for a tool that most turns should
not call. A conversation that turns deep thinking on keeps the tool for that
session until the person turns it off or the session is cleared.

The 7B may suggest the tool. It must not start the GPU handoff by itself.
Chat shows that deep-thinking mode is starting and waits for the person to
allow it, unless that conversation has already allowed deep thinking.

## MCP server

File API hosts one in-process MCP server for this hook. It speaks MCP
JSON-RPC. It is not a separate daemon and it does not listen on TCP.

| Item | Value |
|---|---|
| Server name | `marvinos-chat-deep-thinking` |
| Protocol | MCP tools, JSON-RPC 2.0 |
| Transport | File API Unix socket `/run/marvinos/file-api.sock` |
| Auth | Same as other Chat routes: local API token plus Unix-socket `SO_PEERCRED` |
| Capability | `tools`, with `listChanged: true` |

Initialize, then discover:

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"marvinos-chat","version":"1"}}}
```

```json
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
```

`tools/list` returns this tool only while the conversation has deep thinking
enabled. Name the conversation with `POST /chat/mcp?session_id=<id>`, or with
`params.session_id` or `params._meta.session_id`. Otherwise the list is empty.
When a conversation turns the tool on or off, the `POST /chat/sessions/{id}/tools`
response carries `notifications/tools/list_changed` in `notifications`.

The `model` enum also lists every other Magnitude model installed on the host.
`MARVINOS_DEEP_THINKING_MODEL` changes the default. Without the 9B, the default
is the 27B, then the largest installed model under 30 GB.

### Tool definition

```json
{
  "name": "deep_thinking",
  "title": "Deep thinking",
  "description": "Hand this host's chat GPU to Magnitude for one hard question, then restore the resident Ollama models. Use only when the question is too complicated for the 7B-class Chat model.",
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "prompt": {
        "type": "string",
        "description": "The hard question, including any facts the large model must use."
      },
      "session_id": {
        "type": "string",
        "description": "Chat session that owns this turn."
      },
      "model": {
        "type": "string",
        "enum": ["qwen3.5-9b", "qwen3.8-27b"],
        "default": "qwen3.5-9b",
        "description": "Magnitude model for this call. Default is the measured 9B."
      },
      "reasoning_effort": {
        "type": "string",
        "enum": ["none", "low", "medium", "high"],
        "default": "high",
        "description": "Magnitude reasoning effort. Deep thinking defaults to high."
      }
    },
    "required": ["prompt", "session_id"]
  },
  "outputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "answer": {"type": "string"},
      "model": {"type": "string"},
      "engine": {"type": "string", "const": "magnitude"},
      "restored": {"type": "boolean"},
      "timings_ms": {
        "type": "object",
        "properties": {
          "unload": {"type": "integer"},
          "vram_free": {"type": "integer"},
          "magnitude_load": {"type": "integer"},
          "magnitude_query": {"type": "integer"},
          "magnitude_stop": {"type": "integer"},
          "reload": {"type": "integer"}
        }
      }
    },
    "required": ["answer", "model", "engine", "restored"]
  },
  "annotations": {
    "readOnlyHint": false,
    "destructiveHint": false,
    "idempotentHint": false,
    "openWorldHint": false
  }
}
```

`tools/call`:

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "tools/call",
  "params": {
    "name": "deep_thinking",
    "arguments": {
      "prompt": "Compare these three contract clauses and say which one controls.",
      "session_id": "<session id>",
      "model": "qwen3.5-9b",
      "reasoning_effort": "high"
    }
  }
}
```

Success returns MCP `content` plus `structuredContent` that matches
`outputSchema`:

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": {
    "content": [
      {"type": "text", "text": "<answer text>"}
    ],
    "structuredContent": {
      "answer": "<answer text>",
      "model": "hf:unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q8_K_XL.gguf",
      "engine": "magnitude",
      "restored": true,
      "timings_ms": {
        "unload": 14,
        "vram_free": 1300,
        "magnitude_load": 65000,
        "magnitude_query": 1200,
        "magnitude_stop": 1000,
        "reload": 4000
      }
    },
    "isError": false
  }
}
```

A failed handoff still restores Ollama when restore is possible. The tool
result then has `isError: true`, and `structuredContent.restored` says
whether the three resident models came back.

Unknown tool or invalid arguments are JSON-RPC errors (`-32602`). A busy
GPU, a refused Magnitude load, or a failed restore is a tool result with
`isError: true`, not a silent fallback to the 7B.

## HTTP routes Chat exposes

Chat and the Web Console do not speak raw MCP to the desktop user. File API
exposes the MCP server and a small Chat HTTP wrapper on the same Unix
socket. Remote browsers use the Web Console on **8444** and
`/api/file-api/chat/...`.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/chat/mcp` | MCP JSON-RPC: `initialize`, `tools/list`, `tools/call` |
| `GET` | `/chat/tools` | Tool discovery for Chat clients. Same list as `tools/list` for this session when `session_id` is given |
| `POST` | `/chat/sessions/{id}/tools` | Turn deep thinking on or off for this conversation |
| `POST` | `/chat/sessions/{id}/deep-thinking` | Invoke the tool for this session and return the Magnitude answer |
| `POST` | `/chat/sessions/{id}/deep-thinking/stream` | Same invoke, as NDJSON progress events |

`GET /chat/tools?session_id=<id>`:

```json
{
  "tools": [],
  "deep_thinking": false
}
```

After the conversation enables the tool, `tools` contains the
`deep_thinking` definition above. The response also has `available`, the
installed `models`, and the selected `model`. It also lists the normal Chat
models in `chat_models`, with `chat_model` and `default_chat_model`. The Chat
model picker shows `chat_models` while deep thinking is off and only `models`
while it is on.

### Fleet peers

Before a deep-thinking turn, File API checks each Fleet Group peer's load,
installed Ollama models, and Magnitude models.

- When peers with spare capacity together have the Chat, ranking, and RAG
  embedding models, this host keeps the Magnitude model loaded after the
  answer. Interactive Ollama calls for that GPU go to the least-loaded peer,
  and indexing on that GPU waits. The result has `held: true`. The next
  deep-thinking turn reuses the loaded model.
- The hold ends after 10 idle minutes (`MARVINOS_DEEP_THINKING_HOLD_SECONDS`),
  when no peer can cover the normal models, or when a request needs a model
  no peer has. File API then stops Magnitude and reloads Ollama.
- A peer that has the chosen Magnitude model runs the turn when that model is
  already loaded there, when the peer is clearly less busy than this host, or
  when this host does not have the model. The result names that `host`.
  Models found only on a peer appear in `models` with the peer name.
- Without a usable peer, File API swaps the models on every turn as before.
  `MARVINOS_DEEP_THINKING_FLEET=0` turns fleet use off.

Peers exchange this over the existing gateway on 8443 with
`GET /peer/deep-thinking` and `POST /peer/deep-thinking/run`.

`POST /chat/sessions/{id}/tools`:

```json
{"deep_thinking": true, "model": "qwen3.5-9b"}
```

`model` is optional and is remembered for that conversation.

Response:

```json
{"session_id": "<session id>", "deep_thinking": true}
```

`POST /chat/sessions/{id}/deep-thinking`:

```json
{
  "prompt": "Compare these three contract clauses and say which one controls.",
  "model": "qwen3.5-9b",
  "reasoning_effort": "high"
}
```

Response:

```json
{
  "answer": "<answer text>",
  "model": "hf:unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q8_K_XL.gguf",
  "engine": "magnitude",
  "restored": true,
  "session_id": "<session id>",
  "session": {},
  "timings_ms": {
    "unload": 14,
    "vram_free": 1300,
    "magnitude_load": 65000,
    "magnitude_query": 1200,
    "magnitude_stop": 1000,
    "reload": 4000
  }
}
```

`confirm: true` allows deep thinking and turns it on for the conversation.
`confirm: false` returns 409.

The stream route uses the existing Chat NDJSON pattern. Each `status` event has
`step: "answer"`, `tool: "deep_thinking"`, and the same text in `label` and
`status`. The current status repeats every 15 seconds with `keepalive: true`.
Progress events:

| `type` | `status` text |
|---|---|
| `status` | `Deep thinking is starting.` |
| `status` | `Unloading the resident models.` |
| `status` | `Loading the large model.` |
| `status` | `Thinking.` |
| `status` | `Restoring Chat.` |
| `result` | The same object as the non-stream response |

The last event is `{"type":"result","data":{...}}`.

A normal `/chat/sessions/{id}/ask/stream` turn may emit a tool-call event
before it answers:

```json
{"type":"tool_call","name":"deep_thinking","arguments":{"prompt":"...","session_id":"<session id>"}}
```

While deep thinking is on, Chat gathers a wider set of file or web sources without
asking the 7B for an answer, then sends the question, recent history, and those
sources to Magnitude. A deep-thinking turn searches twice as many candidates,
selects up to 24 sources, adds matching passages from each document, and sends
up to 72,000 characters of source material. Web turns read up to six pages and
keep more of each page. A deep-thinking turn that follows a normal turn runs a
fresh search. If the Magnitude window is too small, File API retries with half
of the source material. The Magnitude answer is the assistant reply and is stored
with `engine: "magnitude"`. Greetings, health checks, open-file requests,
results-folder requests, and host diagnosis stay on the normal path. Send
`deep_thinking: false` on a turn to keep that turn on the resident model.

While deep thinking is off, a request such as "use deep thinking to …", or a
hard question that the 7B flags, makes Chat ask:

> Do you want me to use deep thinking for this? It loads a larger model and can take a couple of minutes.

That clarify reply has `tool_call.confirm: true`. A yes turns deep thinking on
for the conversation and answers the original question. A no answers it with
the resident model and stops further suggestions in that conversation.
"Turn on deep thinking" and "turn off deep thinking" change the switch directly.

## Suspend and restore sequence

Only one deep-thinking call may run on the host at a time. A second call
returns `429`.

1. Signal the user. Stream `Deep thinking is starting.` Desktop Chat and the
   Web Console Chat view show the same status. A spoken turn says that
   sentence before the GPU work starts.
2. Hold the GPU. Acquire the existing interactive GPU session so indexing
   does not claim the card. Refresh that lease for the whole handoff. The
   measured 9B load alone can take 65 to 109 seconds, so the lease TTL must
   cover load, answer, and restore.
3. Unload every model resident on the Ollama workers that share Magnitude's
   GPU. Do not stop the systemd units. For each model, send:

   ```http
   POST http://127.0.0.1:11434/api/generate
   {"model":"qwen2.5:7b","keep_alive":0}
   ```

   `/api/chat` with `"messages":[]` and `"keep_alive":0` is equivalent.
   The HTTP reply is about 14 ms and `done_reason` is `unload`. Then wait
   until `ollama ps` no longer lists those models and the 3090 has free
   VRAM. The HTTP reply returns before the memory is free. The 1080
   embedding worker can stay loaded. Magnitude on this host is pinned to
   the 3090.
4. Start Magnitude if it is not already serving on loopback
   `127.0.0.1:10100`. Load the chosen model and wait until its runtime is
   ready. Default model id:
   `hf:unsloth/Qwen3.5-9B-GGUF/Qwen3.5-9B-UD-Q8_K_XL.gguf`.
   Query `POST http://127.0.0.1:10100/inference/v1/chat/completions` with
   that model id, the deep-thinking prompt, and `reasoning_effort`.
   File API holds the Magnitude credential. Callers do not.
5. Tear down Magnitude. Stop the active model and wait until its VRAM is
   free. Leave the Ollama services running.
6. Reload the three usual models on the 3090: Qwen 2.5 7B, the 1.5B ranking
   model, and the vision model. Use the normal Chat, ranking, and vision
   model names if Settings has changed them. Wait until each is resident,
   about 4 seconds for the current set. A resident Chat request after that
   was about 37 ms.
7. Release the GPU session. Return the Magnitude answer to the Chat turn
   and store it in the session history.

If load, query, or teardown fails, still run steps 5 and 6 before returning
the error. A later Chat, ranking, vision, or search request must find the
resident models again. Do not leave Magnitude loaded after the tool returns.

## Errors

| Status | When |
|---|---|
| 400 | Missing prompt, unknown model, or deep thinking is off for this conversation |
| 401 | Missing local token or desktop identity |
| 404 | Unknown session for this user |
| 409 | The person has not allowed deep thinking for this turn |
| 429 | Another deep-thinking call already holds the GPU |
| 502 | Magnitude failed after the resident models were unloaded |
| 503 | Magnitude is not installed, or the large model is not on disk |
| 500 | Restore failed. The response says which resident model is missing |

## Desktop and Web Console

Desktop Chat is the source of truth. The Web Console Chat view has the same
conversation switch, model choice, starting status, and confirmation. Both clients call the File API routes
above. Neither client calls Ollama or Magnitude.

## Do not

- Stop or restart the Ollama systemd services to free VRAM
- Rely on Magnitude to evict idle Ollama models
- Offer this tool on every Chat turn
- Let the 7B start the handoff without the conversation allowing it
- Add a listen port, or send the browser to Ollama `:11434` or Magnitude `:10100`
- Leave the large model loaded after the tool returns
- Treat a failed handoff as a normal 7B answer
