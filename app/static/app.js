// Literature Lab front end (no build step)
let projects = [], currentProject = null, papers = [], selectedPaper = null;
let sortKey = "added_at", sortDir = -1, currentTab = "papers", currentPage = "overview";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts = {}) {
  const o = { ...opts };
  if (o.body && !(o.body instanceof FormData)) { o.headers = { "Content-Type": "application/json" }; o.body = JSON.stringify(o.body); }
  const r = await fetch(path, o);
  if (!r.ok) {
    let msg = await r.text();
    try { msg = JSON.parse(msg).detail || msg; } catch {}
    throw new Error(msg);
  }
  const ct = r.headers.get("content-type") || "";
  return ct.includes("json") ? r.json() : r.text();
}

function toast(msg, ms = 3500) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(t._h); t._h = setTimeout(() => (t.hidden = true), ms);
}

// ---------------------------------------------------------------- projects
async function loadProjects(selectId) {
  projects = await api("/api/projects");
  const nav = $("#project-list");
  nav.innerHTML = projects.map((p) =>
    `<div class="proj ${currentProject && p.id === currentProject.id ? "active" : ""}" data-id="${p.id}">
      <span>${esc(p.name)}</span><span class="count">${p.n_papers}</span></div>`).join("");
  nav.querySelectorAll(".proj").forEach((el) => (el.onclick = () => selectProject(+el.dataset.id)));
  $("#empty-state").hidden = projects.length > 0;
  let saved = null; try { saved = +localStorage.getItem("pt-project"); } catch {}
  const want = selectId ?? currentProject?.id ?? saved;
  const p = projects.find((x) => x.id === want) || projects[0];
  if (p && (!currentProject || p.id !== currentProject.id || selectId)) selectProject(p.id);
  if (!p) { currentProject = null; $("#project-view").hidden = true; }
}

async function selectProject(id) {
  currentProject = projects.find((p) => p.id === id);
  try { localStorage.setItem("pt-project", id); } catch {}
  document.querySelectorAll(".proj").forEach((el) => el.classList.toggle("active", +el.dataset.id === id));
  $("#project-view").hidden = false; $("#empty-state").hidden = true;
  $("#project-name").textContent = currentProject.name;
  $("#project-desc").textContent = currentProject.description || "";
  $("#drop-project").textContent = currentProject.name;
  ["bib", "apa", "csv"].forEach((f) => ($("#exp-" + f).href = `/api/projects/${id}/export?fmt=${f === "bib" ? "bibtex" : f}`));
  closeDrawer(); closeArtifact(); currentPage = "overview"; selectedSources = null;
  searchSequence++;
  $("#embed-uploads").checked = false;
  $("#ask-assisted").checked = $("#ask-notes").checked = $("#ask-web").checked = false;
  $("#passage-search-input").value = ""; $("#passage-search-results").hidden = true; $("#passage-search-results").innerHTML = ""; $("#passage-search-clear").hidden = true;
  $("#chat-log").innerHTML = ""; $("#lint-report").innerHTML = ""; clearInterval(lintTimer); lintTimer = null; lintJob = null;
  clearInterval(backfillTimer); backfillTimer = null; $("#backfill-status").hidden = true;
  await loadPapers();
  showTab(currentTab);
}

function openProjectDialog(p = null) {
  const d = $("#project-dialog");
  $("#project-dialog-title").textContent = p ? "Edit project" : "New project";
  $("#pf-name").value = p?.name || ""; $("#pf-desc").value = p?.description || "";
  $("#pf-delete").hidden = !p;
  d._project = p; d.showModal();
}
$("#new-project").onclick = () => openProjectDialog();
$("#empty-new-project").onclick = () => openProjectDialog();
$("#edit-project-btn").onclick = () => openProjectDialog(currentProject);
$("#schema-btn").onclick = () => openSchema();
$("#drawer-close").onclick = () => closeDrawer();
$("#project-dialog").addEventListener("close", async () => {
  const d = $("#project-dialog");
  if (d.returnValue !== "ok") return;
  const body = { name: $("#pf-name").value, description: $("#pf-desc").value };
  try {
    const p = d._project ? await api(`/api/projects/${d._project.id}`, { method: "PATCH", body })
                         : await api("/api/projects", { method: "POST", body });
    await loadProjects(p.id);
  } catch (e) { toast(e.message); }
});
$("#pf-delete").onclick = async () => {
  const d = $("#project-dialog");
  if (!(await confirmDialog({
    title: "Delete project?",
    text: `Delete project "${d._project.name}"? Its folder is moved to the trash folder inside your data folder.`,
    ok: "Delete project",
    danger: true,
  }))) return;
  await api(`/api/projects/${d._project.id}`, { method: "DELETE" });
  d.close(); currentProject = null; await loadProjects();
};

async function openSchema() {
  const r = await api(`/api/projects/${currentProject.id}/schema`);
  $("#schema-text").value = r.text; $("#schema-dialog").showModal();
}
$("#schema-dialog").addEventListener("close", async () => {
  if ($("#schema-dialog").returnValue !== "ok") return;
  await api(`/api/projects/${currentProject.id}/schema`, { method: "PUT", body: { text: $("#schema-text").value } });
  toast("Wiki rules saved");
});

// ---------------------------------------------------------------- tabs
document.querySelectorAll(".tab").forEach((t) => (t.onclick = () => showTab(t.dataset.tab)));
function showTab(name) {
  currentTab = name;
  if (name !== "papers") closeDrawer();
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".tab-body").forEach((b) => (b.hidden = b.id !== "tab-" + name));
  if (name === "wiki") loadWiki();
  if (name === "ask") loadChats();
  if (name === "desk") { loadNotes(); loadPodcasts(); renderOutputButtons(); renderSources(); }
  if (name === "lint") { loadLint(); refreshBackfill(); }
  $("#scope-bar").hidden = !["ask", "desk"].includes(name);
}

// ---------------------------------------------------------------- papers
async function loadPapers() {
  if (!currentProject) return;
  const projectId = currentProject.id;
  const response = await api(`/api/projects/${projectId}/papers`);
  if (currentProject?.id !== projectId) return;
  papers = response;
  renderVectors();
  $("#paper-count").textContent = papers.length;
  const proj = projects.find((p) => p.id === currentProject.id);
  if (proj && proj.n_papers !== papers.length) { proj.n_papers = papers.length; const c = document.querySelector(`.proj[data-id="${proj.id}"] .count`); if (c) c.textContent = papers.length; }
  renderPapers();
  if (selectedPaper) {
    const fresh = papers.find((p) => p.id === selectedPaper.id);
    if (fresh && ["meta_status", "wiki_status", "index_status", "vector_status", "embedded", "passages"].some(k => fresh[k] !== selectedPaper[k])) {
      selectedPaper = fresh; if (!drawerDirty) renderDrawer();
    }
  }
}

let bridgeEnabled = false;
const buildingVectors = p => ["queued", "running", "pending"].includes(p.vector_status);
function renderVectors() {
  const count = key => papers.reduce((sum, p) => sum + (p[key] || 0), 0);
  const indexed = count("embedded");
  $("#semantic-tools").hidden = !bridgeEnabled;
  $("#search-hybrid").hidden = $("#semantic-option").hidden = $("#assisted-hybrid").hidden = !bridgeEnabled || !indexed;
  $("#vector-coverage").textContent = `${indexed} / ${count("passages")} passages indexed`;
  $("#embed-project").disabled = !papers.some(p => p.index_status === "done" && !buildingVectors(p) && p.embedded < p.passages);
}
async function queueVectors(paper) {
  const projectId = currentProject.id;
  const scope = paper ? "this paper" : "all papers in this project";
  if (!(await confirmDialog({
    title: "Build semantic index?",
    text: `Send titles and missing passages from ${scope} to your configured /v1/embeddings endpoint for semantic indexing?`,
    ok: "Start indexing",
  }))) return;
  const query = paper ? `?paper_id=${paper.id}` : "";
  const r = await api(`/api/projects/${projectId}/vectors${query}`, { method: "POST" });
  toast(`${r.queued} paper(s) queued for semantic indexing.`);
  await loadPapers();
}
$("#embed-project").onclick = () => queueVectors().catch(err => toast(err.message));

function authorShort(a) {
  if (!a || !a.length) return "";
  const fam = a.map((x) => x.split(",")[0]);
  return fam.length > 3 ? fam.slice(0, 3).join(", ") + " et al." : fam.join(", ");
}

function wikiBadge(p) {
  if (p.meta_status === "pending") return `<span class="badge pending"><span class="spin">◌</span> metadata</span>`;
  const labels = { none: "not in wiki", queued: "queued", running: "<span class='spin'>◌</span> writing", done: "in wiki", failed: "failed", paused: "paused", unknown: "unknown · review" };
  return `<span class="badge ${p.wiki_status}" title="${esc(p.wiki_error)}">${labels[p.wiki_status] || p.wiki_status}</span>`;
}

const STATUSES = ["to read", "reading", "read", "key paper", "not relevant"];
function renderPapers() {
  const q = $("#search").value.toLowerCase().trim(), sf = $("#status-filter").value;
  let rows = papers.filter((p) => (!sf || p.status === sf) && (!q ||
    [p.title, p.journal, p.notes, p.doi, p.filename, ...(p.authors || []), ...(p.tags || [])].join(" ").toLowerCase().includes(q)));
  rows.sort((a, b) => {
    let x = a[sortKey] ?? "", y = b[sortKey] ?? "";
    if (typeof x === "string") { x = x.toLowerCase(); y = String(y).toLowerCase(); }
    return (x > y ? 1 : x < y ? -1 : 0) * sortDir;
  });
  const tb = $("#paper-table tbody");
  if (!rows.length) {
    tb.innerHTML = `<tr class="empty-row"><td colspan="5">${papers.length ? "No papers match your filter." : "No papers yet. Drop PDFs above to get started."}</td></tr>`;
    return;
  }
  tb.innerHTML = rows.map((p) => `
    <tr data-id="${p.id}" class="${selectedPaper?.id === p.id ? "selected" : ""}">
      <td><div class="p-title">${esc(p.title || p.filename)}</div>
        <div class="p-authors">${esc(authorShort(p.authors))}</div>
        ${p.passages !== undefined ? `<span class="small muted">Semantic index · ${p.embedded}/${p.passages} ${buildingVectors(p) ? esc(p.vector_status) : ""}</span>
          ${p.vector_error ? `<span class="error small"> ${esc(p.vector_error)}</span>` : ""}` : ""}
        ${(p.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</td>
      <td>${p.year || ""}</td>
      <td class="journal">${esc(p.journal)}</td>
      <td><select class="status" data-id="${p.id}">${STATUSES.map((s) => `<option ${s === p.status ? "selected" : ""}>${s}</option>`).join("")}</select></td>
      <td>${wikiBadge(p)}</td>
    </tr>`).join("");
  tb.querySelectorAll("tr[data-id]").forEach((tr) => (tr.onclick = (e) => { if (e.target.tagName !== "SELECT") openDrawer(+tr.dataset.id); }));
  tb.querySelectorAll("select.status").forEach((s) => (s.onchange = async () => {
    await api(`/api/papers/${s.dataset.id}`, { method: "PATCH", body: { status: s.value } });
    papers.find((p) => p.id === +s.dataset.id).status = s.value;
  }));
}
$("#search").oninput = renderPapers;
$("#status-filter").onchange = renderPapers;
document.querySelectorAll("th[data-sort]").forEach((th) => (th.onclick = () => {
  const k = th.dataset.sort; sortDir = sortKey === k ? -sortDir : 1; sortKey = k; renderPapers();
}));
async function queueWiki(paper = null, all = false) {
  const projectId = currentProject.id;
  const dialog = $("#build-dialog");
  const retry = paper?.wiki_status === "unknown";
  const status = await api("/api/status");
  if (currentProject?.id !== projectId || dialog.open) return;
  if (!status.generation_ready) return toast(status.openai?.guidance || "Check model settings before building.", 6000);
  $("#build-title").textContent = paper ? "Build wiki for one paper" : all ? "Rebuild all papers" : "Build wiki for pending papers";
  $("#build-notice").textContent = status.provider === "openai"
    ? `Using ${status.model} via OpenAI API. Extracted PDF text, metadata and relevant wiki content will be sent to your configured endpoint.`
    : `Using ${status.model} via Ollama.`;
  $("#build-warning").hidden = !retry;
  $("#build-submit").textContent = retry ? "Retry this paper" : "Build wiki";
  $("#build-related").checked = retry ? !!paper.wiki_related : true;
  $("#build-overview").checked = retry ? !!paper.wiki_overview : true;
  dialog.returnValue = "";
  dialog.showModal();
  await new Promise(resolve => dialog.addEventListener("close", resolve, { once: true }));
  if (dialog.returnValue !== "ok") return;
  const params = new URLSearchParams({ related: $("#build-related").checked, overview: $("#build-overview").checked });
  if (all) params.set("all", "true");
  if (retry) params.set("retry_unknown", "true");
  const path = paper ? `/api/papers/${paper.id}/ingest` : `/api/projects/${projectId}/ingest-pending`;
  const r = await api(`${path}?${params}`, { method: "POST" });
  toast(r.queued ? `${Number(r.queued)} paper(s) queued for the wiki` : "No eligible papers to queue.");
  await loadPapers();
}
$("#ingest-pending").onclick = () => queueWiki().catch(err => toast(err.message));

let searchSequence = 0;
async function runPassageSearch(assisted = false, hybrid = false) {
  const seq = ++searchSequence;
  if (!currentProject) return;
  const q = $("#passage-search-input").value.trim();
  const box = $("#passage-search-results");
  if (!q) {
    box.hidden = true;
    box.innerHTML = "";
    $("#passage-search-clear").hidden = true;
    return;
  }
  $("#passage-search-clear").hidden = false;
  const path = `/api/projects/${currentProject.id}/search`;
  box.hidden = false;
  box.textContent = assisted ? "Expanding the query and ranking PDF passages with AI…" :
    hybrid ? "Combining semantic and keyword matches…" : "Searching pages…";
  if (assisted) $("#search-assisted").disabled = true;
  if (hybrid) $("#search-hybrid").disabled = true;
  let r;
  try {
    r = assisted || hybrid ? await api(path + (assisted ? "/assisted" : "/hybrid"),
      { method: "POST", body: { q, semantic: hybrid || !$("#assisted-hybrid").hidden } })
      : await api(`${path}?q=${encodeURIComponent(q)}`);
  } catch (err) {
    if (seq === searchSequence) box.textContent = err.message;
    return;
  } finally {
    if (assisted) $("#search-assisted").disabled = false;
    if (hybrid) $("#search-hybrid").disabled = false;
  }
  if (seq !== searchSequence) return;
  const warning = r.warning ? `<div class="error small">${esc(r.warning)}</div>` : "";
  if (!r.results.length) {
    box.innerHTML = warning + `<div class="muted small">No matching PDF passages found (mode: ${esc(r.mode)}). Check that papers finished indexing.</div>`;
    box.hidden = false;
    return;
  }
  box.innerHTML = warning + `
    <div class="passage-head"><b>${r.results.length} passage match(es)</b> <span class="muted small">(${esc(r.mode)} search)</span></div>
    ${r.results.map((h) => `
      <div class="passage-hit">
        <div class="passage-meta">
          <span><b>${esc(h.title || "Untitled")}</b> <span class="badge done">p. ${h.page}</span></span>
          <a class="btn small-btn passage-open-pdf" href="/api/papers/${h.paper_id}/pdf#page=${h.page}" target="_blank">Preview p. ${h.page}</a>
        </div>
        <div class="passage-snippet">${esc(h.text.slice(0, 320))}${h.text.length > 320 ? "…" : ""}</div>
      </div>`).join("")}`;
  box.hidden = false;
  box.querySelectorAll(".passage-open-pdf").forEach((a, idx) => {
    a.onclick = (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      const h = r.results[idx];
      if (!h) return;
      openPdfArtifact({
        paperId: h.paper_id,
        page: h.page,
        title: h.title || "Untitled",
        subtitle: `${r.mode} search match`,
        excerpt: h.text || "",
        excerptLabel: `Matched excerpt · p. ${h.page}`,
      });
    };
  });
}
$("#passage-search-form").onsubmit = (e) => { e.preventDefault(); runPassageSearch().catch((err) => toast(err.message)); };
$("#search-assisted").onclick = () => runPassageSearch(true).catch(err => toast(err.message));
$("#search-hybrid").onclick = () => runPassageSearch(false, true).catch(err => toast(err.message));
$("#passage-search-clear").onclick = () => {
  searchSequence++;
  $("#passage-search-input").value = "";
  $("#passage-search-results").hidden = true;
  $("#passage-search-results").innerHTML = "";
  $("#passage-search-clear").hidden = true;
};

// ---------------------------------------------------------------- upload
// One request per file: a large batch no longer fails as a whole, and each file shows its own progress.
let uploadsRunning = 0;
window.addEventListener("beforeunload", (e) => { if (uploadsRunning) { e.preventDefault(); e.returnValue = ""; } });

function uploadOne(url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      let data = null;
      try { data = JSON.parse(xhr.responseText); } catch {}
      if (xhr.status >= 200 && xhr.status < 300 && data) resolve(data);
      else reject(new Error((data && data.detail) || (xhr.status === 413 ? "file too large" : `HTTP ${xhr.status}`)));
    };
    xhr.onerror = () => reject(new Error("network error"));
    xhr.onabort = () => reject(new Error("cancelled"));
    const fd = new FormData(); fd.append("files", file);
    xhr.send(fd);
  });
}

async function uploadFiles(fileList) {
  const files = [...fileList].filter((f) => f.name.toLowerCase().endsWith(".pdf") || f.type === "application/pdf");
  if (!currentProject) return toast("Create a project first");
  if (!files.length) return toast("Only PDF files can be added");
  const option = bridgeEnabled && $("#embed-uploads").checked ? "?semantic=true" : "";
  const url = `/api/projects/${currentProject.id}/upload${option}`;
  const mb = (n) => `${(n / 1048576).toFixed(1)} MB`;
  const added = [], skipped = [], failed = [];
  uploadsRunning++;
  try {
    for (const [i, f] of files.entries()) {
      const label = `Uploading ${i + 1}/${files.length}: ${f.name} (${mb(f.size)})`;
      toast(`${label}…`, 600000);
      try {
        const r = await uploadOne(url, f, (p) => toast(p < 1 ? `${label} · ${Math.round(p * 100)}%` : `${label} · processing…`, 600000));
        added.push(...r.added); skipped.push(...r.skipped);
        if (r.added.length) loadPapers();
      } catch (e) { failed.push(`${f.name} (${e.message})`); }
    }
  } finally { uploadsRunning--; }
  let msg = `${added.length} of ${files.length} paper(s) added.${added.length ? " Looking up metadata…" : ""}`;
  if (skipped.length) msg += ` Skipped ${skipped.length}: ` + skipped.map((s) => `${s.file} (${s.reason})`).join("; ") + ".";
  if (failed.length) msg += ` Failed ${failed.length}: ${failed.join("; ")}.`;
  toast(msg, skipped.length || failed.length ? 20000 : 6000);
  showTab("papers"); await loadPapers();
}
$("#file-input").onchange = (e) => { uploadFiles(e.target.files); e.target.value = ""; };
$("#dropzone").onclick = () => $("#file-input").click();
let dragDepth = 0;
window.addEventListener("dragenter", (e) => { if (!currentProject || !e.dataTransfer.types.includes("Files")) return; dragDepth++; $("#drop-overlay").hidden = false; });
window.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) $("#drop-overlay").hidden = true; });
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  e.preventDefault(); dragDepth = 0; $("#drop-overlay").hidden = true;
  if (e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
});

// ---------------------------------------------------------------- drawer
let drawerDirty = false;
function openDrawer(id) { selectedPaper = papers.find((p) => p.id === id); drawerDirty = false; renderDrawer(); renderPapers(); }
function closeDrawer() { $("#drawer").hidden = true; selectedPaper = null; document.querySelectorAll("tbody tr.selected").forEach((r) => r.classList.remove("selected")); }

function renderDrawer() {
  const p = selectedPaper; if (!p) return;
  $("#drawer").hidden = false;
  const f = (k, label, type = "text") => `<label>${label}<input data-k="${k}" type="${type}" value="${esc(p[k] ?? "")}"></label>`;
  $("#drawer-body").innerHTML = `
    <div class="source-note">${p.meta_status === "pending" ? "<span class='spin'>◌</span> Looking up metadata…" : "Metadata source: <b>" + esc(p.meta_source || "unknown") + "</b>"} · Index: <b>${esc(p.index_status || "none")}</b></div>
    <label>Title<textarea data-k="title" rows="2">${esc(p.title)}</textarea></label>
    <label>Authors (one per line, "Family, Given")<textarea data-k="authors" rows="3">${esc((p.authors || []).join("\n"))}</textarea></label>
    ${f("journal", "Journal")}
    <div class="row">${f("year", "Year", "number")}${f("volume", "Volume")}${f("issue", "Issue")}${f("pages", "Pages")}</div>
    <label>DOI<div style="display:flex;gap:6px"><input data-k="doi" value="${esc(p.doi)}" style="flex:1">
      <button class="btn" id="d-lookup" title="Fetch metadata from CrossRef for this DOI">Look up</button></div></label>
    <div class="row">
      <label>Status<select data-k="status">${STATUSES.map((s) => `<option ${s === p.status ? "selected" : ""}>${s}</option>`).join("")}</select></label>
      <label>Tags (comma separated)<input data-k="tags" value="${esc((p.tags || []).join(", "))}"></label>
    </div>
    <label>My notes<textarea data-k="notes" rows="5" placeholder="Your own notes on this paper">${esc(p.notes)}</textarea></label>
    <label>Abstract<textarea data-k="abstract" rows="5">${esc(p.abstract)}</textarea></label>
    <div class="actions">
      <button class="btn primary" id="d-save">Save</button>
      <button type="button" class="btn" id="d-preview-pdf">Preview PDF</button>
      <a class="btn" href="/api/papers/${p.id}/pdf" target="_blank">Open PDF ↗</a>
      <button class="btn" id="d-reindex">Reindex pages</button>
      ${p.passages > p.embedded && !buildingVectors(p) ? '<button class="btn" id="d-vectors">Build semantic index</button>' : ""}
      <button class="btn" id="d-chat">Ask about this paper</button>
      ${p.wiki_status === "done" ? `<button class="btn" id="d-wiki">Open wiki page</button>` : ""}
      <button class="btn" id="d-ingest" ${["running", "queued", "paused"].includes(p.wiki_status) ? "disabled" : ""}>${p.wiki_status === "unknown" ? "Review and retry" : p.wiki_status === "done" ? "Rebuild wiki page" : "Add to wiki"}</button>
      <button class="btn danger" id="d-delete">Remove</button>
    </div>
    ${p.wiki_status === "paused" ? '<div class="muted small">Open model status to resume paused jobs.</div>' : ""}
    ${["failed", "paused", "unknown"].includes(p.wiki_status) ? `<div class="error">Wiki build ${esc(p.wiki_status)}: ${esc(p.wiki_error)}</div>` : ""}
    <div class="muted small">File: ${esc(p.filename)}${p.citekey ? " · citekey: " + esc(p.citekey) : ""} · added ${esc((p.added_at || "").replace("T", " "))}</div>`;
  $("#drawer-body").querySelectorAll("[data-k]").forEach((el) => (el.oninput = () => (drawerDirty = true)));
  $("#d-save").onclick = saveDrawer;
  $("#d-preview-pdf").onclick = () => openPdfArtifact({
    paperId: p.id,
    page: 1,
    title: p.title || p.filename,
    subtitle: authorShort(p.authors) + (p.year ? ` (${p.year})` : ""),
  });
  if ($("#d-vectors")) $("#d-vectors").onclick = () => queueVectors(p).catch(err => toast(err.message));
  $("#d-reindex").onclick = async () => {
    await api(`/api/papers/${p.id}/reindex`, { method: "POST" });
    toast("Queued for page reindexing");
    loadPapers();
  };
  $("#d-lookup").onclick = async () => {
    const doi = $("#drawer-body [data-k=doi]").value.trim();
    if (!doi) return toast("Enter a DOI first");
    await api(`/api/papers/${p.id}/refresh-metadata`, { method: "POST", body: { doi } });
    drawerDirty = false; toast("Looking up DOI on CrossRef…"); loadPapers();
  };
  $("#d-ingest").onclick = async () => {
    if (drawerDirty) await saveDrawer();
    await queueWiki(p).catch(err => toast(err.message));
  };
  $("#d-chat").onclick = () => { selectedSources = new Set([p.id]); chatMode = "papers";
    document.querySelectorAll("#mode-seg button").forEach((b) => b.classList.toggle("on", b.dataset.mode === "papers")); showTab("ask"); };
  if ($("#d-wiki")) $("#d-wiki").onclick = () => { currentPage = "sources/" + p.citekey; showTab("wiki"); };
  $("#d-delete").onclick = async () => {
    if (!(await confirmDialog({
      title: "Remove paper?",
      text: "Remove this paper from the project? The PDF and its wiki page are moved to the trash folder.",
      ok: "Remove",
      danger: true,
    }))) return;
    await api(`/api/papers/${p.id}`, { method: "DELETE" }); closeDrawer(); loadPapers();
  };
}

async function saveDrawer() {
  const body = {};
  $("#drawer-body").querySelectorAll("[data-k]").forEach((el) => {
    const k = el.dataset.k; let v = el.value;
    if (k === "authors") v = v.split("\n").map((s) => s.trim()).filter(Boolean);
    else if (k === "tags") v = v.split(",").map((s) => s.trim()).filter(Boolean);
    else if (k === "year") v = v ? parseInt(v, 10) : null;
    body[k] = v;
  });
  try {
    selectedPaper = await api(`/api/papers/${selectedPaper.id}`, { method: "PATCH", body });
    drawerDirty = false; toast("Saved"); await loadPapers(); renderDrawer();
  } catch (e) { toast("Save failed: " + e.message); }
}

// ---------------------------------------------------------------- wiki
let wikiPages = [], pageMeta = {}, pageRaw = "", wikiTypes = [], wikiGroups = [];
async function loadWiki() {
  const r = await api(`/api/projects/${currentProject.id}/wiki`);
  wikiPages = r.pages; wikiTypes = r.page_types || []; wikiGroups = r.groups || [];
  $("#wiki-folder").textContent = "Folder: " + r.folder;
  renderWikiTree(); openPage(currentPage);
}
function renderWikiTree() {
  const q = $("#wiki-search").value.toLowerCase();
  const groups = [["Start here", (p) => ["overview", "index"].includes(p.path)], ["Sources", (p) => p.path.startsWith("sources/")],
    ...wikiGroups.map((g) => [g.title, (p) => p.folder === g.folder]), ["My pages", (p) => p.path.startsWith("notes/")],
    ["Saved questions", (p) => p.path.startsWith("queries/")], ["Maintenance", (p) => ["log", "lint-report"].includes(p.path)]];
  $("#wiki-tree").innerHTML = groups.map(([label, fn]) => {
    const items = wikiPages.filter(fn).filter((p) => !q || (p.title + " " + p.summary).toLowerCase().includes(q))
      .sort((a, b) => a.title.localeCompare(b.title));
    if (!items.length) return "";
    return `<div class="wiki-group">${esc(label)} (${items.length})</div>` + items.map((p) =>
      `<div class="wiki-item ${p.path === currentPage ? "active" : ""}" data-page="${esc(p.path)}" title="${esc(p.summary)}">${esc(p.title)}</div>`).join("");
  }).join("");
  $("#wiki-tree").querySelectorAll(".wiki-item").forEach((el) => (el.onclick = () => openPage(el.dataset.page)));
}
$("#wiki-search").oninput = renderWikiTree;

async function openPage(path) {
  currentPage = path; showEditor(false);
  try {
    const r = await api(`/api/projects/${currentProject.id}/wiki/page?path=${encodeURIComponent(path)}`);
    const m = r.meta || {}; pageMeta = m; pageRaw = r.raw;
    const meta = [m.locked ? "🔒 locked" : "", m.edited_by_you ? "edited by you" : "", m.type, m.updated ? "updated " + m.updated : "",
      Array.isArray(m.sources) ? m.sources.length + " source(s)" : ""].filter(Boolean).join(" · ");
    $("#wiki-page").innerHTML = (meta ? `<div class="page-meta">${esc(meta)}</div>` : "") + r.html;
    bindWikilinks($("#wiki-page"));
  } catch (e) { $("#wiki-page").innerHTML = `<p class="muted">${esc(e.message)}</p>`; pageMeta = {}; }
  const generated = ["index", "log"].includes(path), special = ["index", "log", "overview", "lint-report"].includes(path);
  $("#pg-edit").disabled = generated; $("#pg-revise").disabled = generated; $("#pg-lock").disabled = generated;
  $("#pg-lock").textContent = pageMeta.locked ? "Unlock" : "Lock";
  $("#pg-lock").title = pageMeta.locked ? "Let AI update this page again" : "Keep this page as it is when new papers are added";
  const folder = path.includes("/") ? path.split("/")[0] : "";
  $("#pg-rename").style.display = folder && folder !== "sources" ? "" : "none";
  $("#pg-merge").style.display = wikiGroups.some((g) => g.folder === folder) ? "" : "none";
  $("#pg-delete").style.display = special ? "none" : "";
  const more = $("#pg-delete").closest(".menu");
  if (more) more.style.display = ["#pg-rename", "#pg-merge", "#pg-delete"].some((id) => $(id).style.display !== "none") ? "" : "none";
  document.querySelectorAll(".wiki-item").forEach((el) => el.classList.toggle("active", el.dataset.page === path));
  if (currentTab === "wiki") document.getElementById("main").scrollTo({ top: 0 });
}
function bindWikilinks(root, { inArtifact = false } = {}) {
  root.querySelectorAll("a.wikilink").forEach((a) => (a.onclick = (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    const page = a.dataset.page;
    if (!page) return;
    if (inArtifact) { openWikiArtifact(page); return; }
    currentPage = page; if (currentTab !== "wiki") showTab("wiki"); else openPage(page);
  }));
}
function showEditor(on) {
  $("#wiki-editor").hidden = !on; $("#wiki-page").hidden = on; $("#page-toolbar").style.visibility = on ? "hidden" : "";
}
$("#pg-edit").onclick = () => { $("#wiki-edit-text").value = pageRaw; $("#pg-lock-on-save").checked = true; showEditor(true); $("#wiki-edit-text").focus(); };
$("#pg-cancel").onclick = () => showEditor(false);
$("#pg-save").onclick = async () => {
  try {
    await api(`/api/projects/${currentProject.id}/wiki/page`, { method: "PUT", body: { path: currentPage, raw: $("#wiki-edit-text").value } });
    if ($("#pg-lock-on-save").checked) await api(`/api/projects/${currentProject.id}/wiki/lock`, { method: "POST", body: { path: currentPage, locked: true } });
    toast("Page saved"); await loadWiki();
  } catch (e) { toast("Not saved: " + e.message, 6000); }
};
$("#pg-lock").onclick = async () => {
  await api(`/api/projects/${currentProject.id}/wiki/lock`, { method: "POST", body: { path: currentPage, locked: !pageMeta.locked } });
  toast(pageMeta.locked ? "Unlocked: AI may update this page again" : "Locked: AI will keep this page as it is"); openPage(currentPage);
};

// revise with AI
let revision = null;
$("#pg-revise").onclick = () => {
  revision = null; $("#rv-instruction").value = ""; $("#rv-result").hidden = true; $("#rv-accept").disabled = true; $("#rv-status").textContent = "";
  $("#revise-dialog").showModal();
};
$("#rv-go").onclick = async () => {
  const instruction = $("#rv-instruction").value.trim(); if (!instruction) return toast("Describe what should change");
  $("#rv-go").disabled = true; $("#rv-status").innerHTML = "<span class='spin'>◌</span> AI is revising the page…";
  try {
    revision = await api(`/api/projects/${currentProject.id}/wiki/revise`, { method: "POST", body: { path: currentPage, instruction } });
    if (revision.unchanged) {
      $("#rv-result").hidden = true; $("#rv-accept").disabled = true;
      $("#rv-status").textContent = `AI left the page as it is. ${revision.reason || ""} Try wording the change more concretely.`;
    } else {
      $("#rv-diff").innerHTML = revision.diff; $("#rv-preview").innerHTML = revision.html;
      $("#rv-result").hidden = false; $("#rv-accept").disabled = false;
      $("#rv-status").textContent = (revision.change ? revision.change + " " : "") + "Review the changes, then accept or discard.";
    }
  } catch (e) { $("#rv-status").textContent = e.message; }
  $("#rv-go").disabled = false;
};
segment("#rv-seg", (v) => { $("#rv-diff").hidden = v !== "diff"; $("#rv-preview").hidden = v !== "preview"; });
$("#rv-accept").onclick = async () => {
  await api(`/api/projects/${currentProject.id}/wiki/page`, { method: "PUT", body: { path: currentPage, raw: revision.raw } });
  $("#revise-dialog").close(); toast("Changes accepted (previous version kept in History)"); loadWiki();
};

// history
let histSel = null;
$("#pg-history").onclick = async () => {
  const rows = await api(`/api/projects/${currentProject.id}/wiki/history?path=${encodeURIComponent(currentPage)}`);
  histSel = null; $("#hist-restore").disabled = true;
  $("#hist-view").innerHTML = rows.length ? "<p class='muted'>Pick a version on the left.</p>" : "<p class='muted'>No earlier versions yet.</p>";
  $("#hist-list").innerHTML = rows.map((r) => `<div class="hist-item" data-id="${esc(r.id)}"><b>${esc(r.when)}</b><span>${esc(r.reason)}</span></div>`).join("");
  $("#hist-list").querySelectorAll(".hist-item").forEach((el) => (el.onclick = async () => {
    $("#hist-list").querySelectorAll(".hist-item").forEach((x) => x.classList.toggle("active", x === el));
    const v = await api(`/api/projects/${currentProject.id}/wiki/version?path=${encodeURIComponent(currentPage)}&vid=${encodeURIComponent(el.dataset.id)}`);
    $("#hist-view").innerHTML = v.html; histSel = el.dataset.id; $("#hist-restore").disabled = false;
  }));
  $("#history-dialog").showModal();
};
$("#hist-restore").onclick = async () => {
  await api(`/api/projects/${currentProject.id}/wiki/restore`, { method: "POST", body: { path: currentPage, vid: histSel } });
  $("#history-dialog").close(); toast("Version restored"); loadWiki();
};

// generic prompt dialog
function ask(opts) {
  return new Promise((resolve) => {
    const d = $("#prompt-dialog");
    $("#pd-title").textContent = opts.title; $("#pd-text").textContent = opts.text || "";
    $("#pd-input").hidden = !!opts.options && !opts.input; $("#pd-input").value = opts.value || ""; $("#pd-input").placeholder = opts.placeholder || "";
    $("#pd-select").hidden = !opts.options;
    if (opts.options) { $("#pd-select").innerHTML = opts.options.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join("");
      if (opts.selected && opts.options.some((o) => o.value === opts.selected)) $("#pd-select").value = opts.selected; }
    $("#pd-check-wrap").hidden = !opts.check; if (opts.check) $("#pd-check-label").textContent = opts.check;
    $("#pd-ok").textContent = opts.ok || "OK"; $("#pd-ok").className = "btn " + (opts.danger ? "danger" : "primary");
    d.onclose = () => resolve(d.returnValue === "ok" ? { value: opts.options && !opts.input ? $("#pd-select").value : $("#pd-input").value.trim(),
      choice: $("#pd-select").value, check: $("#pd-check").checked } : null);
    d.showModal(); if (!opts.options || opts.input) $("#pd-input").focus();
  });
}
function confirmDialog({ title = "Confirm", text = "", ok = "Confirm", cancel = "Cancel", danger = false }) {
  return new Promise((resolve) => {
    const d = $("#confirm-dialog");
    $("#cf-title").textContent = title;
    $("#cf-text").textContent = text;
    $("#cf-cancel").textContent = cancel;
    const okBtn = $("#cf-ok");
    okBtn.textContent = ok;
    okBtn.className = "btn " + (danger ? "danger" : "primary");
    d.returnValue = "";
    d.addEventListener("close", () => resolve(d.returnValue === "ok"), { once: true });
    d.showModal();
    (danger ? $("#cf-cancel") : okBtn).focus();
  });
}
$("#pg-rename").onclick = async () => {
  const r = await ask({ title: "Rename page", value: pageMeta.title || "", ok: "Rename", text: "Links from other pages are updated automatically." });
  if (!r || !r.value) return;
  try { const x = await api(`/api/projects/${currentProject.id}/wiki/rename`, { method: "POST", body: { path: currentPage, title: r.value } }); currentPage = x.path; toast("Renamed"); loadWiki(); }
  catch (e) { toast(e.message, 6000); }
};
$("#pg-merge").onclick = async () => {
  const folder = currentPage.split("/")[0];
  const opts = wikiPages.filter((p) => p.folder === folder && p.path !== currentPage).map((p) => ({ value: p.path, label: p.title }));
  if (!opts.length) return toast("There is no other page of this type to merge into");
  const r = await ask({ title: "Merge into another page", text: "AI combines both pages into the one you pick; this page is removed and links are redirected. The old versions stay in History.", options: opts, ok: "Merge" });
  if (!r) return;
  toast("AI is merging the pages…", 20000);
  try { const x = await api(`/api/projects/${currentProject.id}/wiki/merge`, { method: "POST", body: { src: currentPage, dst: r.value } }); currentPage = x.path; toast("Pages merged"); loadWiki(); }
  catch (e) { toast(e.message, 6000); }
};
$("#pg-delete").onclick = async () => {
  const r = await ask({ title: "Delete this page?", text: "Links to it become plain text in the health check. You can still find it in the page history folder.", ok: "Delete", danger: true, value: "", placeholder: "Type DELETE to confirm" });
  if (!r || r.value !== "DELETE") return;
  await api(`/api/projects/${currentProject.id}/wiki/delete`, { method: "POST", body: { path: currentPage } });
  currentPage = "overview"; toast("Page deleted"); loadWiki();
};
$("#wiki-new").onclick = async () => {
  const options = [...wikiTypes.filter((t) => t.enabled).map((t) => ({ value: t.key, label: "Type: " + t.title })), { value: "note", label: "Type: My page (free page)" }];
  const cur = currentPage.split("/")[0];
  const r = await ask({ title: "New wiki page", placeholder: "e.g. Intellectual property regime", ok: "Create", input: true, options, selected: cur, check: "Let AI write a first draft from the papers" });
  if (!r || !r.value) return;
  if (r.check) toast("AI is drafting the page from your papers…", 20000);
  try { const x = await api(`/api/projects/${currentProject.id}/wiki/create`, { method: "POST", body: { title: r.value, kind: r.choice, generate: r.check } }); currentPage = x.path; await loadWiki(); toast("Page created"); }
  catch (e) { toast(e.message, 6000); }
};

// wiki settings
let wsSections = [], wsTypes = [], wsTemplates = [];
function renderTypes() {
  $("#ws-types").innerHTML = wsTypes.map((t, i) => `
    <div class="ws-type ${t.enabled ? "" : "off"}" data-i="${i}">
      <div class="ws-type-head">
        <input type="checkbox" class="wt-en" ${t.enabled ? "checked" : ""} title="AI fills this page type">
        <input class="wt-title" value="${esc(t.title)}" placeholder="Name, e.g. Methodologies">
        <label class="small muted">max per paper <input class="wt-max" type="number" min="1" max="20" value="${esc(t.max_per_paper)}"></label>
        <button type="button" class="icon wt-up" title="Move up">↑</button><button type="button" class="icon wt-del" title="Remove this page type">✕</button>
      </div>
      <input class="wt-instr" value="${esc(t.instruction)}" placeholder="What counts as one? AI reads this when it picks items from a paper.">
      <textarea class="wt-secs" rows="4" placeholder="Sections of these pages, one per line">${esc((t.sections || []).join("\n"))}</textarea>
      ${t.key ? `<div class="muted small">Folder: wiki/${esc(t.key)}/</div>` : ""}
    </div>`).join("");
  $("#ws-types").querySelectorAll(".ws-type").forEach((row) => {
    const i = +row.dataset.i, t = wsTypes[i];
    row.querySelector(".wt-en").onchange = (e) => { t.enabled = e.target.checked; row.classList.toggle("off", !t.enabled); };
    row.querySelector(".wt-title").oninput = (e) => (t.title = e.target.value);
    row.querySelector(".wt-max").oninput = (e) => (t.max_per_paper = +e.target.value || 3);
    row.querySelector(".wt-instr").oninput = (e) => (t.instruction = e.target.value);
    row.querySelector(".wt-secs").oninput = (e) => (t.sections = e.target.value.split("\n").map((s) => s.trim()).filter(Boolean));
    row.querySelector(".wt-up").onclick = () => { if (i) { [wsTypes[i - 1], wsTypes[i]] = [wsTypes[i], wsTypes[i - 1]]; renderTypes(); } };
    row.querySelector(".wt-del").onclick = async () => {
      if (wsTypes.length === 1) return toast("Keep at least one page type; you can switch it off instead.");
      const n = wikiPages.filter((p) => p.folder === t.key).length;
      if (n && !(await confirmDialog({
        title: `Remove "${t.title}"?`,
        text: `Its ${n} existing page(s) stay in the wiki, but AI stops updating them.`,
        ok: "Remove",
        danger: true,
      }))) return;
      wsTypes.splice(i, 1); renderTypes(); renderTemplateSelect();
    };
  });
}
function renderTemplateSelect() {
  const used = new Set(wsTypes.map((t) => t.key));
  $("#ws-type-template").innerHTML = wsTemplates.filter((t) => !used.has(t.key))
    .map((t) => `<option value="${esc(t.key)}">${esc(t.title)}</option>`).join("") + `<option value="">Your own page type…</option>`;
}
$("#ws-type-add").onclick = () => {
  const k = $("#ws-type-template").value, tpl = wsTemplates.find((t) => t.key === k);
  wsTypes.push(tpl ? { ...JSON.parse(JSON.stringify(tpl)), enabled: true }
    : { key: "", title: "", singular: "", instruction: "", max_per_paper: 3, sections: ["Summary", "What the papers say", "Open questions"], enabled: true });
  renderTypes(); renderTemplateSelect();
  const rows = $("#ws-types").querySelectorAll(".ws-type"); rows[rows.length - 1].scrollIntoView({ block: "nearest" });
  if (!tpl) rows[rows.length - 1].querySelector(".wt-title").focus();
};
function renderSections() {
  $("#ws-sections").innerHTML = wsSections.map((s, i) => `
    <div class="ws-sec" data-i="${i}">
      <input type="checkbox" class="ws-en" ${s.enabled ? "checked" : ""} title="Include this section">
      <input class="ws-title" value="${esc(s.title)}" placeholder="Section title">
      <input class="ws-instr" value="${esc(s.instruction)}" placeholder="What should AI write here?">
      <label class="small muted"><input type="checkbox" class="ws-list" ${s.list ? "checked" : ""}> bullets</label>
      <button type="button" class="icon ws-up" title="Move up">↑</button><button type="button" class="icon ws-del" title="Remove">✕</button>
    </div>`).join("");
  $("#ws-sections").querySelectorAll(".ws-sec").forEach((row) => {
    const i = +row.dataset.i;
    row.querySelector(".ws-en").onchange = (e) => (wsSections[i].enabled = e.target.checked);
    row.querySelector(".ws-title").oninput = (e) => (wsSections[i].title = e.target.value);
    row.querySelector(".ws-instr").oninput = (e) => (wsSections[i].instruction = e.target.value);
    row.querySelector(".ws-list").onchange = (e) => (wsSections[i].list = e.target.checked);
    row.querySelector(".ws-del").onclick = () => { wsSections.splice(i, 1); renderSections(); };
    row.querySelector(".ws-up").onclick = () => { if (i) { [wsSections[i - 1], wsSections[i]] = [wsSections[i], wsSections[i - 1]]; renderSections(); } };
  });
}
$("#wiki-settings-btn").onclick = async () => {
  const st = await api(`/api/projects/${currentProject.id}/wiki/settings`);
  $("#ws-language").value = st.language || "English"; $("#ws-detail").value = st.detail || "standard";
  wsTypes = st.page_types || []; wsTemplates = st.templates || []; renderTypes(); renderTemplateSelect();
  $("#ws-overview").value = (st.overview_sections || []).join("\n");
  $("#ws-extra").value = st.extra_instructions || ""; wsSections = st.source_sections || []; renderSections();
  $("#settings-dialog").showModal();
};
$("#ws-add").onclick = () => { wsSections.push({ title: "Relevance to my project", instruction: "How this paper relates to the research focus of this project.", list: false, enabled: true }); renderSections(); };
$("#settings-dialog").addEventListener("close", async () => {
  if ($("#settings-dialog").returnValue !== "ok") return;
  const lines = (id) => $(id).value.split("\n").map((s) => s.trim()).filter(Boolean);
  try {
    await api(`/api/projects/${currentProject.id}/wiki/settings`, { method: "PUT", body: {
      language: $("#ws-language").value.trim() || "English", detail: $("#ws-detail").value,
      source_sections: wsSections.filter((s) => s.title.trim()).map((s) => ({ ...s, key: s.key || s.title })),
      page_types: wsTypes.filter((t) => t.title.trim()),
      overview_sections: lines("#ws-overview"), extra_instructions: $("#ws-extra").value.trim() } });
    toast("Wiki settings saved. New papers use them; 'Rebuild all pages' applies them to existing ones.", 6000);
    if (currentTab === "wiki") loadWiki();
  } catch (e) { toast("Settings not saved: " + e.message, 6000); }
});
$("#ws-rebuild").onclick = () => queueWiki(null, true).catch(err => toast(err.message));

// ---------------------------------------------------------------- ask & writing desk
let chatMode = "papers", selectedSources = null, chatRows = [], notesCache = [];
function segment(sel, onChange) {
  document.querySelectorAll(sel + " button").forEach((b) => (b.onclick = () => {
    document.querySelectorAll(sel + " button").forEach((x) => x.classList.toggle("on", x === b));
    onChange(b.dataset.mode || b.dataset.v);
  }));
}
segment("#mode-seg", (m) => { chatMode = m; renderSources(); });
function sourceKey() { return "pt-src-" + currentProject.id; }
function getSelected() { return selectedSources ?? new Set(papers.map((p) => p.id)); }
function renderSources() {
  const sel = getSelected();
  renderScopeChips();
  $("#src-list").innerHTML = papers.length ? papers.slice().sort((a, b) => (a.year || 0) - (b.year || 0)).map((p) => {
    const st = p.index_status === "done" ? "" : `<span class="badge ${p.index_status === "failed" ? "failed" : "pending"}">${p.index_status === "failed" ? "not searchable" : "indexing"}</span>`;
    return `<label class="src-item"><input type="checkbox" data-id="${p.id}" ${sel.has(p.id) ? "checked" : ""}>
      <span><b>${esc(authorShort(p.authors) || "Unknown")} ${p.year ? "(" + p.year + ")" : ""}</b><br><span class="muted small">${esc((p.title || p.filename).slice(0, 80))}</span> ${st}</span></label>`;
  }).join("") : `<p class="muted small">No papers yet.</p>`;
  $("#src-list").querySelectorAll("input").forEach((cb) => (cb.onchange = () => {
    const s = new Set(getSelected()); cb.checked ? s.add(+cb.dataset.id) : s.delete(+cb.dataset.id); selectedSources = s; updateScope(); renderScopeChips();
  }));
  updateScope();
}
function renderScopeChips() {
  const sel = getSelected(), chosen = papers.filter((p) => sel.has(p.id));
  const wikiOnly = chatMode === "wiki" && currentTab === "ask";
  $("#scope-chips").innerHTML = wikiOnly ? `<span class="muted small">the wiki (no PDFs)</span>` : chosen.length
    ? chosen.map((p) => `<span class="chip" title="${esc(p.title || p.filename)}">${esc(authorShort(p.authors) || "Unknown")} ${p.year || ""}<button type="button" data-id="${p.id}" title="Leave out">×</button></span>`).join("")
    : `<span class="muted small">no papers chosen</span>`;
  $("#scope-chips").querySelectorAll("button").forEach((b) => (b.onclick = () => {
    const s2 = new Set(getSelected()); s2.delete(+b.dataset.id); selectedSources = s2; renderSources();
  }));
}
$("#scope-choose").onclick = () => { renderSources(); $("#scope-dialog").showModal(); };
$("#scope-dialog").addEventListener("close", () => renderSources());
function updateScope() {
  $("#ask-options").hidden = chatMode === "wiki";
  const n = [...getSelected()].filter((id) => papers.some((p) => p.id === id)).length;
  $("#src-count").textContent = `${n} of ${papers.length} papers`;
  $("#chat-scope").textContent = chatMode === "wiki" ? "Answering from the wiki" :
    `Answering from ${n} paper${n === 1 ? "" : "s"}${chatMode === "both" ? " and the wiki" : ""}`;
}
$("#src-all").onclick = () => { selectedSources = null; renderSources(); };
$("#src-none").onclick = () => { selectedSources = new Set(); renderSources(); };
function selectedIds() { const s = getSelected(); return papers.filter((p) => s.has(p.id)).map((p) => p.id); }

function formatUsage(u) {
  if (!u || typeof u !== "object") return "";
  const parts = [];
  if (typeof u.input_tokens === "number") parts.push(`${u.input_tokens} in`);
  if (typeof u.output_tokens === "number") parts.push(`${u.output_tokens} out`);
  if (typeof u.total_tokens === "number") parts.push(`${u.total_tokens} tok`);
  if (typeof u.cached_tokens === "number" && u.cached_tokens > 0) parts.push(`${u.cached_tokens} cached`);
  if (typeof u.reasoning_tokens === "number" && u.reasoning_tokens > 0) parts.push(`${u.reasoning_tokens} reasoning`);
  return parts.join(" · ");
}

function chatAnswerBodyHtml(c) {
  const cits = (c.citations || []).filter((x) => x.used);
  const list = cits.map((x) => x.type === "web" && /^https?:\/\//i.test(x.url || "")
    ? `<span class="muted">[${x.n}]</span> <a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.title || x.label)} ↗</a>`
    : `<button class="cite" data-chat="${c.id}" data-n="${x.n}">${x.n}</button> ${esc(x.label)}`).join("<br>");
  let modeLabel = { papers: "papers", wiki: "wiki", both: "papers + wiki" }[c.mode] || c.mode;
  if (cits.some((x) => x.type === "web")) modeLabel += " + web";
  const usageText = formatUsage(c.usage);
  return `${c.html}
      ${list ? `<details class="refs"><summary>${cits.length} source${cits.length === 1 ? "" : "s"} cited</summary>${list}</details>` : ""}
      <div class="sources"><span class="muted">from ${modeLabel}</span>${usageText ? `<span class="usage-pill" title="Reported token usage">${esc(usageText)}</span>` : ""}<span class="grow"></span>
        <button class="btn small-btn to-note" data-id="${c.id}">Save as note</button>
        ${c.saved_path ? `<span>In wiki: <a class="wikilink" data-page="${esc(c.saved_path)}">${esc(c.saved_path)}</a></span>`
                       : `<button class="btn small-btn save-chat" data-id="${c.id}">Save to wiki</button>`}</div>`;
}

function chatHtml(c) {
  return `<div class="q">${esc(c.question)}</div>
    <div class="a" data-id="${c.id}">${chatAnswerBodyHtml(c)}</div>`;
}
async function loadChats() {
  renderSources();
  chatRows = await api(`/api/projects/${currentProject.id}/chats`);
  $("#chat-log").innerHTML = chatRows.length ? chatRows.map(chatHtml).join("") :
    `<div class="chat-empty"><h3>Ask your papers</h3><p class="muted">Choose PDFs, the project wiki, or both. Click a reference to check the original passage.</p></div>`;
  bindChat(); renderSuggestButton(); loadNotes(); loadPodcasts(); renderOutputButtons();
  $("#chat-log").lastElementChild?.scrollIntoView({ block: "end" });
}
function renderSuggestButton() {
  const box = $("#suggest");
  box.innerHTML = "";
  if (chatRows.length || !papers.length) return;
  box.innerHTML = `<button type="button" class="btn small-btn" id="suggest-btn">Suggest questions (uses AI)</button>`;
  $("#suggest-btn").onclick = async () => {
    const btn = $("#suggest-btn");
    btn.disabled = true;
    btn.innerHTML = `<span class="spin">◌</span> Generating question ideas…`;
    try {
      const qs = await api(`/api/projects/${currentProject.id}/suggestions`, { method: "POST" });
      if (!qs.length) {
        box.innerHTML = `<span class="muted small">No suggestions returned.</span>`;
        return;
      }
      box.innerHTML = qs.map((q) => `<button type="button" class="chip-q">${esc(q)}</button>`).join("");
      box.querySelectorAll(".chip-q").forEach((b) => (b.onclick = () => { $("#ask-input").value = b.textContent; $("#ask-form").requestSubmit(); }));
    } catch (err) {
      toast(err.message);
      renderSuggestButton();
    }
  };
}
function bindChat() {
  bindWikilinks($("#chat-log"), { inArtifact: true });
  $("#chat-log").querySelectorAll('a[href^="http"]').forEach((a) => {
    a.target = "_blank";
    a.rel = "noopener noreferrer";
  });
  $("#chat-log").querySelectorAll(".save-chat").forEach((b) => (b.onclick = async () => {
    const r = await api(`/api/chats/${b.dataset.id}/save`, { method: "POST" }); toast("Saved to wiki as " + r.path); loadChats();
  }));
  $("#chat-log").querySelectorAll(".to-note").forEach((b) => (b.onclick = async () => {
    await api(`/api/chats/${b.dataset.id}/to-note`, { method: "POST" }); toast("Saved as note"); loadNotes();
  }));
  $("#chat-log").querySelectorAll(".cite").forEach((b) => (b.onclick = (e) => showCite(e, b)));
}
function showCite(e, b) {
  e.stopPropagation();
  const c = chatRows.find((x) => x.id === +b.dataset.chat); const s = (c?.citations || []).find((x) => x.n === +b.dataset.n);
  if (!s) return;
  $("#cite-pop").hidden = true;
  if (s.type === "paper") {
    openPdfArtifact({
      paperId: s.paper_id,
      page: s.page,
      title: s.title || s.label,
      subtitle: `[${s.n}] ${s.label}`,
      excerpt: s.text || "",
      excerptLabel: `Cited passage [${s.n}] · p. ${s.page}`,
    });
    return;
  }
  if (s.type === "wiki") {
    openWikiArtifact(s.path, {
      excerpt: s.text || "",
      excerptLabel: `Cited passage [${s.n}] · ${s.label}`,
    });
    return;
  }
  if (s.type === "note") {
    openNote(s.note_id);
    return;
  }
  if (s.type === "web" && /^https?:\/\//i.test(s.url || "")) {
    window.open(s.url, "_blank", "noopener,noreferrer");
  }
}
document.addEventListener("click", (e) => { if (!e.target.closest("#cite-pop") && !e.target.closest(".cite")) $("#cite-pop").hidden = true; });

const ASK_SEND_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 13V3"/><path d="M3.5 7.5 8 3l4.5 4.5"/></svg>';
$("#ask-form").onsubmit = async (e) => {
  e.preventDefault();
  if ($("#ask-btn").disabled) return;
  const q = $("#ask-input").value.trim(); if (!q) return;
  const ids = chatMode === "wiki" ? null : selectedIds();
  const web_search = !$("#web-option").hidden && $("#ask-web").checked;
  if (chatMode !== "wiki" && !ids.length && !web_search) return toast("Choose at least one paper first (Choose papers…)");
  const btn = $("#ask-btn"); btn.disabled = true; btn.innerHTML = "<span class='spin' aria-hidden='true'>◌</span>"; btn.setAttribute("aria-label", "Thinking…");
  const log = $("#chat-log");
  if ($("#chat-log .chat-empty")) log.innerHTML = "";
  $("#suggest").innerHTML = "";
  const where = web_search
    ? (chatMode !== "wiki" && !ids.length ? "the web" : "selected sources and the web")
    : chatMode === "wiki" ? "the wiki" : chatMode === "both" ? "the papers and the wiki" : "the papers";
  log.insertAdjacentHTML(
    "beforeend",
    `<div class="q">${esc(q)}</div><div class="a streaming-a"><div class="stream-status muted small"><span class="spin">◌</span> Reading ${where}…</div><div class="stream-text" hidden></div></div>`,
  );
  const answerEl = log.lastElementChild;
  const statusEl = answerEl.querySelector(".stream-status");
  const streamTextEl = answerEl.querySelector(".stream-text");
  const mainEl = $("#main");
  const scrollIfNearBottom = () => {
    if (mainEl && mainEl.scrollHeight - mainEl.scrollTop - mainEl.clientHeight < 160) {
      mainEl.scrollTop = mainEl.scrollHeight;
    }
  };
  answerEl.scrollIntoView({ block: "end" });
  $("#ask-input").value = "";

  let streamBuf = "";
  let sawTerminal = false;
  try {
    const assisted = !!ids && !$("#expand-option").hidden && $("#ask-assisted").checked;
    const include_notes = !!ids && $("#ask-notes").checked;
    const semantic = !!ids && !$("#semantic-option").hidden && $("#ask-semantic").checked;
    const resp = await fetch(`/api/projects/${currentProject.id}/ask/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: q, mode: chatMode, paper_ids: ids, assisted, include_notes, semantic, web_search }),
    });
    if (!resp.ok) {
      let msg = await resp.text();
      try {
        const j = JSON.parse(msg);
        msg = j.detail || msg;
      } catch {}
      throw new Error(msg || `HTTP ${resp.status}`);
    }
    if (!resp.body) throw new Error("Streaming response unavailable.");

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
      let idx;
      while ((idx = buf.indexOf("\n\n")) !== -1) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let ev = "message";
        const dataLines = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) ev = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
        }
        if (!dataLines.length) continue;
        const payload = JSON.parse(dataLines.join("\n"));
        if (ev === "status" && streamTextEl.hidden) {
          statusEl.innerHTML = `<span class="spin">◌</span> ${esc(payload.message || "Working…")}`;
        } else if (ev === "delta") {
          statusEl.hidden = true;
          streamTextEl.hidden = false;
          streamBuf += payload.text || "";
          streamTextEl.textContent = streamBuf;
          scrollIfNearBottom();
        } else if (ev === "done") {
          sawTerminal = true;
          if (payload.retrieval?.warning) toast(payload.retrieval.warning, 7000);
          chatRows.push(payload);
          answerEl.classList.remove("streaming-a");
          answerEl.dataset.id = payload.id;
          answerEl.innerHTML = chatAnswerBodyHtml(payload);
          bindChat();
          poll();
          scrollIfNearBottom();
        } else if (ev === "error") {
          sawTerminal = true;
          answerEl.classList.remove("streaming-a");
          const partialNote = payload.partial_received ? " (Partial output discarded; not saved.)" : "";
          answerEl.innerHTML = `<p class="error">${esc(payload.detail || "Request failed.")}${partialNote}</p>`;
          poll();
        }
      }
    }
    if (!sawTerminal) {
      answerEl.classList.remove("streaming-a");
      answerEl.innerHTML = `<p class="error">Connection closed before completion. The answer was not saved.</p>`;
    }
  } catch (err) {
    answerEl.classList.remove("streaming-a");
    answerEl.innerHTML = `<p class="error">${esc(err.message)}</p>`;
  } finally { btn.disabled = false; btn.innerHTML = ASK_SEND_ICON; btn.setAttribute("aria-label", "Ask"); }
};
$("#ask-input").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#ask-form").requestSubmit(); } };
$("#chat-clear").onclick = async () => {
  if (!chatRows.length) return;
  if (!(await confirmDialog({
    title: "Clear conversation?",
    text: "Start a new conversation? The current questions and answers are removed (saved notes and wiki pages stay).",
    ok: "Clear thread",
    danger: true,
  }))) return;
  await api(`/api/projects/${currentProject.id}/chats`, { method: "DELETE" }); loadChats();
};

// writing desk outputs
let outputKinds = null;
async function renderOutputButtons() {
  outputKinds = outputKinds || await api("/api/output-kinds");
  $("#output-buttons").innerHTML = Object.entries(outputKinds).map(([k, v]) =>
    `<button class="out-btn" data-kind="${k}"><b>${esc(v.title)}</b><span>${esc(v.desc)}</span></button>`).join("");
  $("#output-buttons").querySelectorAll(".out-btn").forEach((b) => (b.onclick = () => makeOutput(b.dataset.kind, b)));
}
async function makeOutput(kind, btn) {
  const ids = selectedIds();
  if (!ids.length) return toast("Choose at least one paper first (Choose papers…)");
  let instruction = "";
  if (kind === "custom") {
    const r = await ask({ title: "Custom output", text: `AI applies your instruction to the ${ids.length} chosen paper(s).`, placeholder: "e.g. Write a table of all constructs and how each paper measures them", ok: "Create" });
    if (!r || !r.value) return; instruction = r.value;
  }
  btn.disabled = true; const old = btn.innerHTML;
  btn.innerHTML = `<b><span class="spin">◌</span> Working…</b><span>${ids.length} paper(s); this can take a few minutes</span>`;
  try {
    const n = await api(`/api/projects/${currentProject.id}/outputs`, { method: "POST", body: { kind, paper_ids: ids, instruction } });
    await loadNotes(); openNote(n.id);
  } catch (e) { toast(e.message, 6000); }
  btn.disabled = false; btn.innerHTML = old;
}

// podcasts
let podcasts = [], openPod = null;
const podStatus = { queued: "Waiting…", writing: "Writing the script", script_ready: "Script ready to review", recording: "Recording", done: "Ready", failed: "Failed" };
function fmtDur(s) { s = Math.round(s || 0); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; }
async function loadPodcasts() {
  if (!currentProject) return;
  podcasts = await api(`/api/projects/${currentProject.id}/podcasts`);
  $("#podcast-list").innerHTML = podcasts.length ? podcasts.map((p) => {
    const busy = ["queued", "writing", "recording"].includes(p.status);
    const info = p.status === "done" ? `${fmtDur(p.duration)} · ${p.minutes} min requested` : (busy ? (p.step || podStatus[p.status]) : podStatus[p.status] || p.status);
    return `<div class="note-item pod-item" data-id="${esc(p.id)}"><b>${busy ? '<span class="spin">◌</span> ' : "▶ "}${esc(p.title)}</b>
      <span class="muted small">${esc(info)}${p.status === "failed" ? " · click for details" : ""}</span></div>`;
  }).join("") : `<p class="muted small">Episodes you create appear here.</p>`;
  $("#podcast-list").querySelectorAll(".pod-item").forEach((el) => (el.onclick = () => openPodcast(el.dataset.id)));
  if (openPod && $("#player-dialog").open) {
    const m = podcasts.find((p) => p.id === openPod.id);
    if (m && (m.status !== openPod.status || m.step !== openPod.step)) openPodcast(m.id, true);
  }
  return podcasts;
}
setInterval(() => { if (currentTab === "desk" && podcasts.some((p) => ["queued", "writing", "recording"].includes(p.status))) loadPodcasts(); }, 3000);
$("#podcast-new").onclick = () => {
  const ids = selectedIds();
  if (!ids.length) return toast("Choose at least one paper first (Choose papers…)");
  $("#pc-papers").textContent = `Based on the ${ids.length} chosen paper(s).`;
  $("#podcast-dialog").showModal(); $("#pc-focus").focus();
};
$("#podcast-dialog").addEventListener("close", async () => {
  if ($("#podcast-dialog").returnValue !== "ok") return;
  try {
    await api(`/api/projects/${currentProject.id}/podcasts`, { method: "POST", body: {
      paper_ids: selectedIds(), minutes: +$("#pc-minutes").value, focus: $("#pc-focus").value.trim(), style: $("#pc-style").value,
      accent: $("#pc-accent").value, host_f: $("#pc-hostf").value.trim(), host_m: $("#pc-hostm").value.trim(), review_first: $("#pc-review").checked } });
    toast("Episode started. You can keep working; it appears under Podcast episodes when ready.", 6000); loadPodcasts();
  } catch (e) { toast(e.message, 6000); }
});
function scriptToText(pod) {
  const n = { F: pod.host_f || "Host 1", M: pod.host_m || "Host 2" };
  return (pod.script.lines || []).map((l) => `${n[l.speaker] || l.speaker}: ${l.text}`).join("\n\n");
}
function textToScript(txt, pod) {
  const lines = [], f = (pod.host_f || "").toLowerCase(), m = (pod.host_m || "").toLowerCase();
  for (const raw of txt.split(/\n+/)) {
    const t = raw.trim(); if (!t) continue;
    const mm = t.match(/^([^:]{1,30}):\s*(.*)$/);
    if (mm) {
      const who = mm[1].trim().toLowerCase();
      const sp = who === m || who === "m" ? "M" : who === f || who === "f" ? "F" : null;
      if (sp) { lines.push({ speaker: sp, text: mm[2] }); continue; }
    }
    if (lines.length) lines[lines.length - 1].text += " " + t; else lines.push({ speaker: "F", text: t });
  }
  return lines;
}
async function openPodcast(id, refresh) {
  const pod = await api(`/api/projects/${currentProject.id}/podcasts/${id}`); openPod = pod;
  const base = `/api/projects/${currentProject.id}/podcasts/${id}`;
  if (!refresh || !$("#player-dialog").open) $("#pl-title").value = pod.title || "Podcast";
  const busy = ["queued", "writing", "recording"].includes(pod.status);
  let st = podStatus[pod.status] || pod.status;
  if (busy && pod.step) st += ": " + pod.step;
  if (pod.status === "done") st = `${fmtDur(pod.duration)} · ${pod.papers.length} paper(s)${pod.focus ? " · focus: " + pod.focus : ""}${pod.script_edited && pod.recorded_at ? " · script changed; record again to update the audio" : ""}`;
  if (pod.status === "failed") st = "Something went wrong: " + (pod.error || "unknown error");
  $("#pl-status").innerHTML = (busy ? '<span class="spin">◌</span> ' : "") + esc(st);
  const hasAudio = pod.status === "done" && pod.audio;
  $("#pl-audio").hidden = !hasAudio;
  if (hasAudio && !$("#pl-audio").src.includes(`v=${pod.recorded_at}`)) $("#pl-audio").src = `${base}/audio?v=${encodeURIComponent(pod.recorded_at || "")}`;
  $("#pl-download").hidden = !hasAudio; $("#pl-download").href = `${base}/audio?download=true`;
  const lines = pod.script.lines || [];
  $("#pl-transcript").hidden = !lines.length; $("#pl-transcript").href = `${base}/transcript`;
  const n = { F: pod.host_f, M: pod.host_m };
  $("#pl-script").innerHTML = lines.length ? lines.map((l) => `<p class="pl-line ${l.speaker}"><b>${esc(n[l.speaker] || l.speaker)}</b> ${esc(l.text)}</p>`).join("")
    : `<p class="muted">${busy ? "The script appears here when AI has written it." : "No script."}</p>`;
  if (!refresh || $("#pl-edit").hidden) $("#pl-edit").value = scriptToText(pod);
  $("#pl-record").hidden = busy || !lines.length; $("#pl-record").textContent = pod.audio ? "Record again" : "Record audio";
  $("#pl-save").hidden = busy || !lines.length;
  if (!refresh) { document.querySelectorAll("#pl-seg button").forEach((b) => b.classList.toggle("on", b.dataset.v === "read")); $("#pl-script").hidden = false; $("#pl-edit").hidden = true; }
  if (!$("#player-dialog").open) $("#player-dialog").showModal();
}
segment("#pl-seg", (v) => { $("#pl-script").hidden = v !== "read"; $("#pl-edit").hidden = v !== "edit"; });
async function savePodScript() {
  const lines = textToScript($("#pl-edit").value, openPod);
  await api(`/api/projects/${currentProject.id}/podcasts/${openPod.id}/script`, { method: "PUT", body: { title: $("#pl-title").value, lines } });
}
$("#pl-save").onclick = async () => { try { await savePodScript(); toast("Script saved"); await loadPodcasts(); openPodcast(openPod.id, false); } catch (e) { toast(e.message, 6000); } };
$("#pl-record").onclick = async () => {
  try {
    if (!$("#pl-edit").hidden) await savePodScript();
    await api(`/api/projects/${currentProject.id}/podcasts/${openPod.id}/record`, { method: "POST" });
    toast("Recording started"); await loadPodcasts(); openPodcast(openPod.id, true);
  } catch (e) { toast(e.message, 6000); }
};
$("#pl-delete").onclick = async () => {
  if (!(await confirmDialog({
    title: "Delete podcast episode?",
    text: "Delete this podcast, its script and its audio?",
    ok: "Delete",
    danger: true,
  }))) return;
  try { await api(`/api/projects/${currentProject.id}/podcasts/${openPod.id}`, { method: "DELETE" }); $("#player-dialog").close(); loadPodcasts(); }
  catch (e) { toast(e.message, 6000); }
};
$("#player-dialog").addEventListener("close", () => { $("#pl-audio").pause(); });

// notes
async function loadNotes() {
  notesCache = await api(`/api/projects/${currentProject.id}/notes`);
  const kindLabel = { note: "Note", answer: "Saved answer", comparison: "Comparison", review: "Review draft", gaps: "Gaps", briefing: "Field summary", faq: "Questions", custom: "Custom" };
  $("#note-list").innerHTML = notesCache.length ? notesCache.map((n) => `<div class="note-item" data-id="${n.id}">
      <b>${esc(n.title)}</b><span class="muted small">${kindLabel[n.kind] || n.kind} · ${esc((n.updated_at || "").slice(0, 10))}${n.use_as_source ? " · available for Ask" : ""}</span></div>`).join("")
    : `<p class="muted small">Drafts and notes you create appear here.</p>`;
  $("#note-list").querySelectorAll(".note-item").forEach((el) => (el.onclick = () => openNote(+el.dataset.id)));
}
let openNoteId = null;
function openNote(id) {
  const n = notesCache.find((x) => x.id === id); if (!n) return;
  openNoteId = id; $("#nt-title").value = n.title; $("#nt-body").value = n.body; $("#nt-view").innerHTML = n.html;
  $("#nt-source").checked = !!n.use_as_source; bindWikilinks($("#nt-view"));
  document.querySelectorAll("#nt-seg button").forEach((b) => b.classList.toggle("on", b.dataset.v === "view"));
  $("#nt-view").hidden = false; $("#nt-body").hidden = true;
  $("#note-dialog").showModal();
}
segment("#nt-seg", (v) => { $("#nt-view").hidden = v !== "view"; $("#nt-body").hidden = v !== "edit"; });
$("#note-new").onclick = async () => {
  const n = await api(`/api/projects/${currentProject.id}/notes`, { method: "POST", body: { title: "New note", body: "" } });
  await loadNotes(); openNote(n.id);
  document.querySelector('#nt-seg button[data-v="edit"]').click(); $("#nt-body").focus();
};
$("#note-dialog").addEventListener("close", async () => {
  if ($("#note-dialog").returnValue !== "ok" || !openNoteId) return;
  await api(`/api/notes/${openNoteId}`, { method: "PATCH", body: { title: $("#nt-title").value, body: $("#nt-body").value, use_as_source: $("#nt-source").checked } });
  toast("Note saved"); loadNotes();
});
$("#nt-delete").onclick = async () => {
  if (!(await confirmDialog({
    title: "Delete note?",
    text: "Delete this note?",
    ok: "Delete",
    danger: true,
  }))) return;
  await api(`/api/notes/${openNoteId}`, { method: "DELETE" }); openNoteId = null; $("#note-dialog").close(); loadNotes();
};
$("#nt-wiki").onclick = async () => {
  await api(`/api/notes/${openNoteId}`, { method: "PATCH", body: { title: $("#nt-title").value, body: $("#nt-body").value } });
  const r = await api(`/api/notes/${openNoteId}/to-wiki`, { method: "POST" }); toast("Saved to wiki as " + r.path);
};
$("#nt-copy").onclick = async () => { try { await navigator.clipboard.writeText($("#nt-body").value); toast("Copied as markdown"); } catch { toast("Copy not allowed by the browser"); } };

// ---------------------------------------------------------------- lint
// The health check runs on the server in the background; this polls it and shows each step with a timer.
let lintTimer = null, lintJob = null, lintProject = null;
const fmtTime = (s) => (s >= 60 ? `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s` : `${s} s`);

function lintSteps(j) {
  const order = ["starting", "structure", "structure_done", "model_reading", "model_writing", "saving", "done"];
  const at = order.indexOf(j.stage), failed = j.stage === "failed";
  const mark = (from, to) => (failed ? (at >= to ? "done" : "") : at >= to ? "done" : at >= from ? "now" : "");
  const steps = [["Checking links, pages and papers", mark(0, 2)]];
  if (j.use_llm) {
    const reading = j.pages ? `AI reads ${j.pages} wiki page${j.pages === 1 ? "" : "s"}` : "AI reads the wiki pages";
    steps.push([reading + (j.stage === "model_reading" ? " (waiting for the first words)" : ""), mark(2, 4)]);
    const words = j.chars ? ` (about ${Math.round(j.chars / 6)} words${j.stage === "model_writing" ? " so far" : ""})` : "";
    steps.push(["AI writes its review" + words, mark(4, 5)]);
  }
  steps.push(["Saving the report", mark(5, 6)]);
  if (failed) { const i = steps.findIndex((s) => s[1] !== "done"); if (i >= 0) steps[i][1] = "fail"; }
  const icon = { done: "✓", now: '<span class="spin">◌</span>', fail: "✕", "": "○" };
  return `<ol class="lint-steps">${steps.map(([t, st]) => `<li class="${st}"><span class="ic">${icon[st]}</span>${esc(t)}</li>`).join("")}</ol>`;
}

function renderLint(j) {
  lintJob = j;
  const running = !["done", "failed", "saved", "none"].includes(j.stage);
  ["#lint-btn", "#lint-quick"].forEach((s) => ($(s).disabled = running));
  $("#lint-btn").textContent = running && j.use_llm ? "Health check running…" : "Run health check";
  let head = "";
  if (running || j.stage === "done" || j.stage === "failed") {
    const title = running ? `${j.use_llm ? "Health check" : "Quick check"} running` : j.stage === "done" ? `${j.use_llm ? "Health check" : "Quick check"} finished` : "Health check stopped";
    head = `<div class="lint-progress ${j.stage}"><div class="lint-head"><b>${title}</b><span class="muted" id="lint-elapsed">${fmtTime(j.elapsed || 0)}</span></div>
      ${lintSteps(j)}${j.note ? `<p class="muted small">${esc(j.note)}</p>` : ""}${j.error ? `<p class="error">${esc(j.error)}</p>` : ""}
      ${running && j.html ? `<p class="muted small">The structural results are below. AI review is added when it is done.</p>` : ""}</div>`;
  } else if (j.stage === "saved") {
    head = `<p class="muted small">Last health check: ${new Date(j.saved_at * 1000).toLocaleString()}. Run it again to refresh.</p>`;
  } else {
    head = `<p class="muted">No health check yet for this project. <b>Run health check</b> lets AI review the wiki (a few minutes); <b>Quick check</b> only counts links, pages and papers (seconds).</p>`;
  }
  const finished = !running && j.stage !== "none";
  $("#lint-report").innerHTML = head + (finished
    ? `<div id="hc-findings"></div><details class="hc-full"><summary>Full report</summary><div id="lint-body">${j.html || ""}</div></details>`
    : `<div id="lint-body">${j.html || ""}</div>`);
  bindWikilinks($("#lint-report"));
  if (finished) loadFindings();
  clearInterval(lintTimer); lintTimer = null;
  if (running) {
    const t0 = Date.now() - (j.elapsed || 0) * 1000, pid = lintProject;
    let ticks = 0;
    lintTimer = setInterval(async () => {
      const el = $("#lint-elapsed"); if (el) el.textContent = fmtTime(Math.round((Date.now() - t0) / 1000));
      if (++ticks % 2) return;
      if (pid !== currentProject?.id) { clearInterval(lintTimer); lintTimer = null; return; }
      try {
        const n = await api(`/api/projects/${pid}/lint`);
        if (pid !== currentProject?.id) return;
        if (n.stage === lintJob.stage && n.chars === lintJob.chars && n.html === lintJob.html && n.note === lintJob.note) return;
        renderLint(n);
        if (n.stage === "done") toast(lintSummary(n), 8000);
        if (n.stage === "failed") toast("Health check failed: " + n.error, 8000);
      } catch { /* server briefly unreachable: keep waiting */ }
    }, 1000);
  }
}

function lintSummary(j) {
  const c = j.counts || {};
  const n = (k, one, many) => `${k ?? 0} ${(k ?? 0) === 1 ? one : many}`;
  const bits = [n(c.broken, "broken link", "broken links"), n(c.orphans, "orphan page", "orphan pages"), n(c.not_ingested, "paper", "papers") + " not in the wiki"];
  if (j.use_llm) bits.push(n(j.issues, "suggestion", "suggestions") + " from AI");
  return `Health check done in ${fmtTime(j.elapsed || 0)}: ${bits.join(", ")}.`;
}

async function loadLint() {
  if (!currentProject) return;
  lintProject = currentProject.id;
  if (lintTimer && lintJob) return; // already following a running check
  try { renderLint(await api(`/api/projects/${lintProject}/lint`)); }
  catch (e) { $("#lint-report").innerHTML = `<p class="error">${esc(e.message)}</p>`; }
}

async function runLint(useLlm) {
  lintProject = currentProject.id;
  ["#lint-btn", "#lint-quick"].forEach((s) => ($(s).disabled = true));
  try { renderLint(await api(`/api/projects/${lintProject}/lint?use_llm=${useLlm}`, { method: "POST" })); }
  catch (e) {
    $("#lint-report").innerHTML = `<p class="error">Could not start the health check: ${esc(e.message)}</p>`;
    ["#lint-btn", "#lint-quick"].forEach((s) => ($(s).disabled = false));
  }
}
// ---------------------------------------------------------------- link earlier papers to newer pages
let backfillTimer = null;
function renderBackfill(j) {
  const el = $("#backfill-status"), active = ["queued", "running"].includes(j.stage);
  $("#backfill-btn").disabled = active;
  el.hidden = j.stage === "none";
  if (j.stage === "queued") el.innerHTML = `<span class="spin">◌</span> Linking earlier papers: waiting for the wiki queue…`;
  else if (j.stage === "running") el.innerHTML = `<span class="spin">◌</span> Linking earlier papers: ${esc(j.step || "starting…")}`;
  else if (j.stage === "done") {
    const r = j.report || {}, linked = r.linked || [];
    const byPaper = {};
    linked.forEach((x) => (byPaper[x.paper] = byPaper[x.paper] || []).push(x));
    const rows = Object.entries(byPaper).map(([paper, xs]) => `<li><a href="#" class="wikilink" data-page="sources/${esc(paper)}">${esc(paper)}</a> → ${
      xs.map((x) => `<a href="#" class="wikilink" data-page="${esc(x.page)}">${esc(x.title)}</a>`).join(", ")}</li>`).join("");
    const extra = [r.skipped?.length ? `${r.skipped.length} skipped (page changed meanwhile)` : "",
                   r.failed?.length ? `${r.failed.length} failed` : ""].filter(Boolean).join(", ");
    el.innerHTML = `<p>Checked ${r.checked || 0} paper(s): added ${linked.length} link(s)${extra ? `; ${esc(extra)}` : ""}.</p>${rows ? `<ul>${rows}</ul>` : ""}`;
    bindWikilinks(el);
  } else if (j.stage === "paused" || j.stage === "failed") {
    const next = j.stage === "paused" && j.auto_resume_minutes
      ? `It continues automatically ${j.auto_resume_minutes} min after the limit; finished steps are reused.`
      : "Run it again to continue; finished steps are reused.";
    el.innerHTML = `<p class="error">${j.stage === "paused" ? "Paused" : "Stopped"}: ${esc(j.error || "")} ${next}</p>`;
  }
}
async function refreshBackfill() {
  if (!currentProject) return;
  try {
    const j = await api(`/api/projects/${currentProject.id}/backfill-links`);
    renderBackfill(j);
    const active = ["queued", "running"].includes(j.stage);
    if (active && !backfillTimer) backfillTimer = setInterval(refreshBackfill, 4000);
    if (!active && backfillTimer) { clearInterval(backfillTimer); backfillTimer = null; }
  } catch {}
}
$("#backfill-btn").onclick = async () => {
  const ok = await confirmDialog({
    title: "Link earlier papers to newer pages",
    text: "Pages are matched to a paper only when the paper is added, so papers added early miss concept, data source and design pages created later. "
      + "For each paper in the wiki, the model reads its source page (not the PDF) and picks up to 4 unlinked pages it substantively speaks to; "
      + "each pick is then written into that page. This uses about one model request per paper plus one per new link, and runs in the background.",
    ok: "Start linking" });
  if (!ok) return;
  try { renderBackfill(await api(`/api/projects/${currentProject.id}/backfill-links`, { method: "POST" })); refreshBackfill(); }
  catch (e) { toast(e.message, 6000); }
};

$("#lint-btn").onclick = () => runLint(true);
$("#lint-quick").onclick = () => runLint(false);
// ---------------------------------------------------------------- acting on health check findings
let health = null, showDone = false;
const hcUrl = (rest = "") => `/api/projects/${currentProject.id}/health${rest}`;

async function loadFindings() {
  try { health = await api(hcUrl()); renderFindings(); } catch (e) { const el = $("#hc-findings"); if (el) el.innerHTML = `<p class="error">${esc(e.message)}</p>`; }
}

function pageChips(f) {
  return (f.pages || []).map((p) => `<a href="#" class="wikilink hc-page" data-page="${esc(p)}">${esc(f.page_titles?.[p] || p)}</a>`).join("");
}

function renderFindings() {
  const box = $("#hc-findings"); if (!box || !health) return;
  const all = health.findings || [], open = all.filter((f) => f.status === "open");
  const done = all.filter((f) => f.status !== "open");
  if (!all.length) { box.innerHTML = `<p class="hc-clean">✓ Nothing to fix. The wiki looks healthy.</p>`; return; }
  let h = `<div class="hc-bar"><b>${open.length ? `${open.length} thing${open.length === 1 ? "" : "s"} to look at` : "All done"}</b>
    <span class="muted small">${done.length ? `${done.filter((f) => f.status === "fixed").length} fixed, ${done.filter((f) => f.status === "dismissed").length} dismissed` : ""}</span>
    <span class="grow"></span>
    ${done.length ? `<label class="small muted"><input type="checkbox" id="hc-show-done" ${showDone ? "checked" : ""}> Show fixed and dismissed</label>` : ""}
    <button class="btn small-btn" id="hc-recheck" title="Counts links, pages and papers again (seconds, no model)">Check again</button>
    ${health.safe.length ? `<button class="btn primary small-btn" id="hc-safe">Fix the safe ones (${health.safe.length})</button>` : ""}</div>`;
  if (health.reviewed_at) h += `<p class="muted small">AI review is from ${esc(health.reviewed_at)}; the link and paper checks from ${esc(health.checked_at)}.</p>`;
  for (const [g, label] of Object.entries(health.groups)) {
    const items = all.filter((f) => f.group === g && (showDone || f.status === "open"));
    if (!items.length) continue;
    h += `<h3 class="desk-h hc-group">${esc(label)} <span>${items.filter((f) => f.status === "open").length}</span></h3>`;
    h += items.map((f) => {
      const st = f.status;
      const acts = st === "open"
        ? f.actions.map((a, i) => `<button class="btn small-btn ${i === 0 ? "hc-main" : ""}" data-fid="${f.id}" data-act="${a.key}">${esc(a.label)}</button>`).join("")
          + `<button class="btn small-btn hc-dismiss" data-fid="${f.id}" title="Not a problem: hide it">Dismiss</button>`
        : st === "dismissed" ? `<button class="btn small-btn" data-fid="${f.id}" data-restore="1">Restore</button>` : "";
      return `<div class="hc-item ${st}">
        <div class="hc-main-col">
          ${f.label ? `<span class="tag">${esc(f.label)}</span>` : ""}
          <div class="hc-text">${st === "fixed" ? "✓ " : ""}${esc(f.text)}</div>
          ${f.detail && st === "open" ? `<div class="muted small">${esc(f.detail)}</div>` : ""}
          ${st === "fixed" && f.result ? `<div class="hc-result small">${esc(f.result.replace(/\[\[|\]\]/g, ""))}</div>` : ""}
          ${f.pages?.length ? `<div class="hc-pages small">${pageChips(f)}</div>` : ""}
        </div>
        <div class="hc-acts">${acts}</div></div>`;
    }).join("");
  }
  box.innerHTML = h;
  bindWikilinks(box);
  $("#hc-show-done") && ($("#hc-show-done").onchange = (e) => { showDone = e.target.checked; renderFindings(); });
  $("#hc-recheck").onclick = () => runLint(false);
  $("#hc-safe") && ($("#hc-safe").onclick = openSafeDialog);
  box.querySelectorAll("button[data-act]").forEach((b) => (b.onclick = () => runAction(b.dataset.fid, b.dataset.act, b)));
  box.querySelectorAll(".hc-dismiss").forEach((b) => (b.onclick = () => setFindingStatus(b.dataset.fid, "dismissed")));
  box.querySelectorAll("button[data-restore]").forEach((b) => (b.onclick = () => setFindingStatus(b.dataset.fid, "open")));
}

// after a fix, recount links and pages in the background (seconds, no model) so the list stays true
async function quietRecheck() {
  const pid = currentProject.id;
  try {
    let j = await api(`/api/projects/${pid}/lint?use_llm=false`, { method: "POST" });
    for (let i = 0; i < 30 && !["done", "failed"].includes(j.stage); i++) { await sleep(700); j = await api(`/api/projects/${pid}/lint`); }
    if (pid === currentProject?.id && currentTab === "lint") loadFindings();
  } catch { /* the list just stays as it is */ }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function setFindingStatus(fid, status) {
  health = await api(hcUrl(`/${fid}/status`), { method: "POST", body: { status } }); renderFindings();
}

async function applyFix(fid, body, btn) {
  if (btn) { btn.disabled = true; btn.innerHTML = `<span class="spin">◌</span> ${esc(btn.textContent)}`; }
  try {
    const r = await api(hcUrl(`/${fid}/apply`), { method: "POST", body });
    health = r; renderFindings(); toast(r.note.replace(/\[\[|\]\]/g, ""), 5000);
    if (r.created) toast(`Page created. Open it from the Wiki tab or the link in the list.`, 5000);
    if (["retry_paper", "refresh_meta"].includes(body.action)) loadPapers();
    quietRecheck();
    return r;
  } catch (e) { toast("Not fixed: " + e.message, 7000); loadFindings(); }
}

async function runAction(fid, act, btn) {
  const f = health.findings.find((x) => x.id === fid); if (!f) return;
  const a = f.actions.find((x) => x.key === act) || {};
  if (act === "open") { currentPage = f.pages[0]; showTab("wiki"); return; }
  if (act === "open_paper") { showTab("papers"); openDrawer(f.data.paper_id); return; }
  if (act === "ask") { showTab("ask"); $("#ask-input").value = f.text; $("#ask-input").focus(); toast("Pick where to look (papers, wiki or both), then send", 5000); return; }
  if (["retry_paper", "refresh_meta", "note"].includes(act)) return applyFix(fid, { action: act }, btn);
  if (act === "delete") {
    const r = await ask({ title: "Delete this page?", text: `“${f.page_titles[f.pages[0]]}” is removed from the wiki. A copy stays in the page history folder.`, ok: "Delete", danger: true, value: "", placeholder: "Type DELETE to confirm" });
    if (r && r.value === "DELETE") applyFix(fid, { action: act }, btn); else if (r) toast("Not deleted: type DELETE to confirm");
    return;
  }
  if (act === "create") {
    const st = await api(`/api/projects/${currentProject.id}/wiki/settings`);
    const types = st.page_types.filter((t) => t.enabled).map((t) => ({ value: t.key, label: t.singular || t.title }));
    const r = await ask({ title: "Create a page with AI", text: "AI drafts it from passages in your papers and cites them. You can edit it afterwards.",
      input: true, value: a.title || "", placeholder: "Page title", options: types, selected: a.kind, ok: "Create page" });
    if (!r || !r.value) return;
    toast("AI is writing the page. This can take a few minutes…", 120000);
    return applyFix(fid, { action: act, title: r.value, kind: r.choice }, btn);
  }
  openFixDialog(f, a);
}

// preview-then-apply dialog
let fixCtx = null;
function openFixDialog(f, a) {
  const gemma = ["strengthen", "revise"].includes(a.key);
  fixCtx = { f, a, proposal: null };
  $("#fx-title").textContent = a.label; $("#fx-text").textContent = f.text;
  $("#fx-lines").innerHTML = ""; $("#fx-result").hidden = true; $("#fx-apply").disabled = true; $("#fx-status").textContent = "";
  $("#fx-apply").textContent = gemma ? "Accept changes" : "Apply";
  $("#fx-page-wrap").hidden = !(a.key === "revise" && f.pages.length > 1);
  $("#fx-page").innerHTML = f.pages.map((p) => `<option value="${esc(p)}">${esc(f.page_titles[p] || p)}</option>`).join("");
  $("#fx-go-bar").hidden = !gemma;
  $("#fix-dialog").showModal();
  if (!gemma || f.pages.length <= 1) fetchPreview();
}
$("#fx-go").onclick = () => fetchPreview();
segment("#fx-seg", (v) => { $("#fx-diff").hidden = v !== "diff"; $("#fx-preview").hidden = v !== "preview"; });

// shows [[path|label]] as an underlined label, so the preview reads like the page
const linkify = (t) => esc(t).replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_, p, l) => `<u title="${p}">${l || p.split("/").pop()}</u>`);

async function fetchPreview() {
  const { f, a } = fixCtx, gemma = ["strengthen", "revise"].includes(a.key);
  $("#fx-go").disabled = true; $("#fx-apply").disabled = true; $("#fx-result").hidden = true;
  const t0 = Date.now();
  const tick = () => ($("#fx-status").innerHTML = `<span class="spin">◌</span> ${gemma ? (a.key === "strengthen" ? "AI is searching your other papers and drafting additions" : "AI is drafting a fix") + `… ${fmtTime(Math.round((Date.now() - t0) / 1000))}` : "Preparing preview…"}`);
  tick(); const timer = setInterval(tick, 1000);
  try {
    const r = await api(hcUrl(`/${f.id}/preview`), { method: "POST", body: { action: a.key, page: $("#fx-page").value } });
    fixCtx.proposal = r;
    if (r.kind === "lines") {
      $("#fx-lines").innerHTML = r.changes.length ? r.changes.map((c) => `<div class="fx-change"><b>${esc(f.page_titles?.[c.page] || c.page.split("/").pop())}</b>
        ${c.lines.map((l) => `<div class="fx-before">${linkify(l.before)}</div><div class="fx-after">${linkify(l.after)}</div>`).join("")}</div>`).join("")
        : `<p class="muted">Nothing left to change. The page may already have been fixed.</p>`;
      $("#fx-status").textContent = r.changes.length ? "Red is the current text, green what it becomes." : "";
      $("#fx-apply").disabled = !r.changes.length;
    } else if (r.unchanged) {
      $("#fx-status").innerHTML = `<b>AI left “${esc(f.page_titles?.[r.page] || r.page)}” as it is.</b> ${esc(r.reason || "")}
        ${f.pages.length > 1 ? " You can pick another page above and try again." : ""} If the finding is not a real problem, dismiss it.`;
      $("#fx-apply").disabled = true;
    } else {
      $("#fx-diff").innerHTML = r.diff; $("#fx-preview").innerHTML = r.html; $("#fx-result").hidden = false;
      $("#fx-status").textContent = `Proposal for “${f.page_titles?.[r.page] || r.page}”${r.change ? `: ${r.change}` : ""}. Review it, then accept or cancel.`;
      $("#fx-apply").disabled = false;
    }
  } catch (e) { $("#fx-status").innerHTML = `<span class="error">${esc(e.message)}</span>`; }
  clearInterval(timer); $("#fx-go").disabled = false;
}

$("#fx-apply").onclick = async () => {
  const { f, a, proposal } = fixCtx;
  $("#fx-apply").disabled = true;
  const body = { action: a.key };
  if (proposal?.kind === "page") Object.assign(body, { raw: proposal.raw, page: proposal.page });
  const r = await applyFix(f.id, body);
  if (r) $("#fix-dialog").close(); else $("#fx-apply").disabled = false;
};

// fix the safe ones
function openSafeDialog() {
  const items = health.findings.filter((f) => health.safe.includes(f.id));
  $("#sf-list").innerHTML = items.map((f) => {
    const a = f.actions.find((x) => x.safe);
    return `<label class="sf-item"><input type="checkbox" value="${f.id}" checked><span><b>${esc(a.label)}</b><br><span class="muted small">${esc(f.text)}</span></span></label>`;
  }).join("");
  $("#safe-dialog").showModal();
}
$("#sf-apply").onclick = async () => {
  const ids = [...$("#sf-list").querySelectorAll("input:checked")].map((i) => i.value);
  if (!ids.length) return $("#safe-dialog").close();
  $("#sf-apply").disabled = true; $("#sf-apply").innerHTML = `<span class="spin">◌</span> Fixing…`;
  try {
    const r = await api(hcUrl("/fix-safe"), { method: "POST", body: { ids } });
    $("#safe-dialog").close();
    toast(`${r.done.length} fixed${r.failed.length ? `, ${r.failed.length} could not be fixed` : ""}. Checking again…`, 5000);
    health = r; loadPapers(); runLint(false);
  } catch (e) { toast("Not fixed: " + e.message, 7000); }
  $("#sf-apply").disabled = false; $("#sf-apply").textContent = "Apply selected";
};

$("#overview-btn").onclick = async () => {
  const b = $("#overview-btn"); b.disabled = true; toast("Rewriting the overview…", 10000);
  try { await api(`/api/projects/${currentProject.id}/rebuild-overview`, { method: "POST" }); toast("Overview rewritten"); currentPage = "overview"; showTab("wiki"); }
  catch (e) { toast(e.message); }
  b.disabled = false;
};

// ---------------------------------------------------------------- status polling
let lastBusy = false;
async function poll() {
  try {
    const s = await api("/api/status");
    const dot = $("#ollama-dot");
    const textEl = $("#ollama-text");
    if (s.provider === "ollama") {
      if (!s.ollama) { dot.className = "dot bad"; textEl.textContent = "Ollama not running · Local mode"; }
      else if (!s.model_available) { dot.className = "dot warn"; textEl.textContent = `Model ${s.model} not found`; }
      else { dot.className = "dot ok"; textEl.textContent = `${s.model} ready`; }
    } else {
      const oa = s.openai || {};
      if (!oa.configured) { dot.className = "dot warn"; textEl.textContent = "OpenAI API not configured · Local mode"; }
      else if (oa.usage_paused) { dot.className = "dot warn"; textEl.textContent = "OpenAI · Usage limit paused"; }
      else if (!s.model) { dot.className = "dot warn"; textEl.textContent = "OpenAI · Select or enter model"; }
      else if (oa.last_error) { dot.className = "dot warn"; textEl.textContent = "OpenAI · Attention needed"; }
      else { dot.className = "dot ok"; textEl.textContent = `OpenAI · ${s.model}`; }
    }
    const isOpenAI = s.provider === "openai";
    $("#search-assisted").hidden = $("#search-notice").hidden = $("#expand-option").hidden = $("#web-option").hidden = !isOpenAI;
    if (isOpenAI) {
      $("#sub-open-btn").textContent = "OpenAI model & status…";
      $("#search-assisted").textContent = "AI search & rank";
      $("#search-notice-text").textContent = "Your selected OpenAI model expands the query and ranks up to 16 local passages (up to two API requests).";
      $("#expand-option-text").textContent = "AI expand (+1)";
      $("#ask-notice").textContent = `Ask sends your question, relevant excerpts and recent context to your OpenAI API endpoint via ${s.model || "your selected model"}.`;
    } else {
      $("#sub-open-btn").textContent = "Model & status…";
      $("#ask-notice").textContent = `Ask uses ${s.model} via Ollama.`;
    }
    const emb = s.embedding || {};
    bridgeEnabled = emb.provider === "openai" && emb.configured;
    renderVectors();
    $("#search-text").textContent = emb.provider === "openai"
      ? emb.error || `${emb.model.replace("google/", "")} · ${emb.dimensions}d · ${emb.ready ? "connected" : "configured"}`
      : emb.mode === "hybrid" ? "Local hybrid search ready" : "Local keyword search ready";
    const parts = [];
    if (s.metadata_queue) parts.push(`${s.metadata_queue} awaiting metadata`);
    if (s.wiki_current) parts.push(`Wiki: ${s.wiki_current.step || "working"} (“${s.wiki_current.title.slice(0, 40)}”)`);
    if (s.backfill_running) parts.push("linking earlier papers…");
    if (s.wiki_paused) parts.push(`${s.wiki_paused} paused · ${s.auto_resume_minutes ? `auto-resumes ${s.auto_resume_minutes} min after the limit` : "check model & status"}`);
    if (s.wiki_queue > 1) parts.push(`${s.wiki_queue - 1} more queued`);
    if (s.index_queue) parts.push(`Search index: ${s.index_step || "working"}${s.index_queue > 1 ? ` (+${s.index_queue - 1})` : ""}`);
    if (s.vector_queue) parts.push(s.vector_step || "Building semantic index…");
    if (s.embed_model === "downloading") parts.push("Downloading the search model (one time)…");
    $("#queue-text").textContent = parts.join(" · ");
    const listBusy = papers.some((p) => p.meta_status === "pending" || ["queued", "running"].includes(p.wiki_status) || ["queued", "running"].includes(p.index_status));
    const busy = s.metadata_queue > 0 || s.wiki_queue > 0 || s.index_queue > 0 || s.vector_queue > 0 ||
      papers.some(p => ["running", "queued"].includes(p.vector_status)) || listBusy;
    if (currentProject && (busy || lastBusy)) {
      await loadPapers();
      if (currentTab === "wiki" && !busy) loadWiki();
      if (currentTab === "ask" || currentTab === "desk") renderSources();
    }
    lastBusy = busy;
  } catch { $("#ollama-dot").className = "dot bad"; $("#ollama-text").textContent = "App server not reachable"; }
}
// ---------------------------------------------------------------- provider & model dialog
let activeDialogProvider = "openai";

function renderSubscriptionDialog(s) {
  activeDialogProvider = s.provider || "openai";
  const oa = s.openai || {};
  const card = $("#sub-status-card");
  let cls = "warn";
  let title = "Local Ollama mode active";
  let detail = "Set LITERATURE_LAB_LLM_PROVIDER to 'openai' to use the Standard OpenAI API.";

  const customRow = $("#sub-custom-model-row");
  const customInput = $("#sub-model-custom");
  const noticeEl = $("#sub-privacy-notice");
  const sel = $("#sub-model-select");
  const refreshBtn = $("#sub-refresh-models");
  const saveBtn = $("#sub-save-model");
  const testBtn = $("#sub-test-run");

  if (s.provider === "openai") {
    $("#sub-dialog-title").textContent = "OpenAI API & Model";
    customRow.hidden = false;
    customInput.value = s.model || "";
    sel.disabled = refreshBtn.disabled = saveBtn.disabled = !oa.configured;
    testBtn.disabled = !(oa.configured && !oa.usage_paused && s.model);
    noticeEl.innerHTML =
      "<b>Endpoint &amp; privacy notice:</b> Selected excerpts, questions, or wiki text are sent to your configured " +
      "<code>OPENAI_BASE_URL</code>. API keys remain on the server in <code>.env</code> and are never exposed to the browser.";
    detail = oa.guidance || "";
    if (!oa.configured) {
      cls = "warn";
      title = "OpenAI API not configured";
    } else if (oa.usage_paused) {
      cls = "warn";
      title = "Paused: usage limit reached";
    } else if (oa.last_error) {
      cls = "warn";
      title = "Last OpenAI request reported an error";
      detail = oa.last_error;
    } else if (!s.model) {
      cls = "warn";
      title = `Configured (${oa.base_url}) · Choose or enter a model`;
    } else {
      cls = "ok";
      title = `Configured (${oa.base_url}) · Model: ${s.model}`;
    }
  } else {
    $("#sub-dialog-title").textContent = "Local Ollama Mode";
    customRow.hidden = true;
    sel.disabled = refreshBtn.disabled = saveBtn.disabled = testBtn.disabled = true;
    noticeEl.innerHTML = "<b>Local mode:</b> Using local Ollama configured via <code>config.json</code> or environment variables.";
  }

  card.className = `sub-card ${cls}`;
  $("#sub-status-title").innerHTML = `<b>${esc(title)}</b>`;
  $("#sub-reasoning-row").hidden = s.provider !== "openai";
  $("#sub-reasoning-select").disabled = !(s.provider === "openai" && oa.configured);
  if (s.provider === "openai") $("#sub-reasoning-select").value = oa.reasoning_effort || "default";
  $("#sub-status-detail").textContent = detail;
  $("#sub-resume-btn").hidden = !(s.wiki_paused || (s.provider === "openai" && oa.usage_paused));
  $("#sub-resume-btn").textContent = s.wiki_paused
    ? `Resume ${s.wiki_paused} paused job(s) across all projects` : "Resume after checking usage";
  $("#sub-resume-btn").title = s.wiki_paused && s.auto_resume_minutes
    ? `Jobs paused by a usage or rate limit resume automatically ${s.auto_resume_minutes} min after the pause.` : "";

  const warn = $("#sub-model-warn");
  if (s.provider === "openai" && oa.configured && !oa.selected_model) {
    warn.textContent = "Select a model or enter a model ID below before running AI tasks.";
    warn.hidden = false;
  } else {
    warn.hidden = true;
  }
}

async function loadSubscriptionModels() {
  const sel = $("#sub-model-select");
  const customInput = $("#sub-model-custom");
  const warn = $("#sub-model-warn");
  $("#sub-refresh-models").disabled = true;
  try {
    const r = await api("/api/llm/models");
    const opts = [`<option value="">-- Select a model --</option>`].concat(
      (r.models || []).map((m) => `<option value="${esc(m.slug)}">${esc(m.display_name)} (${esc(m.slug)})</option>`)
    );
    sel.innerHTML = opts.join("");
    if (activeDialogProvider === "openai" && r.selected_model) {
      customInput.value = r.selected_model;
    }
    if (r.selected_valid && r.selected_model && (r.models || []).some((m) => m.slug === r.selected_model)) {
      sel.value = r.selected_model;
      warn.hidden = true;
    } else if (activeDialogProvider === "openai" && r.selected_model) {
      sel.value = "";
      warn.hidden = true;
    } else {
      sel.value = "";
      warn.textContent = r.selected_model
        ? `Saved model "${r.selected_model}" is no longer available for this account. Choose another model.`
        : "Choose and save a model from the list above.";
      warn.hidden = false;
    }
  } catch (e) {
    warn.textContent = e.message;
    warn.hidden = false;
  } finally {
    $("#sub-refresh-models").disabled = false;
  }
}

$("#sub-model-select").onchange = () => {
  if (activeDialogProvider === "openai" && $("#sub-model-select").value) {
    $("#sub-model-custom").value = $("#sub-model-select").value;
  }
};

async function loadSubscriptionUsage() {
  const sumEl = $("#sub-usage-summary");
  const listEl = $("#sub-usage-recent");
  try {
    const d = await api("/api/llm/usage?limit=8");
    const t = d.totals || {};
    const h = d.last_24h || {};
    sumEl.textContent = `24h: ${h.requests || 0} req (${h.total_tokens || 0} tok) · Total: ${t.requests || 0} req (${t.total_tokens || 0} tok)`;
    const recent = d.recent || [];
    listEl.innerHTML = recent.length
      ? recent.map((r) => {
          const u = formatUsage(r.usage) || "usage not reported";
          const ts = (r.created_at || "").replace("T", " ").replace("+00:00", "Z");
          return `<div class="sub-usage-row"><span><b>${esc(r.task_type)}</b> · ${esc(r.model || "-")}</span><span class="muted">${esc(u)} · ${esc(ts)}</span></div>`;
        }).join("")
      : `<div class="muted">No recorded model requests yet.</div>`;
  } catch {
    sumEl.textContent = "Unavailable";
    listEl.innerHTML = "";
  }
}

$("#sub-open-btn").onclick = async () => {
  $("#sub-test-output").hidden = true;
  $("#sub-test-output").textContent = "";
  $("#subscription-dialog").showModal();
  try {
    const [s] = await Promise.all([api("/api/status"), loadSubscriptionUsage()]);
    renderSubscriptionDialog(s);
    if (s.provider === "openai" && s.openai?.configured) {
      await loadSubscriptionModels().catch(() => {});
    }
  } catch (e) {
    toast(e.message);
  }
};

$("#sub-refresh-models").onclick = async () => {
  await loadSubscriptionModels();
  await poll();
};

$("#sub-reasoning-select").onchange = async () => {
  const sel = $("#sub-reasoning-select"), effort = sel.value;
  sel.disabled = true;
  try {
    await api("/api/llm/reasoning", { method: "PUT", body: { effort } });
    toast(effort === "default" ? "Reasoning effort: endpoint default" : `Reasoning effort: ${effort}`);
    renderSubscriptionDialog(await api("/api/status"));
  } catch (e) { toast(e.message); } finally { sel.disabled = false; }
};

$("#sub-save-model").onclick = async () => {
  const model = (activeDialogProvider === "openai" ? $("#sub-model-custom").value.trim() : "") || $("#sub-model-select").value.trim();
  if (!model) return toast("Select or enter a model ID first");
  $("#sub-save-model").disabled = true;
  try {
    await api("/api/llm/model", { method: "PUT", body: { model } });
    toast(`Saved model: ${model}`);
    const s = await api("/api/status");
    renderSubscriptionDialog(s);
    await loadSubscriptionUsage();
    await poll();
  } catch (e) {
    toast(e.message);
  } finally {
    $("#sub-save-model").disabled = false;
  }
};

$("#sub-resume-btn").onclick = async () => {
  $("#sub-resume-btn").disabled = true;
  try {
    const s = await api("/api/llm/resume", { method: "POST" });
    renderSubscriptionDialog(s);
    await poll();
    if (currentProject) await loadPapers();
    toast(s.resumed ? `Resumed ${s.resumed} wiki job(s).` : "You can retry a request now.");
  } catch (e) {
    toast(e.message);
  } finally {
    $("#sub-resume-btn").disabled = false;
  }
};

$("#sub-test-run").onclick = async () => {
  const prompt = $("#sub-test-prompt").value.trim();
  if (!prompt) return toast("Enter a synthetic prompt first");
  const out = $("#sub-test-output");
  const btn = $("#sub-test-run");
  out.hidden = false;
  out.textContent = "Streaming…\n";
  btn.disabled = true;

  let text = "";
  let sawTerminal = false;
  try {
    const resp = await fetch("/api/llm/test-stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ prompt }),
    });
    if (!resp.ok) {
      let msg = await resp.text();
      try {
        const j = JSON.parse(msg);
        msg = `${j.detail || msg}${j.code ? ` [${j.code}]` : ""}${j.action ? ` (action: ${j.action})` : ""}`;
      } catch {}
      out.textContent = `Error (${resp.status}): ${msg}`;
      await poll();
      const s = await api("/api/status");
      renderSubscriptionDialog(s);
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
      let idx;
      while ((idx = buf.indexOf("\n\n")) !== -1) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let ev = "message";
        const dataLines = [];
        for (const line of block.split("\n")) {
          if (line.startsWith("event:")) ev = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
        }
        if (!dataLines.length) continue;
        const payload = JSON.parse(dataLines.join("\n"));
        if (ev === "delta") {
          text += payload.text || "";
          out.textContent = `Streaming (${payload.request_id})…\n\n${text}`;
        } else if (ev === "done") {
          sawTerminal = true;
          const up = payload.upstream_request_id ? ` | upstream: ${payload.upstream_request_id}` : "";
          const tok = formatUsage(payload.usage);
          const tokLine = tok ? `\nTokens: ${tok}` : "";
          out.textContent = `Completed [${payload.model}] (${payload.request_id}${up})${tokLine}\n\n${payload.text ?? text}`;
        } else if (ev === "error") {
          sawTerminal = true;
          const partialNote = payload.partial_received ? "\nPartial text was discarded because completion was not confirmed." : "";
          out.textContent = `Stream failed [${payload.code || "error"} | action=${payload.action || "none"}]: ${payload.detail || ""}${partialNote}`;
        }
      }
    }
    if (!sawTerminal) {
      out.textContent = `Outcome unknown [result_unknown]: stream closed without completion confirmation.${text ? "\nPartial output received (not committed); avoid blindly retrying if quota may be consumed." : ""}`;
    }
    const s = await api("/api/status");
    renderSubscriptionDialog(s);
    await loadSubscriptionUsage();
    await poll();
  } catch (e) {
    out.textContent = `Stream error: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
};

// ---------------------------------------------------------------- artifact split preview pane
let artifactWikiPath = null;
let artifactSeq = 0;

function closeArtifact() {
  artifactSeq++;
  artifactWikiPath = null;
  document.body.classList.remove("artifact-open");
  $("#artifact-pane").hidden = true;
  $("#artifact-resizer").hidden = true;
  $("#art-pdf").src = "about:blank";
  $("#art-wiki").innerHTML = "";
}

function showArtifactExcerpt(excerpt, excerptLabel) {
  const box = $("#art-excerpt");
  if (excerpt && excerpt.trim()) {
    $("#art-excerpt-label").textContent = excerptLabel || "Cited excerpt";
    $("#art-excerpt-text").textContent = excerpt.trim();
    box.hidden = false;
  } else {
    box.hidden = true;
  }
}

function openPdfArtifact({ paperId, page = 1, title = "PDF", subtitle = "", excerpt = "", excerptLabel = "" }) {
  artifactSeq++;
  artifactWikiPath = null;
  closeDrawer();
  const pageNum = page || 1;
  $("#art-badge").textContent = page ? `PDF · p. ${page}` : "PDF";
  $("#art-title").textContent = title || "PDF";
  $("#art-sub").textContent = subtitle || "";
  $("#art-jump-wiki").hidden = true;
  const ext = $("#art-open-ext");
  ext.href = `/api/papers/${paperId}/pdf${page ? "#page=" + page : ""}`;
  ext.hidden = false;
  showArtifactExcerpt(excerpt, excerptLabel);
  $("#art-wiki-wrap").hidden = true;
  $("#art-pdf-wrap").hidden = false;
  $("#art-pdf").src = `/api/papers/${paperId}/pdf?page=${pageNum}&_=${Date.now()}#page=${pageNum}`;
  $("#artifact-resizer").hidden = false;
  $("#artifact-pane").hidden = false;
  document.body.classList.add("artifact-open");
}

async function openWikiArtifact(path, { excerpt = "", excerptLabel = "" } = {}) {
  const seq = ++artifactSeq;
  if (!currentProject || !path) return;
  closeDrawer();
  artifactWikiPath = path;
  $("#art-badge").textContent = "Wiki";
  $("#art-title").textContent = path;
  $("#art-sub").textContent = "Loading…";
  $("#art-jump-wiki").hidden = false;
  $("#art-open-ext").hidden = true;
  showArtifactExcerpt(excerpt, excerptLabel);
  $("#art-pdf-wrap").hidden = true;
  $("#art-pdf").src = "about:blank";
  $("#art-wiki").innerHTML = `<p class="muted"><span class="spin">◌</span> Loading wiki page…</p>`;
  $("#art-wiki-wrap").hidden = false;
  $("#artifact-resizer").hidden = false;
  $("#artifact-pane").hidden = false;
  document.body.classList.add("artifact-open");

  try {
    const r = await api(`/api/projects/${currentProject.id}/wiki/page?path=${encodeURIComponent(path)}`);
    if (seq !== artifactSeq) return;
    const m = r.meta || {};
    $("#art-title").textContent = m.title || path;
    const metaParts = [m.type, m.updated ? "updated " + m.updated : "", Array.isArray(m.sources) ? m.sources.length + " source(s)" : ""].filter(Boolean);
    $("#art-sub").textContent = metaParts.join(" · ");
    $("#art-wiki").innerHTML = r.html;
    bindWikilinks($("#art-wiki"), { inArtifact: true });
    $("#art-wiki-wrap").scrollTo({ top: 0 });
  } catch (e) {
    if (seq !== artifactSeq) return;
    $("#art-sub").textContent = "Error";
    $("#art-wiki").innerHTML = `<p class="error">${esc(e.message)}</p>`;
  }
}

$("#art-close").onclick = closeArtifact;
$("#art-excerpt-close").onclick = () => { $("#art-excerpt").hidden = true; };
$("#art-jump-wiki").onclick = () => {
  if (!artifactWikiPath) return;
  const target = artifactWikiPath;
  currentPage = target;
  closeArtifact();
  showTab("wiki");
};
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && document.body.classList.contains("artifact-open") && !document.querySelector("dialog[open]")) {
    closeArtifact();
  }
});

(function initArtifactResizer() {
  const resizer = $("#artifact-resizer");
  const pane = $("#artifact-pane");
  if (!resizer || !pane) return;
  try {
    const saved = parseInt(localStorage.getItem("litlab_artifact_w"), 10);
    if (Number.isFinite(saved) && saved >= 340) {
      document.documentElement.style.setProperty("--artifact-w", `${saved}px`);
    }
  } catch {}
  let dragging = false;
  resizer.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    dragging = true;
    document.body.classList.add("resizing-artifact");
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const maxW = Math.max(340, Math.min(Math.floor(window.innerWidth * 0.72), window.innerWidth - 320));
    const width = Math.max(340, Math.min(maxW, Math.round(window.innerWidth - e.clientX)));
    document.documentElement.style.setProperty("--artifact-w", `${width}px`);
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove("resizing-artifact");
    try {
      const width = Math.round(pane.getBoundingClientRect().width);
      if (width >= 340) localStorage.setItem("litlab_artifact_w", String(width));
    } catch {}
  });
})();

// ---------------------------------------------------------------- disclaimer
function openDisclaimer() { $("#disclaimer-dialog").showModal(); }
$("#disclaimer-link").onclick = (e) => { e.preventDefault(); openDisclaimer(); };

// ---------------------------------------------------------------- Claude UI helpers: sidebar collapse, theme toggle, composer auto-grow
(function initClaudeUiHelpers() {
  const body = document.body;
  const openBtn = $("#sidebar-open");
  const toggleBtn = $("#sidebar-toggle");
  const backdrop = $("#sidebar-backdrop");
  const mobileMq = window.matchMedia("(max-width: 720px)");
  function applySidebar(collapsed) {
    body.classList.toggle("sidebar-collapsed", collapsed);
    if (openBtn) {
      openBtn.setAttribute("aria-hidden", String(!collapsed));
      openBtn.tabIndex = collapsed ? 0 : -1;
    }
  }
  function initSidebarState() {
    if (mobileMq.matches) {
      applySidebar(true);
      return;
    }
    try {
      applySidebar(localStorage.getItem("litlab_sidebar") === "collapsed");
    } catch {
      applySidebar(false);
    }
  }
  initSidebarState();
  mobileMq.addEventListener?.("change", initSidebarState);
  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => {
      const collapsed = !body.classList.contains("sidebar-collapsed");
      applySidebar(collapsed);
      if (!mobileMq.matches) {
        try { localStorage.setItem("litlab_sidebar", collapsed ? "collapsed" : "open"); } catch {}
      }
    });
  }
  if (openBtn) {
    openBtn.addEventListener("click", () => {
      applySidebar(false);
      if (!mobileMq.matches) {
        try { localStorage.setItem("litlab_sidebar", "open"); } catch {}
      }
    });
  }
  if (backdrop) {
    backdrop.addEventListener("click", () => applySidebar(true));
  }
  const projectList = $("#project-list");
  if (projectList) {
    projectList.addEventListener("click", (e) => {
      if (mobileMq.matches && e.target.closest(".proj")) applySidebar(true);
    });
  }

  const themeBtn = $("#theme-toggle");
  function syncThemeLabel() {
    if (!themeBtn) return;
    const isDark = document.documentElement.dataset.theme === "dark";
    themeBtn.textContent = isDark ? "Light mode" : "Dark mode";
  }
  syncThemeLabel();
  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const isDark = document.documentElement.dataset.theme === "dark";
      if (isDark) {
        delete document.documentElement.dataset.theme;
        try { localStorage.setItem("litlab_theme", "light"); } catch {}
      } else {
        document.documentElement.dataset.theme = "dark";
        try { localStorage.setItem("litlab_theme", "dark"); } catch {}
      }
      syncThemeLabel();
    });
  }

  const askInput = $("#ask-input");
  const askForm = $("#ask-form");
  if (askInput) {
    const resizeAsk = () => {
      askInput.style.height = "auto";
      askInput.style.height = `${Math.min(askInput.scrollHeight, 220)}px`;
    };
    askInput.addEventListener("input", resizeAsk);
    if (askForm) {
      askForm.addEventListener("submit", () => {
        requestAnimationFrame(() => { askInput.style.height = ""; });
      });
    }
  }
})();

setInterval(poll, 3000);
poll();
loadProjects();
