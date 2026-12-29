# File API Office endpoints

File API forwards document work to the separate `marvinos-office` service.
Office creates, edits, converts, inspects, and previews documents,
spreadsheets, and slide decks. Without that package these routes return 503
and Chat answers as usual.

Auth is the same as `/llm/*`: the host-local API token plus the calling OS
user. Web Console callers use `/api/file-api/office/...`.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/office/health` | Service and backend status |
| `GET` | `/office/actions` | Actions with input and output JSON schemas |
| `POST` | `/office/run` | Run one action as the calling user |
| `GET` | `/office/jobs/{id}` | Job status |
| `POST` | `/office/jobs/{id}/cancel` | Cancel a job |
| `GET` | `/office/file?path=...` | Download an office file or preview from the caller's home folder |

`POST /office/run` takes:

```json
{"action": "convert_document", "params": {"path": "~/Documents/notes.odt", "format": "pdf"}, "wait_seconds": 30}
```

File API sets the user from the caller's identity. A `uid` or `granted_roots`
sent by the client is ignored. `wait_seconds` defaults to 30 and is at most
300. A finished job returns 200. A job still running returns 202, and the
caller polls `GET /office/jobs/{id}`. Office errors keep their status and
`detail`.

```json
{"job_id": "Xk3", "action": "convert_document", "status": "succeeded",
 "result": {"output_path": "/home/<user>/Documents/MarvinOS/notes.pdf", "format": "pdf",
            "summary": "Converted .odt to .pdf.", "warnings": []}}
```

Every write creates a new file in `~/Documents/MarvinOS` unless `output_dir`
names another folder in the caller's home.

## Chat

When a Chat request asks for a document, spreadsheet, or slide deck, File API
loads the office actions for that turn only. Other turns never see them.

- Single actions are planned by the conversation's Chat model. Longer
  multi-step jobs use deep thinking, after the usual confirmation.
- "Make a report from these search results" uses the conversation's last
  search. "Put this into a spreadsheet with a chart" builds a workbook and
  adds a chart. "Turn this document into a slide deck" reads the document
  from the conversation or a named file.
- A request for a new file about a topic searches local files first. Chat
  keeps a group of matching folders and reads up to 14 distinct source
  documents (24 with deep thinking). It searches the web only when those
  local files are not enough, and only when the conversation mode allows the
  web. Chat asks what to use when it finds none.
- For a single new file, the Chat model writes the content as Markdown and
  File API turns it into the office action. Amounts that repeat across
  similar documents, and per-document totals, are copied into tables directly.
  Money figures that do not appear in the sources are removed from the draft.
- Document text is checked by the Sanitizer before a model sees it. If the
  Sanitizer is unavailable, Chat stops instead of sending that text.
- The model refers to files by id. File API resolves those ids to files from
  the conversation, a search, or a path the user typed in their home folder.
- Edits write a new copy. After a text edit, Chat offers to redo it with
  tracked changes.

The result has `local_intent: "office"` and an `office` object, which is also
stored on the assistant turn in the session history:

```json
{"office": {"files": [{"path": "/home/<user>/Documents/MarvinOS/Sales.ods", "name": "Sales.ods",
  "format": "ods", "summary": "...", "action": "add_chart",
  "preview": "/home/<user>/.cache/marvinos-office/previews/Sales-p1-ab12cd.png", "page_count": 1}],
  "track_changes_reply": "Redo that edit with tracked changes"}}
```

`preview` is a PNG of the first page. `track_changes_reply` is present after a
text edit; sending that text as the next turn redoes the edit with tracked
changes. Progress arrives as `status` events with `tool: "office"`.

## Desktop helper

`Client.office_health()`, `office_actions()`, `office_run(action, params, wait_seconds=30)`,
`office_job(job_id)`, and `office_cancel(job_id)`.
