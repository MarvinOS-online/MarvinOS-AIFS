# Fleet mesh: any host can use any other host's GPUs

## Problem
Pairing was a single global link: one `MARVINOS_PEER_URL` + `MARVINOS_PEER_TOKEN` in
`/etc/marvinos/peer.env`. A second `join` overwrote the first, the token was applied to
whichever peer URL was in use, and the desktop Chat app had no pairing UI at all.

## Model
- Each pairing is a **link** (outgoing, "I may use that host's GPUs") stored in
  `/etc/marvinos/peer-links.json` with its own bearer token, collection, pinned cert
  fingerprint, `enabled` and `use_gpu`. Code: `marvinos_common/peer_links.py`.
- Links are **directional and independent**: A->B and B->A are two links, made with one
  pairing code each way. Hosts that offer GPUs need only run the gateway (already the
  case for full hosts).
- A legacy single `peer.env` pairing is surfaced as a synthetic link, so nothing breaks
  on upgrade; unlinking it writes a disabled registry entry that hides it.
- `peer.env` keeps only the **primary provider**: for a thin client the host serving
  Qdrant/Whisper/TTS, for a full host the first pairing. Further joins never overwrite
  it (`marvinos-peer join --gpu-only`, or the "Add GPUs only" checkbox on thin clients).

## Scheduling
- `config.resolved_extra_ollama_urls()` adds `<link>/peer/ollama` for every enabled
  link (up to `MAX_FLEET_LINKS`=8, separate from the 5 manual servers).
- `OllamaClient` and `fleet.fetch_peer_status` look up the token **per gateway URL**
  (`token_for_url`), falling back to the legacy env token.
- The existing fleet scorer (`fleet.rank_ollama_urls`) and the peer's fair-share /
  429 + Retry-After admission control are unchanged, so load balances across all links.

## Surfaces
- CLI: `marvinos-peer links | use <name> on|off | unlink <name> | join ... [--gpu-only]`.
- file_api: `/ops/peer/status` now returns `links` (live reachability, GPUs, free slots);
  new `POST /ops/peer/link/use`, `POST /ops/peer/unlink`; `join` accepts `gpu_only`.
- Desktop: the Fleet section (`peer_prefs.py`) is in the Files *Connection...* dialog
  **and now the Chat Preferences dialog**. Web console has the same section.

## Not done yet (next slices)
1. Whisper/TTS/Qdrant still go to the single primary provider on thin clients.
2. Two-way pairing in one step (a code that also creates the reverse link).
3. Per-link role filters (text / rag / vision) and a fleet-wide GPU overview.
4. Web console Whisper/TTS proxy still uses the single legacy token.
