# MarvinOS stack notes

## Settings can choose Ollama models

- MarvinOS Settings has a Models page that lists installed Ollama models and assigns them to Chat, RAG, Vision, indexing summary, and search ranking.
- Explore models opens the Ollama library at https://ollama.com/library so you can look models over before pulling a name.
- Files Connection, Chat Preferences, and the Web Console Connection dialog have the same controls.
- Replacing the RAG or vision model asks for confirmation because every file or photo on this system and across the fleet has to be reindexed, which can take hours to days.
- Setup is not required. Restart File API after install, then reopen Settings and refresh the Web Console.

## Chat sources open and skip dismissed hits

- Each Chat source opens the local file or the website.
- A source the answer says has no relevant information is left out of the Sources list.
- Reloaded conversations keep those clickable sources.
- The Web Console Chat view uses the same source list and open actions.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Chat asks where to search

- When Chat is unsure where to look, it asks: Do you wish me to search local files, the internet, or both?
- Answers such as local files, the internet, or both still choose the search.
- The Web Console Chat view asks the same question.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Chat ends the conversation after a spoken wrap-up

- A spoken reply such as “No, that's all for now” ends the conversation, including when Chat has just asked a clarifying question.
- Chat then goes back to listening for the wake word.
- The last line stays in the conversation.
- Setup is not required. After install, reopen Chat.

## Vision merge button says Same identity

- The Vision merge button says Same identity.
- The confirm prompt uses the same words.
- The Web Console Vision view uses the same button and prompt.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision lists identified groups first

- MarvinOS Vision lists named people and objects first.
- After those, clusters follow in visual-similarity order, so nearby cards look alike.
- The Web Console Vision view uses the same order.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision right-click opens the identity

- Right-click a Vision crop and choose Open identity to open that identity’s photos.
- Open photo and Open source folder stay on the same menu.
- The same action works on the cluster previews and in the photo review.
- The Web Console Vision view has the same right-click action.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision shows named groups with their names

- MarvinOS Vision opens the People list on All.
- Named groups stay on that list with their photos and identity name, so the name can be edited later.
- After Click Save or Clear, the list switches to All so the group stays visible.
- Unknown and Named still filter the list.
- The Web Console Vision view uses the same All default and the same reload.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision name box says Click Save

- The Vision name button says Click Save.
- After a name is typed and not yet stored, the card says Click Save to keep this name.
- The Web Console Vision view uses the same button and hint.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision name box asks for comma-separated names

- The Vision name box now says `name one, name two, etc.`
- Several names for the same person go on that one line, separated by commas.
- The Web Console Vision view uses the same name box.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision Same person reloads the merged group

- Checking several person IDs and clicking Same person combines them into one ID.
- MarvinOS Vision then reloads the People list so those cards become one group.
- If the merge request fails after the IDs were already combined, the list still reloads.
- The Web Console Vision view does the same reload.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision can open the original photo

- Right-click a Vision crop and choose Open photo to open the original image.
- Open source folder stays on the same right-click menu.
- The Web Console Vision view has the same right-click actions.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision can delete a whole ID group

- Each Vision card has Delete these photos. The photo review has the same action.
- That moves every photo for the ID to Trash and drops those files from the index.
- Photos that also show other people or objects move with the group.
- The Web Console Vision view has the same Delete these photos controls.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision photos open the source folder

- Right-click a Vision crop to open that photo’s source folder.
- The same right-click works on the cluster previews and in the photo review.
- The Web Console Vision view has the same right-click action.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## Vision photo review and mismatch removal

- Clicking a Vision crop opens every photo for that ID.
- Check any photos that do not belong, then Remove mismatches.
- People cards can still be checked. Same person merges the checked IDs into one person.
- The Web Console Vision view has the same review and merge controls.
- Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## MarvinOS Vision names unknown people and objects

- MarvinOS Vision is a desktop app for clustered people, objects, and overlaps.
- Each unknown card shows cropped thumbnails. Saving a name writes it onto every photo in that cluster.
- The Web Console has the same Vision view. Setup is not required. After install, open MarvinOS Vision and refresh the Web Console.

## Trashed folders leave the index immediately

- Moving a folder to Trash, or deleting it, removes those files from the index at once.
- A file that disappears while it is being indexed is dropped, not written back into the index.
- Queued index jobs under a trashed folder are cancelled.
- A delete is applied even if vision just wrote metadata to that file.
- Restoring the folder from Trash indexes it again.
- Setup is not required. After install, the indexer drops paths that are already gone.

## Indexing file click shows the folder

- Clicking a file that a worker is indexing now opens that file’s folder, not the file.
- The Web Console worker list does the same. If the host folder cannot be opened, it copies the folder path.
- Setup is not required. Reopen Files and refresh the Web Console after install.

## Files launcher icon

- MarvinOS Files now uses the folder icon instead of the search icon.
- Setup is not required. After install, open the app grid again if the old icon is still cached.

## Image vision no longer treats JPEG metadata as a caption

- Cheap image index still stores a format/size stub such as `JPEG 1344x1344 RGB`.
- Fleet hash reuse, same-hash copies, and sidecars now accept only a real vision caption.
- Images that were marked indexed with only that stub are returned to the vision queue.
- Setup is not required. After install, the vision indexer and peer gateway restart on their own.

## Chat history and adoption search

- A short factual question such as “tell me the history of Linux” is searched. It is no longer treated as casual chat.
- Clear public questions such as Linux adoption go to the web in auto mode.
- After you choose a web search, Chat searches with the asked question. An adoption question stays an adoption search.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Chat replies, closers, and speaking barge-in

- The Assistant label stays hidden until Chat has an answer to show.
- When you end a spoken conversation, the last thing you said stays in the conversation window.
- While Chat is speaking, it pauses if it hears someone talk. A relevant interruption becomes the next question. If the speech does not fit the conversation, Chat asks whether you were talking to it, and if not, whether it should keep speaking.
- The Web Console Chat view keeps the same conversation labels and closing line.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Chat gear toggles Ask and Search

- The header gear now shows and hides Ask and Search together. Preferences stays in the hamburger menu.
- If Ask, RAG, or Chat search finds an enormous pile of hits, Chat asks a friendly follow-up to narrow the search instead of pruning the pile and answering from what is left.
- The Web Console Chat view uses the same header gear.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Chat titles, prior conversations, and Ask button

- After each turn, Chat names the conversation from the whole discussion so the title stays recognizable later.
- On the first message of a new conversation, Chat looks through past conversations and continues a matching topic unless you ask to start fresh.
- Ask stays hidden until a header button next to Preferences is clicked. The conversation then uses the remaining window.
- The Web Console Chat view uses the same header Ask button and the same title and resume behavior.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Chat Ask section stays collapsed

- Chat hides the whole Ask section until **Ask** is clicked. That includes Always listen, the composer, mode and scope, progress, diagnosis, and sources.
- The Web Console Chat view uses the same collapsed Ask panel.
- Setup is not required. Reopen Chat and refresh the Web Console after install.

## Chat Preferences, history, and follow-up listen

- Chat has a left conversation list, a Voice-like header, and Preferences. Ask diagnosis stays hidden until Preferences shows it. Progress steps and clickable sources stay on the main window.
- Chat no longer shows indexing, CPU, GPU, RAM, or watts. Files still does. The Web Console hides that strip on the Chat view.
- Conversations persist under `/var/lib/marvinos/chat-sessions/` until deleted. `GET /chat/sessions` lists them. Chat and the Web Console can reopen or delete a past conversation.
- After a spoken Chat turn, desktop Chat keeps listening without the wake word until `/llm/chat` judges that the utterance ended the conversation.
- Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Simplified Fleet Controls and Fleet Group only

- Fleet Controls is a short Fleet Group console: start a fleet, join with a host and code, invite a machine, and manage members.
- Invite no longer asks thin or thick. The joining host reports its own mode. Join looks up the other host’s certificate fingerprint and still pins it.
- Pairwise pairing is gone from the GUI, CLI, File API, and gateway. Leftover pairwise links and tokens are dropped on upgrade.
- Files, Chat, and Web Console Connection open Fleet Controls instead of repeating the fleet form.
- Setup is not required. Reopen Fleet Controls, Files, and Chat, and refresh the Web Console after install. A leftover pairwise-only thin client must join the Fleet Group before GPU, Qdrant, Whisper, and TTS work again.

## Settings fleet preferences and Fleet Controls

- MarvinOS Settings Fleet now shows which linked hosts' GPUs this machine uses.
- Pairing, invites, join, unlink, and revoke live in the Fleet Controls app (`marvinos-fleet-controls`). Files, Chat, and the Web Console ☰ menus open that same fleet workflow. Connection still keeps the fleet block.
- Setup is not required. Reopen Chat/Files/Settings and refresh the Web Console after install.

## File API sanitizer facades and web visible text

- File API now proxies `GET /sanitize/health` and `POST /sanitize` to the host-local sanitizer. Apps use the same Unix-socket token and desktop identity as Search.
- Web research pages now document `visible_text`, `vision_error`, and `screenshot_slices`. Ask copies `visible_text` into the model context when it is present, and falls back to `markdown` if vision failed.
- File API `/web/research` keeps a 900-second timeout. Default web research is a rendered crawl and usually finishes well under a minute.
- Setup is not required. Restart File API and the Web Console after install, then reopen Chat/Files and refresh the browser.

## Chat Ask client fix

- Desktop Chat session, search, and model helpers now send JSON with `json_body`, so Ask can create a Chat session again.
- If a Chat session cannot be created, Ask uses one-shot `/chat/prepare` and `/chat/ask/stream` instead of calling `/chat/sessions//ask/stream`.
- Web-only Ask no longer sends page URLs to the file context builder.

## File API Chat routes

- Chat functions now live on File API `/chat/*`, so another app can ask, search, keep a session, or launch Chat while the GTK window is closed.
- MarvinOS Chat and the Web Console Chat view use those routes. `/ask` stays available for older clients.
- How to call the routes: [`file-api-chat.md`](file-api-chat.md). The File API document list is [`file-api.md`](file-api.md).
- Setup is not required. Restart File API, the Web Console, and the desktop agent after install, then reopen Chat and refresh the browser.

## File API ranking latency

- Fleet ranking no longer waits the full peer-status timeout on every Whisper,
  TTS, or model call. Failed or slow peer probes are cached, ranking probes use
  a short timeout, and peer status is fetched in parallel.
- Interactive GPU hold no longer re-ranks fleet Ollama URLs just to see whether
  an indexer is busy.

## File API capability routes

- Local apps call File API for models, vision look, Whisper, and TTS. File API
  ranks fleet workers and talks to the configured token engine (`ollama` today).
- `/llm/health`, `/llm/chat`, `/llm/generate`, `/llm/embed`, `/llm/vision`, and
  `/llm/look` use the same Unix-socket token and desktop identity as Search.
- `/ask` stays the grounded file-question path. Chat, Files, and the Web Console
  send speech through File API `/whisper` and `/tts`.
- Remote browsers still sign in to the Web Console on 8444. The PAM proxy
  forwards `/api/file-api/...` over the Unix socket. File API stays off the LAN.
- How to call the routes: [`file-api-capability.md`](file-api-capability.md).
- Setup is not required. Restart File API and the Web Console after install,
  then reopen Chat/Files and refresh the browser.

## Voice dictation pause

- Chat wake listen, Chat/Files Voice, and Web Console Voice pause while MarvinOS Voice holds a live `~/.config/marvinos/dictation-active` flag.
- The flag stores the Voice PID and process start time. A dead or reused PID is ignored immediately, so dictation can last longer than 10 minutes and a crash cannot deafen wake listen.
- Whisper `/asr` serializes transcriptions. `/health` stays unlocked.
- Setup is not required. Reopen Files/Chat and refresh the Web Console after install.

## NSS identity compatibility

- File API, fleet search, desktop grants, and Web Console login resolve users through NSS and PAM. Local accounts stay the default.
- Search hides other `/home` trees using the account’s real home directory, including names and homes such as `user@domain` and `/home/user@domain`.
- Group membership uses `getgrouplist`, so directory groups still apply when NSS enumeration is off.
- Desktop grants accept NSS users, add them to `marvinos` with `gpasswd`, and write token ACLs by name and uid. Directory users get Files/Chat access on first interactive login.
- AIFS does not join a domain or install an identity manager. Home-directory creation on first login remains a host PAM setting.

## Indexer database write access for the peer gateway

- `/var/lib/marvinos/indexer` stays `root:marvinos` `0750`/`0640`, so desktop accounts in group `marvinos` can read the index and cannot rewrite it.
- User `marvinos` now gets a write ACL on those databases and WAL files. The peer gateway runs as that user and needs the write to serve SQL delta and RAG sync.
- Package install and upgrade re-apply those permissions. Setup is not required for this fix.

## Fleet hardening step 1: sync authorization

- Every `/peer/sync/*` route requires a Fleet Group host token. Pairwise `peers.json` tokens are refused on sync and still work on GPU offload proxy routes.
- Thin members receive only their own SQL watermark cursor. Thick members still receive the full replica map.
- Only a thin fleet member may push SQL replica rows, and only for its own node id. Thick members pull.

## MarvinOS Settings

- `marvinos-settings` mirrors desktop preferences into a GNOME Settings-category app.
- Files, Chat, and the Web Console keep their existing preference dialogs.
- Voice, sound, wake word, search cap, indexing exclusions, GPU/Ollama roles, snapshot schedule, and local endpoints edit the same stores as the apps.
- Fleet pairing codes stay in Files Connection. Settings shows fleet status only.

## Phase one: CLI, update snapshots, disk space, crash-to-Chat

- `/usr/bin/marvinos` dispatches `health`, `snapshot list|create|restore|send`,
  `peer status|list`, `update`, `disk`, `diagnose`, and `setup`. Existing
  `marvinos-*` commands stay aliases. Every subcommand accepts `--json`.
- `sudo marvinos update` and apt system/MarvinOS upgrades take a `pre-update`
  snapshot first. A single unrelated package install does not. The snapshot is
  pinned for 7 days or until dismissed. If snapshot create fails or the store
  stays over the 25% cap, the update stops.
- Files and the Web Console have **Disk space** and **Update**. Disk space uses
  the index, `statvfs`, and the snapshot cap. It does not show SMART data.
- Ops insights, a desktop notification, and `marvinos diagnose` can hand a
  failed service to Chat in `host-diagnosis` mode. That path uses
  `prompts/diagnose.txt` and does not search indexed files.

## Sidecars

- Indexed directories keep embeddings in the MarvinOS database. Hidden
  `.<filename>.marvinos.json` sidecars are written when a copy of an indexed
  file lands outside those directories, and they are imported again if that
  copy later returns to an indexed directory.

## Voice recognition

- Chat and the Web Console check a voice ask against saved voice prints while
  Whisper transcribes it.
- An unfamiliar voice is asked for a name. Chat saves a voice print for that
  person and uses the name when a greeting or direct address fits.
- Voice prints stay in `/var/lib/marvinos/speakers/people.json`.

## Local btrfs snapshots

- Files and the Web Console have **Snapshots**: create, delete, restore, and
  schedule paired `@` + `@home` generations, each with `/boot` and ESP archives.
- Schedule, retention, and a default 25% space cap live in
  `/var/lib/marvinos/snapshots/config.json`. A systemd timer creates snapshots
  even when Files is closed. The schedule can also send each new snapshot to a
  Fleet Group member. Local snapshots and copies received from another machine
  are listed separately, and each group has its own keep count.
- The space cap applies to snapshot storage on this machine, including copies
  received from another machine. A send is limited by the receiving machine's
  own cap. The meter currently counts boot archives and manifests.
- Restore verifies archive checksums, takes a safety snapshot, then requires a
  reboot.
- The Snapshots dialog is wide: schedule and retention sit on the left, and the
  local and received lists sit on the right.
- A Fleet Group member can send a snapshot to another member. The receiver must
  have a local LUKS-encrypted btrfs root. The transfer uses the peer TLS 1.3
  channel with ML-KEM key exchange. Files and the Web Console can send a full
  or incremental copy from the Snapshots dialog. The schedule can send each new
  snapshot the same way. File API keeps the capabilities `btrfs receive` needs
  to restore ownership from that stream.
- `marvinos-snapshot-rescue` restores a generation from live media: unlock the
  installed LUKS disk, list `@marvinos-snapshots`, and restore `@` + `@home`
  plus the matching `/boot` and ESP archives. It uses system `python3`, not the
  setup venv.
- Live rescue passes the LUKS passphrase to `cryptsetup` without a trailing
  newline, and shows its password and restore dialogs on the logged-in desktop
  session.
- Snapshot list/space accounting no longer walks `@` / `@home` snapshot trees,
  which stalled File API when the Snapshots dialog polled.
- Snapshot names are shown as local dates and times. New generations use
  `YYYY-MM-DD_HH-MM-SS` ids, and older `YYYYMMDD-HHMMSS` ids still restore.
- Snapshot create keeps the btrfs top-level mounted until the generation is
  saved, and discards a generation if the `/boot` or EFI archive is missing.
- New snapshots also save the partition table, protective MBR and GPT sectors,
  BIOS boot area when present, EFI boot variables, disk identity, and a LUKS
  header backup. A copy of the newest bundle is kept on `/boot` so rescue can
  repair those structures before unlocking the disk. If the partition table is
  unreadable, rescue scans the whole disk for that `/boot` bundle, including
  the MarvinOS layout where `/boot` starts after the 512 MiB ESP. A full raw
  disk image is recorded as not saved locally, because the snapshot store is
  on that disk. Older snapshots that only have `/boot` and ESP archives still
  restore.

## Filesystem health and first-boot home scan

- Files has **Check file system health**. The scan checks ext4, btrfs, xfs,
  f2fs, and bcachefs, then requeues `/home` files missing from RAG, including
  files that previously failed and were ignored. The dialog shows the finished
  report.
- On the first indexer start, MarvinOS scans `/home` once so planted help files
  enter RAG. Later boots use inotify, including files that appear in a new
  directory before its watch is registered.
- A GPU host no longer finishes setup as a thin client when the NVIDIA driver
  is missing, unless `MARVINOS_MODE=thin` or `MARVINOS_FORCE_DEVICE=cpu` is set.
- Driver replacement restarts MarvinOS services except
  `marvinos-setup-firstboot`, so first-boot setup can finish the reboot path.

Local Docker Compose bring-up has been removed. The host runs a **native
systemd** stack via `marvinos-setup` / `native/bin/setup-native.sh`.

Docker remains only under `Docker Extras/LLMWorker` for **remote** Ollama GPU
workers that this host can offer jobs to.

## Apt repo (GitHub Pages)

- Signed `stable/main` apt tree for every MarvinOS `.deb` published on AIFS
  GitHub Releases, served from GitHub Pages
  (`.github/workflows/publish-apt.yml`). The workflow keeps the newest version
  of each package name found on those Releases.
- Package seeds `/etc/apt/sources.list.d/marvinos-aifs.list` + keyring +
  unattended-upgrades origin `MarvinOS-AIFS`.
- Upgrades `try-restart` the running MarvinOS services so upgraded code loads;
  full `marvinos-setup -y` only when
  `/var/lib/marvinos/needs-setup-after-upgrade` or `/opt/marvinos/NEED_SETUP_ON_UPGRADE`
  is present.

## Model defaults

- Removed the `llama3.2` fallback for `SUMMARY_MODEL` and `RANKING_MODEL`
  in `services/common/marvinos_common/config.py`. Both now default to
  `qwen2.5:1.5b`, which `marvinos-setup` provisions.
- No code path pulls a model automatically. The installer's canonical list is
  `native/env/ollama-models.txt`.
- The model table is documented in `readme.MD` under "Models".
- Commercial cleanup: dropped `qwen2.5:3b` (Qwen Research / NC). Piper default
  is now `en_US-libritts-high` (CC BY 4.0); extras are kristin/joe/sam/
  northern_english_male. NC/undocumented voices (libritts_r, lessac, amy, ryan)
  are removed on setup.

## Historical note

Earlier revisions used Compose (Open WebUI, Nginx ingress, SearXNG, containerized
File Intelligence). Those paths and Dockerfiles are gone; desktop clients talk
to localhost multi-port APIs only.
