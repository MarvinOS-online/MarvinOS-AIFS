# Plan: mirror MarvinOS preferences into GNOME Settings

**Status:** Implemented locally on 2026-12-24 as `marvinos-settings`. In-app preferences stay. Not published as a GitHub Release.  
**Saved:** 2026-12-24  
**Scope:** Desktop preference screens in MarvinOS Files, MarvinOS Chat, and the Web Console. In-app preferences stay. This plan only adds a GNOME Settings mirror.  
**Not in scope:** Removing app menus, changing Web Console login, NVIDIA driver setup, or new listen ports.

## 1. What exists today

Preferences are spread across app menus. Files is the desktop source of truth for host settings. Chat owns the spoken-assistant settings. The Web Console repeats the same controls in modals and stores some of them in the browser.

| Surface | Where it lives now | What it edits |
|---|---|---|
| Files ☰ **Connection…** | `desktop/gnome/files_app.py` | File API, Whisper, and Speech URLs; search result cap; local GPU roles; remote Ollama servers; LLM worker deploy pack; **Open Fleet Controls** |
| Chat **Connection** | `desktop/gnome/chat_app.py` `show_prefs` | Same endpoints, GPUs, and **Open Fleet Controls**, plus wake word, always-listen, aliases, and voice training. Chat’s current ☰ menu does not list Connection; the dialog is still in the Chat client |
| Files and Chat ☰ **Voice…** | `desktop/gnome/voice_prefs.py` | TTS voice, rate, pitch, Piper speaker, Test voice |
| Chat ☰ **Speak replies** | Chat menu and Speak checkbox | Whether typed answers are spoken |
| Chat ☰ **Sound effects…** | Chat | Search/thinking sound file and volume |
| Files ☰ **Directory setup…** | Files and Nautilus exclude action | Index exclusion paths. Also shows largest vision queues |
| Snapshots dialog | Files and Web Console | Schedule, retention, space cap, scheduled send. Also create, restore, delete, and send |
| Web Console ☰ | `services/web_ui/static/index.html` | Connection, Voice, Sound effects, Directory setup. Voice, wake name, speak replies, search cap, and sound effect are stored in browser `localStorage` |

Shared desktop values live in `~/.config/marvinos/desktop.json`. Host GPU, Ollama, and exclusion values live under the indexer config directory. Snapshot schedule lives in `/var/lib/marvinos/snapshots/config.json`.

This machine runs GNOME Settings 48. Built-in panels are compiled into `gnome-control-center`. There is no external panel plugin directory. Third-party tools such as NVIDIA Settings, GNOME Tweaks, and the existing **MarvinOS Setup** launcher appear as separate Settings-category apps, not as pages inside the Settings sidebar.

## 2. Recommendation

Do not inject a panel into `gnome-control-center`. That private API is not available on this GNOME 48 build, and a Settings upgrade could drop it.

Ship a separate **MarvinOS Settings** app:

- libadwaita window, same visual language as the current preference dialogs
- `.desktop` file with `Categories=Settings;`
- placed in the GNOME Settings app folder, next to the existing MarvinOS Setup launcher
- searchable by name and by keywords such as wake word, voice, GPU, fleet, snapshot
- command: `marvinos-settings`

The in-app dialogs stay exactly as they are. A later change may add an **Open MarvinOS Settings** item. That item is optional and is not part of the first mirror.

MarvinOS Settings and the desktop apps must read and write the same stores. Saving in either place updates the other the next time that screen loads. The Settings app does not keep a second copy of the preferences.

## 3. Mirror these, because they are preferences

These are durable choices about how this user or this machine behaves. They make sense in GNOME Settings.

### 3.1 Voice

Mirror the Voice dialog:

- voice picker
- speaking rate
- pitch
- Piper speaker
- Test voice
- Speak replies

This belongs beside other personal audio choices. Chat and Files keep ☰ **Voice…**.

### 3.2 Sound effects

Mirror Chat **Sound effects…**:

- current search sound
- choose a sound file
- restore the default
- volume
- Test

This is a personal sound preference. The Chat menu keeps the same dialog.

### 3.3 Wake word

Mirror the Chat wake-word block:

- wake word
- listen quietly all the time
- Whisper fallback aliases
- how many times to say the phrase
- Train voice

The saved values are preferences. Training needs the microphone and the Chat trainer. MarvinOS Settings should open that same training flow, not invent a second one. Always-listen can stay a live Chat control as well, because it is also a session switch.

### 3.4 Search

Mirror **Search result cap** from Files Connection and the Web Console.

The “Use result cap” checkbox on the Files search row is a per-search choice. Leave that checkbox in Files.

### 3.5 Indexing exclusions

Mirror the exclusion path list from **Directory setup…**.

Saving exclusions already restarts indexers. MarvinOS Settings should do the same save-and-restart the Files dialog does.

The Nautilus right-click **Excluded in AIFS services** action stays. That action is about the selected file, not a Settings page.

### 3.6 GPUs and Ollama

Mirror the host worker choices from Connection:

- local GPU enable, label, and Text / RAG / Vision roles
- remote Ollama servers, names, and roles
- Save and apply, which restarts the workers the same way Connection does

This is machine configuration, which is what GNOME Settings is for. Connection keeps the same controls.

### 3.7 Local service endpoints

Mirror the advanced endpoint fields:

- File API URL
- Whisper URL
- Speech URL

These are preferences, but they are rarely changed and a bad value breaks Chat and Files. Put them on an **Advanced** page, not on the first page.

### 3.8 Snapshot schedule

Mirror only the schedule block from the Snapshots dialog:

- create snapshots on a schedule
- hourly, daily, or weekly, and hour
- keep last N from this machine
- keep last N received copies
- space cap percent
- also send each scheduled snapshot to a fleet peer, destination, and full/incremental mode

Create, browse, restore, delete, prune, and one-shot send stay in the Snapshots dialog. Those are operations.

## 4. Do not treat these as GNOME Settings

These can stay reachable from MarvinOS Settings only as links, or they should stay only in the apps.

| Item | Why it does not belong as a Settings preference |
|---|---|
| Fleet invite, join, revoke, certificate fingerprint, trust-first-use | These are trust operations. They live in the Fleet Controls app. Settings Fleet shows status and **Open Fleet Controls**. Connection opens Fleet Controls. |
| GPU link on/off for a Fleet Group host | Settings Fleet mirrors the Use switches. Fleet Controls keeps the same switches. |
| LLM worker deploy pack download | This is a one-shot action, not a saved preference. A button on the GPU page is acceptable; it is not a setting |
| Largest vision queues | This is live queue status. Directory setup can keep showing it. Settings should not |
| Snapshot create, restore, delete, browse, prune, send now | Operations with reboot or data-loss consequences. The Snapshots dialog stays the place for them |
| Failed queue, Ops insights, Drive health, Disk space, filesystem health, Pause indexing, Rebuild, Duplicates, Update | These are tools and status views, not preferences |
| Nautilus exclude / include | The choice is about one selected path in the file manager |
| Web Console sign-in and session | Browser login is not a GNOME setting |
| Search mode, RAG/filesystem scope, Rank, Search again, ask path limit | These are choices for the current search or question |
| Voice-print enrollment during a spoken ask | Chat asks for a name when it hears an unfamiliar voice. There is no preference dialog for that today, so there is nothing to mirror |
| MarvinOS Setup and NVIDIA driver install or restore | Setup can reconfigure the host and the driver. It already has its own launcher. Do not fold it into MarvinOS Settings |
| `marvinos-setup`, `marvinos update`, diagnose, rescue | Host commands and recovery, not desktop preferences |

## 5. Web Console

GNOME Settings is a desktop app. The Web Console cannot host a GNOME panel.

Keep the Web Console modals. They remain the parity surface for people using the browser.

Host settings changed in MarvinOS Settings — GPU roles, remote Ollama, exclusions, snapshot schedule — are already host state, so the Web Console sees them after refresh.

Personal desktop settings are not the same store as the Web Console today. Desktop Voice, wake word, speak replies, search cap, and sound effects live in `~/.config/marvinos/desktop.json`. The Web Console keeps those in that browser’s `localStorage`. This plan does not merge those two stores. Say so on the Voice and Search pages: “Desktop apps use this page. The Web Console keeps its own browser settings.”

## 6. Proposed MarvinOS Settings pages

1. **Voice** — section 3.1
2. **Sound** — section 3.2
3. **Wake word** — section 3.3
4. **Search** — section 3.4
5. **Indexing** — section 3.5
6. **GPUs** — section 3.6, plus the optional deploy-pack button
7. **Snapshots** — section 3.8, plus a button that opens the Snapshots dialog in Files
8. **Advanced** — section 3.7
9. **Fleet** — status only, with **Open fleet controls** unless the owner asks to mirror link on/off

Each page says that the same control is still in the MarvinOS app.

Admin actions use the existing File API paths and the logged-in user’s local API token, the same way Files does. A user who cannot change host settings sees those pages as read-only.

Thin clients show the GPU page with the same limits Connection already applies. Headless hosts do not get this app; they keep the CLI and config files.

## 7. Implementation order, after review

1. Add `marvinos-settings` and the Settings-category launcher. No preference widgets yet, only the page list.
2. Move the shared preference forms so Files, Chat, and MarvinOS Settings call the same save functions. Do not remove the app dialogs.
3. Mirror Voice, Sound, Wake word, and Search. These are per-user and do not restart services.
4. Mirror Indexing, GPUs, Snapshot schedule, and Advanced endpoints. These save through the existing host APIs.
5. Add Fleet status and the link back to Connection. Do not mirror invite codes unless the owner asks.
6. Package the launcher and desktop files in `marvinos-desktop`. Rebuild the `.deb`. Setup is required only if the package starts installing a new Settings folder rule; otherwise apt install and reopen Settings is enough.

Web Console modals stay unchanged in this work, except for any host setting that already refreshes from the File API.

## 8. Test plan

- Changing a mirrored value in MarvinOS Settings shows up in the matching app dialog, and the reverse.
- Voice Test and sound Test play on the desktop session.
- Saving GPU roles or exclusions restarts the same services Connection and Directory setup restart today.
- Snapshot schedule saved in MarvinOS Settings is the schedule the Snapshots dialog shows.
- Pairing codes are not displayed on the Fleet status page.
- Files, Chat, and Web Console menus still open their current preference dialogs.
- GNOME Activities search finds MarvinOS Settings by “wake word”, “voice”, and “GPU”.
- No new listening port.

## 9. Decisions for the owner

The owner asked for the settings app. Until those questions are answered separately, this implementation uses the plan defaults: Fleet is status plus a link back to Connection, Chat’s menu is unchanged, the Web Console keeps its browser settings, and MarvinOS Settings is a separate app.
