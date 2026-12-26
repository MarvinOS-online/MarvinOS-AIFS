# Plan: fleet hardening step 1 — sync authorization

**Status:** Implemented locally on 2026-12-24. Not published as a GitHub Release.  
**Saved:** 2026-12-24  
**Parent plan:** [`fleet-hardening.md`](fleet-hardening.md)  
**Scope:** Peer gateway `/peer/sync/*` authorization only.  
**Not in this step:** Ollama/Qdrant/Whisper/TTS allow-lists, fleet search `user=` binding, hash lookup, snapshot trust, upload caps, root-key ceremony, LAN firewall.

This is a pre-release change. There is no backwards-compatibility requirement for legacy pairwise hosts on sync routes.

Decision for this step:

- Every `/peer/sync/*` route requires a **fleet host token**. Full stop.
- Pairwise `peers.json` fallback is not accepted on sync routes.
- Watermarks use that same fleet-token check, then branch on role: a thin caller gets only its own cursor; a thick caller gets the full replica map.
- Pairwise tokens may remain valid on GPU offload proxy routes until step 2. Sync must not accept them.

## 1. Current code

All of this lives in `services/peer_gateway/main.py`.

`_authenticate_peer` accepts a fleet roster token first, then falls back to pairwise `peers.json`. Pairwise records have no `fleet_auth` flag and no role.

`_require_thick_peer` is used by SQL delta, SQL snapshot, RAG deltas, RAG scroll, and RAG snapshot:

- Loopback plus the local API token is treated as thick.
- A remote caller is passed through `_authenticate_peer`.
- The function rejects only when `fleet_auth` is set **and** role is not thick.
- A pairwise token therefore passes the thick check and can pull index databases.

`GET /peer/sync/watermarks` uses loopback plus the local API token, or `_authenticate_peer`. Any accepted caller receives every local database and replica: `seq`, `after_id`, `rows`, `size_bytes`, plus the `marvinos_*` RAG map.

`POST /peer/sync/sql/push` uses `_authenticate_peer` only. There is no loopback local-API-token path today. A thin caller may push only its own `node_id`. A caller whose role is thick may push into another node’s replica. Pairwise records have no role, so push treats them as thin.

Fleet-sync clients already send fleet tokens:

- Thin push reads watermarks with the ranked gateway token, then uses only `sql[my_nid].seq` and `sql[my_nid].after_id`.
- Thick pull uses `my_fleet_token()` for watermarks, SQL delta/snapshot, and RAG sync.
- Official fleet-sync does not run unless the host is a Fleet Group member.

There is no existing peer-gateway sync authorization test. `services/common/tests/test_fleet_sync.py` covers SQLite replica apply, not gateway auth.

## 2. Target authorization matrix

| Caller | Watermarks | SQL push | SQL delta/snapshot | RAG deltas/scroll/snapshot |
|---|---|---|---|---|
| No token | 401 | 401 | 401 | 401 |
| Pairwise token | 403 | 403 | 403 | 403 |
| Thin fleet token | 200, own cursor only | 200 for own `node_id` only | 403 | 403 |
| Thick fleet token | 200, full replica map | 403 | 200 | 200 |
| Loopback + local API token | 200, full replica map | keep or add local thick behavior; see below | 200 as local thick | 200 as local thick |

Loopback plus the local API token stays, matching `fleet-hardening.md`. Local services are not pairwise fallback.

Thick SQL push into another node’s replica is refused, as already specified in `fleet-hardening.md` step 1. Current thick fleet-sync pulls; it does not push. Thin own-node push stays.

## 3. Code changes in `services/peer_gateway/main.py`

### 3.1 One fleet-token helper

Replace `_require_thick_peer` and the looser watermark/push checks with helpers that never call the pairwise half of `_authenticate_peer`.

Suggested shape:

- `_require_fleet_sync_peer(request)`  
  - Loopback: require the local API token and return a local thick identity.  
  - Otherwise: read the bearer token, call `fleet_roster.authenticate_fleet_token` only.  
  - Missing token: 401.  
  - Pairwise or unknown token: 403.  
  - Success: return the fleet member record, including `fleet_auth`, `role`, and `peer_id`/`node_id`.

- `_require_thick_fleet_sync_peer(request)`  
  - Call `_require_fleet_sync_peer`.  
  - If role is not thick, 403.

Do not leave `_require_thick_peer` in place with a tighter inner check if any sync route still calls `_authenticate_peer`. Every sync handler must use the new helper.

`_authenticate_peer` itself stays for step 2 proxy routes.

### 3.2 Route wiring

| Route | New check |
|---|---|
| `GET /peer/sync/watermarks` | `_require_fleet_sync_peer` |
| `POST /peer/sync/sql/push` | `_require_fleet_sync_peer` |
| `GET /peer/sync/sql/{node_id}/delta` | `_require_thick_fleet_sync_peer` |
| `GET /peer/sync/sql/{node_id}/snapshot` | `_require_thick_fleet_sync_peer` |
| `GET /peer/sync/rag/{collection}/deltas` | `_require_thick_fleet_sync_peer` |
| `GET /peer/sync/rag/{collection}/scroll` | `_require_thick_fleet_sync_peer` |
| `GET /peer/sync/rag/{collection}/snapshot` | `_require_thick_fleet_sync_peer` |

### 3.3 Watermark response narrowing

After fleet auth:

- Thick caller, or loopback local thick: keep the current full body (`node_id`, `hostname`, full `sql` map, full `rag` map, `time`). Thick fleet-sync uses every replica cursor and size to choose a pull source.
- Thin caller: return only that caller’s SQL cursor. Use the authenticated `node_id`/`peer_id`, not a query parameter. Include `sql[caller_nid].seq` and `sql[caller_nid].after_id`. If this host has no replica for that node yet, return zeros so failover can start cleanly. Do not return other nodes’ replicas, the receiver’s own authoritative index, replica sizes, or the RAG map.

Thin fleet-sync already reads only `sql[my_nid]`, so a narrowed body remains compatible. Returning the full map to a thin caller would leave the watermark leak in place.

### 3.4 SQL push after fleet auth

- Require a thin fleet role for push. A thick fleet member gets 403, including push of its own node id. Thick hosts pull.
- Thin caller may push only its own `node_id`.
- Keep the 500-row batch limit and the refusal to overwrite the receiver’s local authoritative DB.
- Pairwise callers never reach this handler.

### 3.5 What this step does not change

- `/peer/ollama`, `/peer/qdrant`, `/peer/whisper`, `/peer/tts`, `/peer/hash`, `/peer/fleet/search`, `/peer/status`, roster routes.
- Snapshot receive, which already requires a fleet token.
- Fleet-sync client code, unless a test proves the narrowed thin watermark body is missing `seq`/`after_id`.
- Listen ports, bind addresses, systemd units.

## 4. Pairwise fallback removal on sync

`_authenticate_peer` may keep pairwise fallback for GPU offload proxy routes in this step. Sync routes must not call it.

A pairwise-only token that still works for `/peer/ollama` or `/peer/qdrant` must receive 403 on every `/peer/sync/*` route.

A host that is both pairwise-paired and a Fleet Group member succeeds on sync only when it presents the fleet host token. Official fleet-sync already does that for members.

No compatibility shim, feature flag, or “pairwise thick” exception is required for this pre-release step.

## 5. Tests

Add gateway authorization tests. There is no current peer-gateway TestClient suite, so add one, for example `services/common/tests/test_peer_sync_auth.py`, with a temporary roster, pairwise `peers.json`, and local API token.

Required cases:

1. **Pairwise-only token rejected on every sync route.**  
   For watermarks, SQL push, SQL delta, SQL snapshot, RAG deltas, RAG scroll, and RAG snapshot: pairwise token returns 403. The same token still reaches a proxy route such as `/peer/status` or `/peer/ollama` if those remain on `_authenticate_peer`.

2. **Thin versus thick watermark responses differ.**  
   Seed the receiver with its own index and at least one other replica. Thin fleet token: response `sql` contains only the thin caller’s node id, with `seq` and `after_id`. Thick fleet token: response `sql` contains the local node and the other replica, and `rag` is present.

3. Thin fleet token: own SQL push succeeds; push for another `node_id` returns 403; SQL delta, SQL snapshot, and all RAG sync routes return 403.

4. Thick fleet token: SQL delta/snapshot and RAG sync succeed when the data exists; SQL push returns 403.

5. Missing token on a sync route returns 401.

6. Loopback with the local API token can still read the full watermark map.

7. Existing `test_fleet_sync.py` replica-apply tests stay green. They do not replace the gateway auth tests.

Manual check after install, from `fleet-hardening.md`:

- Thin fleet member: watermarks and own push succeed; pull routes 403.
- Thick fleet member: pull succeeds; push 403.
- Pairwise token: every sync route 403; Ollama and Qdrant still work in this step.
- Thin failover: push to thick A, stop A, push to thick B, and confirm B’s own-node watermark is used.

## 6. Rollout order inside this change

Land the change so Fleet Group sync keeps working while the gateway restarts.

1. **Add the tests first, against the current gateway.** Confirm the pairwise thick-check hole and the full thin watermark body fail the new assertions. Do not ship that red state.

2. **Change the gateway helpers and all seven sync routes in one commit.** Do not deploy a half-wired gateway where watermarks require a fleet token but pull routes still use `_require_thick_peer`, or the reverse.

3. **Keep thin watermark fields `sql[node].seq` and `after_id` in the same commit as the auth change.** If auth lands first and the thin body later omits those fields, failover push starts at zero or misses the cursor.

4. **Restart `marvinos-peer-gateway` on each thick host, then confirm fleet-sync.** Thin clients do not host the gateway. Upgrade thick receivers first. A new thick host with the fleet-token rule still accepts current thin and thick fleet-sync clients, because those clients already send fleet tokens.

5. **Upgrade remaining thick hosts next.** Mixed versions are acceptable for Fleet Group members: an old thick host still accepts pairwise sync, a new one refuses it. Official member sync continues on both.

6. **Do not change fleet-sync, Files, or the Web Console in this step** unless the thin watermark contract test fails.

7. **Package and install.** This is gateway code under `/opt/marvinos`. Rebuild the `.deb` when the code lands. Setup is not required unless units or bind addresses change. Restart the peer gateway and fleet-sync, then confirm `/peer/health` and a thin push plus a thick pull.

No new listen port. No ISO firewall change.

## 7. Negative consequences and what breaks during implementation

**Pairwise-only sync stops.** Any caller that still presents a pairwise token to `/peer/sync/*` gets 403. Official pairwise-only hosts already do not run fleet-sync, because that daemon requires Fleet Group membership. The practical break is leftover tokens, scripts, or a mixed host that ranks a pairwise-only URL after fleet gateways fail. GPU offload on that pairwise token can continue until step 2.

**A thin watermark body that is too narrow breaks failover.** If the thin response omits the caller’s own `seq`/`after_id`, `_thin_cursor_for_gateway` treats the miss as zeros or, if the route 403s, also starts from zero after swallowing the error. The client then replays its index. If push still works, catch-up is slow. If push also fails, the thick replica freezes and fleet search of that thin client goes stale.

**A thin watermark body that is still full leaves the leak.** The authorization change is incomplete if thin callers still see every replica size and the RAG map.

**Thick pull breaks if the helper rejects thick tokens or loopback.** If `_require_thick_fleet_sync_peer` checks role incorrectly, omen/p100-style thick sync stops. Existing replica files remain; fleet search serves stale copies until pull recovers.

**SQL push currently has no loopback local-token path.** Adding fleet-only auth without a loopback exception can break a local caller that pushed with a peer token on 127.0.0.1. Official thin push is remote HTTPS to a thick gateway, so production thin push is unaffected if fleet tokens work.

**Refusing thick SQL push is safe only while thick fleet-sync keeps pulling.** A future relay that pushed replica rows from one thick host to another would 403.

**Mid-deploy mixed gateways.** During a rolling thick upgrade, pairwise sync works only against hosts that have not yet restarted onto the new gateway. Fleet member sync continues on both old and new hosts. Search results can differ if a client is still using a pairwise token.

**RAG and SQL can drift if only some pull routes are updated.** Wire every sync route in the same change.

**Gateway restart drops in-flight sync.** Fleet-sync retries on the next interval, about 15 seconds. A push or snapshot pull in flight fails and retries. Files does not currently show “replica sync refused.”

**Step 1 does not close fleet search, hash lookup, proxies, or snapshots.** A pairwise token can still call `/peer/fleet/search` and the proxy routes until later steps. Search looking “fine” after this step does not mean replica sync still accepts pairwise tokens.

**Stolen thick fleet token still pulls indexes.** This step stops pairwise impersonation, thin over-read of watermarks, and thick replica push. Revoking a compromised thick member remains step 6.

## 8. Done when

- Every `/peer/sync/*` route rejects pairwise tokens and accepts only a fleet host token, or loopback with the local API token.
- Thin watermarks return only the caller’s cursor.
- Thick watermarks still return the full replica map.
- Thin own-node push works; thin pull and thick push return 403.
- Tests in section 5 pass.
- A thin fleet client and two thick fleet members still sync after the gateway restart.
- `fleet-hardening.md` remains the parent order; this file is the step 1 implementation plan only.
