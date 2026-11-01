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
    auto: false,
    pendingArr: 0,
    stream: null,                 // live EventSource, if any
    streamJobId: null,            // job the page is following (stays set across reconnects)
    resumeStream: null,           // function to resume a dropped stream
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
    clearSelection: document.getElementById("clear-selection"),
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
    autoToggle: document.getElementById("auto-toggle"),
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
    el.selectionCount.classList.toggle("has-selection", n > 0);
    // Clear button is enabled whenever there is anything to clear.
    const hasAny = state.allSelected || state.selected.size > 0;
    if (el.clearSelection) el.clearSelection.disabled = !hasAny;
  }

  // Clears all current selections (individual + the "All" pseudo-selection)
  // and resets the season picker. Used by the Clear-selection button and
  // automatically whenever the search filter changes.
  function clearSelection() {
    state.selected.clear();
    state.allSelected = false;
    state.seasons = [];
    state.selectedSeason = "all";
    if (el.selectAll) el.selectAll.checked = false;
    if (!isMovies()) {
      el.seasonsList.innerHTML = `<div class="muted small">Select a single show to choose a season.</div>`;
    }
    // Re-render so row highlights/checkboxes reset.
    renderMediaList();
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
    lastSearchValue = "";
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

  // Cap how many rows we build at once. Large libraries (movies OR TV shows) can
  // hold several thousand items; rendering them all as DOM nodes on every filter
  // keystroke blocks the main thread and makes typing feel laggy. This path is
  // shared by both media types, so the cap applies equally to movies and shows.
  // The user filters to narrow down anyway, so we render the first slice and
  // show a hint.
  const MAX_RENDERED_ROWS = 300;

  function renderMediaList() {
    const items = visibleItems();
    if (!items.length) {
      el.mediaList.innerHTML = `<div class="empty">No items match.</div>`;
      updateSelectionCount();
      return;
    }
    const shown = items.length > MAX_RENDERED_ROWS ? items.slice(0, MAX_RENDERED_ROWS) : items;
    // Build the list as a single HTML string (much faster than creating and
    // appending thousands of nodes individually), then parse once.
    let html = "";
    for (const it of shown) {
      const sel = state.selected.has(it.id);
      html +=
        `<div class="media-row${sel ? " is-selected" : ""}" data-id="${escapeHtml(it.id)}" role="checkbox" aria-checked="${sel ? "true" : "false"}" tabindex="0">` +
        `<input type="checkbox" tabindex="-1"${sel ? " checked" : ""} />` +
        `<span class="media-row__text">${escapeHtml(it.title)}` +
        (it.year ? ` <span class="media-row__lib">(${escapeHtml(String(it.year))})</span>` : "") +
        ` <span class="media-row__lib">· ${escapeHtml(it.library_name)}</span></span></div>`;
    }
    if (items.length > MAX_RENDERED_ROWS) {
      html +=
        `<div class="media-more">Showing ${MAX_RENDERED_ROWS} of ${items.length}. ` +
        `Type to narrow the results.</div>`;
    }
    el.mediaList.innerHTML = html;
    updateSelectionCount();
  }

  // Single delegated handler for the whole media list (one listener regardless
  // of item count, which keeps large libraries — movies and shows alike — fast).
  // Toggles selection for the clicked row exactly once.
  function onMediaListActivate(id) {
    const willSelect = !state.selected.has(id);
    toggleItem(id, willSelect);
  }
  el.mediaList.addEventListener("click", (e) => {
    const row = e.target.closest(".media-row");
    if (!row || !row.dataset.id) return;
    onMediaListActivate(row.dataset.id);
  });
  el.mediaList.addEventListener("keydown", (e) => {
    if (e.key !== " " && e.key !== "Enter") return;
    const row = e.target.closest(".media-row");
    if (!row || !row.dataset.id) return;
    e.preventDefault();
    onMediaListActivate(row.dataset.id);
  });

  function toggleItem(id, checked) {
    // Selecting an individual item clears the "All" pseudo-selection.
    if (state.allSelected) { state.allSelected = false; el.selectAll.checked = false; }
    if (checked) state.selected.add(id); else state.selected.delete(id);

    // Update just this row's visual state (no full re-render).
    const row = el.mediaList.querySelector(`.media-row[data-id="${CSS.escape(id)}"]`);
    if (row) {
      row.classList.toggle("is-selected", checked);
      row.setAttribute("aria-checked", checked ? "true" : "false");
      const cb = row.querySelector("input");
      if (cb) cb.checked = checked;
    }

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
  // Changing the filter clears the current selection, so shows that scroll out
  // of view can't remain silently selected and get scanned unexpectedly.
  let searchTimer = null;
  let lastSearchValue = "";
  function onSearchChanged() {
    const v = el.search.value.trim();
    if (v !== lastSearchValue) {
      lastSearchValue = v;
      clearSelection();   // also re-renders the list
    } else {
      renderMediaList();
    }
  }
  el.search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(onSearchChanged, 250);
  });
  // Cmd/Ctrl+Backspace clears the whole filter (not just cursor-to-start).
  el.search.addEventListener("keydown", (e) => {
    if (e.key === "Backspace" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      if (el.search.value !== "") {
        el.search.value = "";
        clearTimeout(searchTimer);
        if (lastSearchValue !== "") { lastSearchValue = ""; clearSelection(); }
        else { renderMediaList(); }
      }
    }
  });
  el.clearSearch.addEventListener("click", () => {
    el.search.value = "";
    clearTimeout(searchTimer);
    if (lastSearchValue !== "") { lastSearchValue = ""; clearSelection(); }
    else { renderMediaList(); }
    el.search.focus();
  });

  // Clear-selection button
  if (el.clearSelection) {
    el.clearSelection.addEventListener("click", () => {
      clearSelection();
      updateSelectionCount();
    });
  }

  // ── Build scan selection payload ────────────────────────
  function buildScanPayload() {
    if (state.allSelected) {
      // "All" means all items CURRENTLY VISIBLE under the active filter, not the
      // entire library. Send them as explicit ids so a filtered "All" only scans
      // the filtered results.
      const ids = visibleItems().map((it) => it.id);
      return {
        media_type: state.mediaType,
        mode: "items",
        item_ids: ids,
        season_id: (!isMovies() && ids.length === 1) ? state.selectedSeason : "all",
      };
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
  // Jobs run server-side regardless of whether this page is connected. The
  // stream is just a view onto them: if it drops (iOS Safari kills it when the
  // page is backgrounded), we resume from the last event id we saw once the
  // page is visible again, so nothing is missed or duplicated.
  //
  // Returns a Promise that resolves with a map of the result events seen
  // (e.g. {scan: {...}} or {purge: {...}}) once the job emits `done`.
  const LAST_SEEN_KEY = "pum.lastSeenJob";
  function getLastSeenJob() { try { return localStorage.getItem(LAST_SEEN_KEY); } catch (_) { return null; } }
  function setLastSeenJob(id) { try { localStorage.setItem(LAST_SEEN_KEY, id); } catch (_) {} }

  function streamJob(jobId, onResult, after = 0) {
    return new Promise((resolve) => {
      if (state.stream) { state.stream.close(); state.stream = null; }
      state.streamJobId = jobId;
      const results = {};
      let lastSeq = after;
      let settled = false;
      let resuming = false;
      let es = null;

      const finish = () => {
        if (settled) return;
        settled = true;
        if (es) es.close();
        state.stream = null;
        state.streamJobId = null;
        state.resumeStream = null;
        setLastSeenJob(jobId);
        resolve(results);
      };

      const track = (e) => {
        const n = parseInt(e.lastEventId, 10);
        if (!Number.isNaN(n)) lastSeq = n;
      };
      const handle = (kind) => (e) => {
        track(e);
        const data = JSON.parse(e.data);
        results[kind] = data;
        if (onResult) onResult(kind, data);
      };

      const open = () => {
        es = new EventSource(`/api/events/${encodeURIComponent(jobId)}?after=${lastSeq}`);
        state.stream = es;
        es.addEventListener("log", (e) => { track(e); logLine(e.data); });
        es.addEventListener("scan_result", handle("scan"));
        es.addEventListener("purge_result", handle("purge"));
        es.addEventListener("arr_search_result", handle("arr"));
        es.addEventListener("done", (e) => { track(e); finish(); });
        es.onerror = () => {
          if (settled) return;
          // Take over reconnection ourselves so the resume point is explicit.
          es.close();
          state.stream = null;
          state.resumeStream = resume;
          if (document.visibilityState === "visible") setTimeout(resume, 2000);
          // Otherwise the visibilitychange handler calls resume() on return.
        };
      };

      const resume = async () => {
        if (settled || resuming || state.stream) return;
        resuming = true;
        try {
          const r = await fetch("/api/status");
          if (r.status === 401) {
            logLine("[WARN] Session expired. Log in again to see the job's progress; it is still running.");
            finish();
            return;
          }
          if (!r.ok) throw new Error(`status ${r.status}`);
          const d = await r.json();
          if (!d.job || d.job.id !== jobId) {
            logLine("[WARN] Lost track of the job (server restarted?).");
            finish();
            return;
          }
          state.resumeStream = null;
          open();   // replays everything after lastSeq, including `done` if it finished
        } catch (_) {
          // Network not back yet; retry while visible.
          if (document.visibilityState === "visible") setTimeout(resume, 3000);
        } finally {
          resuming = false;
        }
      };

      open();
    });
  }

  // Single place that applies result events to the UI, used by every flow
  // (including reattaching to a job started before this page loaded).
  function handleResult(kind, result) {
    if (kind === "scan") {
      state.broken = result.broken_files || [];
      state.brokenSelected.clear();
      renderBroken();
    } else if (kind === "purge" && !result.dry_run) {
      const removed = new Set(result.removed || []);
      state.broken = state.broken.filter((b) => !removed.has(b.part_id));
      state.brokenSelected.clear();
      renderBroken();
      state.pendingArr = result.pending_arr_search || 0;
      updateArrBtn();
    } else if (kind === "arr") {
      state.pendingArr = result.pending_arr_search || 0;
      updateArrBtn();
    }
  }

  // Follow a job this page didn't start (page reloaded, or iOS discarded the
  // tab while it was in the background).
  const REPLAY_FINISHED_WITHIN_S = 3600;
  async function maybeAttach(job) {
    if (!job || state.streamJobId || state.busy) return;
    if (!job.done) {
      setBusy(true); setJobState("running");
      clearResults();
      logLine(`>> Reattached to running ${job.kind === "auto" ? "automatic" : job.kind} job.`);
      await streamJob(job.id, handleResult, 0);
      setBusy(false); setJobState("done");
      return;
    }
    // Finished while we were away: replay it once so the outcome is visible.
    if (job.id === getLastSeenJob()) return;
    if (typeof job.age_s === "number" && job.age_s > REPLAY_FINISHED_WITHIN_S) {
      setLastSeenJob(job.id);
      return;
    }
    clearResults();
    logLine(`>> Replaying ${job.kind === "auto" ? "automatic" : job.kind} job that finished while you were away.`);
    await streamJob(job.id, handleResult, 0);
    setJobState("done");
  }

  // ── Scan ────────────────────────────────────────────────
  // Core scan runner (no confirmation). Returns the scan result or null on error.
  async function runScan() {
    const payload = buildScanPayload();
    setBusy(true); setJobState("running");
    clearResults();
    const { data } = await api("/api/scan", payload);
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return null; }
    const results = await streamJob(data.job_id, handleResult);
    setBusy(false); setJobState("done");
    return results.scan || { broken_files: state.broken };
  }

  async function doScan() {
    // When Automatic is on, the scan button runs the full chain instead.
    if (state.auto) return doAutomatic();

    const hasSelection = state.allSelected || state.selected.size > 0;
    if (!hasSelection) {
      logLine(`[ERROR] Select at least one ${isMovies() ? "movie" : "show"} first.`);
      return;
    }
    const count = state.allSelected ? visibleItems().length : state.selected.size;
    const proceed = count > 1
      ? await confirmModal(
          "Scan multiple items?",
          `You're about to scan ${count} ${isMovies() ? "movies" : "shows"}. ` +
          `This refreshes Plex for each and may take a while.`,
          "Start scan")
      : true;
    if (!proceed) { logLine("[CANCELLED] Scan cancelled."); return; }
    await runScan();
  }

  // ── Purge ───────────────────────────────────────────────
  // Core purge runner (no confirmation). Returns the purge result or null.
  async function runPurge(partIds, dry) {
    setBusy(true); setJobState("running");
    const { data } = await api("/api/purge", { part_ids: partIds, dry_run: dry });
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return null; }
    const results = await streamJob(data.job_id, handleResult);
    setBusy(false); setJobState("done");
    return results.purge || null;
  }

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
    await runPurge(partIds, dry);
  }

  // ── ARR search ──────────────────────────────────────────
  async function runArrSearch() {
    setBusy(true); setJobState("running");
    const { data } = await api("/api/arr-search");
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return null; }
    const results = await streamJob(data.job_id, handleResult);
    setBusy(false); setJobState("done");
    return results.arr || null;
  }

  async function doArrSearch() {
    if (state.pendingArr === 0) { logLine("[ARR-SEARCH] Nothing to search for."); return; }
    await runArrSearch();
  }

  // ── Automatic chain: Scan -> Purge -> Search ARR ────────
  async function doAutomatic() {
    const hasSelection = state.allSelected || state.selected.size > 0;
    if (!hasSelection) {
      logLine(`[ERROR] Select at least one ${isMovies() ? "movie" : "show"} first.`);
      return;
    }
    const count = state.allSelected ? visibleItems().length : state.selected.size;
    const dry = state.dryRun;

    // One upfront confirmation, then run all steps unattended.
    const body = dry
      ? `Automatic (dry run): scan ${count} ${isMovies() ? "movie(s)" : "show(s)"}, then report what would be purged. ` +
        `Nothing is deleted and no ARR search runs in dry-run mode.`
      : `Automatic: scan ${count} ${isMovies() ? "movie(s)" : "show(s)"}, then DELETE every broken file found and ` +
        `remove it from Plex, then trigger Radarr/Sonarr monitoring + search. This runs with no further prompts ` +
        `and cannot be undone.`;
    const proceed = await confirmModal(
      dry ? "Run automatic (dry run)?" : "Run automatic sequence?",
      body,
      dry ? "Run dry-run" : "Run all 3 steps");
    if (!proceed) { logLine("[CANCELLED] Automatic run cancelled."); return; }

    // The whole chain runs server-side as one job, so it completes even if
    // this page is backgrounded, reloaded or closed. We just watch it.
    setBusy(true); setJobState("running");
    clearResults();
    const { data } = await api("/api/auto", { ...buildScanPayload(), dry_run: dry });
    if (!data.ok) { setBusy(false); setJobState("idle"); logLine(`[ERROR] ${data.error}`); return; }
    await streamJob(data.job_id, handleResult);
    setBusy(false); setJobState("done");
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
    updateScanBtnLabel();
    el.btnPurge.textContent = state.dryRun ? "Purge (dry run)" : "Purge broken files";
  }
  el.dryToggle.addEventListener("change", () => { state.dryRun = el.dryToggle.checked; applyDryRun(); });

  // ── Automatic toggle ────────────────────────────────────
  function updateScanBtnLabel() {
    if (state.auto) {
      el.btnScan.textContent = state.dryRun ? "Run automatic (dry run)" : "Run automatic";
    } else {
      el.btnScan.textContent = "Scan for broken files";
    }
  }
  function applyAuto() {
    el.autoToggle.checked = state.auto;
    updateScanBtnLabel();
  }
  el.autoToggle.addEventListener("change", () => { state.auto = el.autoToggle.checked; applyAuto(); });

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

  // ── Status polling + reconnect (connection pill) ────────
  function applyConnState(connected) {
    el.connPill.className = "pill " + (connected ? "pill--ok" : "pill--bad pill--action");
    el.connText.textContent = connected ? "Connected" : "Disconnected";
    el.connPill.title = connected ? "Connected to Plex" : "Disconnected — tap to reconnect";
  }

  async function refreshStatus() {
    try {
      const r = await fetch("/api/status");
      if (!r.ok) return;
      const d = await r.json();
      // Don't stomp on the pill while a manual reconnect is in flight.
      if (!el.connPill.disabled) applyConnState(!!d.connected);
      if (typeof d.pending_arr_search === "number" && !state.busy) {
        state.pendingArr = d.pending_arr_search; updateArrBtn();
      }
      maybeAttach(d.job);
    } catch (_) {}
  }

  // Returning to the page (app switch on iOS, tab switch, bfcache restore):
  // resume a dropped stream, or pick up a job started/finished while away.
  function onPageReturn() {
    if (document.visibilityState !== "visible") return;
    if (state.resumeStream) state.resumeStream();
    refreshStatus();
  }
  document.addEventListener("visibilitychange", onPageReturn);
  window.addEventListener("pageshow", onPageReturn);

  // Tapping the pill while disconnected forces a fresh Plex connection attempt.
  async function doReconnect() {
    if (el.connPill.disabled) return;
    el.connPill.disabled = true;
    el.connText.textContent = "Reconnecting…";
    logLine("[INFO] Attempting to reconnect to Plex…");
    try {
      const { data } = await api("/api/reconnect");
      const connected = !!(data && data.connected);
      applyConnState(connected);
      if (connected) {
        logLine("[OK] Reconnected to Plex.");
        // Reload the current library now that we're back.
        loadLibrary();
      } else {
        logLine(`[ERROR] Reconnect failed: ${(data && data.connection_error) || "Plex still unreachable."}`);
      }
    } catch (e) {
      applyConnState(false);
      logLine("[ERROR] Reconnect request failed.");
    } finally {
      el.connPill.disabled = false;
    }
  }
  el.connPill.addEventListener("click", () => {
    // Only meaningful when disconnected; a connected pill click re-verifies too.
    doReconnect();
  });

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
  applyAuto();
  setMediaType(DEFAULT_TYPE);
  setJobState("idle");
  refreshStatus();
  setInterval(refreshStatus, 20000);
})();
