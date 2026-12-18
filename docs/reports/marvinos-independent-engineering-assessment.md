# MarvinOS Independent Engineering Assessment

**Date:** 2026-12-12  
**Assessor role:** read-only investigation for review by an independent senior systems architect  
**Scope:** `fitlab-core-main` (AIFS / `marvinos-desktop`) and `MarvinOS` (live ISO)  
**Method:** code and documentation inspection; non-disruptive local runtime probes; unit tests executed in the installed venv; Proxmox e2e report artifacts. **No** code/config/infra changes, restarts, deploys, or disruptive load tests.

**Confidence legend:** high = observed in code or runtime; medium = strong inference from multiple sources; low = incomplete evidence.

**Status tags used below:**  
Implemented and verified · Implemented but not fully verified · Partially implemented · Planned but not implemented · Deferred intentionally · Unknown / unable to verify

---

## 1. Executive assessment

MarvinOS today is a **working native-systemd local-AI stack** on a Debian host, with GNOME Files/Chat clients, a PAM Web Console, file indexing + FTS + Qdrant RAG, multi-GPU Ollama workers, Whisper/TTS, and an authenticated HTTPS peer gateway that can share GPU/RAG services among trusted hosts. On the inspected host (**Blackbox**, `10.9.0.132`), `marvinos.target` is active with the core units running, ~110k indexed files, four Ollama models present, and live GPU load (RTX 3090 near saturation during inspection).

It is **not** yet a coherent, release-hardened “local-AI operating environment” in the installer sense. The ISO tree is still an uncommitted working tree (no git history). Offline installer Wave 3 e2e has **not** produced a passing report in the artifacts reviewed: the most complete offline-ish verify run reached GDM but failed `setup-completed`, plant marker, apt keyring/list, and all model assertions. The AIFS git tree is a feature branch with a large dirty working tree; the **installed** package (`2026.12.12.1712`) lags the built deb (`2026.12.12.1728`) and uncommitted sources.

Distributed compute (product name **Octopus** in this brief; **no `Octopus` string exists in code**) is real as **request routing + fair-share admission across whole-node Ollama endpoints**, not as model sharding. Fleet Group (CA/roster/sync) code exists and `marvinos-fleet-sync` runs, but on Blackbox peer GPU links are **disabled**, remote roster members are **revoked**, and **`ca.key` is absent**—so this host cannot currently act as a roster-signing thick authority.

**Bottom line for the reviewing architect:** strong single-host local-AI product engineering with serious security intentionality (UDS + peercred, token gating, TLS 1.3/PQ defaults, peer bearer auth); fleet/Octopus scheduling is measured and clever for embeddings concurrency but operationally dormant here; installer/offline path is the critical path to “usable OS” and is **not verified green**.

---

## 2. What MarvinOS actually is today

### 2.1 Repository / revision state

| Repo | Branch / HEAD | Working tree |
|---|---|---|
| `fitlab-core-main` | `cursor/installer-sidecar-vision-fixes` @ `225361cd5aa0d3499ea01192a035f1b3ef23229e` | **Dirty:** many modified tracked files + untracked LICENSE/AS-IS, offline-bundle-paths, host_power, rag_concurrency, docs/plans, docs/reports, tests |
| `MarvinOS` | `main` with **no commits yet** (`git rev-parse` → empty history) | Entire tree untracked |

**Installed runtime (Blackbox):** `marvinos-desktop` **2026.12.12.1712**  
**Newest local artifact:** `dist/marvinos-desktop_2026.12.12.1728_amd64.deb`  
**Docs claim Tasks A–E shipped in 1728;** host has not been upgraded to that package in this inspection.

### 2.2 Major components and status

| Component | Location | Status |
|---|---|---|
| GNOME Files / Chat | `desktop/gnome/*.py` | **Implemented and verified** (present; load/power UI in workspace; package may lag) |
| Desktop open-file agent | `desktop_agent/`, `:8765` | **Implemented and verified** (`/health` OK) |
| File API | `services/file_api/`, UDS `/run/marvinos/file-api.sock` | **Implemented and verified** |
| Indexer + inotify | `services/indexer/` | **Implemented and verified** (unit active; monitor.py) |
| RAG indexer | `services/rag_indexer/` | **Implemented and verified** (active) |
| Vision indexer | `services/vision_indexer/` | **Implemented and verified** (active) |
| Ranker / context builder | `:8091` / `:8092` | **Implemented and verified** (listening) |
| Qdrant | `marvinos-qdrant`, `127.0.0.1:6333` | **Implemented and verified** (API key required) |
| Ollama primary + extra GPU | `:11434`, `marvinos-ollama-gpu@11435` | **Implemented and verified** |
| Whisper / TTS | `:9000` / `:8000` | **Implemented and verified** (listening) |
| Peer gateway | `:8443` `0.0.0.0` | **Implemented and verified** |
| Web Console | `services/web_ui/` | **Implemented but not fully verified** (service up; parity gaps remain) |
| Fleet sync | `marvinos-fleet-sync` | **Partially implemented** (service running; roster members revoked; no `ca.key`) |
| FleetRouter | `fleet_router.py` used by file_api/web_ui/rag_indexer | **Implemented but not fully verified** (code wired; live multi-peer routing not exercised—links disabled) |
| Apt-on-Pages | packaging + installed list/keyring | **Implemented and verified** on this host paths; ISO offline e2e failed list/gpg asserts on guest |
| Offline prefer-local | `offline-bundle-paths.sh` + consume sites | **Implemented but not fully verified** (code in tree/1728; offline e2e not green) |
| Calamares ISO | `MarvinOS/` | **Partially implemented**; Wave 3 e2e **in_progress / failing or incomplete** |
| Snapshots UI/engine | plan only | **Deferred intentionally** |
| Full Fleet Cluster plan | `docs/fleet-cluster-plan.md` | **Partially implemented** (pieces landed ahead of the mesh “not done” notes) |
| Docker Compose primary stack | removed | **Obsolete** (`docs/CHANGES.md`) |
| Product name “Octopus” | — | **Unknown in codebase** (no matches); treat as fleet/peer GPU sharing |

### 2.3 Documentation vs reality (selected contradictions)

| Claim | Reality | Confidence |
|---|---|---|
| `docs/fleet-mesh-design.md` “Whisper/TTS/Qdrant still go to single primary”; “Web console Whisper/TTS proxy still uses single legacy token” | `services/web_ui/main.py` proxies whisper/tts via `fleet_router.rank_endpoints`; rag_indexer uses fleet_router | **high** — doc stale |
| Target-host rule: Blackbox = GTX 1080 + GTX 970 | Runtime: GTX 1080 + **RTX 3090** | **high** |
| Installer default LUKS+btrfs | Blackbox `/` is **ext4**, `/boot` **ext2**; not an installer-layout host | **high** |
| Offline ISO ready / Tasks A–E enough for ISO | e2e `20261212-145418` fail=8 including setup-completed + models; later Wave 3 reports truncated mid-Calamares | **high** |
| Three-reboot “worked” (AGENTS narrative for earlier ISOs) | Verified in AGENTS prose for specific builds; **not** verified for current offline Wave 3 artifact set | **medium** |
| Peer fleet active | `peer-links.json`: omen/p100 `enabled: false`, `use_gpu: false`; roster omen/p100/minibox **revoked** | **high** |

---

## 3. Architecture and component relationships

### 3.1 Runtime topology (observed)

```mermaid
flowchart TB
  subgraph desktop [Desktop session]
    Files[GNOME Files]
    Chat[GNOME Chat]
    Agent[desktop-agent :8765]
  end

  subgraph local [Loopback / UDS]
    FileAPI[file-api UDS]
    Ollama1[Ollama :11434]
    Ollama2[Ollama GPU worker :11435]
    Qdrant[Qdrant :6333]
    Whisper[Whisper :9000]
    TTS[TTS :8000]
    Ranker[Ranker :8091]
    Ctx[Context builder :8092]
  end

  subgraph indexers [Background]
    FSIdx[indexer]
    RAGIdx[rag-indexer]
    VisIdx[vision-indexer]
    FleetSync[fleet-sync]
  end

  subgraph edge [LAN edge]
    GW[peer-gateway :8443]
    Web[web console :8443 path]
  end

  Files --> FileAPI
  Chat --> FileAPI
  Web --> FileAPI
  FileAPI --> Ollama1
  FileAPI --> Ollama2
  FileAPI --> Qdrant
  FileAPI --> Ranker
  FileAPI --> Ctx
  FileAPI --> Agent
  FSIdx --> FileAPI
  RAGIdx --> Ollama1
  RAGIdx --> Ollama2
  RAGIdx --> Qdrant
  VisIdx --> Ollama1
  GW --> Ollama1
  GW --> Qdrant
  GW --> Whisper
  GW --> TTS
  FleetSync --> GW
```

### 3.2 Data / request paths (verified)

1. **Files become searchable:** `marvinos-indexer` walks/watchs `MARVINOS_ALLOWED_ROOTS` (here `/home`), writes SQLite `fsi.db` (+ FTS5), queues jobs; `rag-indexer` embeds chunks via Ollama embedding model into Qdrant; `vision-indexer` extracts visual entities.  
2. **Ask/Chat:** File API `/ask` builds retrieval plan, may call context-builder, grounds answers (`ask_grounding.py`), streams via Ollama.  
3. **Peer offload:** Clients call remote `https://peer:8443/peer/ollama|qdrant|whisper|tts` with bearer token; gateway applies fair-share slots and proxies to local loopback services.  
4. **Web:** PAM login → Web UI proxies to File API with local token + identity headers; Whisper/TTS via ranked fleet endpoints.

### 3.3 Important dependencies / failure points

| Dependency | Failure mode |
|---|---|
| NVIDIA driver + Ollama models | No inference / vision / embeddings |
| Qdrant up + API key | RAG path fails (health still reported via file-api) |
| UDS socket perms / `marvinos` group | Desktop clients cannot talk to File API |
| `local-api.token` | Middleware returns 503/401 class errors if missing |
| Peer TLS cert pin + token | Offload fails closed |
| Fair-share 429 | Clients must retry; poor clients spin |
| Indexer pause / rebuild | Search freshness stalls |
| ISO auto-setup exit 10 / phase file | Login held or setup incomplete |

---

## 4. Local-AI capabilities

### 4.1 Ingestion and indexing

| Property | Evidence | Status |
|---|---|---|
| Incremental + watch | `services/indexer/monitor.py` — single-FD inotify + periodic rescan fallback | **Implemented and verified** (code) |
| Recoverable jobs / failed queue | File API models `FailedQueue*`; desktop failed_queue_dialog | **Implemented but not fully verified** |
| Pause / rebuild | Indexer checks `indexing_paused`, `rebuild_requested` | **Implemented and verified** (code) |
| Scale | `fsi.db` ~5.6 GiB, **110 551** non-deleted files (RO sqlite) | **Verified** on Blackbox |
| Multimodal | Vision indexer + VL model `qwen3-vl:4b` present | **Implemented and verified** (models list + unit active) |

### 4.2 Embeddings / models / RAG quality

- Models on host: `qwen2.5:1.5b`, `qwen2.5:7b`, `qwen3-embedding:0.6b`, `qwen3-vl:4b` (`/api/tags`).  
- Setup-time **embedding concurrency benchmark** writes `/etc/marvinos/rag-concurrency.json`: both local GPUs `best_parallel=2` (measured 2026-12-12). Env `MARVINOS_RAG_CONCURRENCY_PER_GPU=2`.  
- Ask grounding and retrieval-plan unit tests exist and largely pass in venv run.  
- **Ask-mode eval report (2026-09)** shows RAG-alone rubric **15/100-scale aggregate weakness**; “both” mode **67**. This is **old** relative to current code—treat as historical signal, not current QA gate. **Status:** retrieval quality **Implemented but not fully verified** for current builds.

### 4.3 Interactive vs background interference

- Bench script stops indexers and sets `gpu-bench.lock` so peer gateway returns 429 during measurement (`gpu_bench.py`, `bench-rag-parallel.py`).  
- Live observation: load1 ~14–15, CPU ~60%, **3090 at ~99% util / ~18 GiB VRAM**—background or interactive GPU work was heavy during assessment. Whether indexing “politely” yields to chat was **not** load-tested (would be disruptive). **Unknown / unable to verify** under controlled contention.

### 4.4 Recovery after reboot

- systemd `Restart=on-failure` on many units; `marvinos.target` groups them.  
- Host currently healthy after prior boots. Full reboot recovery **not** re-tested in this assessment (would violate non-disruptive rule).

---

## 5. Octopus and distributed computing assessment

**Naming:** User brief uses “Octopus.” Code/docs use **fleet**, **peer links**, **peer gateway**, **fair-share**, **FleetRouter**. No `Octopus` identifier found (**high**).

### 5.1 What distributed execution **does** support

| Property | Implementation | Status on Blackbox |
|---|---|---|
| Thin vs thick | `MARVINOS_MODE` thin/full; VRAM ≥12 GiB ⇒ full at setup | Host `full`; GPUs 8 GiB+24 GiB |
| Offer GPU to peers | `peer-gateway` `/peer/ollama` with admission | Gateway up; **no enabled outbound links** |
| Expand aggregate capacity by adding nodes | Additional `/peer/ollama` URLs in ranked list; independent Ollama per host | **Designed**; **not exercised** here |
| Report resources/load | `/peer/status` GPUs, loaded models, fair_share, cpu/ram, rag_concurrency | Code present |
| Schedule by measured performance | `bench-rag-parallel.py` → per-GPU parallel; `fleet.rag_concurrency_for_endpoint`; score by free VRAM, util, hot model (+40), fair-share headroom | Local bench **verified**; cross-host scheduling **not verified** live |
| Queue / avoid overwhelm | Slot accountant + HTTP **429** + Retry-After; batch soft-gate `endpoint_can_accept_batch` | **Implemented** (code) |
| Heterogeneous runtimes/drivers | Each node runs its own Ollama/driver; control plane is HTTPS proxy, not shared CUDA | **Architecturally yes** |
| Auth + encryption | Bearer tokens; TLS (PQ openssl conf); cert fingerprint pinning in links/roster | **Implemented**; peer links disabled |

### 5.2 What it **does not** support (verified absence)

- **No model tensor-parallel / VRAM spanning across GPUs or hosts** (no shard/tensor-parallel code paths found).  
- A “fleet of GPUs” means **many independent inference endpoints**, not one giant GPU.  
- Concurrent multi-peer GPU use on this host is **off** (`use_gpu: false`, `enabled: false`).

### 5.3 Design vs implementation gaps

| Intended (brief / plans) | Finding | Confidence |
|---|---|---|
| Fleet expands as nodes added | Roster exists (`fleet_id=ea9baf7a72d9e1de`, version 12) but peers **revoked**; links disabled | high |
| Scheduler uses bench not only VRAM names | True for **local RAG concurrency**; Ollama chat/generate ranking uses telemetry heuristics, not the embedding bench curve | high |
| Whisper/TTS fleet routing | Code in web_ui uses FleetRouter; mesh doc claims unfinished | high (doc drift) |
| Fleet CA signing | `ca.pub` present; **`ca.key` ABSENT** on Blackbox | high |
| SQL/RAG replication | `db.py` SCHEMA_VERSION 8 + `file_sync_seq`; fleet-sync unit running | Partially implemented; **end-to-end replication health not verified** |
| Scale beyond small fleet | `MAX_FLEET_LINKS=8` + manual extras; no evidence of large-fleet soak tests | medium |

### 5.4 Failure / cancellation / version compatibility

- Failover: `fleet_router.mark_failed` backoff (~15s).  
- Job cancellation / mid-flight abort across peers: **not deeply verified** in this pass.  
- Version compatibility: protocol is HTTP JSON to Ollama-compatible APIs; **no** centralized runtime version negotiation beyond “whatever the peer runs.”

**Verdict:** Octopus-as-implemented is a **credible multi-endpoint GPU offload + admission control plane**, with thoughtful embedding concurrency measurement. It is **not** a distributed training/inference fabric, and on the inspected fleet snapshot it is **administratively idle**.

---

## 6. Security assessment

### 6.1 Verified strengths

| Control | Evidence | Confidence |
|---|---|---|
| File API not on LAN TCP | UDS only; CORS restricted (no `*`) | high |
| Token required for most API | `/system/load` without token → detail “Local API token required” | high |
| Peercred identity | Middleware + `peercred.py`; tests exist | high (code + tests; peercred path not live-traced) |
| LAN services drop root | peer-gateway & web: `User=marvinos`, `NoNewPrivileges`, `ProtectSystem=strict` (`test_systemd_drop_root.py`) | high |
| Ollama/Qdrant bind loopback | `ss` shows `127.0.0.1:11434/11435/6333` | high |
| Peer TLS keys group-restricted | `peer-tls/key.pem` `0640 root:marvinos` | high |
| Secrets store abstraction | `/etc/marvinos/secrets/` token files | high |
| Join SSRF tests | `test_join_ssrf.py` present | Implemented; collection needs package path |
| Intentional root File API | Documented for DAC + SMART caps; unit test encodes expectation | high |

### 6.2 Design weaknesses / risks

1. **Peer gateway binds `0.0.0.0:8443`** (`MARVINOS_PEER_BIND` default). Security depends on token + TLS + LAN trust. **Accepted architectural risk** for a home-lab peer product; dangerous if exposed to WAN.  
2. **File API as root with broad capabilities** (`CAP_DAC_READ_SEARCH`, `CAP_SYS_ADMIN`, `CAP_SYS_RAWIO`). Mitigated by UDS + token + optional path ACL (`MARVINOS_ENFORCE_USER_ACCESS=true`). Compromised local client/`marvinos` group member + token ⇒ powerful read surface. **Design weakness / accepted tradeoff.**  
3. **Many indexer/TTS/Whisper units still `User=root`.** Larger blast radius if those processes are compromised.  
4. **Unit test `test_peer_links` failed** because `token_for_url` resolved a **real-looking production token** for `omen.marvinos.online` despite temp registry + `tok-omen` upsert—`secrets_store` path not fully isolated. **Verified test isolation defect**; implies tests can interact with live secret naming. Do not treat as remote exploit by itself.  
5. **Fleet `ca.key` missing** while `ca.pub`/roster remain: roster updates cannot be signed locally; trust story partially broken.  
6. **LUKS/Tang:** product installer targets encrypted roots; **this host is not LUKS**. At-rest encryption for production MarvinOS installs depends on installer path—not present on Blackbox.  
7. **Web session key / PAM:** web runs as `marvinos` + `shadow`—necessary for PAM; classic risk if web process compromised.

### 6.3 Attack scenarios (realistic)

| Scenario | Impact | Class |
|---|---|---|
| LAN attacker without token hits `:8443` | Should fail auth | Intended |
| Stolen peer bearer token | Use remote Ollama/Qdrant/Whisper/TTS within fair-share | Critical if token leaked |
| Local user in `marvinos` group + token file readable | Full File API as enforced principal | Accepted local trust |
| Compromised root indexer | Full host | Classic |
| Malicious peer (trusted) | Exhaust GPU via admitted work; read shared collections as allowed | Trust-boundary of “trusted peers” |
| SSRF via join URL | Mitigated in tests/code paths—**not re-audited line-by-line here** | Needs focused review |

### 6.4 Classification

- **Verified vulnerabilities:** none claimed as exploitable RCE/auth bypass without credentials in this pass.  
- **Design weaknesses:** root-heavy workers; LAN `:8443`; secrets coupling in tests.  
- **Accepted risks:** trusted-peer model; home/lab not internet-hardened (`readme.MD`).  
- **Unevaluable without more testing:** TOFU first-pair UX abuse, web session fixation, full ACL matrix, peer gateway auth fuzzing.

---

## 7. Installation and lifecycle assessment

### 7.1 Two-layer install (verified by design + AGENTS)

1. Calamares → Debian + staged `marvinos-desktop`.  
2. `marvinos-auto-setup` three-reboot → `marvinos-setup` (driver, stack, models).

### 7.2 Offline / plant

- AIFS prefer-local + Tasks A–E marked done for deb **1728** (AGENTS + ISO plan).  
- ISO `stage-offline-bundle` layout present under `vendor/offline/` (multi-GB assets).  
- **E2E evidence against readiness:**

| Report | Result |
|---|---|
| `e2e-report-20261212-145418` (ISO `…194032`) | Calamares OK, GDM reached, **fail=8**: no `setup-completed`, no offline plant marker, no apt list/gpg, **all models missing** |
| `e2e-report-20261212-182117` / `182703` (ISO `…231409`) | Truncated at Calamares phase; **no completion** in artifact |

So: **offline end-state is not verified.** “GDM reached” ≠ “MarvinOS setup completed.”

### 7.3 Three-reboot failure modes (analysis; not re-tested)

| Event | Likely behavior (from code/AGENTS) | Confidence |
|---|---|---|
| Power loss mid-driver | Phase/NEED flags; may stuck or Finish Setup | medium |
| `marvinos-setup` exit 10 | Should schedule reboot; historical bugs around swallowed 10 / TERM | high (fixed in AIFS narrative; depends on staged deb) |
| Unexpected reboot mid-second phase | Signal handler clears/advances phase; risk of `needs-setup` without completed marker | medium |
| Login without setup-completed | Observed in e2e 145418 (GDM with failed asserts)—**bad UX / incomplete stack** | high |

### 7.4 Upgrades vs clean install

- Apt Pages live; package seeds list/keyring.  
- Upgrades `try-restart` target; full setup only on markers (`docs/CHANGES.md`).  
- Blackbox is an **upgraded/lived-in** host (ext4, snaps, dual GPU change)—**not** representative of clean ISO layout.

### 7.5 Licenses / branding

- `license.conf` has four required + optional notices (**code verified**).  
- Wave 2 plan marks branding/CREDITS done; Wave 3 e2e not green to confirm on installed system.

---

## 8. Performance and resource efficiency

### 8.1 Observed (Blackbox, during assessment)

| Metric | Value |
|---|---|
| CPU | Ryzen 9 5950X; ~61–68% busy; load1 ~14–15 |
| RAM | ~32 GiB used / 63 GiB |
| GPU0 1080 | ~7–13% util; ~6.5 GiB / 8 GiB; ~50 W |
| GPU1 3090 | **~99% util**; ~18 GiB / 24 GiB; ~340 W |
| Est. host power API | ~481 W estimated (`host_power` RAPL + nvidia-smi + class estimates) |
| RAG bench | parallel 2 on both local Ollama URLs; ~65–67 chunks/s peak recorded |
| Index DB | 5.6 GiB SQLite |

### 8.2 Interpretation

- System can drive a 3090 hard while serving the stack—**capacity exists**.  
- High load1 with saturated GPU suggests either intentional heavy inference or indexer/embed pressure; **not** isolated.  
- Concurrency caps (`RAG_CONCURRENCY_PER_GPU=2`, `PEER_SLOTS_RAG=4`) show intent to protect GPUs.  
- **No recommendation to buy hardware**—bottleneck identity not proven beyond “3090 was busy.”

### 8.3 Optimization opportunities (theoretical vs measured)

| Item | Type |
|---|---|
| Root/index workers CPU impact under load1 15 | **Needs measurement** |
| SQLite 5.6 GiB growth / vacuum / replica I/O | **Needs measurement** |
| Fleet status TTL 4s chatty peers | Theoretical |
| Hot-model sticky scoring (+40) | Implemented; good for latency |

---

## 9. Reliability and test coverage

### 9.1 Unit tests (executed this assessment)

```text
/opt/marvinos/native/.venv/bin/python -m pytest services/common/tests/
→ 143 passed, 1 failed (test_peer_links.py::test_two_links_have_independent_tokens)
```

- Failure mode: secrets resolution not isolated from host secret naming for omen URL.  
- System python without venv/httpx cannot collect several modules—**CI must use project venv**.

### 9.2 Coverage map

| Area | Tests present? | Live verification |
|---|---|---|
| ACL / peercred / local auth / secrets | Yes | Unit mostly pass |
| Fleet router / roster / sync / peer links | Yes | 1 fail; fleet dormant |
| GPU bench helpers | Yes | JSON on disk verified |
| Ask grounding / retrieval | Yes | Pass in run |
| Host power / rag remap | Yes (untracked in git status) | API power JSON verified |
| ISO e2e | Scripts + reports | **Latest complete offline verify failed**; newer runs incomplete |
| Security regression as suite | Partial | Not a dedicated red-team pass |
| Snapshot backup/restore | None (deferred) | N/A |

### 9.3 Logging / health

- File API `/health` OK with ollama+qdrant flags.  
- Auto-setup logs documented under `/var/log/marvinos-auto-setup*.log` (ISO path).  
- Drive health / ops dialogs exist in desktop.

### 9.4 Snapshots

**Deferred intentionally** — `docs/plans/snapshot-implementation.md`. No backup/restore product yet. Blackbox filesystem would gray-out Snapshots (non-btrfs) even if UI shipped.

---

## 10. User experience and product maturity

**Coherent pieces:** systemd target; GNOME apps; Web Console; Connection/Fleet prefs; failed queue; ops insights; estimated power on load line (workspace + web static).  

**Still “kit of parts”:**  
- ISO experience unfinished/unverified offline.  
- Fleet UI exists while fleet administratively empty/revoked.  
- Web still labels **“Connection…”** while snapshot plan wants **“GPU / Peers…”**; Snapshots button absent (deferred)—parity rule not yet applied for that rename.  
- Lived-in Blackbox ≠ installer-branded MarvinOS desktop experience.  
- Ask quality historically weak on RAG-only (eval report).  
- Admin often still needs `marvinos-setup`, peer CLI, journalctl for real failures.

**Distinctive:** measured RAG concurrency per GPU; fair-share peer admission; UDS+peercred local API; PQ TLS defaults; desktop/web dual clients over one File API; ISO aiming at offline air-gap install of a full AI stack.

---

## 11. Technical debt and architectural risks

1. **ISO ↔ AIFS coupling** — deb pin, exit 10, offline layout, license texts must stay synchronized; ISO git has no commits (process risk).  
2. **Dirty AIFS branch vs installed 1712 vs deb 1728** — three realities.  
3. **Stale fleet-mesh design doc** vs FleetRouter usage.  
4. **Target-host GPU inventory drift** (970→3090).  
5. **Root-centric workers** vs hardened gateway/web.  
6. **Secrets store global default path** breaks test isolation and risks cross-talk.  
7. **Fleet CA key absence** / revoked members — half-migrated Fleet Group.  
8. **Large SQLite + sync_seq** — replication ambition increases DB complexity.  
9. **file_api monolith** (`main.py` enormous) — high change risk.  
10. **E2E flaky/incomplete** — automation cannot yet gate releases.

---

## 12. Prioritized recommendations

### Critical

| # | Problem | Evidence | Impact | Direction | Blocks ISO release? |
|---|---|---|---|---|---|
| C1 | Offline/setup completion not proven | e2e 145418 fail=8; Wave 3 reports incomplete | Users get login without stack/models | Finish Wave 3 offline e2e to green on deb ≥1728; assert setup-completed + plant + models | **Yes** |
| C2 | Three-reboot can surface GDM without setup-completed | Same e2e | False “success” | Hold/finish-setup UX until marker; verify wait-for-setup policy | **Yes** |

### High

| # | Problem | Evidence | Impact | Direction | Blocks ISO? |
|---|---|---|---|---|---|
| H1 | Version skew installed vs shipped | 1712 vs 1728 + dirty tree | ISO pins wrong semantics | Commit/publish 1728+; restage ISO; upgrade test hosts deliberately | Soft-blocks quality |
| H2 | Fleet trust half-broken on Blackbox | no `ca.key`; revoked peers; links disabled | Octopus inert / confusing | Either restore CA ops runbook or document single-node mode; don’t claim fleet-ready | No (ISO) |
| H3 | peer_links/secrets test isolation | 1 failed unit test hitting real token resolution | CI lies; risk of secret clobber | Monkeypatch secrets dir in all peer_links tests; fix resolve precedence | No |
| H4 | Update stale mesh design doc | web_ui FleetRouter vs “not done” list | Agents re-implement or mis-prioritize | Refresh doc to match code | No |

### Medium

| # | Problem | Evidence | Impact | Direction | Blocks ISO? |
|---|---|---|---|---|---|
| M1 | Root indexers/whisper/tts | unit files | Blast radius | Gradual least-privilege where DAC allows | No |
| M2 | Ask RAG quality | Sep 2026 eval weak RAG | User trust | Re-run eval on current stack; fix routing | No |
| M3 | Web “Connection…” rename / Snapshots | parity rule + deferred plan | Future drift | When snapshots scheduled; keep parity | No (deferred OK) |
| M4 | MarvinOS git history empty | `git` status | Irreproducible ISO | Initialize proper version control / tags matching ISO names | Process |

### Low

| # | Problem | Evidence | Impact | Direction | Blocks ISO? |
|---|---|---|---|---|---|
| L1 | FastAPI `on_event` deprecation | pytest warnings | Future break | Lifespan handlers | No |
| L2 | Power estimate accuracy | class estimates for RAM/disk | UX only | Label already “Est.” | No |
| L3 | Target-host doc GPU list | 970 vs 3090 | Ops confusion | Update inventory | No |

**Respect deferral:** do **not** start snapshots until installer baseline + LUKS peers exist.

---

## 13. Release readiness

| Track | Readiness | Notes |
|---|---|---|
| Single-host AIFS on lived-in Debian | **Usable lab software** | Demonstrated on Blackbox |
| Public “reliable local-AI OS” via ISO offline | **Not ready** | Wave 3 e2e not green |
| Octopus multi-host GPU mesh | **Code ready / ops not ready** here | Disabled links, revoked roster, missing ca.key |
| Apt upgrade channel | **Ready** (Pages) | Separate from offline first-boot |
| Snapshot/DR product | **Not started** (deferred) | Correct call |

**ISO release gate recommendation:** require one offline e2e report with `exit=0`, `setup-completed`, plant marker, models present, four licenses accepted, installer removed, branding checks—and pin the exact deb version in the ISO filename/metadata.

---

## 14. Questions and uncertainties requiring human input

1. Is **“Octopus”** an official product name for fleet GPU sharing, or an external codename? (Absent from code.)  
2. Why is **`ca.key` missing** on Blackbox while roster/ca.pub remain? Intentional thin-CA move, accidental deletion, or never provisioned after migration?  
3. Are omen/p100 **intentionally revoked**, or is this fleet damage needing repair before Octopus demos?  
4. Should Wave 3 e2e runs **182117/182703** still be considered in-flight on Proxmox, or abandoned?  
5. Approval for **disruptive** tests later: reboot recovery matrix; GPU contention chat-vs-index; peer failover with links enabled; security fuzz of `:8443`.  
6. Confirm whether Blackbox’s **3090** is permanent (update target-host inventory).  
7. Is the empty-commit **MarvinOS** git state intentional (local-only), or should it be published for the reviewing architect?

---

## Appendix A — Evidence index (paths)

- Runtime: `systemctl` marvinos units; `ss`; `nvidia-smi`; `/etc/marvinos/*`; UDS health; `/system/load` with token  
- Fleet: `peer_links.py`, `fleet.py`, `fleet_router.py`, `peer_gateway/main.py`, `gpu_bench.py`, `bench-rag-parallel.py`  
- Security: `file_api` middleware; `native/systemd/*.service`; `test_systemd_drop_root.py`  
- Install: `MarvinOS/AGENTS.md`, `license.conf`, e2e reports under `MarvinOS/out/`  
- Plans: `offline_iso_full_bundle_e81971d4.plan.md`, `docs/plans/snapshot-implementation.md`  
- Tests: `services/common/tests/` — **143 pass / 1 fail** in `/opt/marvinos/native/.venv`

## Appendix B — Status rollup (selected)

| Item | Classification |
|---|---|
| Native systemd AI stack | Implemented and verified |
| Desktop + Web clients | Implemented but not fully verified (parity/rename gaps) |
| Index/RAG/Vision/ASR/TTS | Implemented and verified (presence); quality partially verified |
| Fair-share peer GPU proxy | Implemented but not fully verified (dormant fleet) |
| Embedding concurrency bench | Implemented and verified |
| Model sharding across GPUs | Planned but not implemented (not in design as such) |
| Offline ISO complete setup | Partially implemented — **e2e failed / incomplete** |
| Snapshots | Deferred intentionally |
| Fleet Cluster full vision | Partially implemented |
| Octopus name in code | Unknown / absent |

---

*End of independent engineering assessment. No system state was intentionally modified by this investigation; unit tests ran in-process against isolated tempdirs except where secrets resolution escaped isolation as noted.*
