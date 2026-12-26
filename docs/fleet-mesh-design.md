# Fleet mesh: any host can use any other host's GPUs

## Model
- Fleet Group membership is the only enrollment path. A thick host starts a group
  and invites other machines. The joining host reports thin or thick from
  `MARVINOS_MODE`.
- After join, every other active thick member appears as an outgoing GPU link from
  the signed roster. Code: `marvinos_common/peer_links.py` and
  `fleet_roster.fleet_links_for_self()`.
- `peer-links.json` stores only local Use / enabled overrides for those fleet
  members.
- `peer.env` is rewritten on Fleet Group join. Thin clients use it for the
  provider’s Ollama, Qdrant, Whisper, and TTS URLs. Pairwise pairing is gone.

## Scheduling
- `config.resolved_extra_ollama_urls()` adds `<link>/peer/ollama` for every enabled
  fleet link (up to `MAX_FLEET_LINKS`=8, separate from the 5 manual servers).
- `OllamaClient` and `fleet.fetch_peer_status` look up the Fleet Group token for
  that gateway URL (`token_for_url`).
- The fleet scorer (`fleet.rank_ollama_urls`) and the peer's fair-share /
  429 + Retry-After admission control stay in place.

## Surfaces
- CLI: `marvinos-peer fleet init|invite|join|revoke|sync` and
  `marvinos-peer links | use <name> on|off | unlink <name>`.
- file_api: `/ops/peer/status` returns fleet GPU `links`;
  `POST /ops/peer/link/use`, `POST /ops/peer/unlink`,
  `POST /ops/fleet/join/preview`, and the Fleet Group init/invite/join/revoke routes.
- Desktop: Fleet Controls is the console. Files and Chat Connection open that app.
  The Web Console ☰ Fleet controls modal matches the desktop form.
