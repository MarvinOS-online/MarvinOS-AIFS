const API_BASE = "/file-api";

const els = {
  form: document.getElementById("search-form"),
  query: document.getElementById("query"),
  mode: document.getElementById("mode"),
  rank: document.getElementById("rank"),
  results: document.getElementById("results"),
  resultsMeta: document.getElementById("results-meta"),
  detail: document.getElementById("detail"),
  status: document.getElementById("status-pill"),
  progressPanel: document.querySelector(".progress-panel"),
  progressLabel: document.getElementById("progress-label"),
  progressPct: document.getElementById("progress-pct"),
  progressBar: document.getElementById("progress-bar"),
  progressFill: document.getElementById("progress-fill"),
  progressDetail: document.getElementById("progress-detail"),
  hostLoadPill: document.getElementById("host-load-pill"),
  askForm: document.getElementById("ask-form"),
  askQuestion: document.getElementById("ask-question"),
  askMode: document.getElementById("ask-mode"),
  askBtn: document.getElementById("ask-btn"),
  askClearBtn: document.getElementById("ask-clear-btn"),
  askSearchAgain: document.getElementById("ask-search-again"),
  askStatus: document.getElementById("ask-status"),
  askSteps: document.getElementById("ask-steps"),
  askStepsFill: document.getElementById("ask-steps-fill"),
  askStepsLabel: document.getElementById("ask-steps-label"),
  askChatScroll: document.getElementById("ask-chat-scroll"),
  askChatBlock: document.getElementById("ask-chat-block"),
  askConversation: document.getElementById("ask-conversation"),
  askAnswer: document.getElementById("ask-answer"),
  askContextWrap: document.getElementById("ask-context-wrap"),
  askContextChars: document.getElementById("ask-context-chars"),
  askContextBody: document.getElementById("ask-context-body"),
  askContextCopy: document.getElementById("ask-context-copy"),
  askSources: document.getElementById("ask-sources"),
  askSourcesMeta: document.getElementById("ask-sources-meta"),
};

let desktopAgentUrl = "http://127.0.0.1:8765";
let osIdentity = null; // {uid, user, gids[]} from desktop agent /whoami
let currentResults = [];
let selectedIndex = -1;
let askHistory = [];
let askSelectedPaths = [];
let askLastSources = [];
let askAssembledContext = "";

async function ensureOsIdentity() {
  if (osIdentity) return osIdentity;
  try {
    const res = await fetch(`${desktopAgentUrl}/whoami`);
    if (!res.ok) return null;
    const data = await res.json();
    if (data && data.uid != null && data.user) {
      osIdentity = {
        uid: data.uid,
        user: data.user,
        gids: Array.isArray(data.gids) ? data.gids : [],
      };
    }
  } catch (_) {
    osIdentity = null;
  }
  return osIdentity;
}

function identityHeaders() {
  if (!osIdentity) return {};
  return {
    "X-MarvinOS-Uid": String(osIdentity.uid),
    "X-MarvinOS-User": String(osIdentity.user),
    "X-MarvinOS-Gids": (osIdentity.gids || []).join(","),
  };
}

async function apiFetch(url, options = {}) {
  await ensureOsIdentity();
  const headers = {
    ...(options.headers || {}),
    ...identityHeaders(),
  };
  return fetch(url, { ...options, headers });
}

function identityQuery() {
  if (!osIdentity) return "";
  const q = new URLSearchParams({
    marvinos_uid: String(osIdentity.uid),
    marvinos_user: String(osIdentity.user),
    marvinos_gids: (osIdentity.gids || []).join(","),
  });
  return q.toString();
}

function fileContentUrl(fileId) {
  const id = encodeURIComponent(fileId);
  const iq = identityQuery();
  return iq
    ? `${API_BASE}/files/${id}/content?${iq}`
    : `${API_BASE}/files/${id}/content`;
}

function toast(message) {
  let el = document.querySelector(".toast");
  if (!el) {
    el = document.createElement("div");
    el.className = "toast";
    document.body.appendChild(el);
  }
  el.textContent = message;
  el.classList.add("show");
  setTimeout(() => el.classList.remove("show"), 2800);
}

function formatBytes(n) {
  if (n == null) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function formatEta(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return null;
  if (seconds < 45) return "under a minute";
  if (seconds < 3600) {
    const m = Math.max(1, Math.round(seconds / 60));
    return `~${m} min`;
  }
  if (seconds < 86400) {
    const h = Math.floor(seconds / 3600);
    const m = Math.round((seconds % 3600) / 60);
    return m > 0 ? `~${h}h ${m}m` : `~${h}h`;
  }
  const d = Math.floor(seconds / 86400);
  const h = Math.round((seconds % 86400) / 3600);
  if (d >= 14) return `~${d}+ days`;
  return h > 0 ? `~${d}d ${h}h` : `~${d}d`;
}

function updateProgress(status) {
  const waiting = Number(status.files_waiting ?? status.pending_jobs ?? 0);
  const done = Number(status.files_done ?? 0);
  const progress = Number(status.progress_percent ?? 100);
  const waitingPct = Number(status.waiting_percent ?? 0);
  const totalFiles = Number(status.total_files ?? 0);
  const visionWaiting = Number(status.vision_waiting ?? 0);
  const ragWaiting = Number(status.rag_waiting ?? 0);
  const pendingJobs = Number(status.pending_jobs ?? 0);
  const pendingStatus = Number(status.files_pending_status ?? 0);
  const etaLabel = formatEta(status.eta_seconds);
  const rate = status.index_rate_per_minute;

  els.progressFill.style.width = `${Math.max(0, Math.min(100, progress))}%`;
  els.progressBar.setAttribute("aria-valuenow", String(Math.round(progress)));

  if (waiting > 0) {
    els.progressPanel.classList.add("is-waiting");
    const stages = status.progress_stages || {};
    if (Number(stages.vision_started || 0) > 0) {
      els.progressLabel.textContent = "Vision in progress";
    } else if (Number(stages.index_started || 0) > 0) {
      els.progressLabel.textContent = "Indexing in progress";
    } else if (Number(status.vision_waiting || 0) > 0) {
      els.progressLabel.textContent = "Waiting for vision";
    } else {
      els.progressLabel.textContent = "Indexing in progress";
    }
    els.progressPct.textContent = etaLabel
      ? `${progress.toFixed(1)}% · ${etaLabel} left`
      : `${progress.toFixed(1)}% · estimating…`;
    const rateBit =
      rate != null && rate > 0 ? ` · ${Number(rate).toFixed(1)}/min` : "";
    const visionBit = visionWaiting > 0 ? ` · ${visionWaiting} vision` : "";
    const ragBit = ragWaiting > 0 ? ` · ${ragWaiting} RAG` : "";
    const jobBit = pendingJobs > 0 ? ` · ${pendingJobs} jobs` : "";
    const startedBit =
      Number(stages.index_started || 0) + Number(stages.vision_started || 0) > 0
        ? ` · ${Number(stages.index_started || 0) + Number(stages.vision_started || 0)} started`
        : "";
    els.progressDetail.textContent =
      `${waiting} waiting (${waitingPct.toFixed(1)}%) · ${done} complete · ${totalFiles} in index${startedBit}${visionBit}${ragBit}${jobBit}${rateBit}`;
  } else if (ragWaiting > 0) {
    // File/vision index can be 100% while RAG embeddings are still catching up
    // (often the real GPU load after the progress bar looks idle).
    els.progressPanel.classList.add("is-waiting");
    els.progressLabel.textContent = "RAG embedding in progress";
    els.progressPct.textContent = `${progress.toFixed(1)}% indexed · ${ragWaiting} RAG left`;
    els.progressDetail.textContent =
      `0 file waiting · ${done} processed · ${totalFiles} in index · ${ragWaiting} RAG embedding (GPU)`;
  } else {
    els.progressPanel.classList.remove("is-waiting");
    els.progressLabel.textContent = "Index idle";
    els.progressPct.textContent = `${progress.toFixed(1)}% done`;
    els.progressDetail.textContent =
      `0 waiting · ${done} processed · ${totalFiles} in index`;
  }
}

function shortGpuModel(name) {
  return String(name || "")
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^GeForce\s+/i, "")
    .trim() || "GPU";
}

function formatGib(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return "—";
  return v >= 10 ? `${v.toFixed(0)}G` : `${v.toFixed(1)}G`;
}

function formatHostLoad(data) {
  const cpuModel = data.cpu_model || "CPU";
  const cpuPct =
    data.cpu_percent != null && Number.isFinite(Number(data.cpu_percent))
      ? `${Number(data.cpu_percent).toFixed(0)}%`
      : "—";
  let ramBit = "—";
  if (data.ram_used_gib != null && data.ram_total_gib != null) {
    ramBit = `${formatGib(data.ram_used_gib)}/${formatGib(data.ram_total_gib)} RAM`;
  }

  let gpuBit = "GPU —";
  if (data.gpu && data.gpu.available) {
    const model = shortGpuModel(data.gpu.model || data.gpu.name);
    const gpuPct = `${Number(data.gpu.util_percent || 0).toFixed(0)}%`;
    const usedMib = Number(data.gpu.mem_used_mib);
    const totalMib = Number(data.gpu.mem_total_mib);
    const vram =
      Number.isFinite(usedMib) && Number.isFinite(totalMib)
        ? `${(usedMib / 1024).toFixed(1)}/${(totalMib / 1024).toFixed(1)}G VRAM`
        : "—";
    gpuBit = `${model} · ${gpuPct} · ${vram}`;
  }

  return `${cpuModel} · ${cpuPct} · ${ramBit} · ${gpuBit}`;
}

async function loadHostLoad() {
  if (!els.hostLoadPill) return;
  try {
    const res = await fetch(`${API_BASE}/system/load`);
    const data = await res.json();
    els.hostLoadPill.textContent = formatHostLoad(data);
    const tipParts = [];
    if (data.cpu_model) tipParts.push(data.cpu_model);
    if (data.ram_total_gib != null) {
      tipParts.push(`System RAM ${formatGib(data.ram_total_gib)} total`);
    }
    if (data.gpu && data.gpu.name) {
      tipParts.push(
        `${data.gpu.name} · ${data.gpu.mem_used_mib || "—"}/${data.gpu.mem_total_mib || "—"} MiB VRAM`,
      );
    }
    els.hostLoadPill.title = tipParts.join(" · ") || "Host CPU / GPU / RAM (1s)";
  } catch (_err) {
    els.hostLoadPill.textContent = "CPU — · GPU —";
  }
}

async function loadStatus() {
  try {
    const [statusRes, cfgRes] = await Promise.all([
      fetch(`${API_BASE}/status`),
      fetch(`${API_BASE}/config/public`),
    ]);
    const status = await statusRes.json();
    const cfg = await cfgRes.json();
    desktopAgentUrl = cfg.desktop_agent_url || desktopAgentUrl;
    osIdentity = null;
    await ensureOsIdentity();
    const waiting = status.files_waiting ?? status.pending_jobs ?? 0;
    els.status.textContent =
      `${status.total_files ?? 0} files · ${waiting} waiting · monitor ${status.monitor_status ?? "?"}`;
    updateProgress(status);
  } catch (err) {
    els.status.textContent = "API offline";
    els.progressLabel.textContent = "Status unavailable";
    els.progressPct.textContent = "—";
    els.progressDetail.textContent = "";
    els.progressFill.style.width = "0%";
  }
}

function isImageHit(item) {
  const mime = String(item.mime_type || "").toLowerCase();
  const ctype = String(item.content_type || "").toLowerCase();
  return ctype === "image" || mime.startsWith("image/");
}

function buildResultCard(item) {
  const li = document.createElement("li");
  li.className = "result";
  const openPath = item.path || item.host_path || "";
  const thumb =
    isImageHit(item) && item.id
      ? `<button type="button" class="result-thumb-btn" data-open-path="${escapeHtml(openPath)}" title="Open on host">
          <img class="result-thumb" src="${fileContentUrl(item.id)}" alt="${escapeHtml(item.filename || "image")}" loading="lazy" />
        </button>`
      : "";
  li.innerHTML = `
    ${thumb}
    <h3>${escapeHtml(item.filename || "(unnamed)")}</h3>
    <div class="path">${escapeHtml(item.path)}</div>
    <p class="summary">${escapeHtml(item.summary || item.snippet || "No summary yet.")}</p>
    <div class="meta-row">
      ${(item.sources || []).map((s) => `<span class="chip">${escapeHtml(s)}</span>`).join("")}
      ${item.content_type ? `<span class="chip">${escapeHtml(item.content_type)}</span>` : ""}
      ${item.modified_time ? `<span class="chip">${escapeHtml(item.modified_time)}</span>` : ""}
      ${item.selected ? `<span class="chip selected">selected</span>` : ""}
    </div>
    ${
      openPath
        ? `<button type="button" class="secondary result-open-btn" data-open-path="${escapeHtml(openPath)}">Open on host</button>`
        : ""
    }
  `;
  li.querySelectorAll("[data-open-path]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openFile(item);
    });
  });
  return li;
}

function renderResults(data, options = {}) {
  const { metaEl = els.resultsMeta, listEl = els.results, syncSelection = true } = options;
  const results = data.results || [];
  if (syncSelection) {
    currentResults = results;
    selectedIndex = -1;
  }
  metaEl.textContent = `${results.length} results · mode ${data.mode}`;
  listEl.innerHTML = "";
  if (!results.length) {
    listEl.innerHTML = `<li class="result"><p class="summary">No matches.</p></li>`;
    return;
  }
  results.forEach((item, idx) => {
    const li = buildResultCard(item);
    if (syncSelection) {
      li.addEventListener("click", () => selectResult(idx));
    } else {
      li.addEventListener("click", () => {
        // Keep detail pane in sync even when rendering Ask sources list.
        const existing = currentResults.findIndex((r) => r.path === item.path);
        if (existing >= 0) {
          selectResult(existing);
          return;
        }
        currentResults = [item, ...currentResults.filter((r) => r.path !== item.path)];
        renderResults(
          { results: currentResults, mode: data.mode || "ask" },
          { metaEl: els.resultsMeta, listEl: els.results, syncSelection: true },
        );
        selectResult(0);
      });
    }
    listEl.appendChild(li);
  });
}

function escapeHtml(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function escapeRegExp(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function sourceLookup(sources) {
  const byPath = new Map();
  for (const src of sources || []) {
    if (src?.path) byPath.set(src.path, src);
  }
  return byPath;
}

function filenamesInText(text, sources) {
  const blob = String(text || "");
  const hits = [];
  const seen = new Set();
  const ranked = [...(sources || [])]
    .filter((s) => s?.filename && s?.path)
    .sort((a, b) => String(b.filename).length - String(a.filename).length);
  for (const src of ranked) {
    const name = String(src.filename);
    const key = name.toLowerCase();
    if (seen.has(key)) continue;
    const re = new RegExp(`(?:^|[^\\w.-])(${escapeRegExp(name)})(?=$|[^\\w.-])`, "i");
    if (re.test(blob)) {
      seen.add(key);
      hits.push(src);
    }
  }
  return hits;
}

function protectFileMentions(text, sources) {
  const ranked = [...(sources || [])]
    .filter((s) => s?.filename && s?.path)
    .sort((a, b) => String(b.filename).length - String(a.filename).length);
  const tokens = [];
  let marked = String(text || "");
  const seen = new Set();
  for (const src of ranked) {
    const name = String(src.filename);
    const key = name.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    const re = new RegExp(`(?:^|[^\\w.-])(${escapeRegExp(name)})(?=$|[^\\w.-])`, "gi");
    marked = marked.replace(re, (full, match) => {
      const idx = tokens.length;
      tokens.push({ match, path: src.path });
      const prefix = full.slice(0, full.length - match.length);
      return `${prefix}%%FILE${idx}%%`;
    });
  }
  return { text: marked, tokens };
}

function restoreFileMentions(html, tokens) {
  return String(html || "").replace(/%%FILE(\d+)%%/g, (_, idx) => {
    const tok = tokens[Number(idx)];
    if (!tok) return "";
    return `<button type="button" class="ask-file-link" data-open-path="${escapeHtml(tok.path)}" title="Open on host">${escapeHtml(tok.match)}</button>`;
  });
}

function renderInlineMarkdown(text) {
  let s = String(text || "");
  s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
  s = s.replace(/_([^_\n]+)_/g, "<em>$1</em>");
  s = s.replace(
    /\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>',
  );
  s = s.replace(
    /!\[([^\]]*)\]\((https?:\/\/[^)\s]+)\)/g,
    '<img class="ask-md-img" src="$2" alt="$1" loading="lazy" />',
  );
  // Host/file-path markdown images are not fetchable; keep alt text only.
  s = s.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, "$1");
  return s;
}

function renderMarkdown(escapedText) {
  const raw = String(escapedText || "").replace(/\r\n/g, "\n");
  const blocks = [];
  const fenceRe = /```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g;
  let last = 0;
  let m;
  while ((m = fenceRe.exec(raw)) !== null) {
    if (m.index > last) {
      blocks.push({ type: "text", value: raw.slice(last, m.index) });
    }
    blocks.push({ type: "code", value: m[2].replace(/\n$/, "") });
    last = m.index + m[0].length;
  }
  if (last < raw.length) {
    blocks.push({ type: "text", value: raw.slice(last) });
  }

  const out = [];
  for (const block of blocks) {
    if (block.type === "code") {
      out.push(`<pre class="ask-md-code"><code>${block.value}</code></pre>`);
      continue;
    }
    const lines = block.value.split("\n");
    let i = 0;
    let para = [];
    const flushPara = () => {
      if (!para.length) return;
      const body = renderInlineMarkdown(para.join(" ").trim());
      if (body) out.push(`<p>${body}</p>`);
      para = [];
    };
    while (i < lines.length) {
      const trimmed = lines[i].trim();
      if (!trimmed) {
        flushPara();
        i += 1;
        continue;
      }
      if (/^---+$/.test(trimmed) || /^\*\*\*+$/.test(trimmed)) {
        flushPara();
        out.push("<hr />");
        i += 1;
        continue;
      }
      const heading = /^(#{1,6})\s+(.+)$/.exec(trimmed);
      if (heading) {
        flushPara();
        const level = heading[1].length;
        out.push(`<h${level}>${renderInlineMarkdown(heading[2])}</h${level}>`);
        i += 1;
        continue;
      }
      if (/^>\s?/.test(trimmed)) {
        flushPara();
        const quote = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          quote.push(lines[i].trim().replace(/^>\s?/, ""));
          i += 1;
        }
        out.push(`<blockquote>${renderInlineMarkdown(quote.join(" "))}</blockquote>`);
        continue;
      }
      if (/^[-*+]\s+/.test(trimmed)) {
        flushPara();
        const items = [];
        while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
          items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^[-*+]\s+/, ""))}</li>`);
          i += 1;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (/^\d+\.\s+/.test(trimmed)) {
        flushPara();
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(`<li>${renderInlineMarkdown(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        out.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      para.push(trimmed);
      i += 1;
    }
    flushPara();
  }
  return out.join("\n");
}

function formatAnswerHtml(text, sources) {
  const { text: protectedText, tokens } = protectFileMentions(text, sources);
  return restoreFileMentions(renderMarkdown(escapeHtml(protectedText)), tokens);
}

function linkifyFileMentions(text, sources) {
  return formatAnswerHtml(text, sources);
}

function renderOpenFileButtons(container, sources, { emptyHidden = true } = {}) {
  if (!container) return;
  const list = sources || [];
  if (!list.length) {
    container.innerHTML = "";
    if (emptyHidden) container.hidden = true;
    return;
  }
  container.hidden = false;
  container.innerHTML = list
    .map(
      (src) =>
        `<button type="button" class="ask-open-file" data-open-path="${escapeHtml(src.path)}" title="${escapeHtml(src.path)}">Open ${escapeHtml(src.filename || src.path)}</button>`,
    )
    .join("");
}

function bindOpenPathClicks(root, sources) {
  if (!root) return;
  const byPath = sourceLookup(sources);
  root.querySelectorAll("[data-open-path]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const path = btn.getAttribute("data-open-path");
      const item = byPath.get(path) || { path, filename: path.split("/").pop() };
      openFile(item);
    });
  });
}

function askHistoryPairsNewestFirst() {
  const pairs = [];
  for (let i = 0; i + 1 < askHistory.length; i += 2) {
    pairs.push({
      user: askHistory[i],
      assistant: askHistory[i + 1],
    });
  }
  // Odd trailing user turn (should be rare).
  if (askHistory.length % 2 === 1) {
    pairs.push({ user: askHistory[askHistory.length - 1], assistant: null });
  }
  return pairs.reverse();
}

function formatTags(tags) {
  if (!tags || !Array.isArray(tags)) return [];
  return tags.filter((t) => typeof t === "string" && !t.startsWith("meta:"));
}

function selectResult(idx) {
  selectedIndex = idx;
  [...els.results.children].forEach((el, i) => {
    el.classList.toggle("active", i === idx);
  });
  if (els.askSources) {
    [...els.askSources.children].forEach((el) => {
      const path = el.querySelector(".path")?.textContent;
      el.classList.toggle(
        "active",
        Boolean(path && currentResults[idx] && path === currentResults[idx].path),
      );
    });
  }
  const item = currentResults[idx];
  if (!item) return;
  renderDetail(item);
  if (item.id) {
    loadFileDiagnostics(item).catch(() => {});
  }
}

function renderDetail(item) {
  const visibleTags = formatTags(item.tags);
  const fs = item.fs || {};
  const entities = item.visual_entities || [];
  const detailThumb =
    isImageHit(item) && item.id
      ? `<button type="button" class="detail-thumb-btn" id="detail-thumb-open" title="Open on host">
          <img class="detail-thumb" src="${fileContentUrl(item.id)}" alt="${escapeHtml(item.filename || "image")}" loading="lazy" />
        </button>`
      : "";
  const owner =
    fs.owner != null
      ? `${fs.owner}${fs.uid != null ? ` (uid ${fs.uid})` : ""}`
      : "—";
  const group =
    fs.group != null
      ? `${fs.group}${fs.gid != null ? ` (gid ${fs.gid})` : ""}`
      : "—";
  const perms =
    fs.permissions || fs.mode_octal
      ? `${fs.permissions || "—"} ${fs.mode_octal || ""}`.trim()
      : "—";
  const accessBits = [
    fs.exists === false ? "missing" : null,
    fs.readable === true ? "readable" : fs.readable === false ? "not-readable" : null,
    fs.mode_writable === true
      ? "mode-writable"
      : fs.mode_writable === false
        ? "mode-read-only"
        : null,
    fs.writable === true
      ? "container-writable"
      : fs.writable === false
        ? "container-read-only"
        : null,
  ]
    .filter(Boolean)
    .join(", ");
  const entityLines = entities.length
    ? entities
        .map(
          (e) =>
            `${e.entity_id || "?"} (${e.kind || "?"})${e.label ? ` — ${e.label}` : ""}`,
        )
        .join("\n")
    : "—";
  const fact = (item.fact_card || "").trim();

  els.detail.classList.remove("empty");
  els.detail.innerHTML = `
    <h2>${escapeHtml(item.filename)}</h2>
    ${detailThumb}
    <dl>
      <dt>Path</dt><dd>${escapeHtml(item.path || "—")}</dd>
      <dt>Host path</dt><dd>${escapeHtml(item.host_path || "—")}</dd>
      <dt>Type</dt><dd>${escapeHtml(item.content_type || item.mime_type || "—")}</dd>
      <dt>Size</dt><dd>${escapeHtml(formatBytes(item.size))}${fs.size_bytes != null && fs.size_bytes !== item.size ? ` · disk ${formatBytes(fs.size_bytes)}` : ""}</dd>
      <dt>Owner</dt><dd>${escapeHtml(owner)}</dd>
      <dt>Group</dt><dd>${escapeHtml(group)}</dd>
      <dt>Rights</dt><dd>${escapeHtml(perms)}</dd>
      <dt>Access</dt><dd>${escapeHtml(accessBits || "—")}${fs.error ? ` · ${escapeHtml(fs.error)}` : ""}</dd>
      <dt>Disk mtime</dt><dd>${escapeHtml(fs.mtime || "—")}</dd>
      <dt>Indexed mtime</dt><dd>${escapeHtml(item.modified_time || "—")}</dd>
      <dt>Document date</dt><dd>${escapeHtml(item.document_date || "—")}</dd>
      <dt>Status</dt><dd>${escapeHtml(item.processing_status || "—")}</dd>
      <dt>Error</dt><dd>${escapeHtml(item.processing_error || "—")}</dd>
      <dt>RAG</dt><dd>${escapeHtml(item.rag_status || "—")}${item.qdrant_document_id ? ` · ${escapeHtml(String(item.qdrant_document_id).slice(0, 24))}…` : ""}</dd>
      <dt>Sources</dt><dd>${escapeHtml((item.sources || []).join(", ") || "—")}</dd>
      <dt>Relevance</dt><dd>${item.relevance_score != null ? escapeHtml(String(item.relevance_score)) : "—"}</dd>
      <dt>SHA-256</dt><dd>${escapeHtml(item.sha256 || "—")}</dd>
      <dt>Indexed at</dt><dd>${escapeHtml(item.indexed_at || "—")}</dd>
      <dt>Updated at</dt><dd>${escapeHtml(item.updated_at || "—")}</dd>
      <dt>Prompts</dt><dd>summary ${escapeHtml(item.summary_prompt_version || "—")} · vision ${escapeHtml(item.vision_prompt_version || "—")}</dd>
      <dt>Entities</dt><dd><pre class="detail-pre">${escapeHtml(entityLines)}</pre></dd>
      <dt>Tags</dt><dd>${visibleTags.length ? escapeHtml(visibleTags.join(", ")) : "—"}</dd>
    </dl>
    <p class="detail-summary">${escapeHtml(item.summary || item.image_description || "No summary.")}</p>
    <section class="detail-fact" aria-label="Fact card">
      <h3>Fact card</h3>
      <pre class="detail-fact-body">${escapeHtml(fact || "(no fact card)")}</pre>
    </section>
    <div class="actions">
      <button type="button" id="open-btn">Open on host</button>
      <button type="button" class="secondary" id="meta-btn">Refresh metadata</button>
    </div>
  `;
  document.getElementById("open-btn").addEventListener("click", () => openFile(item));
  document.getElementById("meta-btn").addEventListener("click", () => refreshMeta(item));
  const thumbOpen = document.getElementById("detail-thumb-open");
  if (thumbOpen) {
    thumbOpen.addEventListener("click", () => openFile(item));
  }
}

async function loadFileDiagnostics(item) {
  if (!item.id) return;
  const res = await apiFetch(`${API_BASE}/files/${item.id}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  Object.assign(item, {
    summary: data.summary,
    image_description: data.image_description,
    fact_card: data.fact_card,
    tags: data.tags,
    size: data.size,
    modified_time: data.modified_time,
    document_date: data.document_date,
    processing_status: data.processing_status,
    processing_error: data.processing_error,
    content_type: data.content_type,
    mime_type: data.mime_type,
    sha256: data.sha256,
    host_path: data.host_path,
    rag_status: data.rag_status,
    qdrant_document_id: data.qdrant_document_id,
    indexed_at: data.indexed_at,
    updated_at: data.updated_at,
    summary_prompt_version: data.summary_prompt_version,
    vision_prompt_version: data.vision_prompt_version,
    fs: data.fs,
    visual_entities: data.visual_entities,
    visual_entity_count: data.visual_entity_count,
  });
  if (currentResults[selectedIndex] && currentResults[selectedIndex].id === item.id) {
    renderDetail(item);
  }
}

async function openFile(item) {
  // Same-origin HTTPS → file-api → host desktop agent (avoids mixed-content block
  // when the UI is served over https://localhost and the agent is http://127.0.0.1).
  const openPath = item.path || item.host_path;
  if (!openPath) {
    toast("No path available for this result");
    return;
  }
  try {
    const res = await apiFetch(`${API_BASE}/open`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: openPath }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      let detail = body.detail;
      if (Array.isArray(detail)) {
        detail = detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      }
      throw new Error(detail || `Open failed (${res.status})`);
    }
    toast(`Opened on host: ${body.path || item.filename || "file"}`);
  } catch (err) {
    const msg = err && err.message ? err.message : String(err);
    toast(`Open failed: ${msg}`);
  }
}

async function refreshMeta(item) {
  if (!item.id) {
    toast("No indexed id for this result");
    return;
  }
  try {
    await loadFileDiagnostics(item);
    toast("Metadata refreshed");
  } catch (err) {
    toast(`Metadata failed: ${err.message}`);
  }
}

function selectedAskSources(data) {
  const all = data.results || [];
  const selectedPaths = new Set(data.selected_paths || []);
  let used = all.filter((r) => selectedPaths.has(r.path) || r.selected);
  if (!used.length && selectedPaths.size) {
    used = all.filter((r) => selectedPaths.has(r.path));
  }
  if (!used.length) {
    // Fall back to whatever the API returned as considered hits.
    used = all.slice(0, 5);
  }
  return used.map((r) => ({ ...r, selected: true }));
}

const ASK_STEPS = ["search", "select", "context", "answer"];

function resetAskSteps() {
  if (!els.askSteps) return;
  els.askSteps.hidden = false;
  els.askSteps.querySelectorAll("[data-step]").forEach((el) => {
    el.classList.remove("is-active", "is-done");
  });
  if (els.askStepsFill) els.askStepsFill.style.width = "0%";
  if (els.askStepsLabel) els.askStepsLabel.textContent = "Starting…";
}

function setAskStep(step, label) {
  if (!els.askSteps) return;
  els.askSteps.hidden = false;
  const idx = ASK_STEPS.indexOf(step);
  els.askSteps.querySelectorAll("[data-step]").forEach((el) => {
    const key = el.getAttribute("data-step");
    const i = ASK_STEPS.indexOf(key);
    // Only prior steps are done; the current step stays active (not done)
    // until finishAskSteps runs after the answer is painted.
    el.classList.toggle("is-done", idx >= 0 && i >= 0 && i < idx);
    el.classList.toggle("is-active", key === step);
  });
  // Leave headroom until the answer is on screen — full bar = Done only.
  const pct =
    idx < 0 ? 10 : Math.min(90, ((idx + 0.55) / ASK_STEPS.length) * 100);
  if (els.askStepsFill) els.askStepsFill.style.width = `${pct}%`;
  if (els.askStepsLabel) els.askStepsLabel.textContent = label || step;
}

function finishAskSteps(label) {
  if (!els.askSteps) return;
  els.askSteps.querySelectorAll("[data-step]").forEach((el) => {
    el.classList.add("is-done");
    el.classList.remove("is-active");
  });
  if (els.askStepsFill) els.askStepsFill.style.width = "100%";
  if (els.askStepsLabel) els.askStepsLabel.textContent = label || "Done";
}

/** Resolve after the browser has painted the current DOM updates. */
function afterPaint() {
  return new Promise((resolve) => {
    requestAnimationFrame(() => {
      requestAnimationFrame(resolve);
    });
  });
}

function scrollAskChatToBottom() {
  if (!els.askChatScroll) return;
  els.askChatScroll.scrollTop = els.askChatScroll.scrollHeight;
}

/** Append the user question immediately; return refs to fill the answer later. */
function appendAskQuestion(question) {
  if (!els.askConversation) return null;
  if (els.askChatBlock) els.askChatBlock.hidden = false;
  const exchange = document.createElement("div");
  exchange.className = "ask-exchange";
  exchange.innerHTML = `
    <div class="ask-turn is-user">
      <div class="ask-turn-role">You</div>
      <div class="ask-turn-body">${escapeHtml(question)}</div>
    </div>
    <div class="ask-turn is-assistant">
      <div class="ask-turn-role">Assistant</div>
      <div class="ask-turn-body ask-answer-body is-pending">Thinking…</div>
      <div class="ask-answer-files" hidden></div>
    </div>`;
  els.askConversation.appendChild(exchange);
  scrollAskChatToBottom();
  return {
    exchange,
    answerBody: exchange.querySelector(".ask-answer-body"),
    answerFiles: exchange.querySelector(".ask-answer-files"),
  };
}

function fillAskAnswer(pending, data) {
  if (!pending?.answerBody) return;
  const used = selectedAskSources(data);
  const answerText = data.answer || "(empty answer)";
  const mentioned = filenamesInText(answerText, used);
  pending.answerBody.classList.remove("is-pending");
  pending.answerBody.innerHTML = linkifyFileMentions(answerText, used);
  bindOpenPathClicks(pending.answerBody, used);
  renderOpenFileButtons(
    pending.answerFiles,
    mentioned.length ? mentioned : used.slice(0, 8),
  );
  bindOpenPathClicks(pending.answerFiles, used);
  scrollAskChatToBottom();
}

function fillAskAnswerError(pending, message) {
  if (!pending?.answerBody) return;
  pending.answerBody.classList.remove("is-pending");
  pending.answerBody.textContent = `Ask failed: ${message}`;
  if (pending.answerFiles) {
    pending.answerFiles.innerHTML = "";
    pending.answerFiles.hidden = true;
  }
  scrollAskChatToBottom();
}

/** Update context/sources diagnostics for the latest answer only. */
function renderAskDiagnostics(data) {
  const used = selectedAskSources(data);
  askSelectedPaths = data.selected_paths || used.map((r) => r.path);
  askLastSources = used;
  if (data.assembled_context) {
    askAssembledContext = data.assembled_context;
  }
  if (els.askAnswer) els.askAnswer.hidden = false;

  const contextText = data.assembled_context || askAssembledContext || "";
  if (els.askContextBody) {
    els.askContextBody.textContent = contextText || "(empty context)";
  }
  if (els.askContextChars) {
    els.askContextChars.textContent = String(
      data.context_chars != null ? data.context_chars : contextText.length,
    );
  }
  if (els.askContextCopy) {
    els.askContextCopy.disabled = !contextText;
  }
  els.askStatus.hidden = false;
  const reuseBits = [];
  if (data.reused_context) reuseBits.push("kept context");
  else if (data.reused_sources) reuseBits.push("reused sources");
  const reuseBit = reuseBits.length ? ` · ${reuseBits.join(", ")}` : "";
  els.askStatus.textContent =
    `mode ${data.mode} · ${used.length} source(s) · ${data.context_chars || 0} context chars${reuseBit}`;

  renderResults(
    { results: used, mode: `ask:${data.mode}` },
    {
      metaEl: els.askSourcesMeta,
      listEl: els.askSources,
      syncSelection: false,
    },
  );
  if (els.askSourcesMeta) {
    els.askSourcesMeta.textContent =
      `${used.length} source file${used.length === 1 ? "" : "s"} used for this answer`;
  }

  renderResults({
    results: used,
    mode: `ask:${data.mode}`,
  });
  els.resultsMeta.textContent =
    `${used.length} source file${used.length === 1 ? "" : "s"} used · ask mode ${data.mode}`;
}

function clearAskContext() {
  askHistory = [];
  askSelectedPaths = [];
  askLastSources = [];
  askAssembledContext = "";
  if (els.askQuestion) els.askQuestion.value = "";
  if (els.askSearchAgain) els.askSearchAgain.checked = false;
  if (els.askStatus) {
    els.askStatus.hidden = true;
    els.askStatus.textContent = "";
  }
  if (els.askSteps) els.askSteps.hidden = true;
  if (els.askChatBlock) els.askChatBlock.hidden = true;
  if (els.askAnswer) els.askAnswer.hidden = true;
  if (els.askConversation) els.askConversation.innerHTML = "";
  if (els.askContextBody) els.askContextBody.textContent = "";
  if (els.askContextChars) els.askContextChars.textContent = "0";
  if (els.askSources) els.askSources.innerHTML = "";
  if (els.askSourcesMeta) els.askSourcesMeta.textContent = "";
  els.resultsMeta.textContent = "";
  els.results.innerHTML = "";
  currentResults = [];
  selectedIndex = -1;
  els.detail.classList.add("empty");
  els.detail.innerHTML = `<p class="muted">Select a result to inspect metadata.</p>`;
  toast("Ask context cleared");
}

els.form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = els.query.value.trim();
  if (!q) return;
  els.resultsMeta.textContent = "Searching…";
  const params = new URLSearchParams({
    q,
    mode: els.mode.value,
    rank: String(els.rank.checked),
    limit: "25",
  });
  try {
    const res = await apiFetch(`${API_BASE}/search?${params}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    renderResults(data);
  } catch (err) {
    els.resultsMeta.textContent = `Search failed: ${err.message}`;
  }
});

els.askForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const question = els.askQuestion.value.trim();
  if (!question) return;

  const searchAgain = Boolean(els.askSearchAgain && els.askSearchAgain.checked);
  const reusePaths =
    !searchAgain && askSelectedPaths.length ? [...askSelectedPaths] : [];
  const reuseContext =
    !searchAgain && askAssembledContext ? askAssembledContext : "";
  const historyPayload = askHistory.map((t) => ({
    role: t.role,
    content: t.content,
  }));

  // Show the question in the conversation immediately; answer fills in later.
  const pending = appendAskQuestion(question);
  els.askQuestion.value = "";
  if (els.askSearchAgain) els.askSearchAgain.checked = false;

  els.askBtn.disabled = true;
  els.askStatus.hidden = true;
  els.askStatus.textContent = "";
  els.resultsMeta.textContent = reuseContext
    ? "Ask follow-up (keeping context)…"
    : reusePaths.length
      ? "Ask follow-up in progress…"
      : "Ask in progress…";
  resetAskSteps();
  setAskStep(
    "search",
    reuseContext
      ? "Keeping previous context…"
      : reusePaths.length
        ? "Reusing previous sources…"
        : "Searching files…",
  );

  try {
    const res = await apiFetch(`${API_BASE}/ask/stream`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/x-ndjson",
      },
      body: JSON.stringify({
        question,
        mode: els.askMode.value,
        limit: 12,
        reuse_paths: reusePaths,
        reuse_context: reuseContext,
        history: historyPayload,
        search_again: searchAgain,
      }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      let detail = body.detail;
      if (Array.isArray(detail)) {
        detail = detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      }
      throw new Error(detail || `Ask failed (${res.status})`);
    }
    if (!res.body) throw new Error("Ask stream unavailable");

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let finalData = null;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop() || "";
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        let evt;
        try {
          evt = JSON.parse(trimmed);
        } catch {
          continue;
        }
        if (evt.type === "status") {
          setAskStep(evt.step || "search", evt.label || evt.step || "Working…");
          if (evt.step === "select" && evt.sources != null) {
            els.resultsMeta.textContent = `Selected ${evt.sources} source(s)…`;
          }
          if (pending?.answerBody?.classList.contains("is-pending")) {
            pending.answerBody.textContent = evt.label || "Thinking…";
          }
        } else if (evt.type === "result") {
          finalData = evt.data;
        } else if (evt.type === "error") {
          throw new Error(evt.detail || "Ask failed");
        }
      }
    }

    if (!finalData) throw new Error("Ask stream ended without a result");
    const used = selectedAskSources(finalData);
    askHistory.push({ role: "user", content: question });
    askHistory.push({
      role: "assistant",
      content: finalData.answer || "",
      sources: used,
    });
    setAskStep("answer", "Showing answer…");
    fillAskAnswer(pending, finalData);
    renderAskDiagnostics(finalData);
    await afterPaint();
    finishAskSteps(
      `Done · ${finalData.selected_paths?.length || 0} source(s) · ${finalData.context_chars || 0} chars`,
    );
  } catch (err) {
    fillAskAnswerError(pending, err.message);
    if (els.askStepsLabel) {
      els.askStepsLabel.textContent = `Ask failed: ${err.message}`;
    }
    els.askStatus.hidden = false;
    els.askStatus.textContent = `Ask failed: ${err.message}`;
    els.resultsMeta.textContent = "Ask failed";
  } finally {
    els.askBtn.disabled = false;
  }
});

if (els.askClearBtn) {
  els.askClearBtn.addEventListener("click", () => clearAskContext());
}

if (els.askContextCopy) {
  els.askContextCopy.addEventListener("click", async () => {
    const text = els.askContextBody?.textContent || "";
    if (!text || text === "(empty context)") {
      toast("No context to copy");
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      toast("Context copied");
    } catch (err) {
      toast(`Copy failed: ${err.message || err}`);
    }
  });
}

loadStatus();
loadHostLoad();
setInterval(loadStatus, 5000);
setInterval(loadHostLoad, 1000);
