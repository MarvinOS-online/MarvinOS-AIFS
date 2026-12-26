# Plan: fleet hardening order

**Status:** Plan for owner review. Do not implement until accepted.  
**Saved:** 2026-12-24  
**Scope:** Peer gateway authorization, model and index proxies, fleet search, hash reuse, snapshot receive and restore, fleet enrollment, and the LAN exposure of ports 8443 and 8444.  
**Not in scope:** New listen ports, factory reset, LAN share, removing fleet search or offload, or separately encrypting snapshot payloads.

This plan follows the 2026-12-24 security review. Fleet membership is intentional trust. The goal is to keep search, thin-client offload, replica sync, hash reuse, and snapshot send working, while reducing what one compromised member can do to another.

## 1. Why the order matters

Close authorization holes before narrowing proxies, and narrow data leaving a host before adding restore friction. Disk caps can land after restore policy, because a hostile snapshot is already on disk once receive succeeds. Enrollment and root-key handling protect membership itself. LAN restriction is last because the current phase-one firewall rule leaves 8443 and 8444 open to the LAN.

Do not start a later step by depending on a hole an earlier step is supposed to close. Do not implement step 7 under the current LAN rule.

| Order | Change | Why this position |
|---|---|---|
| 1 | Fix sync authorization, including pairwise tokens and replica writes | A pairwise token can currently pass the thick-member check and pull index databases |
| 2 | Allow-list Ollama, Qdrant, Whisper, and TTS proxy paths, and keep collection checks on every Qdrant request | Any authenticated peer can reach model, index, speech, and voice admin operations |
| 3 | Limit fleet search and hash lookup without dropping fields Files already shows | Members can read file metadata beyond the search the user asked for |
| 4 | Treat received snapshots as untrusted until a local administrator trusts them | A member can place restorable system content on another host |
| 5 | Cap snapshot uploads while they stream, using free space and the receiver’s space cap | The gateway writes the whole upload before apply checks the disk |
| 6 | Keep the fleet root key sealed, revoke after token theft, and keep fingerprint checks on by default | Membership and revocation depend on that key and on certificate pins |
| 7 | Limit 8443 and 8444 to known fleet or administrator addresses | This reduces LAN password and join attempts, and it conflicts with the current open-LAN rule |

## 2. Current function the hardening must preserve

These paths are live today. A hardening change that breaks one of them is a regression, not a security win.

| Function | Who needs it | Current path |
|---|---|---|
| Thin SQL replica push | Thin fleet members | `GET /peer/sync/watermarks`, then `POST /peer/sync/sql/push` for the caller’s own node |
| Thick replica pull | Thick fleet members | Watermarks, SQL delta, SQL snapshot, RAG deltas, RAG scroll, RAG snapshot |
| Thin-client and remote-worker inference | Pairwise peers and fleet members | `/peer/ollama` generate, chat, embeddings, tags, and process list |
| Remote indexing | Thin clients writing to a provider | Qdrant `readyz`, collection GET/PUT/PATCH, point upsert/delete/scroll/search on the caller’s collection |
| Fleet file search | Files and Chat **All fleet hosts** | Local replica FTS on a thick host, or `GET /peer/fleet/search` from a thin client |
| Fleet RAG search | Files search | Qdrant search of the caller’s own collection names, including `marvinos_{node_id}` on a remote gateway |
| Hash reuse | Indexers on linked hosts | `GET /peer/hash/{sha256}` returning summaries, fact cards, vision text, and embeddings |
| Voice offload | Thin clients | Whisper `/asr`, `/health`, `/speaker/*`; TTS `/health`, `/v1/voices`, `/v1/audio/speech` |
| Snapshot send and receive | Fleet members with LUKS receivers | Full and incremental send; receive requires fleet token, ML-KEM TLS, and LUKS |
| Snapshot restore | Local administrator, including live rescue | Received copies are restorable today, including single-file restore except `/proc`, `/sys`, `/dev`, `/run` |
| Pairwise GPU offload | Hosts paired through `peers.json` and not yet in a Fleet Group | Ollama, Qdrant, Whisper, TTS, and hash lookup with a pairwise token |
| Web Console from the LAN | A person on another LAN machine | Port 8444, Linux login |
| Join and pair | A host that is not yet a member | Unauthenticated `/peer/health`, `/peer/fleet/join`, `/peer/pair` with a one-time code |

Constraints that stay in force:

- Do not add listen ports. Peer gateway stays **8443**. Web Console stays **8444**. Local services stay on loopback.
- Phase one firewall leaves 8443 and 8444 open to anybody on the LAN. AIFS does not add a fleet-only listen rule until the owner and ISO change that rule.
- Snapshots are not separately encrypted. At rest they rely on LUKS on `/`. In transit they rely on fleet TLS. `/boot` and the ESP stay unencrypted on disk; their archives sit on the LUKS root.
- A fleet member still cannot delete a snapshot on another host, change that host’s retention, or start a restore there.

## 3. Corrections to the first hardening list

The first list is the right sequence, and three items would break current function if applied as written.

1. **Do not require a thick fleet member for every sync route.** Thin members must keep watermark reads and their own SQL push. Thick-only on every sync route stops thin replica sync and then stops fleet search of thin-client files.
2. **Do not strip fleet-search fields Files already displays.** Path, filename, type, size, times, summary, fact card, tags, hash, score, and host name are the result list. The safer change is to stop treating caller-supplied `user=` as authority.
3. **Do not drop hash payloads that indexers reuse.** Removing summaries, fact cards, vision text, or embeddings forces GPU recompute. Keep the payloads. Limit who may ask, and keep paths out of the response.

Two more corrections belong in the plan:

- **Trust first use is already off by default.** Join requires a fingerprint unless the unsafe checkbox is used. Step 6 is about keeping that default, deciding whether the checkbox stays, and keeping the root key sealed.
- **Whisper and TTS belong in the proxy allow-list.** They were named in the review and left out of the first numbered proxy step. Leaving them fully open keeps a member able to enroll speaker prints and spend GPU on speech.

## 4. Step 1 — sync authorization

### Current behavior

`_require_thick_peer` rejects a fleet member whose role is not thick. A pairwise peer record has no `fleet_auth` flag, so the same check lets that token through. SQL delta, SQL snapshot, RAG deltas, RAG scroll, and RAG snapshot use that check. Any authenticated peer, including a thin member and a pairwise peer, can read watermarks for every local database and replica, including row counts and sizes.

SQL push authenticates any peer. A thin caller may push only its own node id. A caller whose role is thick may push rows into another node’s replica. Pairwise records have no role, so they are treated as thin for push. Thick members normally pull; they do not need to push.

Thin push reads watermarks on first contact with a gateway, including failover, and uses only its own node’s cursor.

### Change

- Require a fleet token on every `/peer/sync/*` route. Refuse pairwise tokens there.
- Let a thin fleet member read watermarks and push only its own SQL replica.
- Let a thick fleet member pull SQL and RAG sync data, and read the watermarks thick sync uses to choose a source.
- Refuse SQL push from a thick member into another node’s replica.
- On watermarks, give a thin member only its own SQL cursor. Do not return every replica’s size to a thin caller.
- Keep loopback access with the local API token, so local services can still inspect sync state.

### Why this reduces risk

A stolen or leftover pairwise token should not download another machine’s index database. A thin member should not learn every replica’s size, and should not write another member’s replica. A thick member should not be able to plant search rows under another node’s identity through push.

### Function that must keep working

- Thin clients push their index to a thick host, including the first push after failover.
- Thick hosts pull each other’s replicas for fleet search.
- RAG replica sync between thick hosts, including bootstrap from scroll or snapshot.
- Local File API and fleet-sync on the same host.

### Negative consequences

- A host that is paired only through the old pairwise flow, and is not in the Fleet Group, loses replica sync. GPU offload can continue if that token is still accepted on Ollama, Qdrant, Whisper, and TTS. Fleet search from that host stops receiving replica updates. Files on that host disappear from other machines’ fleet results once the last replica goes stale.
- If thin watermark reads are removed entirely, a thin client that fails over to another thick host can restart from the wrong cursor. Fleet search can miss rows or replay old rows until the next full catch-up.
- If thin clients still receive every replica watermark, the authorization fix is incomplete. If they receive none, failover push breaks. The thin response has to keep the caller’s own cursor.
- Rejecting thick SQL push is safe only while no current sync path uses thick-to-thick push. Today thick hosts pull. A later relay design would need a new rule.
- Mixed versions during rollout are uneven. An old thick host still accepts a pairwise token on sync. A new thick host refuses it. Fleet search then depends on which host the thin client reaches.
- Pairwise hosts that currently call `/peer/fleet/search` through a linked gateway also lose that search if search later requires fleet membership. Step 1 itself should not silently change search, but the same pairwise cleanup will affect it.

### Mitigation

Keep pairwise GPU, Qdrant, Whisper, TTS, and hash reuse in this step. Remove only sync rights. Show a clear Files status when a pairwise peer is connected and replica sync is unavailable. Test thin failover: push to thick A, stop A, push to thick B, and confirm the second host’s watermark is used.

### Check before shipping

- Thin fleet token: watermarks and own push succeed; SQL delta, SQL snapshot, and RAG sync return 403.
- Thick fleet token: pull routes succeed; push into another node id returns 403.
- Pairwise token: every sync route returns 403; Ollama and Qdrant still work.
- Local loopback with the local API token still works.

## 5. Step 2 — proxy allow-lists

### Current behavior

Any authenticated peer can call any Ollama path through `/peer/ollama`. Fair-share applies only to generate, chat, embed, and embeddings. Pull, copy, create, and delete are forwarded.

The Qdrant proxy checks a collection name only when the path matches `collections/<name>`. Other Qdrant paths are forwarded with this host’s Qdrant key. A thick fleet member may read and write any `marvinos_*` collection. Any fleet member may read or search any `marvinos_*` collection. A pairwise peer may use only its assigned collection.

Whisper and TTS are fully proxied to any authenticated peer, including speaker enroll.

Current clients need a smaller set:

- Ollama: `GET /api/tags`, `GET /api/ps`, `POST /api/embeddings`, `POST /api/chat`, `POST /api/generate`. The gateway already treats `/api/embed` as a GPU path; include it if a client is shown to call it.
- Qdrant: `GET /readyz`; `GET`, `PUT`, and `PATCH` on `collections/{allowed}`; `PUT` points; `POST` points/delete, points/scroll, and points/search. Count and query can stay on the read list if a live client uses them.
- Whisper: `GET /health`, `POST /asr`, `GET /speaker/status`, `POST /speaker/identify`. Speaker enroll is used from Chat and the Web Console against the local Whisper URL. A thin client that enrolls through a provider proxy needs `POST /speaker/enroll` kept, with a tighter rule if enroll should stay local.
- TTS: `GET /health`, `GET /v1/voices`, `POST /v1/audio/speech`.

Fleet RAG replication writes to local Qdrant after pull. It does not need a thick member to write another collection through the public Qdrant proxy. File API search asks a remote gateway for the caller’s own collection names. File API health does the same.

### Change

- Proxy only the Ollama, Qdrant, Whisper, and TTS calls listed above.
- Refuse Ollama pull, push, copy, create, delete, and any other model-admin path.
- Apply the Qdrant collection check to every Qdrant path. Refuse paths that do not name an allowed collection, including collection list, cluster, aliases, and snapshot admin paths.
- Limit writes to the caller’s own collection. Keep replica copy on the dedicated sync routes from step 1.
- Allow a fleet member to read or search another `marvinos_*` collection only if a current client path needs that read. Current File API search does not.
- Keep pairwise peers on their assigned collection, as they are today.
- Log refused paths for a trial period, then enforce the list.

### Why this reduces risk

A member can currently fill the provider disk with models, delete models, send prompts outside fair-share accounting on unlisted paths, write or delete another collection, and call Qdrant operations that never hit the collection check. Speech enroll on a provider lets a member add a voice print on that host.

### Function that must keep working

- Thin-client and remote-worker chat, embeddings, and generation.
- RAG indexer collection create, on-disk patch, upsert, delete, search, and scroll against the provider.
- File API readiness checks against `readyz` and `collections/{name}`.
- Model list checks through `/api/tags`, including probes of a remote Ollama URL that is actually a peer proxy.
- Thin-client speech recognition and spoken replies.
- Voice training and speaker identify when those calls go through the provider.

### Negative consequences

- Any client that still calls an unlisted Ollama path stops working. `/api/show` is the most likely miss. If a worker uses it to confirm a model, that worker fails until the path is added.
- Refusing remote `pull` means a provider no longer downloads a missing model because a peer asked. The provider administrator must pull models locally. Thin clients that depended on the provider fetching a model on demand see generation or embedding errors until that model is present.
- Refusing remote model delete removes a way to free provider disk from another machine. Disk cleanup stays local.
- A too-narrow Qdrant allow-list breaks collection creation on first index, the on-disk `PATCH` that sets vectors to disk, or filtered search. RAG then falls back or fails. First index of a new thin client is the path most likely to hit `PUT collections/{name}`.
- If `/readyz` is omitted, File API health marks the remote Qdrant down even while search still works.
- If fleet members lose read access to other collections on the proxy, any unused or future search path that queried those collections through the gateway stops returning remote vector hits. Local fleet RAG on a thick host uses collections already synced onto that host. Confirm both paths before removing cross-collection reads.
- Stopping thick members from writing another collection through the proxy is safe for current fleet-sync, which writes locally. It would break a client that still upserts a replica collection through `/peer/qdrant`.
- Pairwise peers already cannot write another collection. Tightening them further is unnecessary if their own collection still accepts create, patch, upsert, delete, scroll, and search.
- If speaker enroll is removed from the proxy, a thin client cannot train a voice print on the provider. If enroll stays open, a member can add or replace a speaker name on that provider. Identify stays available either way.
- Whisper and TTS allow-lists that omit `/health` break provider ranking and readiness, even if `/asr` and `/v1/audio/speech` still work.
- A log-only trial that never switches to enforcement leaves the hole open. Enforcement without the trial will surface missed paths as production failures.

### Mitigation

Record refused paths on a provider and a thin client during normal Files search, Chat, indexing, and voice use. Add a path only after a real client is shown to need it. Keep model pull as a local administrator action. Keep Files and Web Console in the same trial, because both probe remote endpoints.

### Check before shipping

- Thin client: index a file, search, Ask, transcribe, and speak a reply against the provider.
- Provider: `/api/tags` and `/api/ps` still succeed through the proxy; `/api/pull` and `/api/delete` fail.
- Qdrant: create, patch, upsert, search, scroll, and delete on the caller’s collection succeed; a write to another collection fails; `/collections` without a name fails.
- Pairwise peer: own collection still works; sync stays refused from step 1.

## 6. Step 3 — fleet search and hash lookup

### Current behavior

Fleet file search returns path, filename, type, size, times, summary, fact card, tags, content type, status, hash, score, and host. Thick hosts search local replica databases. Thin clients call `GET /peer/fleet/search` on a ranked gateway, including a pairwise link.

The `user=` query value is chosen by the caller. The receiver filters `/home/{user}/` only when that value is present. An empty `user=` returns hits from every home. File API sends the local username only when `enforce_user_access` is on. A member can omit the value or send another username.

Hash lookup authenticates any peer. The caller proves possession of a file by supplying its SHA-256. The response has no path. It can include summary, tags, fact card, vision description, and chunk embeddings. Lookup searches the local index and replica databases, and it can return another user’s derived data when the hash matches.

### Change

- Keep every fleet-search field Files already displays.
- Stop treating caller-supplied `user=` as authority. The receiving host applies its own sharing rule. The searching host may still send the local username as a hint.
- Decide one home rule and use it on both local replica search and `/peer/fleet/search`:
  - same account name on each host, or
  - a configured share list, or
  - all indexed paths on that fleet, which is a product choice and a larger disclosure.
- Keep hash lookup for authenticated members that are allowed to index against that host.
- Keep summaries, fact cards, vision text, and embeddings in the hash response.
- Do not add file paths to the hash response.
- Search replica databases for hash reuse only when that reuse is an accepted fleet behavior. If reuse should stay inside one host’s own files, search only the local index.

### Why this reduces risk

A member can currently ask for another user’s home, or omit the filter and read every home the thick host has indexed or replicated. Hash lookup is narrower because it needs the hash, and it still returns document-derived text and embeddings for any matching file on that host or in its replicas.

### Function that must keep working

- Files and Chat **All fleet hosts** search, including summaries used in the result list and in Ask context.
- Thin-client fleet search through a thick host.
- Indexers skipping GPU work when a peer already processed the same file hash.
- Users who have the same account name on each fleet machine.

### Negative consequences

- Fleet search today assumes the same username on each host. If two machines use different account names for the same person, a stricter receiver rule hides files the user can open on the other machine.
- If the receiver ignores the username and returns every indexed path, fleet search shows other users’ filenames and summaries to any member.
- If the receiver requires a matching local account and the remote account name differs, a shared household fleet looks empty even though the files are indexed.
- If hash lookup is limited to the caller’s own files, two users who have the same file on different hosts lose GPU reuse. Indexing gets slower and uses more GPU time.
- If hash lookup stays open across users, a member who knows a file hash can still read the summary, fact card, and embeddings for that file. The hash is the proof of possession. That is weaker than a path check, and it is the current design.
- If hash lookup stops searching replica databases, a thin client or thick host can miss a reuse hit that currently comes from another member’s replica stored on the provider. The indexer then recomputes.
- Removing summaries or fact cards from fleet hits would make fleet results thinner than local results. Ask answers built from those hits would get worse.
- Binding `user=` only on `/peer/fleet/search` and leaving local replica search unchanged would make thin-client results and thick-host results disagree.

### Mitigation

Document the chosen home rule in Files and the Web Console. Keep hash reuse, and treat a known hash as permission to reuse derived data, not as permission to learn the path. Do not strip fields the Files result list already displays. Change local replica search and the gateway search route in the same slice.

### Check before shipping

- Same username on two hosts: fleet search still returns the other host’s home files.
- Different usernames: results match the chosen rule, and the UI says why a remote home is hidden.
- Empty or forged `user=` does not widen the result set.
- A known shared file hash still skips GPU work.
- An unknown hash still falls back to local or remote compute.

## 7. Step 4 — untrusted received snapshots

### Current behavior

Any fleet member can upload a snapshot tar. Receive requires a fleet token, ML-KEM TLS, LUKS on the receiver, and btrfs. Apply checks checksums, tar path safety, and free space, then runs `btrfs receive`. The stored generation is marked `received` and `received_from`. Restore does not distinguish received copies from local ones. A local administrator can restore a received snapshot, including from the live ISO rescue command, and can restore a single file onto the live system except under `/proc`, `/sys`, `/dev`, and `/run`.

The peer cannot start that restore. The risk is an administrator restoring attacker-controlled content, including a full system restore after reboot. Snapshots are not separately encrypted. A received copy on a LUKS host is covered by that host’s disk encryption while the disk is locked. After unlock, the copy is readable as ordinary snapshot data. The firmware bundle can include a LUKS header backup from the source machine.

### Change

- Mark every received snapshot untrusted.
- Refuse full system restore of an untrusted snapshot.
- Refuse file restore from an untrusted snapshot onto the live system. Browsing can stay available so an administrator can inspect the copy.
- Make trust a local administrator action on the receiving host. The sending host cannot mark its own upload trusted.
- Store the trust record on the receiver, outside the uploaded manifest.
- Keep local snapshots created on this machine trusted.
- Make live rescue refuse an untrusted copy, and say that the copy must be trusted on the installed system first. If rescue must work while the installed system is down, add an explicit rescue trust step that writes the local trust record. Do not invent a second restore procedure.
- Update Files and the Web Console together. Both currently offer **Restore selected…** for a received row.

### Why this reduces risk

Checksums prove the tar matches what the sender wrote. They do not prove the sender’s machine was healthy. An untrusted restore can replace the running system with another member’s files, or copy a hostile file onto a live path.

### Function that must keep working

- Snapshot send and receive, including incremental send after a full baseline.
- Restore of snapshots this machine created.
- Disaster recovery from a copy stored on a peer, after a local administrator accepts that copy.
- Live rescue of a trusted copy.
- Listing, browsing, and deleting received copies on the receiving host.

### Negative consequences

- Recovery from a peer copy gains an extra step. After a disk failure, the administrator must trust the received snapshot before restore. If that step is missed, rescue looks broken.
- If rescue ignores the trusted flag, the hardening does not apply on the recovery path. If rescue requires the flag and the flag cannot be set on the live system, peer-copy rescue fails.
- Refusing all file restore from untrusted snapshots blocks pulling one known file back from a peer copy.
- Allowing file restore from an untrusted snapshot onto a home directory is still a way to place attacker-controlled files on the live system. Browse-until-trust is safer and less convenient.
- A trust flag stored only in the snapshot manifest can be rewritten if the uploaded payload controls that manifest.
- Users may trust a snapshot without inspecting it, which restores the old risk under a new click.
- Incremental chains need a rule: trusting one generation does not trust its parent or child unless the administrator trusts each one, or trusts the whole chain in one action. A partial trust rule can make restore fail after the trust click.
- The sending host still cannot delete the remote copy. Trust does not add remote delete. Administrators who expected send to imply remote control still have to delete on the receiver.
- LUKS still protects the received copy only while the disk is locked. Trust policy does not add snapshot encryption. A stolen unlocked disk, or a local administrator account, can still read the copy.

### Mitigation

Put **Trust this received copy** on the Snapshots dialog in Files and the Web Console, with a warning that restore can replace the running system. Keep the trust record on the receiver. Make untrusted restore fail with that same instruction. Document that peer-copy rescue needs a trusted copy.

### Check before shipping

- Receive succeeds and the copy appears as untrusted.
- Restore and file restore of that copy fail until trust.
- After local trust, restore works and still takes a safety snapshot.
- A local snapshot created on this machine restores without a trust click.
- Rescue of an untrusted copy fails with the trust instruction.
- The sending host still cannot restore or delete the remote copy.

## 8. Step 5 — snapshot upload limits

### Current behavior

The gateway creates `/var/lib/marvinos/snapshot-incoming` and writes the request body to a tar with no size check while streaming. Apply later refuses the tar if it is larger than free space on `/`. Receive capability refuses a new copy when the snapshot store is already at its space cap, default 25 percent of the volume. A sender can still fill the incoming directory before apply runs. The space cap is checked against the store, not against the growing upload. Apply also needs extra space for staging and `btrfs receive`.

SQL index snapshots already have a 256 MiB cap. Snapshot transfer has no equivalent stream cap.

### Change

- While a snapshot upload is streaming, stop and delete the partial file when it exceeds the lower of free space and remaining snapshot-cap budget, with a reserve for the live system.
- Keep the existing checks for LUKS, fleet membership, ML-KEM, checksums, and tar path safety.
- Apply the same budget before `btrfs receive` writes the generation into the snapshot store.
- Return a clear error the Snapshots dialog can show.
- Do not use a fixed size that ignores the receiver’s disk.

### Why this reduces risk

A member can currently fill the incoming directory, and can fill the snapshot store up to the cap with copies the receiver did not ask to keep beyond retention. The live system shares that disk.

### Function that must keep working

- Full and incremental snapshot send between LUKS fleet members.
- The first full baseline to a new peer, which is the large transfer.
- Scheduled snapshot send.
- Receive of `/boot` and ESP archives, which are always full and travel with the root send.

### Negative consequences

- A full send of a large root can be bigger than a compressed estimate. A tight cap aborts a legitimate backup.
- Free space on `/` is not the same as free space inside the snapshot store after `btrfs receive`. A check that uses only one of those numbers can still fill the disk, or can refuse a send that would have fit.
- Incoming files and the live root share `/`. A cap that watches only the snapshot store can still fill the disk during upload. A cap that watches only free space can accept a copy that later exceeds the snapshot budget.
- Incremental sends are smaller. A cap that allows only incrementals breaks the first copy to a new peer.
- Aborting mid-upload leaves a partial incoming file if cleanup fails. The next receive then starts with less free space.
- The sender currently learns about refusal after the peer responds. A mid-stream abort must still return a clear error, or Files shows a generic send failure.
- A reserve that is too large refuses sends on a nearly full but still usable disk. A reserve that is too small lets receive succeed and then leaves the live system short of space for logs, indexes, and the next safety snapshot.
- Parallel receives are not a current user action. If two members send at once, each stream must count the other’s partial file, or both can pass a check that only one would have passed.

### Mitigation

Use the lower of free space and remaining snapshot cap, with a small live-system reserve. Count bytes already sitting in the incoming directory. Delete partial uploads on abort and on apply failure. Show the refusal reason in the Snapshots progress text. Keep the first full send as a supported case on a disk that has room under the cap.

### Check before shipping

- A full send that fits succeeds.
- A send that would exceed free space or the cap is refused before the disk fills, and the partial file is gone.
- An incremental send after a successful full still works.
- Files and the Web Console show the refusal reason.

## 9. Step 6 — root key and enrollment

### Current behavior

The fleet root private key is ceremony-only. After `marvinos-peer fleet root seal`, ordinary thick nodes can serve the fleet and cannot enroll or revoke until the root is unlocked from a backup. Join and revoke already fail when the root is sealed.

Invite and pairing codes are one-time, short-lived, and rate-limited per client address. Join and pair require a certificate fingerprint unless the caller sets **Trust first use**. That checkbox is off by default in Files, the Web Console, and the CLI. Pairwise pairing still exists beside Fleet Group join.

A stolen member token stays valid until some thick host unlocks the root and revokes the member. Sealing the root does not revoke a token by itself.

`/peer/health` is unauthenticated and returns hostname, certificate fingerprint, fleet id, and node id. That is useful for join and also tells a LAN caller that the host is a fleet member.

### Change

- Leave the fleet root key sealed during normal operation. Unlock it only to invite, enroll, or revoke, then seal it again.
- Keep invite and pairing codes one-time and short-lived.
- Keep fingerprint checks on by default.
- Decide whether **Trust first use** stays as an unsafe escape hatch or is removed.
- After a suspected token theft, unlock the root, revoke the member, and seal the root again.
- Keep pairwise pairing until every client that still needs GPU offload has joined the Fleet Group, and apply the same fingerprint rule to pairwise join.
- Leave `/peer/health` reachable for join. Do not add new fields to that unauthenticated response.

### Why this reduces risk

If the root key stays unlocked on a thick host, compromise of that host becomes compromise of membership. The attacker can enroll, revoke, and publish a signed roster. Trust-first-use skips the pin and lets a machine join with a certificate it controls. A stolen token remains a member until revoke.

### Function that must keep working

- Day-to-day fleet search, offload, sync, and snapshot send, which use the signed roster and member tokens.
- Adding or removing a machine, as an administrator ceremony.
- Pairwise thin-client bring-up where Fleet Group join is not yet done.
- Join from a host that can reach 8443 and has the invite code and fingerprint.

### Negative consequences

- Invite and revoke stop working until someone with the root backup unlocks it. If the backup is missing, the fleet cannot add or remove members.
- Sealing the root does not revoke an already stolen member token. Until revoke, the stolen token still works for every right that member still has after steps 1 through 5.
- Requiring a fingerprint makes join fail when the user copies the code and skips the fingerprint. That is the intended stop against a machine-in-the-middle join.
- Removing **Trust first use** breaks a join path used when the fingerprint was not copied. Leaving the checkbox keeps that unsafe path one click away.
- Pairwise pairing keeps old thin-client setups working and keeps a second enrollment path. Removing pairwise before those clients join the Fleet Group cuts off their GPU, Qdrant, Whisper, and TTS.
- An administrator who unlocks the root and forgets to seal it leaves the key on that host.
- DHCP address changes do not break enrollment by themselves. They do break a later LAN allow-list, which is step 7.
- Unauthenticated health still identifies the host on the LAN. Hiding fleet id and node id would make casual join diagnostics worse, and would not stop a caller who already has the address.

### Mitigation

Files and the Web Console should say when the root is sealed and that invite or revoke needs an unlock. Keep the root backup off the fleet machines. Keep fingerprint fields next to the invite and pairing codes. Do not remove pairwise pairing in this step unless every client has joined the Fleet Group.

### Check before shipping

- With the root sealed, search, offload, sync, and snapshot send still work.
- Invite and revoke fail with the unlock instruction.
- After unlock, invite and revoke work, and seal can be applied again.
- Join without a fingerprint fails unless the owner has kept and deliberately used trust-first-use.
- A revoked member token fails on the next peer call.

## 10. Step 7 — LAN restriction

### Current behavior

The peer gateway binds `0.0.0.0:8443`. The Web Console binds `0.0.0.0:8444` and uses Linux passwords. Phase one policy leaves both ports open to anybody on the LAN. A stranger on the LAN can read `/peer/health` and try join or pairing codes. Useful peer APIs still need a token. A fleet machine that can reach 8444 can try the same password attack as any other LAN host. A successful console login acts as that Linux user.

### Change

Only after the owner and the ISO firewall policy allow it, accept 8443 and 8444 only from known fleet addresses or administrator addresses.

Until that policy changes, leave both ports open on the LAN.

This step does not belong to AIFS alone. ISO owns the installer firewall. The umbrella port contract has to change with it. Changing only one host leaves the others open.

### Why this reduces risk

An open LAN port lets any local machine probe health, guess join codes until the rate limit, and try Web Console passwords. Token auth still protects the useful peer APIs. The open port is the remaining door for those guesses and for console login attempts.

### Function that must keep working

- Thin clients reaching a provider on 8443.
- Fleet members sending snapshots and syncing on 8443.
- A person opening the Web Console on 8444 from another machine on the LAN, if that use stays in the product.
- Join from a new host that is on the LAN and not yet a member.
- Hosts whose DHCP address changes. Hosts with `*.marvinos.online` names are still DHCP-assigned.

### Negative consequences

- A phone or laptop on the LAN that is not on the allow-list loses the Web Console.
- DHCP address changes lock out a fleet member until the allow-list is updated.
- A thin client that is on the LAN but not yet enrolled cannot reach join on 8443 if the allow-list contains only current members.
- Snapshot send and fleet sync fail closed when a peer’s address is missing from the list. The error looks like the peer is down.
- An allow-list built from roster URLs fails when a member’s advertised URL and current address differ.
- Closing 8444 and leaving 8443 open still leaves join and token use on the LAN. Closing 8443 and leaving 8444 open still leaves the console password door.
- A local-only bind would break every remote thin client and every remote console session. Loopback is not a substitute for fleet traffic.
- Implementing this in AIFS while ISO still opens the ports produces a host that disagrees with the installer and with the published phase-one rule.

### Mitigation

Do not implement this step under the current phase-one rule. If it is accepted later, allow-list by current fleet address and a separate administrator list, keep a local console path for repair, and update the umbrella port contract and the ISO firewall together. Prefer DNS names in operator docs, and refresh the allow-list when a DHCP address changes.

## 11. Combined effect on current functioning

Each step is meant to be survivable on its own. Together they change how the fleet feels to use.

- **More administrator ceremony.** Invite, revoke, model pull, snapshot trust, and later firewall updates become explicit local actions. Day-to-day search and offload can stay automatic.
- **Pairwise hosts become second-class.** They can keep GPU offload if steps 1 and 2 leave that path open. They lose replica sync, and they lose fleet search if search later requires fleet membership. A mixed pairwise and Fleet Group lab will see uneven results.
- **Thin clients stay dependent on provider policy.** Model pull, speaker enroll, Qdrant collection create, and watermark reads all happen on the provider. A provider that is patched ahead of the thin client can refuse a call the older client still makes.
- **Fleet search becomes less surprising and sometimes less complete.** Binding the home filter stops a caller from asking for another user’s files. It also hides remote files when account names differ.
- **Indexing can get slower.** Any hash-reuse cut forces embeddings, summaries, and vision work to run again.
- **Peer-copy disaster recovery gets slower and more explicit.** The copy can still be stored. Restore waits for local trust. Rescue needs the same rule.
- **Large snapshot sends become easier to refuse.** That protects the receiver’s disk. It also fails a legitimate first full copy when the receiver is close to its cap or free-space reserve.
- **A sealed fleet is safer and harder to repair.** Search and snapshots continue. Membership changes wait for the root backup.
- **LAN lockdown, if later accepted, trades remote convenience for a smaller local attack surface.** Console use from another machine and join from a new address both need a place on the allow-list.
- **Hardening does not encrypt snapshots.** Received copies remain plaintext inside the unlocked LUKS filesystem. A trusted restore is still a restore of another machine’s data.
- **Hardening does not stop a still-valid member token from using the rights that remain.** After these steps, a compromised member can still search what the fleet shares, use models, write its own collection, and upload a snapshot. Revocation remains the stop for a stolen token.

## 12. What this plan does not change

- Fleet members can still use each other’s models and search the indexes the sharing rule allows. That is the product.
- A member still cannot delete a snapshot on another host, change that host’s retention, override an existing remote snapshot id, or start a restore there.
- Local snapshot restore of this machine’s own snapshots stays available.
- No new port is added.
- Snapshot payloads stay unencrypted beyond LUKS at rest and TLS in transit.
- OCR, QR, LAN share, and factory reset stay out of this plan.

## 13. Suggested implementation slices

Implement one slice at a time. Install and check each slice on a provider and a thin client before the next slice. Check a pairwise-only host if one remains.

1. Sync authorization and tests for thin push, thin failover watermarks, thick pull, thick push refusal, and pairwise sync refusal.
2. Proxy allow-lists, with a log-only trial, then enforcement. Include Whisper and TTS.
3. Fleet search home rule on local replica search and `/peer/fleet/search`, without removing result fields. Keep hash payloads.
4. Received-snapshot trust in File API, Files, Web Console, and rescue.
5. Streaming upload cap, incoming-directory accounting, and partial-file cleanup.
6. Sealed-root messaging, fingerprint default, and the trust-first-use decision.
7. LAN restriction only after the owner changes the firewall rule.

Each slice that changes Files must change the Web Console in the same slice. Setup is required only if a slice changes systemd units, bind addresses, or firewall rules. Ordinary gateway code updates need the package install and a service restart, then reopen Files and refresh the Web Console.

## 14. Decisions for the owner

1. Should pairwise peers keep GPU, Qdrant, Whisper, TTS, and hash reuse after they lose replica sync?
2. Should remote model pull stay forbidden, even when the provider is missing a model a thin client needs?
3. Should fleet home search require the same username on every host, use a share list, or show every indexed path?
4. Should hash reuse keep searching replica databases and other users’ matching hashes?
5. Should an untrusted received snapshot allow browse only, or also single-file restore?
6. Should speaker enroll stay available through the provider proxy?
7. Should **Trust first use** be removed, or only stay off by default?
8. Should 8443 and 8444 stay open to the whole LAN, as they are now?
9. Should unauthenticated `/peer/health` keep returning fleet id and node id?
