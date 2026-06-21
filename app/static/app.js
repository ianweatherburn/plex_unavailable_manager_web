/* ============================================================
   Plex Unavailable Manager — web edition (client)
   Vanilla JS. Drives selection, scan/purge/ARR flows, and the
   SSE live log. No build step, no framework runtime.
   ============================================================ */
(() => {
  "use strict";

  const app = document.getElementById("app");
  const DEFAULT_TYPE = app.dataset.defaultType === "Movies" ? "movie" : "show";
  const DEFAULT_DRY  = app.dataset.defaultDryRun === "true";
  const SEARCH_MODE  = app.dataset.searchMode;

  // ── State ───────────────────────────────────────────────
  const state = {
    mediaType: DEFAULT_TYPE,      // "movie" | "show"
    items: [],                    // cached library items (id,title,year,library_name,display_string)
    selected: new Set(),          // selected item ids
    allSelected: false,           // "All" toggle
    seasons: [],                  // seasons for the single selected show
    selectedSeason: "all",
    broken: [],                   // last scan's broken files
    brokenSelected: new Set(),    // selected part_ids in results
    busy: false,
    dryRun: DEFAULT_DRY,
    pendingArr: 0,
    currentEventSource: null,
  };

  // ── Elements ────────────────────────────────────────────
  const el = {
    segTv: document.getElementById("seg-tv"),
    segMovies: document.getElementById("seg-movies"),
    search: document.getElementById("search-box"),
    clearSearch: document.getElementById("clear-search"),
    selectAll: document.getElementById("select-all"),
    selectAllLabel: document.getElementById("select-all-label"),
    selectionCount: document.getElementById("selection-count"),
    mediaList: document.getElementById("media-list"),
    seasonsBlock: document.getElementById("seasons-block"),
    seasonsList: document.getElementById("seasons-list"),
    btnScan: document.getElementById("btn-scan"),
    btnPurge: document.getElementById("btn-purge"),
    btnArr: document.getElementById("btn-arr"),
    btnCancel: document.getElementById("btn-cancel"),
    btnClearLog: document.getElementById("btn-clear-log"),
    brokenList: document.getElementById("broken-list"),
    brokenCount: document.getElementById("broken-count"),
    brokenSelectAll: document.getElementById("broken-select-all"),
    log: document.getElementById("activity-log"),
    jobState: document.getElementById("job-state"),
    connPill: document.getElementById("conn-pill"),
    connText: document.getElementById("conn-text"),
    dryToggle: document.getElementById("dry-run-toggle"),
    dryLabel: document.getElementById("dry-run-label"),
    modalBackdrop: document.getElementById("modal-backdrop"),
    modalTitle: document.getElementById("modal-title"),
    modalBody: document.getElementById("modal-body"),
    modalConfirm: document.getElementById("modal-confirm"),
    modalCancel: document.getElementById("modal-cancel"),
  };

  // ── Helpers ─────────────────────────────────────────────
  const isMovies = () => state.mediaType === "movie";

  function api(path, body) {
    return fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    }).then(async (r) => {
      const data = await r.json().catch(() => ({ ok: false, error: "Bad server response." }));
      return { status: r.status, data };
    });
  }

  function classifyLine(text) {
    const t = text.toUpperCase();
    if (t.includes("[ERROR]")) return "log-line--err";
    if (t.includes("[WARN]")) return "log-line--warn";
    if (t.includes("[OK]") || t.includes("COMPLETE")) return "log-line--ok";
    if (t.includes("DRY-RUN")) return "log-line--dry";
    if (t.startsWith("[SCAN]") || t.includes("[ARR")) return "log-line--info";
    return "";
  }

  function logLine(text) {
    const span = document.createElement("span");
    span.className = "log-line " + classifyLine(text);
    span.textContent = text;
    el.log.appendChild(span);
    el.log.scrollTop = el.log.scrollHeight;
  }

  function setJobState(s) {
    el.jobState.className = "job-state job-state--" + s;
    el.jobState.textContent = s === "running" ? "Running" : s === "done" ? "Done" : "Idle";
  }

  function setBusy(b) {
    state.busy = b;
    el.btnScan.disabled = b;
    el.btnCancel.disabled = !b;
    updatePurgeBtn();
    updateArrBtn();
    el.mediaList.setAttribute("aria-busy", String(b));
  }

  function updatePurgeBtn() {
    el.btnPurge.disabled = state.busy || state.broken.length === 0;
  }

  function updateArrBtn() {
    if (!el.btnArr) return;
    el.btnArr.textContent = `Search ARR (${state.pendingArr})`;
    el.btnArr.disabled = state.busy || state.pendingArr === 0;
  }

  function updateSelectionCount() {
    const n = state.allSelected
      ? visibleItems().length
      : state.selected.size;
    el.selectionCount.textContent = `${n} selected`;
  }

  // ── Media type switch ───────────────────────────────────
  function setMediaType(type) {
    if (state.mediaType === type && state.items.length) return;
    state.mediaType = type;
    state.selected.clear();
    state.allSelected = false;
    state.seasons = [];
    state.selectedSeason = "all";
    el.segTv.setAttribute("aria-selected", String(type === "show"));
    el.segMovies.setAttribute("aria-selected", String(type === "movie"));
    el.selectAll.checked = false;
    el.selectAllLabel.textContent = isMovies() ? "All movies" : "All shows";
    el.seasonsBlock.classList.toggle("is-visible", !isMovies());
    el.search.value = "";
    loadLibrary();
  }

  // ── Library loading ─────────────────────────────────────
  async function loadLibrary() {
    el.mediaList.innerHTML = `<div class="empty">Loading ${isMovies() ? "movies" : "shows"}…</div>`;
    el.seasonsList.innerHTML = `<div class="muted small">Select a single show to choose a season.</div>`;
    const { status, data } = await api("/api/libraries", { media_type: state.mediaType });
    if (!data.ok) {
      el.mediaList.innerHTML = `<div class="empty">Could not load library: ${escapeHtml(data.error || status)}</div>`;
      logLine(`[ERROR] ${data.error || "Failed to load library."}`);
      return;
    }
    state.items = data.items;
    if (data.excluded && data.excluded.length) {
      logLine(`>> Excluding ${data.excluded.length} library section(s): ${data.excluded.join(", ")}`);
    }
    logLine(`>> Loaded ${data.count} item(s) from ${data.sections.join(", ")}.`);
    renderMediaList();
  }

  function visibleItems() {
    const q = el.search.value.trim().toLowerCase();
    if (!q) return state.items;
    return state.items.filter((it) => it.display_string.toLowerCase().includes(q));
  }

  function renderMediaList() {
    const items = visibleItems();
    if (!items.length) {
      el.mediaList.innerHTML = `<div class="empty">No items match.</div>`;
      updateSelectionCount();
      return;
    }
    const frag = document.createDocumentFragment();
    for (const it of items) {
      const row = document.createElement("label");
      row.className = "media-row" + (state.selected.has(it.id) ? " is-selected" : "");
      row.innerHTML = `
        <input type="checkbox" ${state.selected.has(it.id) ? "checked" : ""} data-id="${it.id}" />
        <span class="media-row__text">${escapeHtml(it.title)}${it.year ? ` <span class="media-row__lib">(${it.year})</span>` : ""}
          <span class="media-row__lib">· ${escapeHtml(it.library_name)}</span></span>`;
      const cb = row.querySelector("input");
      cb.addEventListener("change", () => toggleItem(it.id, cb.checked));
      frag.appendChild(row);
    }
    el.mediaList.innerHTML = "";
    el.mediaList.appendChild(frag);
    updateSelectionCount();
  }

  function toggleItem(id, checked) {
    // Selecting an individual item clears the "All" pseudo-selection.
    if (state.allSelected) { state.allSelected = false; el.selectAll.checked = false; }
    if (checked) state.selected.add(id); else state.selected.delete(id);

    // Re-render selection highlight on this row only
    const row = el.mediaList.querySelector(`input[data-id="${CSS.escape(id)}"]`)?.closest(".media-row");
    if (row) row.classList.toggle("is-selected", checked);

    // Seasons: load when exactly one show is individually selected
    if (!isMovies()) {
      if (state.selected.size === 1) {
        loadSeasons([...state.selected][0]);
      } else {
        state.seasons = [];
        el.seasonsList.innerHTML = `<div class="muted small">Select a single show to choose a season.</div>`;
      }
    }
    updateSelectionCount();
  }

  // ── Seasons ─────────────────────────────────────────────
  async function loadSeasons(showId) {
    el.seasonsList.innerHTML = `<div class="muted small">Loading seasons…</div>`;
    const { data } = await api("/api/seasons", { show_id: showId });
    if (!data.ok) {
      el.seasonsList.innerHTML = `<div class="muted small">${escapeHtml(data.error || "Failed to load seasons.")}</div>`;
      return;
    }
    state.seasons = data.seasons;
    state.selectedSeason = "all";
    renderSeasons();
  }

  function renderSeasons() {
    const frag = document.createDocumentFragment();
    for (const s of state.seasons) {
      const row = document.createElement("label");
      row.className = "season-row" + (state.selectedSeason === s.id ? " is-selected" : "");
      row.innerHTML = `
        <input type="radio" name="season" value="${s.id}" ${state.selectedSeason === s.id ? "checked" : ""} />
        <span>${escapeHtml(s.title)}</span>`;
      row.querySelector("input").addEventListener("change", () => {
        state.selectedSeason = s.id;
        renderSeasons();
      });
      frag.appendChild(row);
    }
    el.seasonsList.innerHTML = "";
    el.seasonsList.appendChild(frag);
  }

  // ── Select-all ──────────────────────────────────────────
  el.selectAll.addEventListener("change", () => {
    state.allSelected = el.selectAll.checked;
    if (state.allSelected) {
      state.selected.clear();
      // visually clear individual checks
      el.mediaList.querySelectorAll(".media-row").forEach((r) => {
        r.classList.remove("is-selected");
        const cb = r.querySelector("input"); if (cb) cb.checked = false;
      });
      state.seasons = [];
      el.seasonsList.innerHTML = `<div class="muted small">Scanning all — seasons not applicable.</div>`;
    }
    updateSelectionCount();
  });

  // ── Search ──────────────────────────────────────────────
  let searchTimer = null;
  el.search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(renderMediaList, 200);
  });
  el.clearSearch.addEventListener("click", () => { el.search.value = ""; renderMediaList(); el.search.focus(); });

  // ── Build scan selection payload ────────────────────────
  function buildScanPayload() {
    if (state.allSelected) {
      return { media_type: state.mediaType, mode: "all", item_ids: [], season_id: "all" };
    }
    const ids = [...state.selected];
    return {
      media_type: state.mediaType,
      mode: "items",
      item_ids: ids,
      season_id: (!isMovies() && ids.length === 1) ? state.selectedSeason : "all",
    };
  }

  // ── SSE plumbing ────────────────────────────────────────
  function streamJob(jobId, onResult) {
    if (state.currentEventSource) { state.currentEventSource.close(); }
    const es = new EventSource(`/api/events/${jobId}`);
    state.currentEventSource = es;

    es.addEventListener("log", (e) => logLine(e.data));
    es.addEventListener("scan_result", (e) => onResult && onResult("scan", JSON.parse(e.data)));
    es.addEventListener("purge_result", (e) => onResult && onResult("purge", JSON.parse(e.data)));
    es.addEventListener("arr_search_result", (e) => onResult && onResult("arr", JSON.parse(e.data)));
    es.addEventListener("done", () => {
      es.close();
      state.currentEventSource = null;
      setBusy(false);
      setJobState("done");
    });
    es.onerror = () => {
      // Stream closed (often right after 'done'); only treat as error if still busy.
      if (state.busy) { logLine("[WARN] Event stream interrupted."); }
      es.close();
      state.currentEventSource = null;
      setBusy(false);
    };
  }

  // ── Scan ────────────────────────────────────────────────
  async function doScan() {
    const hasSelection = state.allSelected || state.selected.size > 0;
    if (!hasSelection) {
      logLine(`[ERROR] Select at least one ${isMovies() ? "movie" : "show"} first.`);
      return;
    }
    const payload = buildScanPayload();
    const count = state.allSelected ? visibleItems().length : state.selected.size;

    const proceed = count > 1
      ? await confirmModal(
          "Scan multiple items?",
          `You're about to scan ${count} ${isMovies() ? "movies" : "shows"}. ` +
          `This refreshes Plex for each and may take a while.`,
          "Start scan")
      : true;
    if (!proceed) { logLine("[CANCELLED] Scan cancelled."); return; }

    setBusy(true); setJobState("running");
    clearResults();
    const { data } = await api("/api/scan", payload);
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return; }
    streamJob(data.job_id, (kind, result) => {
      if (kind === "scan") { state.broken = result.broken_files || []; renderBroken(); }
    });
  }

  // ── Purge ───────────────────────────────────────────────
  async function doPurge() {
    if (state.broken.length === 0) { logLine("No broken files to purge."); return; }
    const selectedIds = [...state.brokenSelected];
    const targetCount = selectedIds.length > 0 ? selectedIds.length : state.broken.length;
    const partIds = selectedIds.length > 0 ? selectedIds : null;  // null = all
    const dry = state.dryRun;

    const proceed = await confirmModal(
      dry ? "Run dry-run purge?" : "Delete files?",
      dry
        ? `Dry run: ${targetCount} part(s) will be reported but nothing will be deleted.`
        : `This permanently deletes ${targetCount} file(s) from disk and removes them from Plex. This cannot be undone.`,
      dry ? "Run dry-run" : `Delete ${targetCount}`);
    if (!proceed) { logLine("[CANCELLED] Purge cancelled."); return; }

    setBusy(true); setJobState("running");
    const { data } = await api("/api/purge", { part_ids: partIds, dry_run: dry });
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return; }
    streamJob(data.job_id, (kind, result) => {
      if (kind === "purge") {
        if (!result.dry_run) {
          const removed = new Set(result.removed || []);
          state.broken = state.broken.filter((b) => !removed.has(b.part_id));
          state.brokenSelected.clear();
          renderBroken();
          state.pendingArr = result.pending_arr_search || 0;
          updateArrBtn();
        }
      }
    });
  }

  // ── ARR search ──────────────────────────────────────────
  async function doArrSearch() {
    if (state.pendingArr === 0) { logLine("[ARR-SEARCH] Nothing to search for."); return; }
    setBusy(true); setJobState("running");
    const { data } = await api("/api/arr-search");
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return; }
    streamJob(data.job_id, (kind, result) => {
      if (kind === "arr") { state.pendingArr = result.pending_arr_search || 0; updateArrBtn(); }
    });
  }

  // ── Cancel ──────────────────────────────────────────────
  async function doCancel() {
    await api("/api/cancel");
    logLine("[INFO] Cancel requested…");
  }

  // ── Results rendering ───────────────────────────────────
  function clearResults() {
    state.broken = [];
    state.brokenSelected.clear();
    renderBroken();
  }

  function renderBroken() {
    el.brokenSelectAll.checked = false;
    if (!state.broken.length) {
      el.brokenList.innerHTML = `<div class="empty">No unavailable parts found.</div>`;
      el.brokenCount.textContent = "0 parts";
      updatePurgeBtn();
      return;
    }
    const frag = document.createDocumentFragment();
    for (const b of state.broken) {
      const row = document.createElement("label");
      row.className = "broken-row";
      row.innerHTML = `
        <input type="checkbox" data-part="${escapeHtml(b.part_id)}" ${state.brokenSelected.has(b.part_id) ? "checked" : ""} />
        <span class="broken-row__body">
          <span class="broken-row__label">${escapeHtml(b.label)}</span>
          <span class="broken-row__path">${escapeHtml(b.file_path)}</span>
        </span>`;
      const cb = row.querySelector("input");
      cb.addEventListener("change", () => {
        if (cb.checked) state.brokenSelected.add(b.part_id); else state.brokenSelected.delete(b.part_id);
        updateBrokenCount();
      });
      frag.appendChild(row);
    }
    el.brokenList.innerHTML = "";
    el.brokenList.appendChild(frag);
    updateBrokenCount();
    updatePurgeBtn();
  }

  function updateBrokenCount() {
    const sel = state.brokenSelected.size;
    el.brokenCount.textContent = sel > 0
      ? `${sel} of ${state.broken.length} selected`
      : `${state.broken.length} part(s)`;
  }

  el.brokenSelectAll.addEventListener("change", () => {
    state.brokenSelected.clear();
    if (el.brokenSelectAll.checked) state.broken.forEach((b) => state.brokenSelected.add(b.part_id));
    renderBroken();
    el.brokenSelectAll.checked = state.brokenSelected.size > 0;
  });

  // ── Dry-run toggle ──────────────────────────────────────
  function applyDryRun() {
    el.dryToggle.checked = state.dryRun;
    el.dryLabel.textContent = state.dryRun ? "Dry run ON" : "Dry run";
    el.btnPurge.textContent = state.dryRun ? "Purge (dry run)" : "Purge broken files";
  }
  el.dryToggle.addEventListener("change", () => { state.dryRun = el.dryToggle.checked; applyDryRun(); });

  // ── Confirm modal ───────────────────────────────────────
  function confirmModal(title, body, confirmLabel) {
    return new Promise((resolve) => {
      el.modalTitle.textContent = title;
      el.modalBody.textContent = body;
      el.modalConfirm.textContent = confirmLabel || "Confirm";
      el.modalBackdrop.hidden = false;
      const onConfirm = () => { cleanup(); resolve(true); };
      const onCancel = () => { cleanup(); resolve(false); };
      const onKey = (e) => { if (e.key === "Escape") onCancel(); if (e.key === "Enter") onConfirm(); };
      function cleanup() {
        el.modalBackdrop.hidden = true;
        el.modalConfirm.removeEventListener("click", onConfirm);
        el.modalCancel.removeEventListener("click", onCancel);
        document.removeEventListener("keydown", onKey);
      }
      el.modalConfirm.addEventListener("click", onConfirm);
      el.modalCancel.addEventListener("click", onCancel);
      document.addEventListener("keydown", onKey);
      el.modalConfirm.focus();
    });
  }

  // ── Status polling (connection pill) ────────────────────
  async function refreshStatus() {
    try {
      const r = await fetch("/api/status");
      if (!r.ok) return;
      const d = await r.json();
      el.connPill.className = "pill " + (d.connected ? "pill--ok" : "pill--bad");
      el.connText.textContent = d.connected ? "Connected" : "Disconnected";
      if (typeof d.pending_arr_search === "number" && !state.busy) {
        state.pendingArr = d.pending_arr_search; updateArrBtn();
      }
    } catch (_) {}
  }

  // ── Utils ───────────────────────────────────────────────
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // ── Wire up & init ──────────────────────────────────────
  el.segTv.addEventListener("click", () => setMediaType("show"));
  el.segMovies.addEventListener("click", () => setMediaType("movie"));
  el.btnScan.addEventListener("click", doScan);
  el.btnPurge.addEventListener("click", doPurge);
  if (el.btnArr) el.btnArr.addEventListener("click", doArrSearch);
  el.btnCancel.addEventListener("click", doCancel);
  el.btnClearLog.addEventListener("click", () => { el.log.innerHTML = ""; });

  state.dryRun = DEFAULT_DRY;
  applyDryRun();
  setMediaType(DEFAULT_TYPE);
  setJobState("idle");
  refreshStatus();
  setInterval(refreshStatus, 20000);
})();
