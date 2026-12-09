# MarvinOS Distributed Fleet Cluster Plan

## Goal

Evolve MarvinOS from pairwise parent/child peer links into a **true peer-to-peer Fleet Group** where:

1. **No single parent / zero quorum lockouts:** Thick clients (full/provider hosts) form a resilient peer group with no Raft write-quorum dependency. Any surviving thick node stays 100% readable and writable even if other thick nodes are offline or rebooting.
2. **Join once, access the whole group:** Joining *any* thick node via one invite code grants the joining host (thick or thin) credentials and live discovery for **all** thick nodes in the group — GPUs (Ollama), RAG (Qdrant), Whisper, TTS, and replicated SQL databases. Adding or revoking a thick node propagates automatically across all members.
3. **Distributed SQL & RAG across all thick clients:** Every thick node holds its own authoritative SQLite `fsi.db` and Qdrant collection **plus** up-to-date replicas of every other group member's SQLite DB and Qdrant collection.
4. **Always pick the lightest thick client:** A unified load-aware router (`FleetRouter`) scores all active thick nodes using live telemetry (GPU VRAM/utilization, hot model residency, fair-share slots, CPU/RAM load, Qdrant latency, Whisper/TTS busy flags, replica freshness) and dynamically routes every workload to the lightest healthy thick node with automatic failover.
5. **Namespaced datasets with opt-in fleet search:** Per-host ownership and POSIX permissions remain intact, while any thick node can serve HA reads and users can toggle between searching *This Machine* or *All Fleet Hosts* across GNOME Files, GNOME Chat, and the Web Console.

---

## Architecture Overview

```text
                    Signed Fleet Roster + Fleet CA (gossip over :8443)
        ┌────────────────────────────────────────────────────────────────────┐
        │                                                                    │
        ▼                                ▼                                   ▼
 ┌───────────────┐    SQL + RAG     ┌───────────────┐    SQL + RAG     ┌───────────────┐
 │   Thick-A     │◄─── delta sync ─►│    Thick-B    │◄─── delta sync ─►│    Thick-C    │
 │  (Full/Prov.) │                  │  (Full/Prov.) │                  │  (Full/Prov.) │
 │ ≥12 GiB VRAM  │                  │ ≥12 GiB VRAM  │                  │ ≥12 GiB VRAM  │
 │ Local+Replicas│                  │ Local+Replicas│                  │ Local+Replicas│
 └───────▲───────┘                  └───────▲───────┘                  └───────▲───────┘
         │                                  │                                  │
         └──────────────────┬───────────────┴──────────────────────────────────┘
                            │  Lightest-thick-node routing (Ollama, Qdrant,
                            │  Whisper, TTS, SQL push & fleet search)
                     ┌──────┴────────┐
                     │    Thin-1     │
                     │ (Thin Client) │
                     └───────────────┘
```

---

## Pillar 1 — Fleet CA & Signed Membership Roster

- **On-disk state (`/etc/marvinos/fleet/`):**
  - `ca.pub`: Ed25519 Fleet CA public key (all nodes, `0644`).
  - `ca.key`: Ed25519 Fleet CA private key (thick nodes only, `0600 root:marvinos`).
  - `node.json`: This host's identity (`fleet_id`, `node_id`, `name`, `role: thick|thin`, `url`, `collection`, `token`, `cert_sha256`).
  - `roster.json`: Signed fleet directory containing:
    - `payload`: `fleet_id`, monotonic `version`, `updated_at`, `members[]` (`node_id`, `name`, `role`, `url`, `collection`, `cert_sha256`, `cert_pem`, `token_sha256`, `status: active|revoked`, `added_at`, `updated_at`).
    - `signature`: Base64 Ed25519 signature over canonical JSON of `payload`, verifiable by every node via `ca.pub` using `/usr/bin/openssl` (zero extra Python dependencies).
- **Authentication & zero-overhead hot path:**
  - `peer_gateway` verifies incoming bearer tokens in microseconds by comparing `sha256(token)` against active members in the verified, in-memory cached `roster.json` (plus legacy `peers.json` for backward compatibility).
  - Thin nodes never hold `ca.key`, so they can verify roster authenticity without being able to forge rosters or admit peers.
- **Automatic multi-thick TLS trust:**
  - Every thick node publishes its `:8443` certificate PEM & SHA-256 in `roster.json`. Whenever a signed roster is accepted, every node rebuilds `/etc/marvinos/peer-ca.pem` (system roots + all active thick certs) so `httpx` / `QdrantClient` seamlessly trust every thick host in the group.
- **One-step group join & gossip:**
  - `POST /peer/fleet/join` on any thick node redeems a one-time invite code, appends the member to `roster.json`, increments `version`, signs with `ca.key`, broadcasts `POST /peer/fleet/roster` to all other thick nodes, and returns credentials + signed roster to the joiner.
  - Background roster sync (`GET /peer/fleet/roster`) runs every 30s on all nodes so hosts that were offline converge automatically upon return.
  - Revoking a member (`POST /peer/fleet/revoke` or `marvinos-peer fleet revoke <node>`) marks `status: "revoked"`, bumps & signs the roster, and broadcasts fleet-wide.

---

## Pillar 2 — Unified Lightest-Node Router (`FleetRouter`)

- **Expanded `/peer/status` telemetry:**
  - Existing: GPU list (`mem_free_mib`, `util_percent`), `loaded_models`, fair-share `slots`.
  - Added: `cpu_load_1m`, `cpu_cores`, `ram_avail_mb`, `qdrant_ok`, `qdrant_latency_ms`, `whisper_busy`, `tts_busy`, and `replicas: {node_id: {sql_seq, rag_seq}}`.
- **Workload routing (`services/common/marvinos_common/fleet_router.py`):**
  - **Ollama (`text`, `rag`, `vision`, `chat`):** All active thick nodes automatically appear in `peer_links.load_links()` / `resolved_extra_ollama_urls()`. Scored by fair-share capacity, hot model residency (`+40`), free VRAM, GPU utilization, and `429` backoff.
  - **Qdrant Reads:** Thick nodes prefer local Qdrant when healthy; thin clients (or overloaded thick nodes) pick the lightest thick node with the freshest `rag_seq` for the target collection.
  - **Qdrant Writes:** Thick nodes write locally; thin clients write to the lightest healthy thick node, which records the write in `rag_oplog` for async fan-out.
  - **Whisper & TTS:** Routes to the lightest thick node where `whisper_busy`/`tts_busy` is false and GPU/CPU load is lowest (wired into both desktop apps and `services/web_ui/main.py`).
  - **Heavy SQL Offload:** Thin clients can dispatch heavy read queries (e.g. `/duplicates`, fleet-wide search) to the lightest thick node holding their replica.

---

## Pillar 3 — Distributed SQLite Replication (`sqlite_sync`)

- **Schema (`SCHEMA_VERSION = 8` in `db.py`):**
  - Store stable `host_id` in `meta`.
  - Add `sync_seq INTEGER NOT NULL DEFAULT 0` + index on `files` and `visual_entities`, auto-incremented via SQLite triggers on `INSERT`/`UPDATE` (deletes already use `deleted = 1` tombstones).
- **Replica layout on thick nodes:**
  - Authoritative local DB: `/opt/MarvinOS_Data/indexer/fsi.db`
  - Peer replicas: `/opt/MarvinOS_Data/indexer/replicas/<node_id>.db` (WAL mode + FTS5 triggers intact).
- **Sync daemon (`services/fleet_sync/` → `marvinos-fleet-sync.service`):**
  - **Bootstrap:** Consistent online SQLite backup (`conn.backup()`) gzip-streamed over `GET /peer/sync/sql/{node_id}/snapshot` (non-blocking for live writers).
  - **Thin → Thick push:** Thin clients push bounded batches (e.g., 200 rows) to the lightest healthy thick node (`POST /peer/sync/sql/push`), keeping thin-client RAM well within cgroup caps.
  - **Thick ↔ Thick pull:** Every 15s, thick nodes compare `GET /peer/sync/watermarks` and pull missing `sync_seq` ranges (`GET /peer/sync/sql/{node_id}?since_seq=N&limit=500`) for all `node_id`s they don't yet match — so thin-client data pushed to any thick node fans out to all thick nodes.
  - **Hash reuse boost:** `find_text_donor_by_sha256` and `/peer/hash/{sha256}` also check local `replicas/*.db` directly with zero extra network calls.

---

## Pillar 4 — Async Qdrant / RAG Replication (`app_sync`)

- **Per-host collections:** Each host owns `marvinos_<node_id>` (existing `marvinos_files` is aliased/migrated cleanly without re-embedding).
- **Write log (`rag_oplog` in `/opt/MarvinOS_Data/indexer/sync_state.db`):**
  - Recorded on local `rag_indexer` upserts/deletes and on `peer_gateway` `/peer/qdrant/*` writes from thin clients.
- **Sync mechanics (`marvinos-fleet-sync.service`):**
  - **Bootstrap:** Qdrant 1.13 native collection snapshot streamed over `GET /peer/sync/rag/{collection}/snapshot` and restored atomically with `on_disk: true` HNSW + vectors.
  - **Incremental sync:** Pulls changed `doc_id` point batches (`GET /peer/sync/rag/{collection}/deltas?since_seq=N`) and upserts/deletes into local Qdrant.
  - **Conflict model:** Single authoritative owner per `marvinos_<node_id>` collection; last-writer-wins by `(record_version, updated_at)`.

---

## Pillar 5 — Opt-In Fleet Search & Desktop / Web Parity

- **API (`services/file_api/main.py`):**
  - `/search`, `/ask`, `/ask/stream` accept `scope=local|fleet` (default `local`) and optional `hosts=<node_id,...>`.
  - Enforces POSIX user matching and tags results with `host_id` + `host_name`.
  - `/files/{file_id}/content` and `/files/{file_id}/text` accept `host_id` to stream remote files on demand.
- **UI Parity (`desktop/gnome/peer_prefs.py`, `files_app.py`, `chat_app.py`, `services/web_ui/static/index.html`):**
  - Fleet Group management section (Group ID, role, Invite, Join, Revoke, live thick-node telemetry & SQL/RAG sync badges).
  - `This Machine` vs `All Fleet Hosts` search/ask scope toggle with host badges on remote results.

---

## Phased Rollout

1. **Phase 1 — Fleet CA, Signed Roster & Group Join** (`fleet_roster.py`, `peer_links.py`, `peer_gateway/main.py`, `peer_gateway/cli.py`, unit tests)
2. **Phase 2 — Unified Lightest-Node Router** (`fleet_router.py`, expanded `/peer/status`, Ollama + Qdrant + Whisper + TTS routing across all thick nodes)
3. **Phase 3 — SQLite Snapshot & Delta Replication** (`db.py` schema v8, `services/fleet_sync/`, `/peer/sync/sql/*`, thin push + thick pull)
4. **Phase 4 — Async Qdrant Replication** (`rag_oplog`, `/peer/sync/rag/*`, Qdrant snapshot + delta sync, multi-replica reads)
5. **Phase 5 — Opt-In Fleet Search & Desktop/Web UI Parity** (`scope=fleet`, Fleet Group UI in GNOME Files, GNOME Chat, and Web Console)
