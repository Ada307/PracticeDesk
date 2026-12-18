let state = {
  token: localStorage.getItem("pd_token") || "",
  user: null,
  firms: [],
  workspaces: [],
  activeWsId: null,
  docs: [],
  selectedDocId: null,
  extraction: null,
  currentPage: 1,
  highlightBbox: null,
  pollTimer: null,
};

const $ = (id) => document.getElementById(id);

async function api(path, opts = {}) {
  const headers = opts.headers ? { ...opts.headers } : {};
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  const res = await fetch(path, { ...opts, headers, credentials: "same-origin" });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    const msg = (data && data.detail) ? data.detail : `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data;
}

function setAlert(el, msg, kind = "error") {
  el.textContent = msg;
  el.className = `alert alert-${kind}`;
  el.classList.remove("hidden");
}

function clearAlert(el) {
  el.classList.add("hidden");
  el.textContent = "";
}

async function initSession() {
  try {
    const me = await api("/api/auth/me");
    onAuthenticated(me);
  } catch {
    showAuth();
  }
}

function showAuth() {
  stopPolling();
  $("auth-view").classList.remove("hidden");
  $("app-view").classList.add("hidden");
  $("topbar-controls").classList.add("hidden");
  $("active-firm-badge").classList.add("hidden");
  $("active-ws-badge").classList.add("hidden");
}

function onAuthenticated(payload) {
  state.user = payload.user;
  state.firms = payload.firms || [];
  state.workspaces = payload.workspaces || [];

  $("auth-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  $("topbar-controls").classList.remove("hidden");
  $("user-label").textContent = state.user.email;

  const wsSelect = $("ws-select");
  wsSelect.innerHTML = "";
  if (state.workspaces.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No assigned workspaces";
    wsSelect.appendChild(opt);
    state.activeWsId = null;
    $("active-firm-badge").classList.add("hidden");
    $("active-ws-badge").classList.add("hidden");
    $("docs-list").innerHTML = "<div class='empty-state'>No workspaces available. Create a firm and client workspace via Manage Firm &amp; Access.</div>";
    $("chat-history").innerHTML = "";
  } else {
    state.workspaces.forEach((w) => {
      const opt = document.createElement("option");
      opt.value = w.id;
      opt.textContent = `${w.firm_name} / ${w.name} (${w.role})`;
      wsSelect.appendChild(opt);
    });
    const stillValid = state.workspaces.some((w) => w.id === state.activeWsId);
    state.activeWsId = stillValid ? state.activeWsId : state.workspaces[0].id;
    wsSelect.value = String(state.activeWsId);
    switchWorkspace(state.activeWsId);
  }
  populateManageSelect();
}

function populateManageSelect() {
  const sel = $("manage-firm-select");
  sel.innerHTML = "";
  state.firms.forEach((f) => {
    const opt = document.createElement("option");
    opt.value = f.id;
    opt.textContent = `${f.name} (${f.role})`;
    sel.appendChild(opt);
  });
}

async function switchWorkspace(wsId) {
  state.activeWsId = Number(wsId);
  state.selectedDocId = null;
  state.extraction = null;
  state.highlightBbox = null;
  resetInspector();

  const ws = state.workspaces.find((w) => w.id === state.activeWsId);
  if (ws) {
    $("active-firm-badge").textContent = `Firm: ${ws.firm_name}`;
    $("active-firm-badge").classList.remove("hidden");
    $("active-ws-badge").textContent = `Client: ${ws.name}`;
    $("active-ws-badge").classList.remove("hidden");
  }
  await Promise.all([loadDocuments(), loadChatHistory()]);
}

function resetInspector() {
  $("inspector-title").textContent = "Extraction & Evidence Inspector";
  $("inspector-actions").classList.add("hidden");
  $("inspector-empty").classList.remove("hidden");
  $("inspector-body").classList.add("hidden");
}

function startPolling() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(loadDocuments, 1800);
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

async function loadDocuments() {
  if (!state.activeWsId) return;
  try {
    const data = await api(`/api/workspaces/${state.activeWsId}/documents`);
    state.docs = data.documents || [];
    $("index-rev-bar").textContent = `Index revision: ${data.workspace.index_revision} | Total docs: ${state.docs.length}`;
    renderDocsList();
    renderDocFilter();
    const hasPending = state.docs.some((d) => d.status === "Queued" || d.status === "Processing");
    if (hasPending) startPolling(); else stopPolling();
  } catch (e) {
    $("docs-list").innerHTML = `<div class="alert alert-error">${e.message}</div>`;
  }
}

function renderDocFilter() {
  const sel = $("chat-doc-filter");
  const prev = sel.value;
  sel.innerHTML = `<option value="">All Ready documents in workspace</option>`;
  state.docs.filter((d) => d.status === "Ready").forEach((d) => {
    const opt = document.createElement("option");
    opt.value = String(d.id);
    opt.textContent = `${d.filename} (${d.document_type || "doc"})`;
    sel.appendChild(opt);
  });
  if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
}

function renderDocsList() {
  const box = $("docs-list");
  if (state.docs.length === 0) {
    box.innerHTML = "<div class='empty-state'>No documents uploaded yet.</div>";
    return;
  }
  box.innerHTML = "";
  state.docs.forEach((d) => {
    const div = document.createElement("div");
    div.className = `doc-item ${state.selectedDocId === d.id ? "active" : ""}`;
    const job = d.job;
    const stageTxt = job ? `Stage: ${job.stage} (${job.attempts}/${job.max_attempts})` : "";
    const warnTxt = d.warnings && d.warnings.length ? ` | ${d.warnings.length} warning(s)` : "";
    const errTxt = (job && job.error_message) ? `<div class="muted-sm" style="color:#991b1b;margin-top:4px;">${escapeHtml(job.error_message)}</div>` : "";
    div.innerHTML = `
      <div class="doc-item-top">
        <span class="doc-name">${escapeHtml(d.filename)}</span>
        <span class="status-pill status-${d.status}">${d.status}</span>
      </div>
      <div class="muted-sm">${escapeHtml(stageTxt)}${escapeHtml(warnTxt)}</div>
      ${errTxt}
    `;
    div.addEventListener("click", () => {
      if (d.status === "Ready") openExtraction(d.id, 1, null);
    });
    if (d.status === "Failed" && job && job.attempts < job.max_attempts) {
      const btn = document.createElement("button");
      btn.className = "btn btn-secondary btn-sm";
      btn.style.marginTop = "6px";
      btn.textContent = "Retry Job";
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        await api(`/api/workspaces/${state.activeWsId}/jobs/${job.id}/retry`, { method: "POST" });
        await loadDocuments();
      });
      div.appendChild(btn);
    }
    box.appendChild(div);
  });
}

async function openExtraction(docId, pageNum = 1, bbox = null) {
  state.selectedDocId = docId;
  state.currentPage = pageNum;
  state.highlightBbox = bbox;
  renderDocsList();

  const data = await api(`/api/workspaces/${state.activeWsId}/documents/${docId}/extraction`);
  state.extraction = data;

  $("inspector-title").textContent = `${data.document.filename} (${data.document.document_type || "document"})`;
  $("inspector-empty").classList.add("hidden");
  $("inspector-body").classList.remove("hidden");
  $("inspector-actions").classList.remove("hidden");
  $("btn-export-json").href = `/api/workspaces/${state.activeWsId}/documents/${docId}/export`;
  $("btn-download-orig").href = `/api/workspaces/${state.activeWsId}/documents/${docId}/file`;

  const warnEl = $("inspector-warnings");
  const warns = data.document.warnings || [];
  if (warns.length) {
    warnEl.textContent = "Warnings: " + warns.join(" | ");
    warnEl.classList.remove("hidden");
  } else {
    warnEl.classList.add("hidden");
  }

  renderStructuredSummary(data.structured);
  renderPageView();
}

function renderStructuredSummary(st) {
  const grid = $("structured-summary");
  grid.innerHTML = "";
  if (!st) return;

  const fields = [
    ["Document Type", st.document_type],
    ["Vendor / Supplier", st.vendor ? st.vendor.value : "—"],
    ["Bill-To Party", st.bill_to ? st.bill_to.value : "—"],
    ["Manufacturer", st.manufacturer ? st.manufacturer.value : "—"],
    ["GST Registrant", st.registrant ? st.registrant.value : "—"],
    ["Invoice / Doc #", st.invoice_number ? st.invoice_number.value : "—"],
    ["Original Invoice Ref", st.original_invoice_ref ? st.original_invoice_ref.value : "—"],
    ["Date", st.date ? st.date.value : "—"],
    ["Currency", st.currency ? st.currency.value : "—"],
    ["GSTINs", (st.gstins || []).map((g) => `${g.role}: ${g.value}`).join("; ") || "—"],
    ["Reported Total", st.reported_total ? String(st.reported_total.value) : "—"],
    ["Computed Line Sum", st.computed_line_sum !== null && st.computed_line_sum !== undefined ? String(st.computed_line_sum) : "—"],
    ["Reconciliation", st.reconciliation_status || "—"],
  ];

  fields.forEach(([label, val]) => {
    const box = document.createElement("div");
    box.className = "kv-box";
    box.innerHTML = `<div class="kv-label">${escapeHtml(label)}</div><div class="kv-val">${escapeHtml(String(val))}</div>`;
    grid.appendChild(box);
  });

  const items = st.line_items || [];
  const tbody = $("line-items-body");
  tbody.innerHTML = "";
  if (items.length > 0) {
    $("line-items-wrap").classList.remove("hidden");
    items.slice(0, 200).forEach((it) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${escapeHtml(it.sku || "—")}</td>
        <td>${escapeHtml(it.description || "—")}</td>
        <td>${it.quantity !== null && it.quantity !== undefined ? it.quantity : "—"}</td>
        <td>${it.unit_price !== null && it.unit_price !== undefined ? it.unit_price : "—"}</td>
        <td>${it.amount !== null && it.amount !== undefined ? it.amount : "—"}</td>
        <td>${it.source ? it.source.page : "—"}</td>
      `;
      tr.style.cursor = "pointer";
      tr.addEventListener("click", () => {
        if (it.source) {
          state.currentPage = it.source.page;
          state.highlightBbox = it.source.bbox;
          renderPageView();
        }
      });
      tbody.appendChild(tr);
    });
  } else {
    $("line-items-wrap").classList.add("hidden");
  }
}

function renderPageView() {
  const pages = (state.extraction && state.extraction.pages) || [];
  if (!pages.length) return;
  if (state.currentPage < 1) state.currentPage = 1;
  if (state.currentPage > pages.length) state.currentPage = pages.length;
  const p = pages[state.currentPage - 1];

  $("page-indicator").textContent = `Page ${p.page_number} of ${pages.length}`;
  $("page-meta").textContent = `Method: ${p.extraction_method} | Rotation: ${p.rotation_applied}° | Flagged regions: ${p.flagged_regions.length}`;
  $("page-transcription").textContent = p.transcription || "(Empty page)";
  $("page-image").src = p.image_url;

  const ov = $("bbox-overlay");
  if (state.highlightBbox && state.highlightBbox.length === 4) {
    const [x0, y0, x1, y1] = state.highlightBbox;
    ov.style.left = `${x0 * 100}%`;
    ov.style.top = `${y0 * 100}%`;
    ov.style.width = `${Math.max(2, (x1 - x0) * 100)}%`;
    ov.style.height = `${Math.max(1.5, (y1 - y0) * 100)}%`;
    ov.classList.remove("hidden");
  } else {
    ov.classList.add("hidden");
  }
}

async function loadChatHistory() {
  if (!state.activeWsId) return;
  const data = await api(`/api/workspaces/${state.activeWsId}/chat`);
  const box = $("chat-history");
  box.innerHTML = "";
  (data.messages || []).forEach((m) => appendChatMessage(m));
  box.scrollTop = box.scrollHeight;
}

function appendChatMessage(m) {
  const box = $("chat-history");
  const div = document.createElement("div");
  div.className = `msg msg-${m.role}`;
  if (m.role === "assistant" && m.cache_status) {
    const badge = document.createElement("div");
    badge.className = `cache-badge cache-${m.cache_status}`;
    badge.textContent = `Cache: ${m.cache_status}`;
    div.appendChild(badge);
  }
  const textNode = document.createElement("div");
  textNode.textContent = m.content;
  div.appendChild(textNode);

  if (m.citations && m.citations.length) {
    const cList = document.createElement("div");
    cList.className = "citations-list";
    m.citations.forEach((c, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "citation-btn";
      btn.innerHTML = `<strong>[${idx + 1}] ${escapeHtml(c.filename)} — Page ${c.page_number}</strong> (${escapeHtml(c.section_title)})<br><span class="muted-sm">${escapeHtml(c.content.slice(0, 180))}...</span>`;
      btn.addEventListener("click", () => openExtraction(c.document_id, c.page_number, c.bbox));
      cList.appendChild(btn);
    });
    div.appendChild(cList);
  }
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// Event bindings
$("tab-login").addEventListener("click", () => {
  $("tab-login").classList.add("active");
  $("tab-register").classList.remove("active");
  $("login-form").classList.remove("hidden");
  $("register-form").classList.add("hidden");
  clearAlert($("auth-error"));
});
$("tab-register").addEventListener("click", () => {
  $("tab-register").classList.add("active");
  $("tab-login").classList.remove("active");
  $("register-form").classList.remove("hidden");
  $("login-form").classList.add("hidden");
  clearAlert($("auth-error"));
});

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearAlert($("auth-error"));
  try {
    const res = await api("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: $("login-email").value, password: $("login-password").value }),
    });
    state.token = res.access_token;
    localStorage.setItem("pd_token", state.token);
    onAuthenticated(res);
  } catch (err) {
    setAlert($("auth-error"), err.message);
  }
});

$("register-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  clearAlert($("auth-error"));
  try {
    const res = await api("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        full_name: $("reg-name").value,
        email: $("reg-email").value,
        password: $("reg-password").value,
        practice_name: $("reg-practice").value || null,
      }),
    });
    state.token = res.access_token;
    localStorage.setItem("pd_token", state.token);
    onAuthenticated(res);
  } catch (err) {
    setAlert($("auth-error"), err.message);
  }
});

$("btn-logout").addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" }).catch(() => {});
  state.token = "";
  localStorage.removeItem("pd_token");
  showAuth();
});

$("ws-select").addEventListener("change", (e) => {
  if (e.target.value) switchWorkspace(e.target.value);
});

$("btn-refresh-docs").addEventListener("click", loadDocuments);
$("btn-prev-page").addEventListener("click", () => { state.currentPage--; state.highlightBbox = null; renderPageView(); });
$("btn-next-page").addEventListener("click", () => { state.currentPage++; state.highlightBbox = null; renderPageView(); });

$("upload-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.activeWsId) return;
  const files = $("file-input").files;
  if (!files.length) return;
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  fd.append("simulate_transient_error", $("sim-error").checked ? "true" : "false");

  const stEl = $("upload-status");
  try {
    const res = await api(`/api/workspaces/${state.activeWsId}/documents`, { method: "POST", body: fd });
    const acc = res.accepted.map((a) => `${a.filename} (doc #${a.document_id}${a.deduplicated ? ", deduplicated" : ""})`).join("; ");
    const rej = res.rejected.map((r) => `${r.filename}: ${r.error}`).join("; ");
    setAlert(stEl, `Queued: ${acc}${rej ? " | Rejected: " + rej : ""}`, rej && !acc ? "error" : "ok");
    $("file-input").value = "";
    $("sim-error").checked = false;
    await loadDocuments();
  } catch (err) {
    setAlert(stEl, err.message, "error");
  }
});

$("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.activeWsId) return;
  const q = $("chat-input").value.trim();
  if (!q) return;
  const docFilter = $("chat-doc-filter").value ? Number($("chat-doc-filter").value) : null;
  $("chat-input").value = "";
  appendChatMessage({ role: "user", content: q, citations: [] });
  try {
    const res = await api(`/api/workspaces/${state.activeWsId}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: q, document_id: docFilter }),
    });
    appendChatMessage({
      role: "assistant",
      content: res.answer,
      citations: res.citations,
      cache_status: res.cache_status,
    });
  } catch (err) {
    appendChatMessage({ role: "assistant", content: `Error: ${err.message}`, citations: [] });
  }
});

$("btn-clear-chat").addEventListener("click", async () => {
  if (!state.activeWsId) return;
  await api(`/api/workspaces/${state.activeWsId}/chat`, { method: "DELETE" });
  $("chat-history").innerHTML = "";
});

// Manage modal
$("btn-manage").addEventListener("click", () => { clearAlert($("manage-msg")); $("manage-modal").classList.remove("hidden"); });
$("btn-close-manage").addEventListener("click", () => $("manage-modal").classList.add("hidden"));

$("create-firm-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/firms", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: $("new-firm-name").value }),
    });
    $("new-firm-name").value = "";
    const me = await api("/api/auth/me");
    onAuthenticated(me);
    setAlert($("manage-msg"), "Firm created.", "ok");
  } catch (err) { setAlert($("manage-msg"), err.message); }
});

$("create-ws-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fid = $("manage-firm-select").value;
  if (!fid) return;
  try {
    await api(`/api/firms/${fid}/workspaces`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: $("new-ws-name").value }),
    });
    $("new-ws-name").value = "";
    const me = await api("/api/auth/me");
    onAuthenticated(me);
    setAlert($("manage-msg"), "Client workspace created.", "ok");
  } catch (err) { setAlert($("manage-msg"), err.message); }
});

$("add-firm-member-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fid = $("manage-firm-select").value;
  if (!fid) return;
  try {
    await api(`/api/firms/${fid}/members`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: $("fm-email").value,
        full_name: $("fm-name").value || null,
        password: $("fm-pass").value || null,
        role: $("fm-role").value,
      }),
    });
    setAlert($("manage-msg"), "Firm member added/updated.", "ok");
  } catch (err) { setAlert($("manage-msg"), err.message); }
});

$("add-ws-member-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.activeWsId) return;
  try {
    await api(`/api/workspaces/${state.activeWsId}/members`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: $("wm-email").value }),
    });
    setAlert($("manage-msg"), "Member assigned to active workspace.", "ok");
  } catch (err) { setAlert($("manage-msg"), err.message); }
});

initSession();
