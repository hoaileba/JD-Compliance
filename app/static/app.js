// ALICE Policy Console — clean, controllable T&S Admin UI (zero dependencies, XSS-safe via esc()).
//   #/                 Operations (Pipeline strip, unified Triage strip, 7-col table, Quick Slide-Over Drawer)
//   #/posting/:job_id  Full Decision Inspector (split-view verbatim highlights, solution, policy apply, history)
//   #/policies         Policy Workspace (visual form builder, Diff Preview vs active, Raw JSON, backfill, rollback)

const view = document.getElementById("view");
const drawerEl = document.getElementById("drawer");
const drawerBg = document.getElementById("drawer-backdrop");
const modalEl = document.getElementById("modal");
const modalBg = document.getElementById("modal-backdrop");
const toastRoot = document.getElementById("toast-root");

const LABELS = ["VIOLATING", "NEEDS_REVIEW", "ALLOWED"];
const RESOLUTIONS = [
  { value: "confirmed_violating", label: "Confirm Violating", short: "Confirmed" },
  { value: "approved", label: "Approve / Override", short: "Approved" },
  { value: "escalated", label: "Escalate", short: "Escalated" },
];
const TEXT_FIELDS = ["title", "company_profile", "description", "requirements", "benefits"];
const META_FIELDS = ["location", "department", "salary_range", "employment_type", "required_experience",
  "required_education", "industry", "function", "telecommuting", "has_company_logo", "has_questions"];

const SAMPLE_SCAM = {
  title: "Remote Data Entry Clerk",
  company_profile: "",
  description: "Work from home with flexible hours. Pay a $50 training fee before hiring to receive your starter kit. Send your bank details via Telegram @fast_hr_hire to complete the application.",
  requirements: "No experience required.",
  benefits: "$5,000/week guaranteed.",
  location: "US, Remote",
  salary_range: "",
  employment_type: "Full-time",
  telecommuting: 1,
  has_company_logo: 0,
  has_questions: 0,
};

const SAMPLE_LEGIT = {
  title: "Backend Python Engineer",
  company_profile: "Northbridge Cloud Systems is a 180-person software company based in Austin, TX, building logistics APIs since 2016.",
  description: "Join our platform team to design and maintain FastAPI services and PostgreSQL schemas. Hybrid schedule (3 days/week in Austin). Apply directly through this job board.",
  requirements: "3+ years Python, SQL, and Docker experience.",
  benefits: "Health insurance, 401(k) match, 20 days PTO.",
  location: "US, TX, Austin",
  salary_range: "120000-145000",
  employment_type: "Full-time",
  telecommuting: 0,
  has_company_logo: 1,
  has_questions: 1,
};

// ---------- Helpers ----------
function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

async function api(path, options = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail || body));
  return body;
}

function toast(text, type = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = text;
  toastRoot.appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

const badge = (label) => label ? `<span class="badge dot ${esc(label)}">${esc(label.replace("_", " "))}</span>` : "";
const secChips = (list) => (list || []).map((s) => `<span class="sec">${esc(s)}</span>`).join("");
const fmtTime = (iso) => iso ? new Date(iso).toLocaleString() : "";

function stateOrLabelCell(r) {
  if (r.status === "running") return `<span class="state-pill running"><span class="live-dot"></span>Labeling…</span>`;
  if (r.status === "pending") return `<span class="state-pill pending">Queued</span>`;
  if (r.status === "failed") {
    return `<span class="row" style="gap:6px"><span class="state-pill failed">Failed</span>` +
      `<button class="btn small danger retry-btn" data-task="${r.task_id}" type="button">Retry</button></span>`;
  }
  return `${badge(r.label)}${r.system_generated ? ' <span class="tag">fallback</span>' : ""}`;
}

function resolutionPill(res) {
  if (!res) return `<span class="res-pill unresolved">Pending review</span>`;
  const hit = RESOLUTIONS.find((r) => r.value === res);
  return `<span class="res-pill ${esc(res)}">${esc(hit ? hit.short : res)}</span>`;
}

let refreshTimer = null;
function autoRefresh(fn, ms = 3500) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(fn, ms);
}

// ---------- Shared App State ----------
const filters = {
  state: "", q: "", label: "", section: "", policy_version: "", resolution: "",
  sort: "newest", page: 1, page_size: 25,
};
const selectedJobs = new Set();
let currentItems = [];
let lastTableMeta = { total: 0, page: 1, page_size: 25 };
let cachedPolicies = [];
let lastStats = null;
let drawerJobId = null;
let drawerTaskId = null;
let policyEditorMode = "visual"; // visual | diff | json
let draftCache = null; // unsaved edits while switching tabs in draft editor

async function fetchStats() {
  try {
    const s = await api("/api/stats");
    lastStats = s;
    const d = s.dashboard || {};
    const proc = d.processing || 0;
    const isMock = s.model === "mock";
    document.getElementById("status-strip").innerHTML = `
      <span class="status-chip">Policy: <b>${esc(s.active_policy || "—")}</b></span>
      <span class="status-chip ${isMock ? "warn" : ""}">${esc(s.model)}</span>
      ${proc > 0 ? `<span class="status-chip live"><span class="live-dot"></span>${proc} processing</span>` : ""}`;
    return s;
  } catch { return lastStats; }
}

// ---------- Modals (Submit Posting, New Draft, Confirm) ----------
function openModal(html) {
  modalEl.innerHTML = html;
  modalBg.classList.remove("hidden");
  modalEl.classList.remove("hidden");
}

function closeModal() {
  modalBg.classList.add("hidden");
  modalEl.classList.add("hidden");
  modalEl.innerHTML = "";
}

modalBg.addEventListener("click", closeModal);

function openConfirmModal({ title, message, confirmText = "Confirm", danger = false, onConfirm }) {
  openModal(`
    <div class="modal-head">
      <h3>${esc(title)}</h3>
      <button class="btn icon-btn subtle" id="m-close" type="button">×</button>
    </div>
    <p style="margin:0;color:var(--ink-2)">${esc(message)}</p>
    <div class="modal-foot">
      <button class="btn" id="m-cancel" type="button">Cancel</button>
      <button class="btn ${danger ? "danger" : "primary"}" id="m-ok" type="button">${esc(confirmText)}</button>
    </div>`);
  modalEl.querySelector("#m-close").onclick = closeModal;
  modalEl.querySelector("#m-cancel").onclick = closeModal;
  modalEl.querySelector("#m-ok").onclick = async () => {
    const btn = modalEl.querySelector("#m-ok");
    btn.disabled = true;
    try {
      await onConfirm();
      closeModal();
    } catch (err) {
      btn.disabled = false;
      toast(err.message, "err");
    }
  };
}

function downloadSampleCsv() {
  const cols = ["job_id", "title", "company_profile", "description", "requirements", "benefits", "location", "salary_range", "employment_type", "telecommuting", "has_company_logo", "has_questions"];
  const rows = [
    ["sample-scam-1", SAMPLE_SCAM.title, SAMPLE_SCAM.company_profile, SAMPLE_SCAM.description, SAMPLE_SCAM.requirements, SAMPLE_SCAM.benefits, SAMPLE_SCAM.location, SAMPLE_SCAM.salary_range, SAMPLE_SCAM.employment_type, 1, 0, 0],
    ["sample-legit-1", SAMPLE_LEGIT.title, SAMPLE_LEGIT.company_profile, SAMPLE_LEGIT.description, SAMPLE_LEGIT.requirements, SAMPLE_LEGIT.benefits, SAMPLE_LEGIT.location, SAMPLE_LEGIT.salary_range, SAMPLE_LEGIT.employment_type, 0, 1, 1],
    ["sample-review-1", "Customer Support Associate", "", "Assist customers by chat and email during business hours. Full training provided.", "Good written communication.", "", "US, Remote", "", "Full-time", 1, 0, 0],
  ];
  const csvEsc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  const text = [cols.join(",")].concat(rows.map((r) => r.map(csvEsc).join(","))).join("\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8;" }));
  a.download = "sample_job_postings.csv";
  a.click();
}

function openSubmitModal(mode = "file") {
  const active = lastStats?.active_policy || "v1";
  const base = location.origin;
  let pickedFile = null;

  const curlSingle = `curl -X POST ${base}/api/postings \\\n  -H "Content-Type: application/json" \\\n  -d '{"job_id":"ext-001","title":"Data Entry","description":"Pay a $50 training fee before hiring."}'`;
  const curlBatch = `curl -X POST ${base}/api/batches \\\n  -H "Content-Type: application/json" \\\n  -d '{"postings":[{"job_id":"ext-1","title":"Role A","description":"..."},{"job_id":"ext-2","title":"Role B","description":"..."}]}'`;
  const curlUpload = `curl -X POST "${base}/api/postings/upload?limit=100" \\\n  -F "file=@sample_job_postings.csv"`;
  const curlLatest = `curl ${base}/api/postings/ext-001/latest`;

  openModal(`
    <div class="modal-head">
      <h3>Import Job Postings</h3>
      <button class="btn icon-btn subtle" id="m-close" type="button">×</button>
    </div>
    <div class="subtabs">
      <button class="subtab ${mode === "file" ? "active" : ""}" data-sm="file" type="button">Upload File</button>
      <button class="subtab ${mode === "form" ? "active" : ""}" data-sm="form" type="button">Quick Form</button>
      <button class="subtab ${mode === "api" ? "active" : ""}" data-sm="api" type="button">API / cURL</button>
    </div>

    ${mode === "file" ? `
      <div class="dropzone" id="dz">
        <input type="file" id="sf-file" accept=".csv,.json,.jsonl,.ndjson,.docx,.pdf" class="hidden">
        <div class="dropzone-title">Drop a .csv, .json, .jsonl, .docx, or .pdf file here — or click to browse</div>
        <div class="dropzone-sub">CSV/JSON/JSONL for bulk jobs (<code>fraudulent</code> stripped) · DOCX/PDF for a single job document</div>
        <div id="dz-picked"></div>
      </div>
      <div class="row" style="justify-content:space-between;margin-bottom:4px">
        <div class="row">
          <label for="sf-limit" class="muted" style="font-size:12.5px">Max rows to import:</label>
          <input type="number" id="sf-limit" value="50" min="1" max="500" style="width:76px;padding:5px 8px;border:1px solid var(--line);border-radius:var(--radius-sm);background:var(--bg);font:12.5px var(--mono)">
        </div>
        <button class="btn small subtle" id="dl-sample-csv" type="button">↓ Download Sample CSV</button>
      </div>
    ` : mode === "form" ? `
      <div class="row" style="margin-bottom:12px">
        <span class="muted" style="font-size:12px">Try a sample:</span>
        <button class="btn small subtle" id="fill-scam" type="button">Load Scam Sample</button>
        <button class="btn small subtle" id="fill-legit" type="button">Load Clean Sample</button>
      </div>
      <div class="form-group"><label>Job Title *</label><input type="text" id="sf-title" placeholder="e.g. Data Entry Clerk"></div>
      <div class="form-group"><label>Company Profile</label><textarea id="sf-company" rows="2" placeholder="Leave blank if unverifiable / missing"></textarea></div>
      <div class="form-group"><label>Description *</label><textarea id="sf-desc" rows="4" placeholder="Paste full job description text…"></textarea></div>
      <div class="row" style="gap:10px">
        <div class="form-group" style="flex:1"><label>Salary Range</label><input type="text" id="sf-salary" placeholder="e.g. 60000-80000"></div>
        <div class="form-group" style="flex:1"><label>Location</label><input type="text" id="sf-loc" placeholder="e.g. US, Remote"></div>
        <div class="form-group" style="flex:1"><label>Job ID (optional)</label><input type="text" id="sf-id" placeholder="auto-generated"></div>
      </div>
    ` : `
      <p class="sub" style="margin-bottom:10px">External clients can push postings directly via REST API (CORS enabled). All requests return <code>202 Accepted</code> immediately.</p>
      ${[
        { title: "1. Submit Single Posting", code: curlSingle },
        { title: "2. Submit Batch (up to 500)", code: curlBatch },
        { title: "3. Upload File (CSV / JSON / JSONL / DOCX / PDF)", code: curlUpload },
        { title: "4. Read Latest Decision (Redis cache + stale flag)", code: curlLatest },
      ].map((item, i) => `
        <div class="code-card">
          <div class="code-card-head"><span>${item.title}</span><button class="btn small subtle copy-btn" data-ci="${i}" type="button">Copy</button></div>
          <pre id="code-${i}">${esc(item.code)}</pre>
        </div>`).join("")}
    `}

    <div class="modal-foot">
      <span class="muted" style="margin-right:auto;font-size:12px">Active policy: <b>${esc(active)}</b></span>
      ${mode === "api" ? `
        <a class="btn" href="/docs" target="_blank" style="text-decoration:none">Open Swagger /docs ↗</a>
        <button class="btn primary" id="m-cancel" type="button">Done</button>
      ` : `
        <button class="btn" id="m-cancel" type="button">Cancel</button>
        <button class="btn primary" id="sf-submit" type="button">${mode === "file" ? "Upload & Queue" : "Queue for Labeling"}</button>
      `}
    </div>`);

  modalEl.querySelector("#m-close").onclick = closeModal;
  modalEl.querySelector("#m-cancel").onclick = closeModal;
  modalEl.querySelectorAll("[data-sm]").forEach((b) => b.onclick = () => openSubmitModal(b.dataset.sm));

  if (mode === "file") {
    const dz = modalEl.querySelector("#dz");
    const fileInp = modalEl.querySelector("#sf-file");
    const setFile = (f) => {
      if (!f) return;
      pickedFile = f;
      const kb = (f.size / 1024).toFixed(1);
      modalEl.querySelector("#dz-picked").innerHTML = `<span class="file-chip">✓ ${esc(f.name)} (${kb} KB)</span>`;
    };
    dz.onclick = () => fileInp.click();
    fileInp.onchange = () => setFile(fileInp.files[0]);
    dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("drag"); };
    dz.ondragleave = () => dz.classList.remove("drag");
    dz.ondrop = (e) => {
      e.preventDefault();
      dz.classList.remove("drag");
      setFile(e.dataTransfer.files[0]);
    };
    modalEl.querySelector("#dl-sample-csv").onclick = downloadSampleCsv;
  }

  if (mode === "form") {
    const fillForm = (sample) => {
      modalEl.querySelector("#sf-title").value = sample.title || "";
      modalEl.querySelector("#sf-company").value = sample.company_profile || "";
      modalEl.querySelector("#sf-desc").value = sample.description || "";
      modalEl.querySelector("#sf-salary").value = sample.salary_range || "";
      modalEl.querySelector("#sf-loc").value = sample.location || "";
      modalEl.querySelector("#sf-id").value = "";
    };
    modalEl.querySelector("#fill-scam").onclick = () => fillForm(SAMPLE_SCAM);
    modalEl.querySelector("#fill-legit").onclick = () => fillForm(SAMPLE_LEGIT);
  }

  if (mode === "api") {
    modalEl.querySelectorAll(".copy-btn").forEach((btn) => btn.onclick = async () => {
      const txt = modalEl.querySelector(`#code-${btn.dataset.ci}`).textContent;
      await navigator.clipboard?.writeText(txt).catch(() => {});
      toast("Copied cURL command");
    });
    return;
  }

  modalEl.querySelector("#sf-submit").onclick = async () => {
    const btn = modalEl.querySelector("#sf-submit");
    btn.disabled = true;
    try {
      if (mode === "file") {
        if (!pickedFile) throw new Error("Choose a .csv, .json, .jsonl, .docx, or .pdf file first.");
        const limit = Math.max(1, Math.min(500, Number(modalEl.querySelector("#sf-limit").value) || 50));
        const fd = new FormData();
        fd.append("file", pickedFile, pickedFile.name);
        const res = await fetch(`/api/postings/upload?limit=${limit}&filename=${encodeURIComponent(pickedFile.name)}`, {
          method: "POST",
          body: fd,
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail || body));
        toast(`Imported ${body.total_imported} row(s) · ${body.queued} queued (batch #${body.batch_id})`);
      } else {
        const title = modalEl.querySelector("#sf-title").value.trim();
        const description = modalEl.querySelector("#sf-desc").value.trim();
        if (!title && !description) throw new Error("Enter at least a title or description.");
        const payload = {
          title: title || null,
          company_profile: modalEl.querySelector("#sf-company").value.trim() || null,
          description: description || null,
          salary_range: modalEl.querySelector("#sf-salary").value.trim() || null,
          location: modalEl.querySelector("#sf-loc").value.trim() || null,
        };
        const jid = modalEl.querySelector("#sf-id").value.trim();
        if (jid) payload.job_id = jid;
        const r = await api("/api/postings", { method: "POST", body: JSON.stringify(payload) });
        toast(`Queued task #${r.task_id} (${r.job_id})`);
      }
      closeModal();
      if (!location.hash || location.hash === "#/" || location.hash === "#") loadWorklistData();
      else fetchStats();
    } catch (err) {
      btn.disabled = false;
      toast(err.message, "err");
    }
  };
}

document.getElementById("global-submit-btn").addEventListener("click", () => openSubmitModal("file"));

// ---------- Screen 1: Operations Worklist ----------
async function renderWorklist() {
  const [policies, stats] = await Promise.all([api("/api/policies"), fetchStats()]);
  cachedPolicies = policies;
  const published = policies.filter((p) => p.status === "published");
  const sectionIds = [...new Set(published.flatMap((p) => p.body.sections.map((s) => s.id)))];

  view.innerHTML = `
    <div id="flow-slot"></div>
    <div id="triage-slot"></div>

    <div class="filter-bar">
      <div class="search-wrap">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>
        <input type="search" id="q" placeholder="Search title or job ID…" value="${esc(filters.q)}">
      </div>
      <select id="section" class="${filters.section ? "has-val" : ""}">
        <option value="">All sections</option>
        ${sectionIds.map((s) => `<option value="${esc(s)}" ${filters.section === s ? "selected" : ""}>Section ${esc(s)}</option>`).join("")}
      </select>
      <select id="policy_version" class="${filters.policy_version ? "has-val" : ""}">
        <option value="">Any policy</option>
        ${published.map((p) => `<option value="${esc(p.version)}" ${filters.policy_version === p.version ? "selected" : ""}>Policy ${esc(p.version)}${p.is_active ? " ★" : ""}</option>`).join("")}
      </select>
      <select id="resolution" class="${filters.resolution ? "has-val" : ""}">
        <option value="">All solutions</option>
        <option value="unresolved" ${filters.resolution === "unresolved" ? "selected" : ""}>Pending review</option>
        ${RESOLUTIONS.map((r) => `<option value="${r.value}" ${filters.resolution === r.value ? "selected" : ""}>${esc(r.short)}</option>`).join("")}
      </select>
      <select id="sort" class="${filters.sort !== "newest" ? "has-val" : ""}">
        <option value="newest" ${filters.sort === "newest" ? "selected" : ""}>Newest</option>
        <option value="conf_desc" ${filters.sort === "conf_desc" ? "selected" : ""}>Confidence ↓</option>
        <option value="conf_asc" ${filters.sort === "conf_asc" ? "selected" : ""}>Confidence ↑</option>
        <option value="latency_desc" ${filters.sort === "latency_desc" ? "selected" : ""}>Slowest</option>
      </select>
      <select id="page_size" title="Rows per page">
        ${[25, 50, 100, 200].map((n) => `<option value="${n}" ${Number(filters.page_size) === n ? "selected" : ""}>${n}/pg</option>`).join("")}
      </select>
      <button class="btn small subtle hidden" id="reset-filters" type="button">Clear</button>
      <button class="btn small" id="export-csv" type="button" title="Export current view or selection as CSV">↓ CSV</button>
    </div>

    <div id="table-slot"></div>
    <div id="bulk-slot"></div>`;

  const reload = () => { filters.page = 1; loadWorklistData(); };
  let typing;
  view.querySelector("#q").addEventListener("input", (e) => {
    filters.q = e.target.value;
    clearTimeout(typing);
    typing = setTimeout(reload, 220);
  });
  ["section", "policy_version", "resolution", "sort", "page_size"].forEach((id) =>
    view.querySelector(`#${id}`).addEventListener("change", (e) => {
      filters[id] = id === "page_size" ? Number(e.target.value) : e.target.value;
      e.target.classList.toggle("has-val", id !== "page_size" && e.target.value !== "" && e.target.value !== "newest");
      reload();
    }));
  view.querySelector("#reset-filters")?.addEventListener("click", () => {
    Object.assign(filters, { state: "", q: "", label: "", section: "", policy_version: "", resolution: "", sort: "newest", page: 1 });
    renderWorklist();
  });
  view.querySelector("#export-csv").addEventListener("click", exportCurrentCsv);

  renderFlowAndTriage(stats);
  loadWorklistData();
}

function renderFlowAndTriage(stats) {
  const flowSlot = document.getElementById("flow-slot");
  const triageSlot = document.getElementById("triage-slot");
  if (!flowSlot || !triageSlot || !stats) return;
  const d = stats.dashboard || {};
  const total = d.postings_total || 0;
  const queued = d.by_status?.pending || 0;
  const running = d.by_status?.running || 0;
  const proc = queued + running;
  const done = d.by_status?.done || 0;
  const failed = d.by_status?.failed || 0;
  const viol = d.by_label?.VIOLATING || 0;
  const rev = d.by_label?.NEEDS_REVIEW || 0;
  const ok = d.by_label?.ALLOWED || 0;
  const stale = d.stale || 0;
  const unresolved = d.by_resolution?.unresolved || 0;

  const pctDone = total ? (done / total * 100).toFixed(1) : 0;
  const pctProc = total ? (proc / total * 100).toFixed(1) : 0;
  const pctFail = total ? (failed / total * 100).toFixed(1) : 0;
  const dlqDepth = stats.queues?.["q:dlq"] || 0;

  // Visual 3-stage pipeline strip so anyone grasps system state in 1 second.
  flowSlot.innerHTML = `<div class="flow-card">
    <div class="flow-top">
      <div class="flow-steps">
        <button class="flow-node ${queued > 0 ? "active-proc" : ""}" data-jump="processing" type="button">
          <span class="fn-label">1. Queued</span><span class="fn-val">${queued}</span>
        </button>
        <span class="flow-arrow">→</span>
        <button class="flow-node ${running > 0 ? "active-proc" : ""}" data-jump="processing" type="button">
          ${running > 0 ? '<span class="live-dot"></span>' : ""}
          <span class="fn-label">2. Labeling</span><span class="fn-val">${running}</span>
        </button>
        <span class="flow-arrow">→</span>
        <button class="flow-node" data-jump="completed" type="button">
          <span class="fn-label">3. Completed</span><span class="fn-val">${done}</span>
        </button>
        ${stale > 0 ? `<button class="flow-node active-stale" data-jump="stale" type="button"><span class="fn-label">Stale (${esc(stats.active_policy)})</span><span class="fn-val">${stale}</span></button>` : ""}
        ${failed > 0 ? `<button class="flow-node active-fail" data-jump="failed" type="button"><span class="fn-label">Failed</span><span class="fn-val">${failed}</span></button>` : ""}
        ${dlqDepth > 0 ? `<button class="btn small danger" id="replay-dlq-btn" type="button">Replay DLQ (${dlqDepth})</button>` : ""}
      </div>
      <div class="flow-metrics">
        <span>Done <b>${pctDone}%</b></span>
        <span>Queue <b>${d.avg_queue_wait_ms || 0}ms</b></span>
        <span>Infer <b>${d.avg_latency_ms || 0}ms</b></span>
        <span>Tokens <b>${(d.total_tokens || 0).toLocaleString()}</b></span>
      </div>
    </div>
    <div class="progress-track" title="Completed ${pctDone}% · Processing ${pctProc}% · Failed ${pctFail}%">
      <div class="progress-done" style="width:${pctDone}%"></div>
      <div class="progress-proc" style="width:${pctProc}%"></div>
      <div class="progress-fail" style="width:${pctFail}%"></div>
    </div>
  </div>`;

  // Unified triage strip (replaces redundant KPI cards + separate tabs).
  const activeKey = filters.label ? filters.label : (filters.state || "all");
  const pills = [
    { key: "all", cls: "", title: "All Jobs", num: total, sub: `${unresolved} to review` },
    { key: "processing", cls: "c-proc", title: "In Progress", num: proc, sub: proc > 0 ? `${running} labeling` : "idle" },
    { key: "VIOLATING", cls: "c-viol", title: "Violating", num: viol, sub: done ? `${Math.round(viol / done * 100)}% of done` : "0%" },
    { key: "NEEDS_REVIEW", cls: "c-rev", title: "Needs Review", num: rev, sub: done ? `${Math.round(rev / done * 100)}% of done` : "0%" },
    { key: "ALLOWED", cls: "c-ok", title: "Allowed", num: ok, sub: done ? `${Math.round(ok / done * 100)}% of done` : "0%" },
    { key: "stale", cls: "c-stale", title: "Stale Policy", num: stale, sub: `not on ${stats.active_policy || "—"}` },
    { key: "failed", cls: "c-fail", title: "Failed", num: failed, sub: failed > 0 ? "needs retry" : "healthy" },
  ];
  triageSlot.innerHTML = `<div class="triage-strip">${pills.map((p) => `
    <button class="t-pill ${p.cls} ${activeKey === p.key ? "active" : ""}" data-triage="${p.key}" type="button">
      <span class="tp-top"><span>${p.title}</span>${p.key === "processing" && proc > 0 ? '<span class="live-dot"></span>' : ""}</span>
      <span class="tp-num">${p.num}</span>
      <span class="tp-sub">${esc(p.sub)}</span>
    </button>`).join("")}</div>`;

  const applyTriage = (k) => {
    filters.page = 1;
    if (k === "all") { filters.state = ""; filters.label = ""; }
    else if (["processing", "completed", "stale", "failed"].includes(k)) { filters.state = k; filters.label = ""; }
    else { filters.state = "completed"; filters.label = k; }
    loadWorklistData();
  };
  flowSlot.querySelectorAll("[data-jump]").forEach((b) => b.onclick = () => applyTriage(b.dataset.jump));
  triageSlot.querySelectorAll("[data-triage]").forEach((b) => b.onclick = () => applyTriage(b.dataset.triage));
  flowSlot.querySelector("#replay-dlq-btn")?.addEventListener("click", async () => {
    try {
      const r = await api("/api/dlq/replay", { method: "POST" });
      toast(`Replayed ${r.requeued} task(s) from DLQ`);
      loadWorklistData();
    } catch (err) { toast(err.message, "err"); }
  });
}

async function loadWorklistData() {
  const slot = document.getElementById("table-slot");
  if (!slot) return;
  const params = new URLSearchParams(Object.entries(filters).filter(([, v]) => v !== ""));
  let data, stats;
  try {
    [data, stats] = await Promise.all([api(`/api/postings?${params}`), fetchStats()]);
  } catch (err) {
    slot.innerHTML = `<div class="table-card"><div class="empty"><div class="empty-title">Could not load postings</div>${esc(err.message)}</div></div>`;
    return;
  }
  renderFlowAndTriage(stats);
  const resetBtn = document.getElementById("reset-filters");
  if (resetBtn) {
    const anyFilter = Boolean(filters.state || filters.label || filters.q || filters.section || filters.policy_version || filters.resolution || filters.sort !== "newest");
    resetBtn.classList.toggle("hidden", !anyFilter);
  }
  currentItems = data.items;
  lastTableMeta = { total: data.total, page: data.page, page_size: data.page_size };
  renderTable();
  renderFloatingBulkBar();

  const anyActive = (stats?.dashboard?.processing || 0) > 0
    || data.items.some((r) => r.status === "pending" || r.status === "running");
  if (anyActive) autoRefresh(loadWorklistData);
}

function renderTable() {
  const slot = document.getElementById("table-slot");
  if (!slot) return;

  if (!currentItems.length) {
    const hasFilter = Boolean(filters.state || filters.label || filters.q || filters.section || filters.policy_version || filters.resolution);
    slot.innerHTML = `<div class="table-card"><div class="empty">
      <div class="empty-title">${hasFilter ? "No postings match your current filters" : "No job postings yet"}</div>
      <div>${hasFilter ? "Try clearing a filter or switching triage view." : "Submit a job posting above or run <code>python -m utils.seed_dev --n 15</code> to populate sample jobs."}</div>
      <div class="empty-actions">
        ${hasFilter ? `<button class="btn small" id="empty-reset" type="button">Clear Filters</button>`
          : `<button class="btn primary small" id="empty-upload" type="button">↑ Upload CSV / JSON</button>
             <button class="btn small" id="empty-submit" type="button">+ Quick Form</button>
             <button class="btn small subtle" id="empty-api" type="button">API / cURL</button>`}
      </div>
    </div></div>`;
    slot.querySelector("#empty-reset")?.addEventListener("click", () => {
      Object.assign(filters, { state: "", q: "", label: "", section: "", policy_version: "", resolution: "", sort: "newest", page: 1 });
      renderWorklist();
    });
    slot.querySelector("#empty-upload")?.addEventListener("click", () => openSubmitModal("file"));
    slot.querySelector("#empty-submit")?.addEventListener("click", () => openSubmitModal("form"));
    slot.querySelector("#empty-api")?.addEventListener("click", () => openSubmitModal("api"));
    return;
  }

  const allChecked = currentItems.every((r) => selectedJobs.has(r.job_id));
  const pages = Math.max(1, Math.ceil(lastTableMeta.total / lastTableMeta.page_size));

  slot.innerHTML = `<div class="table-card">
    <div class="table-scroll">
      <table>
        <thead><tr>
          <th style="width:36px"><input type="checkbox" id="sel-all" ${allChecked ? "checked" : ""} aria-label="Select all"></th>
          <th>Job Posting</th>
          <th>Decision / State</th>
          <th>Policy &amp; Rules</th>
          <th>Confidence*</th>
          <th>Admin Solution</th>
          <th style="width:32px"></th>
        </tr></thead>
        <tbody>${currentItems.map((r) => {
          const isSel = selectedJobs.has(r.job_id);
          const isOpen = drawerJobId === r.job_id;
          return `
          <tr data-job="${esc(r.job_id)}" class="${isOpen ? "inspecting" : isSel ? "selected" : ""}">
            <td><input type="checkbox" class="row-chk" data-job="${esc(r.job_id)}" ${isSel ? "checked" : ""}></td>
            <td class="job-cell">
              <span class="job-title">${esc(r.title || "(no title)")}</span>
              <span class="job-meta">
                <code>${esc(r.job_id)}</code>
                ${r.location ? `<span>${esc(r.location)}</span>` : ""}
                ${r.industry ? `<span>· ${esc(r.industry)}</span>` : ""}
                ${r.status === "failed" && r.error ? `<span style="color:var(--failed)">· ${esc(r.error.slice(0, 60))}</span>` : ""}
              </span>
            </td>
            <td>
              ${stateOrLabelCell(r)}
              ${r.status === "done" && r.label === "ALLOWED" && r.route === "review" ? '<span class="tag stale" style="margin-left:4px" title="Flagged by repeat-fraud history router for human review">ROUTER REVIEW</span>' : ""}
            </td>
            <td>
              <div class="row" style="gap:4px">
                <span class="tag">${esc(r.policy_version)}</span>
                ${r.stale ? '<span class="tag stale">STALE</span>' : ""}
                ${secChips(r.policy_sections)}
              </div>
            </td>
            <td>
              ${r.confidence == null ? `<span class="muted">—</span>` : `
                <span class="conf-cell" title="${r.latency_ms != null ? `Latency: ${r.latency_ms}ms` : ""}">
                  <span class="conf-bar"><i style="width:${r.confidence * 100}%"></i></span>
                  <span>${r.confidence.toFixed(2)}</span>
                </span>`}
            </td>
            <td>${r.status === "done" ? resolutionPill(r.resolution) : `<span class="muted">—</span>`}</td>
            <td class="muted" style="text-align:right;font-size:16px">›</td>
          </tr>`;
        }).join("")}</tbody>
      </table>
    </div>
    <div class="table-footer">
      <span>Showing <b>${currentItems.length}</b> of <b>${lastTableMeta.total}</b> postings · *confidence is model-reported, uncalibrated</span>
      <div class="pager-btns">
        <button class="btn small" id="prev" ${filters.page <= 1 ? "disabled" : ""} type="button">← Prev</button>
        <span class="mono" style="padding:0 6px">${filters.page} / ${pages}</span>
        <button class="btn small" id="next" ${filters.page >= pages ? "disabled" : ""} type="button">Next →</button>
      </div>
    </div>
  </div>`;

  slot.querySelector("#sel-all").addEventListener("change", (e) => {
    currentItems.forEach((r) => e.target.checked ? selectedJobs.add(r.job_id) : selectedJobs.delete(r.job_id));
    renderTable();
    renderFloatingBulkBar();
  });
  slot.querySelectorAll(".row-chk").forEach((chk) => chk.addEventListener("change", (e) => {
    e.stopPropagation();
    const jid = chk.dataset.job;
    chk.checked ? selectedJobs.add(jid) : selectedJobs.delete(jid);
    chk.closest("tr").classList.toggle("selected", chk.checked);
    renderFloatingBulkBar();
  }));
  slot.querySelectorAll(".retry-btn").forEach((btn) => btn.addEventListener("click", async (e) => {
    e.stopPropagation();
    try {
      await api(`/api/tasks/${btn.dataset.task}/retry`, { method: "POST" });
      toast("Task re-queued for labeling");
      loadWorklistData();
    } catch (err) { toast(err.message, "err"); }
  }));
  slot.querySelectorAll("tbody tr").forEach((tr) => tr.addEventListener("click", (e) => {
    if (e.target.closest("input, button")) return;
    openDrawer(tr.dataset.job);
  }));
  slot.querySelector("#prev").onclick = () => { filters.page--; loadWorklistData(); };
  slot.querySelector("#next").onclick = () => { filters.page++; loadWorklistData(); };
}

function renderFloatingBulkBar() {
  const slot = document.getElementById("bulk-slot");
  if (!slot) return;
  const n = selectedJobs.size;
  if (n === 0) {
    slot.innerHTML = "";
    return;
  }
  const published = cachedPolicies.filter((p) => p.status === "published");
  const active = published.find((p) => p.is_active)?.version || published[0]?.version || "";
  slot.innerHTML = `<div class="bulk-float">
    <span class="bf-count">${n} selected</span>
    <span class="bf-sep"></span>
    <select id="bf-sol">
      <option value="">Set solution…</option>
      ${RESOLUTIONS.map((r) => `<option value="${r.value}">${esc(r.label)}</option>`).join("")}
      <option value="__clear__">Clear solution</option>
    </select>
    <input type="text" id="bf-note" placeholder="Optional note…" style="width:130px">
    <button class="btn small" id="bf-apply-sol" type="button">Apply</button>
    <span class="bf-sep"></span>
    <select id="bf-pol">
      ${published.map((p) => `<option value="${esc(p.version)}" ${p.version === active ? "selected" : ""}>Policy ${esc(p.version)}${p.is_active ? " ★" : ""}</option>`).join("")}
    </select>
    <button class="btn small" id="bf-apply-pol" type="button">Re-label</button>
    <button class="btn small ghost" id="bf-clear" type="button">×</button>
  </div>`;

  slot.querySelector("#bf-clear").onclick = () => {
    selectedJobs.clear();
    renderTable();
    renderFloatingBulkBar();
  };
  slot.querySelector("#bf-apply-sol").onclick = async () => {
    const val = document.getElementById("bf-sol").value;
    if (!val) { toast("Select a solution first", "err"); return; }
    try {
      const r = await api("/api/postings/bulk-resolve", {
        method: "POST",
        body: JSON.stringify({
          job_ids: [...selectedJobs],
          resolution: val === "__clear__" ? null : val,
          note: document.getElementById("bf-note").value,
        }),
      });
      toast(`Updated solution for ${r.updated} job(s)`);
      selectedJobs.clear();
      loadWorklistData();
    } catch (err) { toast(err.message, "err"); }
  };
  slot.querySelector("#bf-apply-pol").onclick = async () => {
    const pv = document.getElementById("bf-pol").value;
    try {
      const r = await api("/api/postings/bulk-relabel", {
        method: "POST",
        body: JSON.stringify({ job_ids: [...selectedJobs], policy_version: pv }),
      });
      toast(`Queued ${r.queued} job(s) under ${r.policy_version}${r.reused ? ` (${r.reused} already labeled)` : ""}`);
      selectedJobs.clear();
      loadWorklistData();
    } catch (err) { toast(err.message, "err"); }
  };
}

function exportCurrentCsv() {
  const rows = selectedJobs.size > 0
    ? currentItems.filter((r) => selectedJobs.has(r.job_id))
    : currentItems;
  if (!rows.length) { toast("Nothing to export", "err"); return; }
  const cols = ["job_id", "title", "status", "label", "policy_sections", "policy_version", "stale", "confidence", "latency_ms", "resolution"];
  const csvEsc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  const lines = [cols.join(",")].concat(rows.map((r) => cols.map((c) => csvEsc(Array.isArray(r[c]) ? r[c].join(";") : r[c])).join(",")));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" }));
  a.download = `alice_postings_${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  toast(`Exported ${rows.length} row(s) to CSV`);
}

// ---------- Shared Inspection Renderer (used by Quick Drawer AND Full Page) ----------
function highlight(text, spans) {
  let html = "", cursor = 0;
  [...spans].sort((a, b) => a.start - b.start).forEach((s) => {
    if (s.start < cursor) return;
    html += esc(text.slice(cursor, s.start));
    html += `<mark id="ev-${s.i}"><span class="mark-sec">${esc(s.section)}</span>${esc(text.slice(s.start, s.end))}</mark>`;
    cursor = s.end;
  });
  return html + esc(text.slice(cursor));
}

function buildPostingDocHtml(content, spans) {
  const fields = TEXT_FIELDS.map((f) => `
    <div class="field">
      <div class="field-name">${f.replace("_", " ")}</div>
      ${content[f] == null
        ? `<div class="field-text missing">— missing —</div>`
        : `<div class="field-text">${highlight(content[f], spans.filter((s) => s.field === f))}</div>`}
    </div>`).join("");
  const meta = META_FIELDS.map((f) => {
    const hit = spans.filter((s) => s.field === f);
    const val = content[f] == null ? `<span class="field-text missing">missing</span>`
      : hit.length ? highlight(String(content[f]), hit) : esc(content[f]);
    return `<dt>${f}</dt><dd>${val}</dd>`;
  }).join("");
  return `${fields}<div class="field"><div class="field-name">Metadata</div><dl class="meta-grid">${meta}</dl></div>`;
}

function buildAttemptLogHtml(task) {
  const logs = task?.attempt_logs || [];
  if (!logs.length) return "";
  return `
    <details style="margin-top:10px">
      <summary class="muted mono" style="font-size:11.5px;cursor:pointer">Attempt Log (${logs.length})</summary>
      <ul style="margin:6px 0 0 16px;padding:0;font:11.5px/1.6 var(--mono);color:var(--ink-2)">
        ${logs.map((a) => `<li>#${a.attempt} · <b>${esc(a.status)}</b>${a.error_code ? ` (${esc(a.error_code)})` : ""} · queue ${a.queue_wait_ms ?? "—"}ms · infer ${a.inference_ms ?? "—"}ms${a.repaired ? " · repaired" : ""}${a.error ? ` — <span style="color:var(--failed)">${esc(a.error.slice(0, 120))}</span>` : ""}</li>`).join("")}
      </ul>
    </details>`;
}

function buildDecisionCardHtml(task, d, sectionInfo, isStale, activeVersion) {
  if (!d) {
    return `<div class="card">
      <div class="card-head">
        <div class="row">${stateOrLabelCell(task)}<span class="tag">Policy ${esc(task.policy_version)}</span></div>
        <span class="mono muted" style="font-size:11px">Task #${task.task_id}</span>
      </div>
      <p class="sub">${task.status === "failed" ? "Labeling failed after retries." : "Waiting in queue for labeler worker & batch writer…"}</p>
      ${task.error ? `<div class="callout">${esc(task.error)}</div>` : ""}
      ${buildAttemptLogHtml(task)}
    </div>`;
  }
  const secDefs = d.policy_sections.map((id) => {
    const s = sectionInfo[`${d.policy_version}::${id}`];
    return `<div style="font-size:13px;margin:4px 0"><span class="sec">${esc(id)}</span> ${esc(s ? s.title : "unknown section")}</div>`;
  }).join("");

  return `<div class="card">
    <div class="card-head">
      <div class="row">
        ${badge(d.label)}
        ${d.router_signals?.length ? `<span class="tag stale" title="Repeat-fraud history signals">${esc(d.router_signals.join(", "))} → review</span>` : ""}
        <span class="tag">Policy ${esc(d.policy_version)}</span>
        ${isStale ? `<span class="tag stale">STALE · active ${esc(activeVersion)}</span>` : ""}
        ${d.system_generated ? '<span class="tag">system fallback</span>' : ""}
      </div>
      <span class="conf-cell" title="Model-reported confidence (uncalibrated)">
        <span class="conf-bar"><i style="width:${d.confidence * 100}%"></i></span>
        <span>${d.confidence.toFixed(2)}</span>
      </span>
    </div>
    <p class="rationale">${esc(d.rationale)}</p>
    ${Object.keys(d.section_checks || {}).length ? `<div class="row" style="gap:6px;flex-wrap:wrap;margin:6px 0 10px">${Object.entries(d.section_checks).map(([sid, v]) => `<span class="tag">${esc(sid)}: <b>${esc(v)}</b></span>`).join("")}</div>` : ""}
    ${secDefs ? `<h2>Matched Sections</h2>${secDefs}` : ""}
    <h2>Verbatim Evidence (${d.evidence.length})</h2>
    ${d.evidence.length ? `<ul class="ev-list">${d.evidence.map((e, i) => `
      <li data-ev="${i}" title="Click to highlight in posting">
        <q>${esc(e.quote)}</q>
        <div class="where"><span class="sec">${esc(e.section)}</span> ${esc(e.field)} · chars ${e.start}–${e.end} · verified verbatim</div>
      </li>`).join("")}</ul>` : `<p class="sub">No quotes cited.</p>`}
    ${d.observations.length ? `<h2>Missing-Field Observations</h2><ul style="margin:4px 0 0 18px;padding:0;font-size:13px;color:var(--muted)">${d.observations.map((o) => `<li>${esc(o)}</li>`).join("")}</ul>` : ""}
    ${d.validation_notes.length ? `<div class="callout"><b>Validation notes:</b> ${d.validation_notes.map(esc).join(" · ")}</div>` : ""}
    <div class="telemetry">
      <span>model <b>${esc(d.model)}</b></span>
      <span>${d.llm_calls} call(s)</span>
      <span>${d.input_tokens}/${d.output_tokens} tok</span>
      <span>${d.latency_ms} ms</span>
      <span>task #${task.task_id}</span>
    </div>
    ${buildAttemptLogHtml(task)}
  </div>`;
}

function buildAdminControlCardHtml(jobId, current, d, published, activeVersion, history, nextId = null) {
  return `
    ${d ? `<div class="card">
      <div class="card-head" style="margin-bottom:8px">
        <h2 style="margin:0">Admin Solution</h2>
        ${resolutionPill(d.resolution)}
      </div>
      <div class="sol-grid">
        ${RESOLUTIONS.map((r) => `
          <button class="sol-btn ${d.resolution === r.value ? `active ${r.value}` : ""}" data-pick-sol="${r.value}" type="button">${esc(r.short)}</button>
        `).join("")}
      </div>
      <div class="row">
        <input type="text" class="sol-note-inp" value="${esc(d.resolution_note || "")}" placeholder="Optional analyst note…" style="flex:1;padding:6px 9px;border:1px solid var(--line);border-radius:var(--radius-sm);background:var(--bg);font-size:13px">
        <button class="btn small primary save-sol-btn" type="button">Save</button>
        ${nextId ? `<button class="btn small save-next-btn" type="button" title="Save &amp; advance to next job">Save &amp; Next →</button>` : ""}
        ${d.resolution ? `<button class="btn small subtle clear-sol-btn" type="button">Clear</button>` : ""}
      </div>
      ${d.resolved_at ? `<div class="muted mono" style="font-size:11px;margin-top:8px">Updated ${fmtTime(d.resolved_at)}</div>` : ""}
    </div>` : ""}

    <div class="card">
      <h2 style="margin-top:0">Apply Policy &amp; History (${history.length})</h2>
      <div class="row" style="margin-bottom:12px">
        <select class="relabel-pol-sel" style="flex:1;padding:6px 9px;border:1px solid var(--line);border-radius:var(--radius-sm);background:var(--bg);font-size:13px">
          ${published.map((p) => `<option value="${esc(p.version)}" ${p.version === activeVersion ? "selected" : ""}>Policy ${esc(p.version)}${p.is_active ? " (active)" : ""}</option>`).join("")}
        </select>
        <button class="btn small relabel-btn" type="button">Apply Policy</button>
      </div>
      <ul class="history-list">${history.map((h) => `
        <li data-htask="${h.task_id}" class="${h === current ? "current" : ""}">
          <span class="tag">${esc(h.policy_version)}</span>
          ${h.decision ? badge(h.decision.label) : stateOrLabelCell(h)}
          ${h.decision?.resolution ? resolutionPill(h.decision.resolution) : ""}
          <span class="when">${fmtTime(h.created_at)}</span>
        </li>`).join("")}
      </ul>
    </div>`;
}

function wireInspectionContainer(container, jobId, current, onReload, onSaveNext = null) {
  let pickedSol = current?.decision?.resolution || null;

  container.querySelectorAll("[data-ev]").forEach((li) => li.addEventListener("click", () => {
    const mark = container.querySelector(`#ev-${li.dataset.ev}`);
    if (!mark) return;
    mark.scrollIntoView({ behavior: "smooth", block: "center" });
    mark.classList.add("flash");
    setTimeout(() => mark.classList.remove("flash"), 1200);
  }));

  container.querySelectorAll("[data-pick-sol]").forEach((btn) => btn.addEventListener("click", async () => {
    pickedSol = btn.dataset.pickSol;
    const note = container.querySelector(".sol-note-inp")?.value || "";
    try {
      await api("/api/postings/bulk-resolve", {
        method: "POST",
        body: JSON.stringify({ job_ids: [jobId], resolution: pickedSol, note }),
      });
      toast("Solution saved");
      onReload(current.task_id);
    } catch (err) { toast(err.message, "err"); }
  }));

  container.querySelector(".save-sol-btn")?.addEventListener("click", async () => {
    if (!pickedSol) {
      toast("Pick a solution (Confirmed / Approved / Escalated) first", "err");
      return;
    }
    const note = container.querySelector(".sol-note-inp")?.value || "";
    try {
      await api("/api/postings/bulk-resolve", {
        method: "POST",
        body: JSON.stringify({ job_ids: [jobId], resolution: pickedSol, note }),
      });
      toast("Solution saved");
      onReload(current.task_id);
    } catch (err) { toast(err.message, "err"); }
  });

  container.querySelector(".save-next-btn")?.addEventListener("click", async () => {
    if (!pickedSol) {
      toast("Pick a solution (Confirmed / Approved / Escalated) first", "err");
      return;
    }
    const note = container.querySelector(".sol-note-inp")?.value || "";
    try {
      await api("/api/postings/bulk-resolve", {
        method: "POST",
        body: JSON.stringify({ job_ids: [jobId], resolution: pickedSol, note }),
      });
      toast("Solution saved");
      if (onSaveNext) onSaveNext();
      else onReload(current.task_id);
    } catch (err) { toast(err.message, "err"); }
  });

  container.querySelector(".clear-sol-btn")?.addEventListener("click", async () => {
    try {
      await api("/api/postings/bulk-resolve", {
        method: "POST",
        body: JSON.stringify({ job_ids: [jobId], resolution: null, note: null }),
      });
      toast("Solution cleared");
      onReload(current.task_id);
    } catch (err) { toast(err.message, "err"); }
  });

  container.querySelector(".relabel-btn")?.addEventListener("click", async () => {
    const pv = container.querySelector(".relabel-pol-sel").value;
    try {
      const r = await api(`/api/postings/${encodeURIComponent(jobId)}/relabel?policy_version=${encodeURIComponent(pv)}`, { method: "POST" });
      toast(`Queued under ${pv} (task #${r.task_id})`);
      onReload(r.task_id);
    } catch (err) { toast(err.message, "err"); }
  });

  container.querySelectorAll(".retry-btn").forEach((btn) => btn.addEventListener("click", async () => {
    try {
      await api(`/api/tasks/${btn.dataset.task}/retry`, { method: "POST" });
      toast("Task re-queued");
      onReload(Number(btn.dataset.task));
    } catch (err) { toast(err.message, "err"); }
  }));

  container.querySelectorAll("[data-htask]").forEach((li) =>
    li.addEventListener("click", () => onReload(Number(li.dataset.htask))));
}

// ---------- Quick Triage Slide-Over Drawer ----------
async function openDrawer(jobId, selectedTask = null) {
  drawerJobId = jobId;
  drawerTaskId = selectedTask;
  drawerBg.classList.remove("hidden");
  drawerEl.classList.remove("hidden");
  drawerEl.setAttribute("aria-hidden", "false");
  renderTable(); // highlight active row

  let data, policies;
  try {
    [data, policies] = await Promise.all([api(`/api/postings/${encodeURIComponent(jobId)}`), api("/api/policies")]);
  } catch (err) {
    drawerEl.innerHTML = `<div class="drawer-head"><h3>Error</h3><button class="btn icon-btn subtle" id="d-close">×</button></div><div class="drawer-body"><div class="callout">${esc(err.message)}</div></div>`;
    drawerEl.querySelector("#d-close").onclick = closeDrawer;
    return;
  }

  const published = policies.filter((p) => p.status === "published");
  const activeVersion = published.find((p) => p.is_active)?.version || "";
  const sectionInfo = Object.fromEntries(policies.flatMap((p) => p.body.sections.map((s) => [`${p.version}::${s.id}`, s])));
  const current = data.history.find((h) => h.task_id === selectedTask) || data.history[0];
  const revision = data.revisions.find((r) => r.posting_id === current?.posting_id) || data.revisions.at(-1);
  const content = revision.content;
  const d = current?.decision;
  const spans = (d?.evidence || []).map((s, i) => ({ ...s, i }));
  const isStale = Boolean(d && activeVersion && d.policy_version !== activeVersion);

  const idx = currentItems.findIndex((x) => x.job_id === jobId);
  const prevId = idx > 0 ? currentItems[idx - 1].job_id : null;
  const nextId = idx >= 0 && idx < currentItems.length - 1 ? currentItems[idx + 1].job_id : null;

  drawerEl.innerHTML = `
    <div class="drawer-head">
      <div class="drawer-head-left">
        <h3>${esc(content.title || "(no title)")}</h3>
        <div class="muted mono" style="font-size:11.5px">Job ${esc(jobId)} · ${data.revisions.length} rev · ${data.history.length} task(s)</div>
      </div>
      <div class="drawer-head-actions">
        <button class="btn small subtle" id="d-prev" ${!prevId ? "disabled" : ""} title="Previous job (←)" type="button">←</button>
        <button class="btn small subtle" id="d-next" ${!nextId ? "disabled" : ""} title="Next job (→)" type="button">→</button>
        <a class="btn small" href="#/posting/${encodeURIComponent(jobId)}" id="d-full" style="text-decoration:none">Full View ↗</a>
        <button class="btn icon-btn subtle" id="d-close" title="Close (Esc)" type="button">×</button>
      </div>
    </div>
    <div class="drawer-body">
      ${current ? buildDecisionCardHtml(current, d, sectionInfo, isStale, activeVersion) : ""}
      ${buildAdminControlCardHtml(jobId, current, d, published, activeVersion, data.history, nextId)}
      <div class="card">
        <h2 style="margin-top:0">Original Posting (Verbatim Highlights)</h2>
        ${buildPostingDocHtml(content, spans)}
      </div>
    </div>`;

  drawerEl.querySelector("#d-close").onclick = closeDrawer;
  drawerEl.querySelector("#d-full").onclick = closeDrawer;
  if (prevId) drawerEl.querySelector("#d-prev").onclick = () => openDrawer(prevId);
  if (nextId) drawerEl.querySelector("#d-next").onclick = () => openDrawer(nextId);

  wireInspectionContainer(
    drawerEl,
    jobId,
    current,
    (tid) => {
      openDrawer(jobId, tid);
      loadWorklistData();
    },
    nextId ? () => {
      openDrawer(nextId);
      loadWorklistData();
    } : null,
  );

  if (current && (current.status === "pending" || current.status === "running")) {
    autoRefresh(() => { if (drawerJobId === jobId) openDrawer(jobId, current.task_id); });
  }
}

function closeDrawer() {
  drawerJobId = null;
  drawerTaskId = null;
  drawerBg.classList.add("hidden");
  drawerEl.classList.add("hidden");
  drawerEl.setAttribute("aria-hidden", "true");
  renderTable();
}

drawerBg.addEventListener("click", closeDrawer);

// Keyboard shortcuts: Esc closes modal/drawer; Left/Right navigate drawer when not typing.
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (!modalEl.classList.contains("hidden")) closeModal();
    else if (drawerJobId) closeDrawer();
  }
  if (drawerJobId && modalEl.classList.contains("hidden") && !e.target.closest("input, textarea, select")) {
    const idx = currentItems.findIndex((x) => x.job_id === drawerJobId);
    if (e.key === "ArrowLeft" && idx > 0) openDrawer(currentItems[idx - 1].job_id);
    if (e.key === "ArrowRight" && idx >= 0 && idx < currentItems.length - 1) openDrawer(currentItems[idx + 1].job_id);
  }
});

// ---------- Screen 2: Full Decision Inspector Page ----------
async function renderInspectorPage(jobId, selectedTask = null) {
  let data, policies;
  try {
    [data, policies] = await Promise.all([api(`/api/postings/${encodeURIComponent(jobId)}`), api("/api/policies")]);
  } catch (err) {
    view.innerHTML = `<div class="card"><div class="empty">${esc(err.message)}</div></div>`;
    return;
  }
  const published = policies.filter((p) => p.status === "published");
  const activeVersion = published.find((p) => p.is_active)?.version || "";
  const sectionInfo = Object.fromEntries(policies.flatMap((p) => p.body.sections.map((s) => [`${p.version}::${s.id}`, s])));
  const current = data.history.find((h) => h.task_id === selectedTask) || data.history[0];
  const revision = data.revisions.find((r) => r.posting_id === current?.posting_id) || data.revisions.at(-1);
  const content = revision.content;
  const d = current?.decision;
  const spans = (d?.evidence || []).map((s, i) => ({ ...s, i }));
  const isStale = Boolean(d && activeVersion && d.policy_version !== activeVersion);

  view.innerHTML = `
    <div style="margin-bottom:14px">
      <a href="#/" class="muted" style="font-size:13px;text-decoration:none">← Back to Operations</a>
      <div class="row" style="justify-content:space-between;margin-top:6px">
        <div>
          <h1>${esc(content.title || "(no title)")}</h1>
          <p class="sub">Job <code>${esc(jobId)}</code> · ${data.revisions.length} revision(s) · ${data.history.length} task(s)</p>
        </div>
        <div>${d ? resolutionPill(d.resolution) : stateOrLabelCell(current)}</div>
      </div>
    </div>

    <div class="inspector-grid">
      <article class="card">${buildPostingDocHtml(content, spans)}</article>
      <aside class="inspector-side">
        ${current ? buildDecisionCardHtml(current, d, sectionInfo, isStale, activeVersion) : ""}
        ${buildAdminControlCardHtml(jobId, current, d, published, activeVersion, data.history)}
      </aside>
    </div>`;

  wireInspectionContainer(view, jobId, current, (tid) => renderInspectorPage(jobId, tid));
  if (current && (current.status === "pending" || current.status === "running")) {
    autoRefresh(() => renderInspectorPage(jobId, current.task_id));
  }
}

// ---------- Screen 3: Policy Management + Visual Form + Diff Preview ----------
async function renderPolicies(selected) {
  const [policies, stats] = await Promise.all([api("/api/policies"), fetchStats()]);
  const current = policies.find((p) => p.version === selected) || policies.find((p) => p.is_active) || policies[0];
  if (!current) {
    view.innerHTML = `<div class="card"><div class="empty">No policy versions found.</div></div>`;
    return;
  }
  const activePolicy = policies.find((p) => p.is_active) || null;
  const editable = current.status === "draft";
  const { version, ...bodyOnly } = current.body;
  if (!draftCache || draftCache._version !== current.version) {
    draftCache = { _version: current.version, body: structuredClone(bodyOnly) };
  }
  const coverage = stats?.dashboard?.policy_coverage || {};
  const totalJobs = stats?.dashboard?.postings_total || 0;
  const onThis = coverage[current.version] || 0;

  view.innerHTML = `
    <div class="row" style="justify-content:space-between;margin-bottom:14px">
      <div>
        <h1>Policies</h1>
        <p class="sub">Versioned, editable rules applied at runtime without code changes. Published versions are immutable.</p>
      </div>
      <div class="row">
        <button class="btn small" id="import-policy-btn" type="button">↑ Import PDF / DOCX</button>
        <button class="btn primary small" id="new-draft-btn" type="button">+ New Draft from ${esc(current.version)}</button>
      </div>
    </div>

    <div class="policy-grid">
      <ul class="ver-list">${policies.map((p) => {
        const cnt = coverage[p.version] || 0;
        const pct = totalJobs ? Math.round(cnt / totalJobs * 100) : 0;
        return `<li data-v="${esc(p.version)}" class="${p === current ? "current" : ""}">
          <div class="ver-top">
            <span class="ver-name">${esc(p.version)}</span>
            ${p.is_active ? '<span class="badge dot ALLOWED">ACTIVE</span>'
              : p.status === "draft" ? '<span class="badge NEEDS_REVIEW">DRAFT</span>'
              : '<span class="tag">published</span>'}
          </div>
          <div class="ver-cov">
            <span>${cnt}/${totalJobs} jobs</span>
            <span class="ver-bar"><i style="width:${pct}%"></i></span>
          </div>
        </li>`;
      }).join("")}</ul>

      <section class="card">
        <div class="card-head">
          <div class="row">
            <h1 style="margin:0">${esc(current.version)}</h1>
            <span class="tag">${current.status}</span>
            <span class="tag mono">hash ${esc(current.body_hash)}</span>
            ${current.published_at ? `<span class="tag">published ${fmtTime(current.published_at)}</span>` : ""}
          </div>
          <span class="tag">Coverage: <b>${onThis}/${totalJobs}</b></span>
        </div>

        ${editable ? renderDraftWorkspace(draftCache.body, activePolicy) : renderPublishedWorkspace(current, onThis, totalJobs)}
      </section>
    </div>`;

  view.querySelectorAll(".ver-list li").forEach((li) =>
    li.addEventListener("click", () => {
      draftCache = null;
      location.hash = `#/policies/${encodeURIComponent(li.dataset.v)}`;
    }));

  view.querySelector("#new-draft-btn").onclick = () => openNewDraftModal(policies, current.version, bodyOnly);
  view.querySelector("#import-policy-btn").onclick = () => openImportPolicyModal(policies);

  if (editable) wireDraftWorkspace(current, activePolicy);
  else wirePublishedWorkspace(current);
}

function openNewDraftModal(policies, baseVersion, baseBody) {
  const suggestion = `v${policies.length + 1}`;
  openModal(`
    <div class="modal-head">
      <h3>Create Policy Draft</h3>
      <button class="btn icon-btn subtle" id="m-close" type="button">×</button>
    </div>
    <p class="sub" style="margin-bottom:12px">Clones all sections and edge cases from <b>${esc(baseVersion)}</b> into an editable draft.</p>
    <div class="form-group">
      <label>New Version Name</label>
      <input type="text" id="nd-name" value="${esc(suggestion)}" placeholder="e.g. v2">
    </div>
    <div class="modal-foot">
      <button class="btn" id="m-cancel" type="button">Cancel</button>
      <button class="btn primary" id="nd-create" type="button">Create Draft</button>
    </div>`);
  modalEl.querySelector("#m-close").onclick = closeModal;
  modalEl.querySelector("#m-cancel").onclick = closeModal;
  modalEl.querySelector("#nd-create").onclick = async () => {
    const name = modalEl.querySelector("#nd-name").value.trim();
    if (!name) { toast("Version name is required", "err"); return; }
    try {
      await api("/api/policies", { method: "POST", body: JSON.stringify({ version: name, body: baseBody }) });
      draftCache = null;
      policyEditorMode = "visual";
      closeModal();
      toast(`Created draft ${name}`);
      location.hash = `#/policies/${encodeURIComponent(name)}`;
    } catch (err) { toast(err.message, "err"); }
  };
}

function openImportPolicyModal(policies) {
  const suggestion = `v${policies.length + 1}`;
  let pickedFile = null;
  openModal(`
    <div class="modal-head">
      <h3>Import Policy Draft (PDF / DOCX)</h3>
      <button class="btn icon-btn subtle" id="m-close" type="button">×</button>
    </div>
    <p class="sub" style="margin-bottom:12px">Extracts sections and edge cases into an editable <b>draft</b>. Review changes in Visual Builder before publishing.</p>
    <div class="form-group">
      <label>New Draft Version Name</label>
      <input type="text" id="ip-name" value="${esc(suggestion)}" placeholder="e.g. v2">
    </div>
    <div class="dropzone" id="ip-dz">
      <input type="file" id="ip-file" accept=".pdf,.docx,.txt,.md" class="hidden">
      <div class="dropzone-title">Drop a .pdf, .docx, .txt, or .md policy document here</div>
      <div class="dropzone-sub">Converted into structured sections &amp; edge cases (never auto-published)</div>
      <div id="ip-picked"></div>
    </div>
    <div class="modal-foot">
      <button class="btn" id="m-cancel" type="button">Cancel</button>
      <button class="btn primary" id="ip-submit" type="button">Import as Draft</button>
    </div>`);

  modalEl.querySelector("#m-close").onclick = closeModal;
  modalEl.querySelector("#m-cancel").onclick = closeModal;
  const dz = modalEl.querySelector("#ip-dz");
  const fileInp = modalEl.querySelector("#ip-file");
  const setFile = (f) => {
    if (!f) return;
    pickedFile = f;
    modalEl.querySelector("#ip-picked").innerHTML = `<span class="file-chip">✓ ${esc(f.name)} (${(f.size / 1024).toFixed(1)} KB)</span>`;
  };
  dz.onclick = () => fileInp.click();
  fileInp.onchange = () => setFile(fileInp.files[0]);
  dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("drag"); };
  dz.ondragleave = () => dz.classList.remove("drag");
  dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove("drag"); setFile(e.dataTransfer.files[0]); };

  modalEl.querySelector("#ip-submit").onclick = async () => {
    const version = modalEl.querySelector("#ip-name").value.trim();
    if (!version) { toast("Version name is required", "err"); return; }
    if (!pickedFile) { toast("Choose a .pdf, .docx, .txt, or .md file first", "err"); return; }
    const btn = modalEl.querySelector("#ip-submit");
    btn.disabled = true;
    btn.textContent = "Extracting…";
    try {
      const fd = new FormData();
      fd.append("file", pickedFile, pickedFile.name);
      const res = await fetch(`/api/policies/import?version=${encodeURIComponent(version)}&filename=${encodeURIComponent(pickedFile.name)}`, {
        method: "POST",
        body: fd,
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail || body));
      draftCache = null;
      policyEditorMode = "visual";
      closeModal();
      toast(`Imported draft ${version} (${body.parser})`);
      location.hash = `#/policies/${encodeURIComponent(version)}`;
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "Import as Draft";
      toast(err.message, "err");
    }
  };
}

function computePolicyDiff(draftBody, activePolicy) {
  if (!activePolicy) return [{ kind: "added", label: "NEW", text: "No active policy to compare against." }];
  const base = activePolicy.body;
  const items = [];
  if (draftBody.decision_rule !== base.decision_rule) {
    items.push({ kind: "changed", label: "RULE", text: `Decision rule updated.` });
  }
  const baseMap = Object.fromEntries((base.sections || []).map((s) => [s.id, s]));
  const draftMap = Object.fromEntries((draftBody.sections || []).map((s) => [s.id, s]));
  for (const s of draftBody.sections || []) {
    if (!baseMap[s.id]) items.push({ kind: "added", label: `+ ${s.id}`, text: `${s.title}: ${s.text}` });
    else if (baseMap[s.id].title !== s.title || baseMap[s.id].text !== s.text) {
      items.push({ kind: "changed", label: `~ ${s.id}`, text: `${s.title}: ${s.text}` });
    }
  }
  for (const s of base.sections || []) {
    if (!draftMap[s.id]) items.push({ kind: "removed", label: `- ${s.id}`, text: `${s.title}` });
  }
  const baseEdges = new Set(base.edge_cases || []);
  const draftEdges = new Set(draftBody.edge_cases || []);
  for (const c of draftEdges) if (!baseEdges.has(c)) items.push({ kind: "added", label: "+ EDGE", text: c });
  for (const c of baseEdges) if (!draftEdges.has(c)) items.push({ kind: "removed", label: "- EDGE", text: c });
  return items;
}

function renderDraftWorkspace(body, activePolicy) {
  const diffs = computePolicyDiff(body, activePolicy);
  return `
    <div class="subtabs" style="margin-top:6px">
      <button class="subtab ${policyEditorMode === "visual" ? "active" : ""}" data-emode="visual" type="button">Visual Builder</button>
      <button class="subtab ${policyEditorMode === "diff" ? "active" : ""}" data-emode="diff" type="button">Changes vs ${esc(activePolicy?.version || "Active")} (${diffs.length})</button>
      <button class="subtab ${policyEditorMode === "json" ? "active" : ""}" data-emode="json" type="button">Raw JSON</button>
    </div>

    ${policyEditorMode === "visual" ? `
      <div class="form-group"><label>Policy Title</label><input type="text" id="pe-title" value="${esc(body.title)}"></div>
      <div class="form-group"><label>Decision Rule</label><textarea id="pe-rule" rows="2">${esc(body.decision_rule)}</textarea></div>
      <h2>Policy Sections (${body.sections.length})</h2>
      <div id="pe-sections">${body.sections.map((s) => secEditHtml(s)).join("")}</div>
      <button class="btn small subtle" id="add-sec" type="button">+ Add Section</button>

      <h2>Edge Cases (${(body.edge_cases || []).length})</h2>
      <div id="pe-edges">${(body.edge_cases || []).map((c) => edgeEditHtml(c)).join("")}</div>
      <button class="btn small subtle" id="add-edge" type="button">+ Add Edge Case</button>
    ` : policyEditorMode === "diff" ? `
      <p class="sub" style="margin-bottom:12px">Review exact changes compared to currently active policy <b>${esc(activePolicy?.version || "—")}</b> before publishing.</p>
      ${diffs.length ? diffs.map((x) => `<div class="diff-item ${x.kind}"><span class="diff-tag">${esc(x.label)}</span>${esc(x.text)}</div>`).join("")
        : `<div class="empty" style="padding:24px">No differences from ${esc(activePolicy?.version || "active policy")}.</div>`}
    ` : `
      <textarea class="json-box" id="pe-json">${esc(JSON.stringify(body, null, 2))}</textarea>
    `}

    <div class="row" style="margin-top:18px;padding-top:12px;border-top:1px solid var(--line);justify-content:flex-end">
      <button class="btn" id="save-draft" type="button">Save Draft</button>
      <button class="btn primary" id="pub-draft" type="button">Publish &amp; Activate</button>
    </div>`;
}

function secEditHtml(s = { id: "", title: "", text: "" }) {
  return `<div class="sec-edit">
    <div class="sec-edit-top">
      <input type="text" class="se-id mono" placeholder="§6" value="${esc(s.id)}">
      <input type="text" class="se-title" placeholder="Section title" value="${esc(s.title)}">
      <button class="btn small danger rm-sec" type="button">×</button>
    </div>
    <textarea class="se-text" rows="2" style="width:100%;padding:7px 9px;border:1px solid var(--line);border-radius:var(--radius-sm);background:var(--surface)" placeholder="Rule description…">${esc(s.text)}</textarea>
  </div>`;
}

function edgeEditHtml(text = "") {
  return `<div class="edge-edit">
    <input type="text" class="ee-text" value="${esc(text)}" placeholder="Edge case rule…">
    <button class="btn small danger rm-edge" type="button">×</button>
  </div>`;
}

function captureDraftEdits() {
  if (policyEditorMode === "visual") {
    const sectionsList = [...document.querySelectorAll(".sec-edit")].map((card) => ({
      id: card.querySelector(".se-id").value.trim(),
      title: card.querySelector(".se-title").value.trim(),
      text: card.querySelector(".se-text").value.trim(),
    })).filter((s) => s.id || s.title || s.text);
    const edgeCases = [...document.querySelectorAll(".ee-text")].map((i) => i.value.trim()).filter(Boolean);
    draftCache.body = {
      title: document.getElementById("pe-title").value.trim(),
      decision_rule: document.getElementById("pe-rule").value.trim(),
      sections: sectionsList,
      edge_cases: edgeCases,
    };
  } else if (policyEditorMode === "json") {
    draftCache.body = JSON.parse(document.getElementById("pe-json").value);
  }
  return draftCache.body;
}

function wireDraftWorkspace(current, activePolicy) {
  const persist = async () => {
    const body = captureDraftEdits();
    await api(`/api/policies/${encodeURIComponent(current.version)}`, { method: "PATCH", body: JSON.stringify({ body }) });
  };

  view.querySelectorAll("[data-emode]").forEach((btn) => btn.onclick = () => {
    if (btn.dataset.emode === policyEditorMode) return;
    try {
      captureDraftEdits();
      policyEditorMode = btn.dataset.emode;
      renderPolicies(current.version);
    } catch (err) { toast(`Invalid JSON: ${err.message}`, "err"); }
  });

  view.querySelector("#add-sec")?.addEventListener("click", () => {
    const n = document.querySelectorAll(".sec-edit").length + 1;
    document.getElementById("pe-sections").insertAdjacentHTML("beforeend", secEditHtml({ id: `§${n}`, title: "", text: "" }));
  });
  view.querySelector("#add-edge")?.addEventListener("click", () => {
    document.getElementById("pe-edges").insertAdjacentHTML("beforeend", edgeEditHtml(""));
  });
  view.querySelector("#pe-sections")?.addEventListener("click", (e) => {
    if (e.target.classList.contains("rm-sec")) e.target.closest(".sec-edit").remove();
  });
  view.querySelector("#pe-edges")?.addEventListener("click", (e) => {
    if (e.target.classList.contains("rm-edge")) e.target.closest(".edge-edit").remove();
  });

  view.querySelector("#save-draft").onclick = async () => {
    try { await persist(); toast(`Draft ${current.version} saved`); } catch (err) { toast(err.message, "err"); }
  };
  view.querySelector("#pub-draft").onclick = () => {
    let diffCount = 0;
    try { diffCount = computePolicyDiff(captureDraftEdits(), activePolicy).length; } catch (err) { toast(err.message, "err"); return; }
    openConfirmModal({
      title: `Publish & Activate ${current.version}?`,
      message: `${current.version} (${diffCount} change(s) vs ${activePolicy?.version || "none"}) will become immutable and active for all new postings. In-flight tasks keep their pinned policy.`,
      confirmText: `Publish ${current.version}`,
      onConfirm: async () => {
        await persist();
        await api(`/api/policies/${encodeURIComponent(current.version)}/publish`, { method: "POST" });
        draftCache = null;
        toast(`Published & activated ${current.version}`);
        renderPolicies(current.version);
      },
    });
  };
}

function renderPublishedWorkspace(current, onThis, totalJobs) {
  const remaining = Math.max(0, totalJobs - onThis);
  return `
    <h2>Decision Rule</h2>
    <p class="rationale" style="margin-top:0">${esc(current.body.decision_rule)}</p>

    <h2>Sections (${current.body.sections.length})</h2>
    ${current.body.sections.map((s) => `
      <div class="rule-card">
        <div class="rc-head"><span class="sec">${esc(s.id)}</span><span class="rc-title">${esc(s.title)}</span></div>
        <div class="rc-text">${esc(s.text)}</div>
      </div>`).join("")}

    ${current.body.edge_cases?.length ? `
      <h2>Edge Cases</h2>
      <div class="callout" style="margin-top:0"><ul style="margin:0 0 0 18px;padding:0">${current.body.edge_cases.map((c) => `<li>${esc(c)}</li>`).join("")}</ul></div>` : ""}

    <div class="row" style="margin-top:18px;padding-top:14px;border-top:1px solid var(--line);justify-content:space-between">
      <div class="sub" style="margin:0">
        <b>${remaining}</b> posting(s) not yet labeled under ${esc(current.version)}. Backfill runs on the low-priority queue behind live traffic.
      </div>
      <div class="row">
        ${!current.is_active ? `<button class="btn" id="activate-btn" type="button">Activate (Rollback)</button>` : ""}
        <button class="btn primary" id="backfill-btn" type="button">Apply to All Postings (${remaining})</button>
      </div>
    </div>`;
}

function wirePublishedWorkspace(current) {
  view.querySelector("#backfill-btn").onclick = async () => {
    try {
      const r = await api(`/api/policies/${encodeURIComponent(current.version)}/relabel`, { method: "POST" });
      toast(`Queued ${r.queued} posting(s) on backfill queue`);
      renderPolicies(current.version);
    } catch (err) { toast(err.message, "err"); }
  };
  view.querySelector("#activate-btn")?.addEventListener("click", () => {
    openConfirmModal({
      title: `Rollback to ${current.version}?`,
      message: `All new postings will use ${current.version}. All historical decisions under newer policies remain preserved.`,
      confirmText: `Activate ${current.version}`,
      onConfirm: async () => {
        await api(`/api/policies/${encodeURIComponent(current.version)}/activate`, { method: "POST" });
        toast(`Activated ${current.version}`);
        renderPolicies(current.version);
      },
    });
  });
}

// ---------- Router ----------
function route() {
  clearTimeout(refreshTimer);
  if (drawerJobId) closeDrawer();
  const [, page, arg] = location.hash.split("/");
  document.querySelectorAll("[data-nav]").forEach((a) =>
    a.classList.toggle("active", a.dataset.nav === (page === "policies" ? "policies" : "worklist")));
  fetchStats();
  if (page === "posting" && arg) return renderInspectorPage(decodeURIComponent(arg));
  if (page === "policies") return renderPolicies(arg && decodeURIComponent(arg));
  return renderWorklist();
}
window.addEventListener("hashchange", route);
route();
