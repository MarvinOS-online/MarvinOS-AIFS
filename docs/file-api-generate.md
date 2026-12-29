# File API generators

Chat can call the local image generator, music generator, and code generator.
The generators stay in their own packages. File API runs them as the calling
user. Do not add a listen port. Do not open the generator processes from a
desktop app.

Auth is the same local token and desktop identity as Search. How Chat
conversations work is in [`file-api-chat.md`](file-api-chat.md).

## Where the generators are found

File API looks for each generator root in this order:

1. `MARVINOS_IMAGE_ROOT`, `MARVINOS_MUSIC_ROOT`, or `MARVINOS_CODER_ROOT`
2. `/opt/marvinos-image`, `/opt/marvinos-music`, `/opt/marvinos-coder`, and `/usr/lib/marvinos-coder`
3. `/etc/marvinos/generators.json` or `/var/lib/marvinos/generators.json`

A normal install does not need the JSON file. That file is only a development override when the package is not installed. It may name `image`, `music`, `coder`, and `code_model`.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/generate/health` | Which generators this computer can run |
| `POST` | `/generate/image` | Generate one image |
| `POST` | `/generate/music` | Generate one song |
| `POST` | `/generate/code` | Save source text as a file |
| `GET` | `/generate/file?path=` | Download a generated file from the caller's home |

`POST /generate/image`

```json
{"prompt": "A closed notebook and a ceramic mug on a wooden desk", "seed": 0}
```

The image is drawn at 512 by 512 and saved at 1024 by 1024 under
`~/Pictures/MarvinOS/`.

`POST /generate/music`

```json
{"caption": "warm acoustic folk", "lyrics": "", "duration": 15}
```

Duration is clamped to 5–60 seconds. The song is saved under `~/Music/MarvinOS/`.

`POST /generate/code` writes `source` under `~/Documents/MarvinOS/`.

Chat code requests do not use that route. File API runs the installed command as the logged-in user:

```bash
/usr/bin/marvinos-coder generate --prompt "<request>" --out-dir "$HOME/Documents/MarvinOS"
```

The command prints one JSON object. The created file is the absolute path in `path`. Readiness is `/usr/bin/marvinos-coder generate --check`.

## Chat

A Chat turn that asks to draw an image, compose music, or write code runs
the matching generator. The reply includes `generated.files`, and Chat shows
each file with an Open button. An image is shown in the conversation. A song
can be played in the Web Console.

These requests stay on this computer:

- “Draw a ceramic mug on a wooden desk.”
- “Compose a short song about rain.”
- “Write a Python script that renames photos.”

A file search such as “Show me pictures of trees” still searches indexed files.

A Chat request to write code runs `marvinos-coder generate`. Until File API
`/coder/*` exists, that command asks Chat for the source and writes the file.
A coding session starts only after those routes exist.

A generator turn returns 429 while another app holds the GPU session.
