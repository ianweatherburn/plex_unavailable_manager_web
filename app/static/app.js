/* Plex Unavailable Manager v3 front end. No build step, no framework.
 *
 * Views (hash routed): #library, #item/<ratingKey>, #progress, #activity, #settings.
 * Flow: open a show or movie -> its files are checked on request -> tick missing files (or
 * "Fix automatically" ticks them all) -> review sheet -> remove job streamed over SSE.
 */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const appEl = $("#app");
  const searchMode = appEl.dataset.searchMode || "manual";

  const DRY_RUN_KEY = "pum.dryRun";
  const LAST_SEEN_KEY = "pum.lastSeenJob";
  const LABELS_KEY = "pum.jobLabels";
  const SORT_KEY = "pum.sort";
  const SORTS = {
    "title-asc": "Title A–Z", "title-desc": "Title Z–A",
    "released-desc": "Newest released", "released-asc": "Oldest released",
    "added-desc": "Newest added", "added-asc": "Oldest added",
    // Shows only: Plex's "Last Episode Date Added" (a show moves up when a new episode arrives).
    "episode-desc": "Newest episode added", "episode-asc": "Oldest episode added",
  };
  const PAGE = 90;

  const state = {
    type: (appEl.dataset.defaultType || "").toLowerCase().startsWith("movie") ? "movie" : "show",
    lib: { show: null, movie: null },     // loaded library payloads
    section: "all",
    query: "",
    libUpdating: null,                     // "show"/"movie" while that list is being re-read
    sort: "title-asc",                     // Search grid order (remembered on this device)
    rendered: 0,
    filtered: [],
    item: null,                            // last check result
    itemKey: null,
    season: null,
    showFine: false,
    collapsed: new Set(),                 // season sections folded in "All seasons" ("att:1", "fine:2")
    open: new Set(),                       // expanded episode cards (rating keys)
    selected: new Set(),                   // "rk:mid"
    dryRun: true,
    busy: false,
    stream: null,
    streamJobId: null,
    autoMode: false,
    settings: { redownload_default: true, refresh_after_removal: true, background_arr: true, search_history_size: 20, library_cache_hours: 24 },
    history: [],                          // recent searches, newest first (server-side)  // app-wide, from /api/settings
    progress: null,                        // {jobId, title, itemKey, cards: Map}
  };

  // ── Utilities ──────────────────────────────────────────────────────
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const imgUrl = (src, w, h) => src ? `/api/image?src=${encodeURIComponent(src)}&w=${w}&h=${h}` : "";
  const plural = (n, one, many) => `${n} ${n === 1 ? one : (many || one + "s")}`;
  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} },
  };

  async function api(path, body) {
    const opts = body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json", "X-PUM-Request": "1" }, body: JSON.stringify(body) };
    const r = await fetch(path, opts);
    if (r.status === 401) { location.href = "/login"; throw new Error("Signed out"); }
    let data = {};
    try { data = await r.json(); } catch (_) {}
    if (!r.ok || data.ok === false) throw new Error(data.error || `Request failed (${r.status})`);
    return data;
  }

  let toastTimer = null;
  function toast(msg, isError = false) {
    const t = $("#toast");
    t.textContent = msg;
    t.className = "toast" + (isError ? " toast--error" : "");
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, isError ? 6000 : 3500);
  }

  function posterHtml(thumb, title, w = 240, h = 360) {
    const img = thumb ? `<img src="${imgUrl(thumb, w, h)}" alt="" loading="lazy" onerror="this.remove()">` : "";
    return `<span class="poster__fallback">${esc(title)}</span>${img}`;
  }
  function stillHtml(thumb, cls = "still") {
    const img = thumb ? `<img src="${imgUrl(thumb, 320, 180)}" alt="" loading="lazy" onerror="this.remove()">` : "";
    return `<div class="${cls}">${img}</div>`;
  }

  // Taps that count on the first try. iOS Safari skips the click (treats the tap as a "hover") when
  // anything visible changes while the finger is down, which happens right after a search: the
  // keyboard closes, the page grows, more posters load and images arrive. So on touch screens the
  // action runs when the finger lifts, if it was a tap (not a scroll, not a tap that just stops a
  // moving scroll); the click that may follow is ignored. Mouse and keyboard keep using click.
  let lastScroll = 0;
  window.addEventListener("scroll", () => { lastScroll = Date.now(); }, { passive: true });
  function onTap(root, selector, fn) {
    let start = null, handledAt = 0;
    root.addEventListener("pointerdown", (e) => {
      const el = e.pointerType !== "mouse" && e.isPrimary ? e.target.closest(selector) : null;
      start = el && root.contains(el)
        ? { el, x: e.clientX, y: e.clientY, t: Date.now(), y0: window.scrollY, scrolling: Date.now() - lastScroll < 120 }
        : null;
    });
    root.addEventListener("pointercancel", () => { start = null; });   // the browser took it as a scroll
    root.addEventListener("pointerup", (e) => {
      const s = start; start = null;
      if (!s || e.pointerType === "mouse" || s.scrolling) return;
      const moved = Math.hypot(e.clientX - s.x, e.clientY - s.y) > 10 || Math.abs(window.scrollY - s.y0) > 10;
      if (moved || Date.now() - s.t > 800 || !s.el.isConnected) return;
      handledAt = Date.now();
      fn(s.el, e);
    });
    root.addEventListener("click", (e) => {
      const el = e.target.closest(selector);
      if (!el || !root.contains(el)) return;
      if (Date.now() - handledAt < 800) { e.preventDefault(); return; }   // already done on finger-lift
      fn(el, e);
    });
  }

  // ── Navigation ─────────────────────────────────────────────────────
  const VIEWS = ["library", "item", "progress", "health", "activity", "settings"];
  function show(view) {
    VIEWS.forEach((v) => { $(`#view-${v}`).hidden = v !== view; });
    const tab = view === "item" || view === "progress" ? "library" : view;
    $$(".tabbar__link, .topnav__link").forEach((a) => a.classList.toggle("is-on", a.dataset.nav === tab));
    $("#select-bar").hidden = view !== "item" || state.selected.size === 0;
    window.scrollTo(0, 0);
  }

  let leaving = 0;                     // one back per gesture/tap, even if two fire close together
  function route() {
    const h = location.hash.replace(/^#/, "") || "library";
    const [view, arg] = h.split("/");
    if (view !== "item") leaving = 0;     // left the title: the next "<"/Esc/swipe counts again
    if (view === "item" && arg) {
      // The hero "<", the desktop "Return to …" button and Esc all go to the same place:
      // Search, or Health when the title was opened from the Health list.
      const dest = state.origin === "health" ? "health" : "library";
      const name = dest === "health" ? "Health" : "Search";
      const back = $(".hero__back"), ret = $("#btn-return");
      back.dataset.nav = ret.dataset.nav = dest;
      back.setAttribute("aria-label", `Back to ${name}`);
      $("#btn-return-text").textContent = `Return to ${name}`;
      ret.title = `Return to ${name} (Esc)`;
      show("item");
      if (state.itemKey !== arg || !state.item) openItem(arg);
    } else if (view === "progress") {
      // A reload on the progress screen (iOS reloads home-screen apps it has suspended) used to bounce
      // to Search and then back here when the running job was re-attached. Stay here and reattach.
      show("progress");
      if (!state.progress) reattachProgress();
    } else if (view === "health") {
      show("health"); loadHealth();
    } else if (view === "activity") {
      show("activity"); loadActivity(); loadQueue();
    } else if (view === "settings") {
      show("settings"); renderSettings();
    } else {
      state.origin = null;            // titles opened from here on came from Search
      show("library");
      if (!state.lib[state.type]) loadLibrary(); else checkLibrary();
    }
  }
  // ── History ──
  // Every in-app move goes through navTo(): pushState (never a page load) + route(). Each entry records
  // the screen it was opened from, so leaving a title can step back over its own entry instead of
  // stacking a new "#library" on top. That keeps the history a clean Search -> title -> Search, so
  // the iPhone's own back swipe from a title always lands on Search (it used to walk back through
  // older copies of the same title, sometimes via a white, reloading page).
  const hereHash = () => location.hash || "#library";
  function navTo(hash, replace = false) {
    if (!replace && hash === hereHash()) { route(); return; }
    const entry = { pum: hash, from: replace ? history.state?.from ?? null : hereHash() };
    history[replace ? "replaceState" : "pushState"](entry, "", hash);
    route();
  }
  // Leave a title for where it was opened from (Search or Health): `<`, Return, Esc, swipe.
  function leaveItem() {
    if ($("#view-item").hidden || document.querySelector("dialog[open]") || !location.hash.startsWith("#item/")) return;
    if (Date.now() - leaving < 600) return;
    leaving = Date.now();
    const dest = "#" + ($("#btn-return").dataset.nav || "library");
    if (history.state?.pum === location.hash && history.state.from === dest) history.back();
    else navTo(dest, true);
  }
  // Back/forward (buttons, swipes) fire popstate, and hashchange too when the hash differs: route once.
  let popped = false;
  window.addEventListener("popstate", () => { popped = true; setTimeout(() => { popped = false; }, 0); route(); });
  window.addEventListener("hashchange", () => { if (!popped) route(); });
  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button > 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const nav = e.target.closest("[data-nav], a[href^='#']");
    if (!nav) return;
    if (nav.tagName === "A") e.preventDefault();      // no fragment navigation: navTo() owns history
    if (nav.matches(".hero__back, #btn-return")) { leaveItem(); return; }
    navTo(nav.getAttribute("href") || "#" + nav.dataset.nav);
  });
  // Esc on a title's screen goes back (same target as the "<" button). Ignored while a sheet is open
  // (Esc closes the sheet instead), while typing in a field, or with a modifier key held.
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.defaultPrevented || e.isComposing) return;
    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    if ($("#view-item").hidden || document.querySelector("dialog[open]")) return;
    if (e.target.closest && e.target.closest("input, textarea, select, [contenteditable]")) return;
    e.preventDefault();
    leaveItem();
  });

  // Swipe back on a title's screen (same target as "<"). The app runs as a home-screen / standalone
  // web app, where neither iOS nor a desktop web-app window offers the browser's own back swipe, so
  // the app recognises it itself: a finger swipe to the right on touch screens, or a two-finger swipe
  // to the right on a trackpad. Swipes that start in a sideways-scrolling row (season chips) are left
  // to that row. In a normal browser tab, if the browser's own back swipe already left the title's
  // screen, nothing more happens.
  const goBackFromItem = leaveItem;
  function inSideScroller(el) {
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      if (n.scrollWidth > n.clientWidth + 2 && /(auto|scroll)/.test(getComputedStyle(n).overflowX)) return true;
    }
    return false;
  }
  (function swipeBack() {
    const view = $("#view-item");
    let t = null;
    view.addEventListener("touchstart", (e) => {
      t = e.touches.length === 1 && !inSideScroller(e.target)
        ? { x: e.touches[0].clientX, y: e.touches[0].clientY, at: Date.now(), hash: location.hash } : null;
    }, { passive: true });
    view.addEventListener("touchmove", (e) => {
      if (!t) return;
      const dx = e.touches[0].clientX - t.x, dy = e.touches[0].clientY - t.y;
      if (Math.abs(dy) > 30 && Math.abs(dy) > Math.abs(dx)) t = null;      // it's a vertical scroll
    }, { passive: true });
    view.addEventListener("touchend", (e) => {
      const s = t; t = null;
      if (!s || !e.changedTouches.length) return;
      const dx = e.changedTouches[0].clientX - s.x, dy = e.changedTouches[0].clientY - s.y;
      if (!(dx >= 80 && Math.abs(dx) >= 2 * Math.abs(dy) && Date.now() - s.at < 1000)) return;
      // The browser may do its own back for the same swipe (iOS edge swipe, Chrome on Android): give it
      // a moment and only step back if it didn't, or the swipe would go back twice and leave the app.
      setTimeout(() => { if (location.hash === s.hash) goBackFromItem(); }, 350);
    });
    view.addEventListener("touchcancel", () => { t = null; });

    // Trackpad: horizontal wheel events from one gesture (momentum included) arrive in a burst;
    // fire once per burst, after enough sideways travel to the right.
    let sum = 0, fired = false, idle = null;
    window.addEventListener("wheel", (e) => {
      if (view.hidden || e.ctrlKey || Math.abs(e.deltaX) <= Math.abs(e.deltaY) || inSideScroller(e.target)) return;
      e.preventDefault();                      // stop the browser's own back swipe doing it twice
      clearTimeout(idle);
      idle = setTimeout(() => { sum = 0; fired = false; }, 300);
      sum += e.deltaX;
      if (!fired && sum <= -120) { fired = true; goBackFromItem(); }
    }, { passive: false });
  })();

  // ── Dry Run ────────────────────────────────────────────────────────
  function applyDryRun() {
    $("#mode-banner").hidden = !state.dryRun;
    $("#dry-run-toggle").checked = state.dryRun;
  }
  $("#dry-run-toggle").addEventListener("change", (e) => {
    state.dryRun = e.target.checked;
    store.set(DRY_RUN_KEY, state.dryRun);
    applyDryRun();
    toast(state.dryRun ? "Dry Run on. Nothing will be removed." : "Dry Run off. Removals are real.");
  });

  // ── Library ────────────────────────────────────────────────────────
  $$("[data-type]").forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.type === state.type) return;
    state.type = b.dataset.type;
    state.section = "all";
    renderTypeChips();
    window.scrollTo(0, 0);
    if (state.lib[state.type]) { renderGrid(); checkLibrary(); } else loadLibrary();
  }));
  function renderTypeChips() {
    $$("[data-type]").forEach((b) => b.classList.toggle("is-on", b.dataset.type === state.type));
    $("#search").placeholder = state.type === "show" ? "Search shows" : "Search movies";
    syncSort();
  }

  // The library list comes from the server's cache (read from Plex at most once a day by default, or
  // when you tap refresh). Opening Search again only asks the server whether that cache changed.
  async function loadLibrary(force = false, quiet = false) {
    const type = state.type;
    if (state.lib[type] && !force && !quiet) return renderGrid();
    const btn = $("#btn-reload");
    if (quiet && state.lib[type]) {
      // Keep the posters on screen while the list is re-read; just show that it's updating.
      btn.classList.add("is-busy"); btn.disabled = true;
      state.libUpdating = type; renderCount();
      try {
        const lib = await api("/api/libraries", { media_type: type, force });
        const old = state.lib[type];
        state.lib[type] = lib;
        if (type === state.type) {
          const changed = !old || old.items.length !== lib.items.length || old.items.some((it, i) => it.id !== lib.items[i]?.id);
          changed ? renderGrid() : renderCount();
        }
        if (force) toast(`${state.type === "show" ? "Shows" : "Movies"} re-read from Plex.`);
      } catch (e) {
        toast(e.message, true);
      } finally {
        btn.classList.remove("is-busy"); btn.disabled = false;
        state.libUpdating = null; renderCount();
      }
      return;
    }
    // Forget the other library's list first, so the scroll-to-load-more trigger can't put its posters back.
    state.filtered = [];
    state.rendered = 0;
    $("#section-chips").hidden = true;
    $("#grid-count").textContent = "";
    btn.classList.add("is-busy"); btn.disabled = true;
    $("#poster-grid").innerHTML = `<div class="grid-loading" role="status">
      <svg class="ico spin" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 12a8 8 0 1 1-2.34-5.66"/></svg>
      <span>Loading ${type === "show" ? "shows" : "movies"}…</span></div>`;
    try {
      state.lib[type] = await api("/api/libraries", { media_type: type, force });
      if (type === state.type) renderGrid();
    } catch (e) {
      $("#poster-grid").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    } finally {
      btn.classList.remove("is-busy"); btn.disabled = false;
    }
  }
  $("#btn-reload").addEventListener("click", () => loadLibrary(true, !!state.lib[state.type]));

  // Back on Search (or the app comes back to the front): if the server's list is newer than ours
  // (another device, or a title left Plex) fetch it; if it is older than the cache setting, re-read Plex.
  let libChecking = false;
  async function checkLibrary() {
    const type = state.type, mine = state.lib[type];
    if (!mine || libChecking || state.libUpdating) return;
    libChecking = true;
    try {
      const st = (await api("/api/library-cache"))[type];
      if (!st || !st.fresh || st.cached_at !== mine.cached_at || st.count !== mine.items.length) await loadLibrary(false, true);
    } catch (_) { /* offline: keep what we have */ }
    finally { libChecking = false; }
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && !$("#view-library").hidden) checkLibrary();
  });

  function updatedAgo(ts) {
    if (!ts) return "";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return "updated just now";
    if (s < 3600) return `updated ${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `updated ${Math.floor(s / 3600)} h ago`;
    return `updated ${new Date(ts * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" })}`;
  }
  function renderCount() {
    const lib = state.lib[state.type], el = $("#grid-count");
    if (!lib) { el.textContent = ""; return; }
    const noun = state.type === "show" ? ["show", "shows"] : ["movie", "movies"];
    const n = state.query ? plural(state.filtered.length, "match", "matches") : plural(state.filtered.length, noun[0], noun[1]);
    const when = state.libUpdating === state.type ? "updating from Plex…" : updatedAgo(lib.cached_at);
    el.textContent = when ? `${n} · ${when}` : n;
    el.title = lib.cached_at ? `List read from Plex ${new Date(lib.cached_at * 1000).toLocaleString()}. Tap ↻ to read it again.` : "";
  }
  setInterval(() => { if (!$("#view-library").hidden) renderCount(); }, 60000);

  let searchTimer = null;
  const searchBox = $("#search");
  const searchClear = $("#search-clear");
  function onSearch(immediate = false) {
    searchClear.hidden = searchBox.value === "";
    syncHistoryBtn();
    clearTimeout(searchTimer);
    const apply = () => { state.query = searchBox.value.trim(); state.queryKey = searchKey(state.query); renderGrid(); };
    immediate ? apply() : (searchTimer = setTimeout(apply, 150));
  }
  searchBox.addEventListener("input", () => { closeHistory(); onSearch(); });   // typing hides Recent searches
  searchBox.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#search-history").hidden) { closeHistory(); return; }
    if (e.key === "Escape" && searchBox.value) { searchBox.value = ""; onSearch(true); }
    if (e.key === "Enter" && searchBox.value.trim()) { rememberSearch(searchBox.value); searchBox.blur(); }
  });

  // ── Search history: the history button sits before the X (or at the right edge when there's no X).
  // A search is remembered when you press Enter / Search, or open a title from its results.
  const histBtn = $("#search-history-btn"), histBox = $("#search-history");
  function syncHistoryBtn() {
    histBtn.hidden = !(state.settings.search_history_size > 0 && state.history.length);
    histBtn.style.marginRight = searchClear.hidden ? "-6px" : "0";   // right edge when there is no X
  }
  async function loadHistory() {
    try { state.history = (await api("/api/search-history")).items || []; } catch (_) { state.history = []; }
    syncHistoryBtn();
  }
  async function rememberSearch(q) {
    q = String(q || "").trim();
    if (!q || !(state.settings.search_history_size > 0)) return;
    try { state.history = (await api("/api/search-history", { action: "add", query: q })).items || state.history; } catch (_) {}
    syncHistoryBtn();
  }
  function renderHistory() {
    histBox.innerHTML = state.history.map((q) => `<div class="search-history__row" role="option">
        <button type="button" class="search-history__item" data-hq="${esc(q)}">
          <svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/><path d="M12 8v4l3 2"/></svg>
          <span>${esc(q)}</span></button>
        <button type="button" class="search-history__del" data-hdel="${esc(q)}" aria-label="Remove ${esc(q)} from history">×</button></div>`).join("")
      + `<button type="button" class="search-history__clear" id="history-clear">Clear history</button>`;
  }
  function openHistory() {
    if (!state.history.length) return;
    renderHistory();
    histBox.hidden = false;
    histBtn.setAttribute("aria-expanded", "true");
  }
  function closeHistory() {
    histBox.hidden = true;
    histBtn.setAttribute("aria-expanded", "false");
  }
  histBtn.addEventListener("click", (e) => {
    e.preventDefault();
    histBox.hidden ? openHistory() : closeHistory();
  });
  histBox.addEventListener("click", async (e) => {
    const pick = e.target.closest("[data-hq]"), del = e.target.closest("[data-hdel]");
    if (e.target.id === "history-clear") {
      try { state.history = (await api("/api/search-history", { action: "clear" })).items; } catch (err) { toast(err.message, true); }
      closeHistory(); syncHistoryBtn(); return;
    }
    if (del) {
      try { state.history = (await api("/api/search-history", { action: "remove", query: del.dataset.hdel })).items; } catch (_) {}
      if (state.history.length) renderHistory(); else closeHistory();
      syncHistoryBtn(); return;
    }
    if (pick) {
      searchBox.value = pick.dataset.hq;
      closeHistory();
      onSearch(true);
      rememberSearch(pick.dataset.hq);
    }
  });
  document.addEventListener("click", (e) => {
    if (!histBox.hidden && !e.target.closest(".search-wrap")) closeHistory();
  });
  searchClear.addEventListener("click", () => {
    searchBox.value = "";
    onSearch(true);
    searchBox.focus();
  });

  function renderGrid() {
    const lib = state.lib[state.type];
    if (!lib) return;
    const chips = $("#section-chips");
    chips.hidden = lib.sections.length < 2;
    chips.innerHTML = ["all", ...lib.sections].map((s) =>
      `<button type="button" class="chip${state.section === s ? " is-on" : ""}" data-section="${esc(s)}">${s === "all" ? "All" : esc(s)}</button>`).join("");
    $$("[data-section]", chips).forEach((b) => b.addEventListener("click", () => { state.section = b.dataset.section; renderGrid(); }));

    state.filtered = sortItems(displayItems(lib));
    state.rendered = 0;
    renderCount();
    $("#poster-grid").innerHTML = state.filtered.length ? "" :
      `<div class="empty">${state.query ? "Nothing matches that search." : "This library is empty."}</div>`;
    renderMore();
  }

  // Search matching ignores case, accents and punctuation: "the handmaids tale" finds
  // "The Handmaid's Tale", "careme" finds "Carême", "spiderman" finds "Spider-Man", and
  // "law and order" finds "Law & Order". Also compared with spaces removed.
  function searchKey(text) {
    const words = String(text || "")
      .normalize("NFKD").replace(/\p{M}/gu, "")            // strip accents
      .toLowerCase()
      .replace(/&/g, " and ")
      .replace(/['’‘`´ʼ]/g, "")                            // apostrophes join: handmaid's -> handmaids
      .replace(/[\p{P}\p{S}]/gu, " ")                     // other punctuation/symbols separate words
      .replace(/\s+/g, " ").trim();
    return { words, compact: words.replace(/ /g, "") };
  }
  function matches(it, q) {
    if (!q || !q.words) return true;
    if (!it._key) {
      const keys = [it.title, it.original_title].filter(Boolean).map(searchKey);
      it._key = { words: keys.map((k) => k.words).join(" | "), compact: keys.map((k) => k.compact).join("|") };
    }
    return it._key.words.includes(q.words) || it._key.compact.includes(q.compact);
  }

  // In "All", the same title held in several libraries (Shows + Shows 4K) is one poster: Plex gives
  // both the same match id (guid). Picking a single library chip shows that library's items only.
  function libBadge(name) { return /4k|uhd|2160/i.test(name || "") ? "4K" : "HD"; }
  function displayItems(lib) {
    const items = lib.items.filter((it) =>
      (state.section === "all" || it.library_name === state.section) &&
      (!state.query || matches(it, state.queryKey)));
    const merge = state.section === "all" && lib.sections.length > 1;
    const out = [], byGuid = new Map();
    items.forEach((it) => {
      const twin = merge && it.guid ? byGuid.get(it.guid) : null;
      if (twin && twin.ids.length < 4) {
        twin.ids.push(it.id); twin.libs.push(it.library_name);
        twin.seasons = Math.max(twin.seasons || 0, it.seasons || 0) || null;
        twin.added_at = Math.max(twin.added_at || 0, it.added_at || 0) || null;   // latest copy added
        twin.last_episode_at = Math.max(twin.last_episode_at || 0, it.last_episode_at || 0) || null;
        twin.episode_rank = Math.min(twin.episode_rank ?? Infinity, it.episode_rank ?? Infinity);
        twin.released = twin.released || it.released;
        return;
      }
      const e = { ...it, ids: [it.id], libs: [it.library_name] };
      out.push(e);
      if (merge && it.guid) byGuid.set(it.guid, e);
    });
    return out;
  }

  // Sort the grid. Titles use Plex's sort title ("The Office" files under O) with natural number order
  // ("Saw 2" before "Saw 10"). Dates: release date (year if that's all Plex has) or date added; titles
  // without that date always go last, and ties fall back to title A–Z.
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  // "Last episode added" (shows): when the show's newest episode arrived in Plex, read with the list.
  // Movies have no episodes, so on Movies that choice sorts by date added (and is kept for Shows).
  function activeSort() {
    const s = SORTS[state.sort] ? state.sort : "title-asc";
    return state.type !== "show" && s.startsWith("episode-") ? s.replace("episode-", "added-") : s;
  }
  function sortValue(it, field) {
    if (field === "added") return it.added_at || null;
    if (field === "episode") return it.last_episode_at || null;
    if (field === "released") return it.released || (it.year ? `${it.year}-00-00` : null);
    return it.sort_key || (it.title || "").toLowerCase();
  }
  function sortItems(items) {
    const [field, dir] = activeSort().split("-");
    const sign = dir === "desc" ? -1 : 1;
    const byTitle = (a, b) => collator.compare(sortValue(a, "title"), sortValue(b, "title"));
    return items.slice().sort((a, b) => {
      if (field === "title") return sign * byTitle(a, b);
      const va = sortValue(a, field), vb = sortValue(b, field);
      if (va == null || vb == null) return va == null && vb == null ? byTitle(a, b) : (va == null ? 1 : -1);
      const c = typeof va === "number" ? va - vb : (va < vb ? -1 : va > vb ? 1 : 0);
      if (c) return sign * c;
      // Same last-episode date: keep Plex's own order (its rank within the library) before titles.
      if (field === "episode" && a.episode_rank != null && b.episode_rank != null && a.episode_rank !== b.episode_rank)
        return dir === "desc" ? a.episode_rank - b.episode_rank : b.episode_rank - a.episode_rank;
      return byTitle(a, b);
    });
  }
  const sortSelect = $("#sort-select");
  // The two "last episode added" choices exist only on Shows (removed, not hidden: iOS's picker
  // ignores hidden options).
  const episodeOptions = $$("option[data-shows-only]", sortSelect);
  function syncSort() {
    const shows = state.type === "show";
    episodeOptions.forEach((o) => { if (shows && !o.parentNode) sortSelect.append(o); else if (!shows) o.remove(); });
    const s = activeSort();
    sortSelect.value = s;
    $("#sort-label").textContent = SORTS[s];
  }
  sortSelect.addEventListener("change", () => {
    state.sort = SORTS[sortSelect.value] ? sortSelect.value : "title-asc";
    store.set(SORT_KEY, state.sort);
    syncSort();
    window.scrollTo(0, 0);
    renderGrid();
  });

  function renderMore() {
    const grid = $("#poster-grid");
    const next = state.filtered.slice(state.rendered, state.rendered + PAGE);
    const multi = (state.lib[state.type]?.sections.length || 0) > 1;
    grid.insertAdjacentHTML("beforeend", next.map((it) => {
      const twins = it.libs.length > 1;
      const meta = [it.year, it.seasons ? plural(it.seasons, "season") : null].filter(Boolean).join(" · ");
      // In "All", every poster says which libraries hold it (HD, 4K, or both).
      const badges = multi && state.section === "all"
        ? `<span class="badges">${[...new Set(it.libs.map(libBadge))].map((b) => `<span class="badge">${b}</span>`).join("")}</span>` : "";
      return `<button type="button" class="poster-card" data-key="${esc(it.ids.join(","))}"
        aria-label="${esc(it.title)}${twins ? ` (in ${esc(it.libs.join(" and "))})` : ""}">
        <div class="poster">${posterHtml(it.thumb, it.title)}${badges}</div>
        <span class="poster-card__title">${esc(it.title)}</span>
        <span class="poster-card__meta">${esc(meta)}</span></button>`;
    }).join(""));
    state.rendered += next.length;
  }
  onTap($("#poster-grid"), ".poster-card", (card) => {
    if (searchBox.value.trim()) rememberSearch(searchBox.value);
    navTo(`#item/${card.dataset.key}`);
  });
  new IntersectionObserver((entries) => {
    if (entries.some((e) => e.isIntersecting) && state.rendered < state.filtered.length) renderMore();
  }, { rootMargin: "600px" }).observe($("#grid-sentinel"));

  // ── Item: check on request ─────────────────────────────────────────
  function libraryMeta(key) {
    const first = String(key).split(",")[0];
    for (const t of ["show", "movie"]) {
      const it = state.lib[t]?.items.find((x) => x.id === first);
      if (it) return it;
    }
    return null;
  }

  // Tap (or click / Enter) the title on a title's screen to copy it, as in Ian's other tools.
  // navigator.clipboard only exists on HTTPS/localhost; over plain http on the LAN it falls back to
  // a hidden textarea + execCommand("copy"), which must run synchronously inside the tap (iOS).
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text).then(() => true, () => false);
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;font-size:16px";   // 16px: no iOS zoom
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
    ta.remove();
    return Promise.resolve(ok);
  }
  const itemTitleEl = $("#item-title");
  let copiedTimer = null;
  async function copyItemTitle() {
    const text = itemTitleEl.textContent.trim();
    if (!text) return;
    const ok = await copyText(text);
    if (!ok) { toast("Couldn't copy the title", true); return; }
    toast(`Copied “${text}”`);
    itemTitleEl.classList.add("is-copied");
    clearTimeout(copiedTimer);
    copiedTimer = setTimeout(() => itemTitleEl.classList.remove("is-copied"), 1200);
  }
  itemTitleEl.addEventListener("click", copyItemTitle);
  itemTitleEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); copyItemTitle(); }
  });

  function renderHero(info) {
    $("#item-title").textContent = info.title || "";
    const meta = [info.year, info.seasons ? plural(info.seasons, "season") : null, info.library].filter(Boolean);
    $("#item-meta").textContent = meta.join(" · ");
    $("#hero-poster").innerHTML = posterHtml(info.thumb, info.title, 200, 300);
    const art = $("#hero-art");
    if (info.art) { art.src = imgUrl(info.art, 1280, 720); art.hidden = false; art.onerror = () => { art.hidden = true; }; }
    else { art.hidden = true; art.removeAttribute("src"); }
  }

  // "Artwork": open the title in TMDB Search (TMDB_SEARCH_URL), which looks it up by its Plex
  // ratingKey (/?plex=<key>). Same window: on an iPhone home-screen app it opens in a Safari
  // sheet with Done, which returns here.
  const tmdbSearchUrl = (appEl.dataset.tmdbSearchUrl || "").replace(/\/+$/, "");
  function syncArtworkLink(key) {
    const a = $("#btn-artwork");
    if (!a) return;
    const first = String(key || "").split(",")[0];
    a.hidden = !tmdbSearchUrl || !first;
    if (!a.hidden) a.href = `${tmdbSearchUrl}/?plex=${encodeURIComponent(first)}`;
  }

  function openItem(key) {
    state.itemKey = String(key);
    syncArtworkLink(key);
    state.item = null;
    state.selected.clear();
    state.open.clear();
    state.collapsed = new Set();
    state.season = null;
    state.showFine = false;
    const meta = libraryMeta(key);
    renderHero(meta ? { title: meta.title, year: meta.year, thumb: meta.thumb, seasons: meta.seasons, library: meta.library_name } : {});
    $("#episodes").innerHTML = "";
    $("#season-chips").innerHTML = "";
    $("#attention-row").hidden = true;
    updateSelectBar();
    runCheck();
  }

  async function runCheck() {
    const key = state.itemKey;
    const status = $("#check-status");
    status.className = "check-status muted";
    status.innerHTML = `<svg class="ico spin" viewBox="0 0 24 24" aria-hidden="true" style="width:14px;height:14px;vertical-align:-2px"><path d="M21 12a9 9 0 1 1-3-6.7"/></svg> Checking files…`;
    $("#btn-check").disabled = $("#btn-auto").disabled = true;
    try {
      const r = await api("/api/check", { rating_keys: key.split(",").map(Number) });
      if (state.itemKey !== key) return null;
      state.item = r;
      const meta = libraryMeta(key);
      renderHero({ ...r.item, seasons: meta?.seasons, library: (r.item.libraries || [r.item.library]).filter(Boolean).join(" + ") });
      const took = r.duration_ms < 1000 ? "under a second" : `${(r.duration_ms / 1000).toFixed(r.duration_ms < 10000 ? 1 : 0)} s`;
      const entries = (r.item.entries || 1) > (r.item.libraries || []).length ? r.item.entries : 0;
      status.textContent = `Checked just now · ${plural(r.counts.files, "file")}${entries ? ` in ${entries} Plex entries (editions)` : ""} in ${took}`;
      // keep only selections that are still removable
      const valid = new Set(allVersions().filter((v) => v.ver.deletable).map((v) => v.key));
      [...state.selected].forEach((k) => { if (!valid.has(k)) state.selected.delete(k); });
      if (state.season !== "all" && (state.season === null || !r.seasons.some((s) => s.season === state.season))) {
        // Several seasons need attention: start on All seasons; otherwise the season that does.
        const first = r.seasons.find((s) => s.attention) || r.seasons[0];
        state.season = r.item.type === "show" && r.seasons.filter((s) => s.attention).length > 1
          ? "all" : (first ? first.season : null);
      }
      r.seasons.forEach((s) => s.episodes.forEach((e) => { if (e.state !== "ok") state.open.add(e.key); }));
      renderItem();
      return r;
    } catch (e) {
      status.className = "check-status check-status--bad";
      status.textContent = e.message;
      return null;
    } finally {
      $("#btn-check").disabled = $("#btn-auto").disabled = false;
    }
  }
  $("#btn-check").addEventListener("click", runCheck);
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (!$("#view-item").hidden && state.item) renderItem(); }, 200);
  });

  function allVersions() {
    const out = [];
    (state.item?.seasons || []).forEach((s) => s.episodes.forEach((ep) => ep.versions.forEach((ver) =>
      out.push({ key: vkey(ver), ep, ver }))));
    return out;
  }
  const vkey = (v) => `${v.rating_key}:${v.media_id}`;
  const multiLib = () => (state.item?.item.libraries || []).filter(Boolean).length > 1;
  const resOf = (v) => v.label.split(" · ")[0];
  const shortLabel = (v) => multiLib() && v.library ? `${resOf(v)} (${v.library})` : resOf(v);

  // Per episode card: which library copies disappear entirely if the selection is removed.
  // Per card: which Plex entries lose every file if the selection is removed, and whether the title
  // still plays in that library through another entry (Plex keeps {edition-…} files as separate
  // entries). Such an entry is "covered": it disappears, but the movie/episode stays.
  function cardImpact(ep) {
    const sel = ep.versions.filter((v) => state.selected.has(vkey(v)));
    const emptied = [...new Set(ep.versions.map((v) => v.rating_key))]
      .filter((rk) => ep.versions.filter((v) => v.rating_key === rk).every((v) => state.selected.has(vkey(v))));
    const stays = ep.versions.filter((v) => !state.selected.has(vkey(v)));
    const covered = {};
    emptied.forEach((rk) => {
      const lib = ep.versions.find((v) => v.rating_key === rk)?.library;
      const sibs = [...new Set(stays.filter((v) => v.class === "available" && v.library === lib && v.rating_key !== rk)
        .map((v) => v.rating_key))];
      if (sibs.length) covered[rk] = sibs;
    });
    const lost = emptied.filter((rk) => !covered[rk]);
    const lostLibs = [...new Set(ep.versions.filter((v) => lost.includes(v.rating_key)).map((v) => v.library))];
    const stayLibs = [...new Set(stays.filter((v) => v.class === "available").map((v) => v.library))];
    return { sel, lost, lostLibs, stays, stayLibs, covered };
  }

  function epName(ep) {
    if (state.item?.item.type === "movie") return ep.title;
    return `S${ep.season ?? "?"} E${ep.index ?? "?"} · ${ep.title}`;
  }

  function renderItem() {
    const r = state.item;
    if (!r) return;
    const isShow = r.item.type === "show";
    const chips = $("#season-chips");
    chips.hidden = !isShow || r.seasons.length < 2;
    const allMode = isShow && state.season === "all";
    const totalAttention = r.seasons.reduce((a, s) => a + s.attention, 0);
    chips.innerHTML = (r.seasons.length > 1
      ? `<button type="button" class="chip${allMode ? " is-on" : ""}" data-season="all">All seasons · ${totalAttention || "OK"}</button>` : "")
      + r.seasons.map((s) => {
        const label = `${s.title} · ${s.attention || "OK"}`;
        const quiet = !s.attention && s.season !== state.season ? " chip--quiet" : "";
        return `<button type="button" class="chip${s.season === state.season ? " is-on" : ""}${quiet}" data-season="${s.season}">${esc(label)}</button>`;
      }).join("");
    $$("[data-season]", chips).forEach((b) => b.addEventListener("click", () => {
      const v = b.dataset.season;
      state.season = v === "all" ? "all" : v === "null" ? null : Number(v);
      state.showFine = false;
      renderItem();
    }));

    const season = allMode ? null : (r.seasons.find((s) => s.season === state.season) || r.seasons[0]);
    const groups = allMode ? r.seasons : (season ? [season] : []);
    const eps = groups.flatMap((g) => g.episodes);
    const attention = eps.filter((e) => e.state !== "ok");
    const fine = eps.filter((e) => e.state === "ok");
    const removable = attention.flatMap((e) => e.versions.filter((v) => v.deletable));

    const row = $("#attention-row");
    row.hidden = attention.length === 0;
    const inSeasons = allMode ? groups.filter((g) => g.attention).length : 0;
    $("#attention-text").textContent = isShow
      ? `${plural(attention.length, "episode")}${inSeasons > 1 ? ` in ${inSeasons} seasons` : ""} ${attention.length === 1 ? "needs" : "need"} attention`
      : "This movie needs attention";
    $("#btn-select-all").hidden = removable.length === 0;

    // All seasons: one list with a heading per season (only seasons that have something to show)
    // Each season heading collapses/expands its episodes (like an episode card); the heading keeps
    // a summary of what's inside, including how many files are selected.
    const multi = allMode && groups.filter((g) => list0(g).length).length > 1;
    function list0(g) { return g.episodes.filter((e) => e.state !== "ok" || state.showFine); }
    const section = (list, part) => allMode
      ? groups.map((g) => {
        const mine = list.filter((e) => g.episodes.includes(e));
        if (!mine.length) return "";
        const ck = `${part}:${g.season}`;
        const shut = multi && state.collapsed.has(ck);
        const nsel = mine.reduce((a, e) => a + e.versions.filter((v) => state.selected.has(vkey(v))).length, 0);
        const what = part === "fine" ? `${plural(mine.length, "episode")} play fine` : `${plural(mine.length, "episode")} need${mine.length === 1 ? "s" : ""} attention`;
        const head = multi
          ? `<button type="button" class="season-head season-head--btn${shut ? " is-shut" : ""}" data-collapse="${esc(ck)}" aria-expanded="${!shut}">
              <span>${esc(g.title)}</span><span class="season-head__meta">${esc(what)}${nsel ? ` · ${nsel} selected` : ""}</span>
              <svg class="ico season-head__chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></button>`
          : `<h3 class="season-head">${esc(g.title)}</h3>`;
        return head + (shut ? "" : mine.map(epCard).join(""));
      }).join("")
      : list.map(epCard).join("");
    const collapsible = [...groups.filter((g) => g.episodes.some((e) => e.state !== "ok")).map((g) => `att:${g.season}`),
      ...(state.showFine ? groups.filter((g) => g.episodes.some((e) => e.state === "ok")).map((g) => `fine:${g.season}`) : [])];
    const allShut = collapsible.length && collapsible.every((k) => state.collapsed.has(k));
    let html = multi
      ? `<div class="season-tools"><button type="button" class="link-btn" id="btn-collapse-all">${allShut ? "Expand all seasons" : "Collapse all seasons"}</button></div>` : "";
    html += section(attention, "att");
    if (!attention.length) {
      html += `<div class="empty">${isShow ? `Every episode in ${esc(allMode ? "this show" : (season?.title || "this season"))} plays fine.` : "This movie plays fine."}</div>`;
    }
    if (fine.length && isShow) {
      html += `<button type="button" class="fine-toggle" id="fine-toggle">${state.showFine ? "Hide" : "Show"} ${plural(fine.length, "episode")} that ${fine.length === 1 ? "plays" : "play"} fine</button>`;
      if (state.showFine) html += section(fine, "fine");
    }
    $("#episodes").innerHTML = html;
    $$("[data-collapse]", $("#episodes")).forEach((b) => b.addEventListener("click", () => {
      const k = b.dataset.collapse;
      state.collapsed.has(k) ? state.collapsed.delete(k) : state.collapsed.add(k);
      renderItem();
    }));
    const ca = $("#btn-collapse-all");
    if (ca) ca.addEventListener("click", () => {
      if (allShut) collapsible.forEach((k) => state.collapsed.delete(k));
      else collapsible.forEach((k) => state.collapsed.add(k));
      renderItem();
    });
    const ft = $("#fine-toggle");
    if (ft) ft.addEventListener("click", () => { state.showFine = !state.showFine; renderItem(); });
    updateSelectBar();
  }

  function epCard(ep) {
    const isOpen = state.open.has(ep.key);
    const impact = cardImpact(ep);
    const selCount = impact.sel.length;
    const leaving = impact.lost.length > 0;
    const isMovie = state.item.item.type === "movie";
    // Shows: always say which season (Plex's season 0 is Specials), e.g. "Season 1 · Episode 10".
    const seasonName = ep.season === 0 ? "Specials" : `Season ${ep.season ?? "?"}`;
    const num = isMovie ? (state.item.item.year || "Movie") : `${seasonName} · Episode ${ep.index ?? "?"}`;
    const summary = selCount && !isOpen ? `${ep.summary} · ${selCount} selected` : ep.summary;
    const versions = isOpen ? ep.versions.map((v) => verRow(ep, v)).join("") : "";
    return `<article class="ep${isOpen ? " is-open" : ""}${leaving ? " ep--leaving" : ""}" data-ep="${esc(ep.key)}">
      <button type="button" class="ep__head" data-toggle="${esc(ep.key)}" aria-expanded="${isOpen}">
        ${stillHtml(ep.thumb)}
        <span class="ep__text">
          <span class="ep__num">${esc(num)}</span>
          <span class="ep__title">${esc(ep.title)}</span>
          <span class="ep__summary ep__summary--${ep.state}">${esc(summary)}</span>
        </span>
        <svg class="ico ep__chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>
      </button>
      ${versions}
    </article>`;
  }

  // File name for a version, shortened in the MIDDLE so the start (title, episode) and the end
  // (release group, extension) both stay visible. Phones get a shorter budget than desktops.
  function baseName(path) { return String(path || "").split(/[\\/]/).pop(); }
  function midTrim(text, max) {
    if (text.length <= max) return text;
    const tail = Math.ceil((max - 1) * 0.55), head = max - 1 - tail;
    return `${text.slice(0, head)}…${text.slice(-tail)}`;
  }
  // Drop what the card already shows (show/movie title, year, SxxEyy, episode title) so the space
  // goes to what tells copies apart: quality tags and release group. Falls back to the full name.
  const reEsc = (t) => String(t || "").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  function distinctive(name, ep) {
    let n = name;
    const title = state.item?.item.title;
    const sep = "[\\s._-]*";
    if (title) n = n.replace(new RegExp(`^${reEsc(title).replace(/\\? /g, "[\\s._]")}${sep}(\\(?\\d{4}\\)?)?${sep}`, "i"), "");
    if (ep && ep.season != null && ep.index != null) {
      const se = `S0*${ep.season}E0*${ep.index}`;
      n = n.replace(new RegExp(`^${se}${sep}`, "i"), "");
      if (ep.title) n = n.replace(new RegExp(`^${reEsc(ep.title).replace(/\\? /g, "[\\s._]")}${sep}`, "i"), "");
    }
    n = n.trim().length >= 6 ? n.trim() : name;
    return n.replace(/\.(mkv|mp4|m4v|avi|ts|m2ts|mov|wmv|webm)$/i, "");  // container is on line 1
  }
  function fileLine(v, ep, used = 0) {
    const names = v.parts.map((p) => distinctive(baseName(p.file), ep)).filter(Boolean);
    if (!names.length) return "";
    // "Plays fine · " / "Missing · " take ~12 of the ~42 characters a phone row fits at 12px.
    const budget = (window.innerWidth < 500 ? Math.floor((window.innerWidth - 110) / 7) - 12
      : window.innerWidth < 900 ? 56 : 80) - used;
    if (budget < 12) return "";  // no room: the full name stays in the tooltip
    return midTrim(names[0], budget) + (names.length > 1 ? ` +${names.length - 1} more` : "");
  }
  function fullInfo(v) {
    return [v.detail, ...v.parts.map((p) => p.file + (p.target ? `\n  → ${p.target}` : ""))].join("\n");
  }

  function verRow(ep, v) {
    const key = vkey(v);
    const label = multiLib() && v.library ? `${v.library} · ${v.label}` : v.label;
    const file = esc(fileLine(v, ep));
    const tip = esc(fullInfo(v));
    if (v.deletable) {
      const sameCopyOk = ep.versions.some((x) => x !== v && x.rating_key === v.rating_key && x.class === "available");
      const otherEntry = ep.versions.some((x) => x.rating_key !== v.rating_key && x.library === v.library && x.class === "available");
      const elsewhere = [...new Set(ep.versions.filter((x) => x.rating_key !== v.rating_key && x.class === "available").map((x) => x.library))];
      const note = sameCopyOk ? "" : otherEntry ? " · another entry plays" : elsewhere.length ? ` · leaves ${v.library}` : " · leaves Plex";
      const mfile = esc(fileLine(v, ep, note.length));
      return `<label class="ver ver--missing" title="${tip}">
        <input type="checkbox" data-sel="${key}"${state.selected.has(key) ? " checked" : ""}>
        <span class="ver__text"><span class="ver__label">${esc(label)}</span>
        <span class="ver__detail"><span class="ver__status">Missing${esc(note)}</span>${mfile ? ` · <span class="ver__file">${mfile}</span>` : ""}</span></span></label>`;
    }
    if (v.class === "available") {
      return `<div class="ver ver--ok" title="${tip}">
        <svg class="ico" viewBox="0 0 24 24" role="img" aria-label="Plays fine"><path d="M5 12l5 5 9-10"/></svg>
        <span class="ver__text"><span class="ver__label">${esc(label)}</span>
        <span class="ver__detail"><span class="ver__status">Plays fine</span>${file ? ` · <span class="ver__file">${file}</span>` : ""}</span></span></div>`;
    }
    const path = v.parts.map((p) => p.file).join("\n");
    return `<div class="ver ver--blocked" title="${tip}">
      <svg class="ico" viewBox="0 0 24 24" role="img" aria-label="Needs a manual look"><circle cx="12" cy="12" r="9"/><path d="M12 8v5"/><path d="M12 16h.01"/></svg>
      <span class="ver__text"><span class="ver__label">${esc(label)}</span>
      <span class="ver__detail">${esc(v.detail)} · left alone</span>
      <span class="ver__path">${esc(path)}</span></span></div>`;
  }

  $("#episodes").addEventListener("click", (e) => {
    const t = e.target.closest("[data-toggle]");
    if (!t) return;
    const k = t.dataset.toggle;
    state.open.has(k) ? state.open.delete(k) : state.open.add(k);
    renderItem();
  });
  $("#episodes").addEventListener("change", (e) => {
    const k = e.target.dataset.sel;
    if (!k) return;
    e.target.checked ? state.selected.add(k) : state.selected.delete(k);
    renderItem();
  });
  $("#btn-select-all").addEventListener("click", () => {
    const seasons = state.season === "all" ? state.item.seasons
      : [state.item.seasons.find((s) => s.season === state.season) || state.item.seasons[0]];
    seasons.flatMap((s) => s.episodes).forEach((ep) => ep.versions.forEach((v) => {
      if (v.deletable) { state.selected.add(vkey(v)); state.open.add(ep.key); }
    }));
    renderItem();
  });

  function selectionGroups() {
    const keep = [], leave = [];
    (state.item?.seasons || []).forEach((s) => s.episodes.forEach((ep) => {
      const imp = cardImpact(ep);
      if (!imp.sel.length) return;
      const row = { ep, vers: imp.sel, stays: imp.stays, lostLibs: imp.lostLibs, stayLibs: imp.stayLibs, covered: imp.covered };
      (imp.lost.length ? leave : keep).push(row);
    }));
    return { keep, leave };
  }

  function updateSelectBar() {
    const n = state.selected.size;
    const bar = $("#select-bar");
    bar.hidden = n === 0 || $("#view-item").hidden;
    if (!n) return;
    const { keep, leave } = selectionGroups();
    $("#select-count").textContent = `${plural(n, "missing file")} selected`;
    const subs = [];
    if (keep.length) subs.push(`${plural(keep.length, "good copy", "good copies")} ${keep.length === 1 ? "stays" : "stay"}`);
    if (leave.length) {
      const where = leave.every((g) => g.stayLibs.length) ? [...new Set(leave.flatMap((g) => g.lostLibs))].join(", ") : "Plex";
      subs.push(`${plural(leave.length, state.item.item.type === "movie" ? "movie" : "episode")} ${leave.length === 1 ? "leaves" : "leave"} ${where}`);
    }
    $("#select-sub").textContent = subs.join(" · ");
  }

  // ── Fix automatically ──────────────────────────────────────────────
  $("#btn-auto").addEventListener("click", async () => {
    const r = await runCheck();  // always fresh
    if (!r) return;
    state.selected.clear();
    allVersions().forEach(({ key, ver, ep }) => { if (ver.deletable) { state.selected.add(key); state.open.add(ep.key); } });
    renderItem();
    if (!state.selected.size) { toast("Nothing to fix. Every file is present or needs a manual look."); return; }
    openReview(true);
  });

  // ── Review sheet ───────────────────────────────────────────────────
  $("#btn-review").addEventListener("click", () => openReview(false));

  // Per-run "Refresh Radarr/Sonarr" switch (starts from Settings). Re-download always refreshes first,
  // so while Re-download is on the refresh switch is shown on and locked.
  function syncRefresh(pre, name) {
    const rd = $(`#${pre}-redownload`), rf = $(`#${pre}-refresh`);
    const locked = !$(`#${pre}-redownload-row`).hidden && rd.checked;
    if (locked) { rf.dataset.user = rf.dataset.user ?? String(rf.checked); rf.checked = true; }
    else if (rf.dataset.user !== undefined) { rf.checked = rf.dataset.user === "true"; delete rf.dataset.user; }
    rf.disabled = locked;
    // Background only matters when Radarr/Sonarr will be contacted at all.
    const anyArr = rf.checked || (!$(`#${pre}-redownload-row`).hidden && rd.checked);
    $(`#${pre}-bg`).disabled = !anyArr;
    $(`#${pre}-bg-row`).classList.toggle("is-off", !anyArr);
    $(`#${pre}-bg-sub`).textContent = anyArr
      ? `Finish now; the ${name} step is queued and runs on its own (see Activity)` : `Nothing to queue: ${name} won't be contacted`;
    $(`#${pre}-refresh-title`).textContent = `Refresh ${name}`;
    $(`#${pre}-refresh-sub`).textContent = locked ? "Part of re-downloading"
      : `Tell ${name} the file is gone (once per title, after removal)`;
    if (pre === "rv" && state.rvGoodOnly && !anyArr) {
      $("#rv-bg-sub").textContent = `Off because a good copy stays for every file; ${name} won't be contacted`;
    }
  }
  function initRefresh(pre, name) {
    const rf = $(`#${pre}-refresh`);
    delete rf.dataset.user;
    rf.checked = !!state.settings.refresh_after_removal;
    $(`#${pre}-bg`).checked = !!state.settings.background_arr;
    syncRefresh(pre, name);
  }
  $("#rv-redownload").addEventListener("change", () => syncRefresh("rv", arrName()));
  $("#bk-redownload").addEventListener("change", () => syncRefresh("bk", $("#bk-refresh").dataset.arr || "Radarr/Sonarr"));
  $("#rv-refresh").addEventListener("change", (e) => { if (!e.target.disabled) delete e.target.dataset.user; syncRefresh("rv", arrName()); });
  $("#bk-refresh").addEventListener("change", () => syncRefresh("bk", $("#bk-refresh").dataset.arr || "Radarr/Sonarr"));

  function arrName() { return state.item.item.type === "movie" ? "Radarr" : "Sonarr"; }

  function openReview(auto) {
    state.autoMode = auto;
    const n = state.selected.size;
    const { keep, leave } = selectionGroups();
    const isMovie = state.item.item.type === "movie";
    const show = state.item.item.title;
    $("#rv-title").textContent = `Remove ${plural(n, "missing file")}?`;
    const mode = $("#rv-mode");
    mode.textContent = state.dryRun ? "DRY RUN" : "LIVE";
    mode.className = "tag " + (state.dryRun ? "tag--dry" : "tag--live");

    const row = ({ ep, vers, stays, lostLibs, stayLibs, covered }, leaving) => {
      const title = isMovie ? ep.title : `${show} · S${ep.season} E${ep.index}`;
      const sub = !leaving
        ? `${vers.map(shortLabel).join(", ")} removed · ${stays.filter((x) => x.class === "available").map(shortLabel).join(", ") || stays.map(shortLabel).join(", ")} stays`
          + (Object.keys(covered || {}).length ? " (a separate Plex entry, e.g. another edition; the broken entry is removed)" : "")
        : stayLibs.length
          ? `Leaves ${lostLibs.join(", ")} (watch history there is lost) · still in ${stayLibs.join(", ")}`
          : (ep.versions.length > 1 ? "All copies missing." : "Only copy.") + " Watch history for it is lost.";
      return `<div class="rv-row${leaving ? " rv-row--leave" : ""}">${stillHtml(ep.thumb, "still still--sm")}
        <div class="rv-row__text"><span class="rv-row__title">${esc(title)}</span><span class="rv-row__sub">${esc(sub)}</span></div></div>`;
    };
    $("#rv-keep").innerHTML = keep.length
      ? `<span class="rv-group__title rv-group__title--keep">GOOD COPY STAYS · ${keep.length}</span>` + keep.map((g) => row(g, false)).join("") : "";
    const partial = leave.length && leave.every((g) => g.stayLibs.length);
    const target = partial ? [...new Set(leave.flatMap((g) => g.lostLibs))].join(", ").toUpperCase() : "PLEX";
    const leaveWord = `${isMovie ? "MOVIE" : (leave.length === 1 ? "EPISODE" : "EPISODES")} ${leave.length === 1 ? "LEAVES" : "LEAVE"} ${target}`;
    $("#rv-leave").innerHTML = leave.length
      ? `<span class="rv-group__title rv-group__title--leave">${leaveWord} · ${leave.length}</span>` + leave.map((g) => row(g, true)).join("") : "";

    const rd = $("#rv-redownload-row");
    rd.hidden = searchMode === "off";
    $("#rv-redownload").checked = searchMode !== "off" && state.settings.redownload_default;
    $("#rv-redownload-title").textContent = `Re-download with ${arrName()}`;
    const seasons = [...new Set(leave.concat(keep).map((g) => g.ep.season))].filter((s) => s !== null && s !== undefined);
    $("#rv-redownload-sub").textContent = (isMovie ? "Refresh, monitor, then search"
      : `Refresh, monitor ${seasons.map((s) => "S" + s).join(", ") || "the season"}, then search`)

      + (multiLib() ? " · each library uses its own instance" : "");

    initRefresh("rv", arrName());
    // Starting positions on an item's review sheet (Fix automatically or Review) follow what is being
    // removed, not the Settings defaults (those apply to the Health bulk runs):
    //   every removal leaves a good copy -> Refresh and Re-download start OFF (nothing to tell Radarr/Sonarr);
    //   any removal leaves no good copy  -> both start ON (refresh, then fetch it again).
    // Either way the switches can be changed before confirming.
    state.rvGoodOnly = leave.length === 0 && keep.length > 0;
    const arrOn = leave.length > 0;
    $("#rv-redownload").checked = arrOn && searchMode !== "off";
    delete $("#rv-refresh").dataset.user;     // don't restore a position it was locked to
    $("#rv-refresh").checked = arrOn;
    syncRefresh("rv", arrName());
    const ack = $("#rv-ack");
    ack.checked = false;
    $("#rv-ack-row").hidden = leave.length === 0;
    const name0 = leave[0] ? (isMovie ? leave[0].ep.title : `S${leave[0].ep.season} E${leave[0].ep.index}`) : "";
    $("#rv-ack-text").textContent = leave.length === 1
      ? (leave[0].stayLibs.length
        ? `I understand ${name0} leaves ${leave[0].lostLibs.join(", ")} (it stays in ${leave[0].stayLibs.join(", ")})`
        : `I understand ${name0} leaves Plex until it is downloaded again`)
      : (partial
        ? `I understand ${leave.length} ${isMovie ? "movies" : "episodes"} leave ${target === "PLEX" ? "Plex" : [...new Set(leave.flatMap((g) => g.lostLibs))].join(", ")} (other copies stay)`
        : `I understand ${leave.length} ${isMovie ? "movies" : "episodes"} leave Plex until they are downloaded again`);
    updateGo();
    $("#review").showModal();
  }
  function updateGo() {
    const n = state.selected.size;
    const needsAck = !$("#rv-ack-row").hidden;
    const go = $("#rv-go");
    go.disabled = needsAck && !$("#rv-ack").checked;
    go.textContent = state.dryRun ? `Dry Run (${n})` : `Remove ${plural(n, "file")}`;
    go.className = "btn " + (state.dryRun ? "btn--primary" : "btn--danger");
  }
  $("#rv-ack").addEventListener("change", updateGo);
  $("#rv-cancel").addEventListener("click", () => $("#review").close());
  $("#review").addEventListener("click", (e) => { if (e.target.id === "review") $("#review").close(); });
  $("#rv-go").addEventListener("click", startRemove);

  // ── Remove job + progress ──────────────────────────────────────────
  const STEP_LABELS = {
    check: "Confirm the file is gone",
    unlink: "Remove the broken link",
    plex: "Clear it from Plex",
    arr: "Ask Radarr/Sonarr to re-download",
  };

  async function startRemove() {
    const go = $("#rv-go");
    go.disabled = true;
    const selections = [...state.selected].map((k) => { const [rk, mid] = k.split(":"); return { rating_key: Number(rk), media_id: Number(mid) }; });
    const redownload = !$("#rv-redownload-row").hidden && $("#rv-redownload").checked;
    const coveredBy = {};
    (state.item?.seasons || []).forEach((s) => s.episodes.forEach((ep) => Object.assign(coveredBy, cardImpact(ep).covered)));
    try {
      const r = await api("/api/remove", {
        selections, confirmed: true, acknowledge_last_versions: !$("#rv-ack-row").hidden && $("#rv-ack").checked,
        covered_by: coveredBy,
        refresh: $("#rv-refresh").checked,
        background: $("#rv-bg").checked,
        redownload, dry_run: state.dryRun,
      });
      $("#review").close();
      const labels = {
        title: state.item.item.title, itemKey: state.itemKey, dryRun: r.dry_run, redownload,
        refresh: $("#rv-refresh").checked,
        fromHealth: state.origin === "health",
        arrName: arrName(),
        items: allVersions().filter((v) => state.selected.has(v.key))
          .map(({ key, ep, ver }) => ({ key, name: epName(ep), thumb: ep.thumb, version: shortLabel(ver) })),
      };
      const all = store.get(LABELS_KEY, {});
      all[r.job_id] = labels;
      const ids = Object.keys(all);
      ids.slice(0, Math.max(0, ids.length - 5)).forEach((id) => delete all[id]);
      store.set(LABELS_KEY, all);
      beginProgress(r.job_id, labels);
      navTo("#progress");
      followJob(r.job_id, 0);
    } catch (e) {
      toast(e.message, true);
      updateGo();
    }
  }

  function beginProgress(jobId, labels) {
    const cards = new Map();
    const steps = ["check", "unlink", "plex"].concat(labels.redownload || labels.refresh ? ["arr"] : []);
    labels.items.forEach((it) => cards.set(it.key, { ...it, steps: Object.fromEntries(steps.map((s) => [s, { state: "wait", text: "" }])) }));
    state.progress = { jobId, labels, cards, done: false, fromHealth: labels.fromHealth ?? state.origin === "health" };
    $("#prog-eyebrow").textContent = labels.title || "";
    $("#prog-title").textContent = `${labels.dryRun ? "Dry Run" : "Removing"}: ${plural(cards.size, "missing file")}`;
    $("#prog-summary").hidden = true;
    $("#techlog").textContent = "";
    $("#btn-stop").hidden = false;
    $("#btn-stop").disabled = false;
    $("#btn-prog-back").hidden = true;
    $("#btn-prog-next").hidden = true;
    renderProgress();
  }

  // A file is finished once it is removed (check, link, Plex). Radarr/Sonarr run once per title for the
  // whole run afterwards, so they are shown in one panel above the cards, not as a step of every file.
  function cardStatus(c) {
    const vals = Object.entries(c.steps).filter(([n]) => n !== "arr").map(([, s]) => s);
    if (vals.some((s) => s.state === "error")) return ["error", vals.find((s) => s.state === "error").text || "Failed"];
    if (vals.some((s) => s.state === "skipped")) return ["skipped", vals.find((s) => s.state === "skipped").text || "Skipped"];
    if (vals.every((s) => s.state === "done")) return ["done", state.progress.labels.dryRun ? "Done (Dry Run)" : "Done"];
    if (vals.some((s) => s.state === "active" || s.state === "done")) return ["active", "Working…"];
    return ["wait", "Waiting"];
  }

  // Seconds an active step has been running (client clock), shown once it is noticeably slow.
  const elapsed = (since) => {
    const n = since ? Math.floor((Date.now() - since) / 1000) : 0;
    return n >= 3 ? ` · ${n} s` : "";
  };
  // Once a second: only the "· 12 s" counters change; the cards (and their thumbnails) are not rebuilt.
  // Rebuilding every card each second was heavy on iPhones with many files in a run.
  setInterval(() => {
    if (!$("#view-progress").hidden) $$("#prog-items [data-since]").forEach((el) => { el.textContent = elapsed(Number(el.dataset.since)); });
    if (bulkView.since && !$("#view-health").hidden) drawBulkCurrent();
  }, 1000);

  // Coalesce redraws: a run with 170 files sends hundreds of step events; draw at most once a frame.
  let renderQueued = false;
  function renderProgress() {
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => { renderQueued = false; drawProgress(); });
  }
  function arrPanel(p) {
    const arr = [...p.cards.values()].map((c) => c.steps.arr).filter(Boolean);
    const box = $("#prog-arr");
    const used = arr.filter((s) => s.state !== "wait" && s.state !== "skip-wait");
    if (!arr.length || (!used.length && !p.done)) {
      const any = arr.length && [...p.cards.values()].some((c) => cardStatus(c)[0] === "done");
      box.hidden = !arr.length;
      box.className = "prog-arr";
      const what = `${p.labels.arrName || "Radarr/Sonarr"} ${p.labels.redownload ? "refresh and re-download" : "refresh"}`;
      box.innerHTML = `<span class="step__dot"></span><span>${esc(what)} runs once the removals are done${any ? "…" : ""}</span>`;
      return;
    }
    if (!used.length) {
      // Finished with no Radarr/Sonarr step in the stream: it was queued to run in the background
      // (or skipped). Used to crash here reading used[0], which stopped the last redraw of the screen.
      const what = `${p.labels.arrName || "Radarr/Sonarr"} ${p.labels.redownload ? "refresh and re-download" : "refresh"}`;
      box.hidden = false;
      box.className = "prog-arr";
      box.innerHTML = `<span class="step__dot"></span><span>${esc(what)} is queued and runs on its own · <a href="#activity" data-nav="activity">follow it in Activity</a></span>`;
      return;
    }
    const active = used.filter((s) => s.state === "active");
    const err = used.find((s) => s.state === "error");
    const done = used.find((s) => s.state === "done" && !/^Covered by/.test(s.text || ""));
    const state = active.length ? "active" : err ? "error" : "done";
    const text = active.length ? (active[0].text || `Asking ${p.labels.arrName}`) : (err || done || used[0]).text;
    const since = active.length ? Math.min(...active.map((s) => s.since || Date.now())) : null;
    box.hidden = false;
    box.className = `prog-arr prog-arr--${state}`;
    box.innerHTML = `<span class="step__dot"></span><span>${esc(text)}${since ? `<span data-since="${since}">${elapsed(since)}</span>` : ""}`
      + `${state === "active" ? `<span class="muted small"> · once per title; can take a few minutes for a big show</span>` : ""}</span>`;
  }
  function drawProgress() {
    const p = state.progress;
    if (!p) return;
    let finished = 0;
    arrPanel(p);
    $("#prog-items").innerHTML = [...p.cards.values()].map((c) => {
      const [st, text] = cardStatus(c);
      if (st === "done" || st === "error" || st === "skipped") finished++;
      const showSteps = st !== "wait";
      const steps = Object.entries(c.steps).filter(([name]) => name !== "arr").map(([name, s]) => {
        const label = s.text || (name === "arr"
          ? `Ask ${p.labels.arrName || "Radarr/Sonarr"} to ${p.labels.redownload ? "refresh and re-download" : "refresh"}` : STEP_LABELS[name]);
        return `<li class="step step--${s.state}"><span class="step__dot"></span><span>${esc(label)}${s.state === "active" && s.since ? `<span data-since="${s.since}">${elapsed(s.since)}</span>` : ""}</span></li>`;
      }).join("");
      return `<article class="prog${st === "active" ? " prog--active" : ""}">
        <div class="prog__head">${stillHtml(c.thumb, "still still--sm")}
          <div class="ep__text"><span class="ep__title">${esc(c.name)}</span>
          <span class="prog__status prog__status--${st}">${esc(text)}${c.version ? ` · ${esc(c.version)}` : ""}</span></div></div>
        ${showSteps ? `<ol class="steps">${steps}</ol>` : ""}</article>`;
    }).join("");
    const total = p.cards.size || 1;
    $("#prog-fill").style.width = `${Math.round((finished / total) * 100)}%`;
    $("#prog-bar").setAttribute("aria-valuemax", String(total));
    $("#prog-bar").setAttribute("aria-valuenow", String(finished));
    $("#prog-count").textContent = `${finished} of ${p.cards.size}${finished === p.cards.size && !p.done ? " removed" : ""}`;
  }

  function onStep(ev) {
    const p = state.progress;
    if (!p) return;
    let c = p.cards.get(ev.key);
    if (!c) {  // reattached without labels
      c = { key: ev.key, name: `Item ${ev.key}`, thumb: null, steps: { check: { state: "wait", text: "" }, unlink: { state: "wait", text: "" }, plex: { state: "wait", text: "" } } };
      p.cards.set(ev.key, c);
    }
    if (!c.steps[ev.step]) c.steps[ev.step] = { state: "wait", text: "" };
    c.steps[ev.step] = { state: ev.state, text: ev.text || "", since: ev.state === "active" ? Date.now() : null };
    if (ev.state === "skipped" || ev.state === "error") {
      Object.keys(c.steps).forEach((s) => { if (c.steps[s].state === "wait") c.steps[s].state = "skip-wait"; });
    }
    renderProgress();
  }

  function onSummary(s) {
    const p = state.progress;
    const box = $("#prog-summary");
    let title, cls = "summary summary--ok";
    if (s.dry_run) title = `Dry Run complete: ${plural(s.removed, "file")} would be removed`;
    else title = s.removed ? `Removed ${plural(s.removed, "missing file")}` : "Nothing was removed";
    const lines = [];
    if (s.skipped) lines.push(`${plural(s.skipped, "file")} left alone after re-checking.`);
    if (s.timed_out) lines.push(`${plural(s.timed_out, "file")} left alone because Plex didn't answer its file check in time. Try ${s.timed_out === 1 ? "it" : "them"} again later.`);
    if (s.errors || s.aborted) { cls = "summary summary--warn"; if (s.reason) lines.push(`Stopped: ${s.reason}`); }
    if (s.arr) lines.push(s.arr);
    if (s.health && s.health.length) {
      health.flash = s.health;
      s.health.forEach((h) => lines.push(h.remaining
        ? `Health list: ${h.title} (${h.library}) still has ${plural(h.remaining, "missing file")}.`
        : `Health list: ${h.title} (${h.library}) is fixed and off the list.`));
    }
    box.className = cls;
    box.innerHTML = `<span class="summary__title">${esc(title)}</span>${lines.map((l) => `<span class="muted">${esc(l)}</span>`).join("")}`;
    box.hidden = false;
    $("#prog-title").textContent = s.dry_run ? "Dry Run finished" : "Finished";
    if (p) {
      // outcomes the stream did not cover (e.g. aborted before an item started)
      (s.outcomes || []).forEach((o) => {
        const c = p.cards.get(o.key);
        if (c && o.status === "skipped" && !Object.values(c.steps).some((x) => x.state === "skipped")) c.steps.check = { state: "skipped", text: o.message };
      });
      renderProgress();
    }
  }

  function followJob(jobId, after) {
    return new Promise((resolve) => {
      if (state.stream) { state.stream.close(); state.stream = null; }
      state.busy = true;
      state.streamJobId = jobId;
      let lastSeq = after, settled = false, es = null;
      const track = (e) => { const n = parseInt(e.lastEventId, 10); if (!Number.isNaN(n)) lastSeq = n; };
      const finish = () => {
        if (settled) return;
        settled = true;
        if (es) es.close();
        state.stream = null; state.streamJobId = null; state.busy = false;
        store.set(LAST_SEEN_KEY, jobId);
        if (state.progress) {
          state.progress.done = true;
          $("#btn-stop").hidden = true;
          $("#btn-prog-next").hidden = false;
          $("#btn-prog-next span").textContent = state.progress.fromHealth ? "Back to the Health list" : "Find the next title";
          const back = $("#btn-prog-back");
          back.hidden = !state.progress.labels.itemKey;
          back.textContent = `Back to ${state.progress.labels.title || "item"}`;
        }
        resolve();
      };
      const open = () => {
        es = new EventSource(`/api/events/${encodeURIComponent(jobId)}?after=${lastSeq}`);
        state.stream = es;
        es.addEventListener("log", (e) => { track(e); const pre = $("#techlog"); pre.textContent += e.data + "\n"; });
        es.addEventListener("step", (e) => { track(e); onStep(JSON.parse(e.data)); });
        es.addEventListener("summary", (e) => { track(e); onSummary(JSON.parse(e.data)); });
        es.addEventListener("done", (e) => { track(e); finish(); });
        es.onerror = () => {
          if (settled) return;
          es.close(); state.stream = null;
          const retry = async () => {
            if (settled || state.stream) return;
            try {
              const st = await api("/api/status");
              if (!st.job || st.job.id !== jobId) { toast("Lost track of the job (server restarted?)", true); finish(); return; }
              open();
            } catch (_) { if (document.visibilityState === "visible") setTimeout(retry, 3000); }
          };
          state.resume = retry;
          if (document.visibilityState === "visible") setTimeout(retry, 2000);
        };
      };
      open();
    });
  }

  $("#btn-stop").addEventListener("click", async () => {
    $("#btn-stop").disabled = true;
    try { await api("/api/cancel", {}); toast("Stopping after the current file."); } catch (e) { toast(e.message, true); }
  });
  // Straight back to the library with an empty, focused search box, ready for the next title.
  // Done synchronously inside the tap so iOS will open the keyboard.
  $("#btn-prog-next").addEventListener("click", () => {
    if (state.progress?.fromHealth) { state.item = null; state.itemKey = null; navTo("#health"); return; }
    searchBox.value = "";
    onSearch(true);
    state.item = null;
    state.itemKey = null;
    show("library");
    if (!state.lib[state.type]) loadLibrary();
    history.pushState({ pum: "#library", from: hereHash() }, "", "#library");
    searchBox.focus();
  });
  $("#btn-prog-back").addEventListener("click", () => {
    const key = state.progress?.labels.itemKey;
    if (!key) { navTo("#library"); return; }
    state.item = null;              // force a fresh check
    if (location.hash === `#item/${key}`) route(); else navTo(`#item/${key}`);
  });


  // ── Health: library-wide scan (read-only) ──────────────────────────
  const HEALTH_LIBS_KEY = "pum.healthLibs";
  const bulkView = { title: "", since: null, text: "" };
  const health = { finished: new Set(), libs: [], selected: null, latest: null, filter: "all", following: null, flash: null };

  async function loadHealth() {
    try {
      const d = await api("/api/health");
      health.libs = d.libraries || [];
      health.latest = d.latest;
      if (d.error) toast(`Can't list Plex libraries: ${d.error}`, true);
    } catch (e) { toast(e.message, true); }
    if (!health.selected) {
      const saved = store.get(HEALTH_LIBS_KEY, null);
      const titles = health.libs.map((l) => l.title);
      health.selected = new Set((saved || titles).filter((t) => titles.includes(t)));
      if (!health.selected.size) titles.forEach((t) => health.selected.add(t));
    }
    renderHealthSetup();
    renderHealthResults();
    const job = lastStatus?.job;
    // health.finished: jobs this page has already seen end (lastStatus can still call them running).
    const fresh = job && !job.done && health.following !== job.id && !health.finished.has(job.id);
    if (fresh && job.kind === "scan") followScan(job.id);
    if (fresh && job.kind === "bulk") followBulk(job.id);
  }

  function renderHealthSetup() {
    const box = $("#health-libs");
    box.innerHTML = health.libs.map((l) =>
      `<button type="button" class="chip${health.selected.has(l.title) ? " is-on" : ""}" data-lib="${esc(l.title)}"
        aria-pressed="${health.selected.has(l.title)}">${esc(l.title)}</button>`).join("")
      || `<span class="muted small">No libraries available (check MOVIE_LIBRARIES / TV_LIBRARIES).</span>`;
    $("#btn-scan").disabled = !health.selected.size;
    $("#btn-scan").textContent = health.selected.size === health.libs.length
      ? "Scan all libraries" : `Scan ${plural(health.selected.size, "library", "libraries")}`;
  }
  $("#health-libs").addEventListener("click", (e) => {
    const b = e.target.closest("[data-lib]");
    if (!b) return;
    const t = b.dataset.lib;
    health.selected.has(t) ? health.selected.delete(t) : health.selected.add(t);
    store.set(HEALTH_LIBS_KEY, [...health.selected]);
    renderHealthSetup();
  });

  $("#btn-scan").addEventListener("click", async () => {
    $("#btn-scan").disabled = true;
    try {
      const r = await api("/api/health/scan", { libraries: [...health.selected] });
      followScan(r.job_id, r.libraries);
    } catch (e) { toast(e.message, true); renderHealthSetup(); }
  });
  $("#btn-scan-stop").addEventListener("click", async () => {
    $("#btn-scan-stop").disabled = true;
    try { await api("/api/cancel", {}); toast("Stopping the scan. Results so far will be kept."); } catch (e) { toast(e.message, true); }
  });

  function renderBars(bars) {
    $("#health-bars").innerHTML = Object.entries(bars).map(([lib, b]) => {
      const pct = b.total ? Math.round((b.done / b.total) * 100) : 0;
      const unit = b.unit || "items";
      const done = b.total && b.done >= b.total;
      const count = b.total == null ? "" : `${b.done.toLocaleString()} of ${b.total.toLocaleString()} ${unit}`;
      const phase = done ? "" : (b.phase || (b.total == null ? "Waiting…" : ""));
      const txt = [count, phase].filter(Boolean).map(esc).join(" · ");
      return `<div class="hbar${b.total && b.done >= b.total ? " hbar--done" : ""}"><div class="hbar__top"><span>${esc(lib)}</span><span>${txt}</span></div>
        <div class="hbar__track"><div class="hbar__fill" style="width:${pct}%"></div></div></div>`;
    }).join("");
  }

  function followScan(jobId, libraries) {
    health.following = jobId;
    health.lastRun = null;
    const bars = {};
    (libraries || [...health.selected]).forEach((l) => { bars[l] = { done: 0, total: null, phase: "Queued" }; });
    $("#health-setup").hidden = true;
    $("#health-progress").hidden = false;
    health.scanning = true;
    $("#health-results").hidden = true;
    $("#btn-health-csv").hidden = true;
    $("#health-bulk").hidden = true;
    $("#btn-scan-stop").disabled = false;
    $("#health-found").textContent = "";
    renderBars(bars);
    let lastSeq = 0, es = null, settled = false, found = 0;
    const finish = async () => {
      if (settled) return;
      settled = true;
      if (es) es.close();
      health.following = null;
      health.scanning = false;
      health.finished.add(jobId);
      $("#health-progress").hidden = true;
      $("#health-setup").hidden = false;
      await loadHealth();
    };
    const open = () => {
      es = new EventSource(`/api/events/${encodeURIComponent(jobId)}?after=${lastSeq}`);
      const track = (e) => { const n = parseInt(e.lastEventId, 10); if (!Number.isNaN(n)) lastSeq = n; };
      es.addEventListener("scan_progress", (e) => {
        track(e);
        const ev = JSON.parse(e.data);
        if (ev.kind === "store" && !(ev.library in bars)) {
          const rest = { ...bars };
          Object.keys(bars).forEach((k) => delete bars[k]);
          Object.assign(bars, { [ev.library]: {} }, rest);     // store bars go first: they run first
        }
        bars[ev.library] = { ...(bars[ev.library] || {}), ...ev };
        found = Object.values(bars).reduce((a, b) => a + (b.problems || 0), 0);
        $("#health-found").textContent = found ? `${plural(found, "title")} with missing files so far` : "";
        renderBars(bars);
      });
      es.addEventListener("scan_result", (e) => {
        track(e);
        const r = JSON.parse(e.data);
        if (r.error) toast(r.error, true);
      });
      es.addEventListener("log", track);
      es.addEventListener("done", (e) => { track(e); finish(); });
      es.onerror = () => {
        if (settled) return;
        es.close();
        const retry = async () => {
          if (settled) return;
          try {
            const st = await api("/api/status");
            if (!st.job || st.job.id !== jobId) { finish(); return; }
            open();
          } catch (_) { setTimeout(retry, 3000); }
        };
        setTimeout(retry, 2000);
      };
    };
    open();
  }

  function whenText(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    const day = dayLabel(d);
    const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return day === "TODAY" ? `today at ${t}` : day === "YESTERDAY" ? `yesterday at ${t}` : `${d.toLocaleDateString()} ${t}`;
  }

  $("#lastrun-close").addEventListener("click", () => { health.lastRun = null; $("#health-lastrun").hidden = true; });
  function renderLastRun() {
    const box = $("#health-lastrun"), r = health.lastRun;
    box.hidden = !r || health.scanning;
    if (!r) return;
    box.className = `summary lastrun ${r.warn ? "summary--warn" : "summary--ok"}`;
    $("#lastrun-title").textContent = r.title;
    $("#lastrun-text").textContent = r.text;
    const list = $("#lastrun-list");
    const ts = r.titles || [];
    list.hidden = !ts.length;
    list.innerHTML = ts.length ? titleListHtml(ts, (t) => {
      const what = `${plural(t.files, "file")} ${t.dry_run ? "would be removed" : "removed"}`
        + (t.episodes && t.episodes.length ? ` (${t.episodes.join(", ")})` : "");
      const state = t.dry_run ? "" : t.fixed === true ? "fixed, off the list"
        : t.fixed === false ? `${plural(t.remaining, "missing file")} left` : "";
      return { mark: t.dry_run ? "·" : t.fixed === false ? "◐" : "✓", detail: [what, state].filter(Boolean).join(" · ") };
    }) : "";
  }

  // One line per title: "✓ Title (Year) · Library" with a detail line under it.
  function titleListHtml(items, describe) {
    return `<ul class="titlelist">` + items.map((t) => {
      const d = describe(t);
      const name = `${t.title || "Untitled"}${t.year ? ` (${t.year})` : ""}`;
      return `<li><span class="titlelist__mark" aria-hidden="true">${esc(d.mark)}</span><span class="titlelist__body">`
        + `<span class="titlelist__name">${esc(name)}</span> <span class="titlelist__lib">${esc(t.library || "")}</span>`
        + (d.detail ? `<span class="titlelist__detail">${esc(d.detail)}</span>` : "") + `</span></li>`;
    }).join("") + `</ul>`;
  }
  function renderHealthResults() {
    renderLastRun();
    const L = health.latest;
    // While a scan runs, the old results stay hidden: they'd be mistaken for the new ones.
    $("#health-results").hidden = !L || health.scanning;
    $("#btn-health-csv").hidden = !(L && L.rows && L.rows.length) || health.scanning;
    $("#health-note").textContent = (L ? `Last scan ${whenText(L.finished_at)}. ` : "")
      + "Usually under a minute; very large libraries can take a few minutes. It keeps running if you leave this screen.";
    if (!L) return;
    const sm = L.summary || {};
    const lines = [];
    const orphans = L.orphans || [];
    lines.push(`${(sm.missing_files || 0).toLocaleString()} missing ${sm.missing_files === 1 ? "file" : "files"} · ${(sm.files || 0).toLocaleString()} files checked in ${plural(L.libraries.length, "library", "libraries")} · ${L.duration_s < 1 ? "under a second" : L.duration_s + " s"}`);
    if (sm.orphans) lines.push(`${plural(sm.orphans, "broken link")} on disk that Plex no longer lists, in ${plural(orphans.length, "title")} (👻 below)`);
    if (L.cancelled) lines.push("Stopped early: these are partial results.");
    if (L.error) lines.push(L.error);
    const why = {};
    (L.stats || []).forEach((st) => Object.entries(st.unverifiable_reasons || {}).forEach(([k, n]) => { why[k] = (why[k] || 0) + n; }));
    const whyText = Object.entries(why).sort((a, b) => b[1] - a[1]).slice(0, 5).map(([k, n]) => `${n.toLocaleString()} in ${k}`).join(" · ");
    if (sm.unverifiable) lines.push(`${plural(sm.unverifiable, "file")} couldn't be checked and ${sm.unverifiable === 1 ? "is" : "are"} not listed`
      + (whyText ? `: ${whyText}` : " (no store configured for where they point, a store that couldn't be reached, or outside your library folders)."));
    const orphUnver = (L.stats || []).reduce((a, st) => a + (st.orphans_unverifiable || 0), 0);
    if (orphUnver) lines.push(`${plural(orphUnver, "link")} that Plex doesn't list couldn't be checked either.`);
    const title = sm.titles ? `${plural(sm.titles, "title")} ${sm.titles === 1 ? "has" : "have"} missing files`
      : orphans.length ? `${plural(orphans.length, "title")} ${orphans.length === 1 ? "has" : "have"} broken links` : "No missing files found";
    const resolvedList = (sm.resolved_titles || []);
    const stores = Object.values(L.stores || {}).filter((o) => o.links);
    if (stores.length) lines.push("Links per store: " + stores.map((o) =>
      `${o.label}${o.retired ? " (retired)" : ""} ${o.links.toLocaleString()}${o.missing ? `, ${o.missing.toLocaleString()} missing` : ""}`).join(" · "));
    const suspects = stores.filter((o) => o.suspect);
    const box = $("#health-summary");
    box.className = "summary " + (sm.titles || orphans.length || L.error || L.cancelled ? "summary--warn" : "summary--ok");
    box.innerHTML = `<span class="summary__title">${esc(title)}</span>` + lines.map((l) => `<span class="muted">${esc(l)}</span>`).join("")
      + suspects.map((o) => {
        const cause = o.source === "webdav" ? `${o.label} was down or its URL or login is wrong`
          : o.source === "infinidysk_db" ? "InfiniDysk's database is out of date or not the right one"
          : o.source === "infinidysk_api" ? "InfiniDysk is still importing or repairing, or INFINIDYSK_URL points at the wrong server"
          : o.source === "scandir" ? `the ${o.label} folder isn't mounted properly` : `${o.label} isn't set up right`;
        return `<span class="summary__warn">⚠️ ${esc(o.label)}: ${o.pct}% of its ${o.links.toLocaleString()} links look missing (warning above ${o.max_missing_pct}%). That often means ${esc(cause)}, not that the files are gone. Check it before fixing in bulk.</span>`;
      }).join("")
      + (sm.resolved ? `<details class="resolved"><summary>${esc(plural(sm.resolved, "title"))} fixed since this scan</summary>`
        + (resolvedList.length ? titleListHtml(resolvedList, (t) => ({ mark: "✓",
            detail: [t.missing_files ? `${plural(t.missing_files, "missing file")} cleared` : "", t.at ? whenText(t.at) : ""]
              .filter(Boolean).join(" · ") }))
          : `<span class="muted small">Names are kept for fixes made from version 4.8 on.</span>`)
        + `</details>` : "")
      + `<span class="muted small">Titles drop off this list as you fix them here. Problems that appear later need a new scan.</span>`;
    if (health.flash) {
      const fixed = health.flash.filter((h) => !h.remaining);
      if (fixed.length) toast(fixed.length === 1 ? `${fixed[0].title} is fixed and off the list.` : `${plural(fixed.length, "title")} fixed and off the list.`);
      health.flash = null;
      requestAnimationFrame(() => $("#health-summary").scrollIntoView({ block: "start" }));
    }

    const everyRow = L.rows.concat(orphans);
    const libsInRows = [...new Set(everyRow.map((r) => r.library))];
    if (health.filter !== "all" && !libsInRows.includes(health.filter)) health.filter = "all";
    $("#health-filter").hidden = libsInRows.length < 2;
    $("#health-filter").innerHTML = ["all", ...libsInRows].map((l) => {
      const n = l === "all" ? everyRow.length : everyRow.filter((r) => r.library === l).length;
      return `<button type="button" class="chip${health.filter === l ? " is-on" : ""}" data-hfilter="${esc(l)}">${l === "all" ? "All" : esc(l)} · ${n}</button>`;
    }).join("");

    const rows = L.rows.filter((r) => health.filter === "all" || r.library === health.filter);
    let anyBulk = false, shown = 0;
    [["good", "#btn-bulk"], ["last", "#btn-bulk-last"], ["orphan", "#btn-bulk-orphan"]].forEach(([mode, sel]) => {
      const n = bulkEligible(mode).length;
      const b = $(sel);
      b.hidden = !n || !!health.following;
      b.classList.toggle("bulk-row__wide", mode === "orphan" && shown === 2);
      anyBulk = anyBulk || !b.hidden;
      shown += b.hidden ? 0 : 1;
      b.textContent = `${BULK[mode].icon} Fix ${plural(n, "title")} ${BULK[mode].label}`;
    });
    $("#bulk-row").hidden = !anyBulk;
    $("#bulk-row").classList.toggle("bulk-row--one", shown === 1);
    $("#health-list").innerHTML = rows.map((r) => {
      const miss = r.type === "movie"
        ? (r.missing_files === 1 ? "Missing file" : `${r.missing_files} missing files`)
        : `${plural(r.missing_files, "missing file")}${r.seasons && r.seasons.length ? ` in ${r.seasons.map((n) => "S" + String(n).padStart(2, "0")).join(", ")}` : ""}`;
      const lastCopy = (r.only_copy || 0) > 0;
      const mark = lastCopy
        ? `<span class="hrow__mark" role="img" aria-label="Last copy" title="Plex has no other copy: cleaning up removes ${r.type === "movie" ? "this movie" : "these episodes"} from the library">☠️</span>`
        : `<span class="hrow__mark" role="img" aria-label="Good copy remains" title="A good copy remains: cleaning up keeps it in the library">⚠️</span>`;
      const viaOther = r.other_entry ? " (in another Plex entry, e.g. an edition)" : "";
      const good = r.type === "movie" ? (r.with_good_copy ? `A good copy remains${viaOther}` : "")
        : (r.with_good_copy ? `${plural(r.with_good_copy, "episode")} with a good copy${viaOther}` : "");
      const last = !lastCopy ? ""
        : r.type === "movie" ? "Last copy · cleaning up removes this movie from the library"
        : `${plural(r.only_copy, "episode")} with no other copy · cleaning up removes ${r.only_copy === 1 ? "it" : "them"} from the library`;
      return `<button type="button" class="hrow" data-hkey="${r.rating_key}">
        <div class="poster">${posterHtml(r.thumb, r.title, 92, 138)}</div>
        <span class="hrow__text">
          <span class="hrow__title">${mark}${esc(r.title)}</span>
          <span class="hrow__meta"><span class="hrow__lib">${esc(r.library)}</span>${r.year ? esc(r.year) : ""}${(r.stores || []).length ? `<span class="hrow__store">${esc(r.stores.map((n) => L.stores?.[n]?.label || n).join(", "))}</span>` : ""}</span>
          <span class="hrow__miss">${esc(miss)}</span>
          ${good ? `<span class="hrow__sub">${esc(good)}</span>` : ""}
          ${last ? `<span class="hrow__sub hrow__sub--last">${esc(last)}</span>` : ""}
        </span>
        <svg class="ico ep__chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></button>`;
    }).join("") + orphans.filter((t) => health.filter === "all" || t.library === health.filter).map((t) => {
      const seasons = [...new Set(t.links.flatMap((x) => x.episodes.map((e) => e[0])))].sort((a, b) => a - b);
      const good = t.links.filter((x) => x.good_copy).length;
      return `<details class="hrow hrow--orphan"><summary><span class="hrow__text">
          <span class="hrow__title"><span class="hrow__mark" role="img" aria-label="Not in Plex" title="Plex no longer lists these files; only the broken links are left on disk">👻</span>${esc(t.title)}</span>
          <span class="hrow__meta"><span class="hrow__lib">${esc(t.library)}</span>${t.year ? esc(t.year) : ""}${t.stores.length ? `<span class="hrow__store">${esc(t.stores.map((n) => L.stores?.[n]?.label || n).join(", "))}</span>` : ""}</span>
          <span class="hrow__miss">${esc(plural(t.links.length, "broken link"))}${seasons.length ? ` in ${seasons.map((n) => "S" + String(n).padStart(2, "0")).join(", ")}` : ""}</span>
          <span class="hrow__sub">Not in Plex${good ? ` · ${plural(good, "link")} with a working copy beside ${good === 1 ? "it" : "them"}` : ""}</span>
        </span><svg class="ico ep__chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></summary>
        <ul class="hrow__links">${t.links.map((x) => `<li>${esc(baseName(x.path))}<span class="muted">→ ${esc(x.target || "")}</span></li>`).join("")}</ul></details>`;
    }).join("");
  }
  // ── Health: bulk fix of titles that keep a good copy ───────────────
  const BULK = {
    good: { field: "with_good_copy", icon: "⚠️", label: "with Good Copy", name: "Good Copy" },
    last: { field: "only_copy", icon: "☠️", label: "with Last Copy", name: "Last Copy" },
    orphan: { icon: "👻", label: "Not in Plex", name: "Not in Plex" },
  };
  let bulkMode = "good";
  function bulkEligible(mode = bulkMode) {
    const L = health.latest, f = BULK[mode].field;
    if (mode === "orphan") return (L?.orphans || []).filter((t) => health.filter === "all" || t.library === health.filter);
    return (L?.rows || []).filter((r) => r[f] && (health.filter === "all" || r.library === health.filter));
  }
  function openBulk(mode) {
    bulkMode = mode;
    const rows = bulkEligible(mode);
    if (!rows.length) return;
    const last = mode === "last", orphan = mode === "orphan";
    const other = rows.reduce((a, r) => a + ((last ? r.with_good_copy : r.only_copy) || 0), 0);
    const leaving = rows.reduce((a, r) => a + (r.only_copy || 0), 0);
    $("#bk-title").textContent = `${BULK[mode].icon} Fix ${plural(rows.length, "title")} ${BULK[mode].label}?`;
    const tag = $("#bk-mode");
    tag.textContent = state.dryRun ? "DRY RUN" : "LIVE";
    tag.className = "tag " + (state.dryRun ? "tag--dry" : "tag--live");
    const tail = " It runs in the background, one title at a time; you can leave this screen.";
    $("#bk-lede").textContent = orphan
      ? "Plex already dropped these files; only the broken links are left on disk. Each link is checked again, then the "
        + "link itself is deleted. Real files are never touched. Radarr/Sonarr only searches for what has no other working copy in its folder." + tail
      : last
      ? "Each title is checked again, then the missing files that are the LAST copy Plex has are removed. "
        + "Those movies and episodes leave your library, with their watch history. "
        + (other ? `${plural(other, "episode")} with a good copy ${other === 1 ? "is" : "are"} left for the ⚠️ button.` : "") + tail
      : "Each title is checked again and fixed as if you'd tapped Fix automatically, but only files whose episode or "
        + "movie still has a good copy are removed, so nothing leaves Plex."
        + (other ? ` ${plural(other, "episode")} that would lose ${other === 1 ? "its" : "their"} only copy ${other === 1 ? "is" : "are"} left for the ☠️ button.` : "") + tail;
    const show = rows.slice(0, 8);
    const count = (r) => orphan ? plural(r.links.length, "link") : r.type === "movie" ? "movie" : plural(last ? r.only_copy : r.with_good_copy, "episode");
    $("#bk-list").innerHTML = show.map((r) => `<li><span>${esc(r.title)}</span><span class="muted">${esc(r.library)} · ${count(r)}</span></li>`).join("")
      + (rows.length > show.length ? `<li class="muted">and ${rows.length - show.length} more</li>` : "");
    const arrs = [...new Set(rows.map((r) => (r.type === "movie" ? "Radarr" : "Sonarr")))].sort();
    $("#bk-redownload-title").textContent = `Re-download with ${arrs.join(" and ")}`;
    $("#bk-refresh").dataset.arr = arrs.join(" and ");
    $("#bk-redownload-row").hidden = searchMode === "off";
    $("#bk-redownload").checked = searchMode !== "off" && state.settings.redownload_default;
    initRefresh("bk", arrs.join(" and "));
    const ack = $("#bk-ack");
    $("#bk-ack-row").hidden = !last;
    ack.checked = false;
    $("#bk-ack-text").textContent = `I understand ${plural(leaving, "movie or episode", "movies and episodes")} will leave Plex${state.dryRun ? " (Dry Run: nothing is removed)" : ""}.`;
    const suspect = Object.entries(health.latest?.stores || {}).filter(([, o]) => o.suspect).map(([n]) => n);
    bulkSuspects = [...new Set(rows.flatMap((r) => (r.stores || []).filter((n) => suspect.includes(n))))];
    const labels = bulkSuspects.map((n) => health.latest.stores[n].label);
    $("#bk-ack2-row").hidden = !bulkSuspects.length;
    $("#bk-ack2").checked = false;
    $("#bk-ack2-text").textContent = `I've checked ${labels.join(" and ")} ${labels.length === 1 ? "is" : "are"} working: an unusually large share of ${labels.length === 1 ? "its" : "their"} links look missing.`;
    const go = $("#bk-go");
    go.disabled = last || bulkSuspects.length > 0;
    go.textContent = state.dryRun ? `Dry Run (${rows.length})` : `Fix ${plural(rows.length, "title")}`;
    go.className = "btn " + (state.dryRun ? "btn--primary" : "btn--danger");
    $("#bulk-dialog").showModal();
  }
  $("#btn-bulk").addEventListener("click", () => openBulk("good"));
  $("#btn-bulk-last").addEventListener("click", () => openBulk("last"));
  $("#btn-bulk-orphan").addEventListener("click", () => openBulk("orphan"));
  let bulkSuspects = [];
  const bulkAcksOk = () => ($("#bk-ack-row").hidden || $("#bk-ack").checked) && ($("#bk-ack2-row").hidden || $("#bk-ack2").checked);
  $("#bk-ack").addEventListener("change", () => { $("#bk-go").disabled = !bulkAcksOk(); });
  $("#bk-ack2").addEventListener("change", () => { $("#bk-go").disabled = !bulkAcksOk(); });
  $("#bk-cancel").addEventListener("click", () => $("#bulk-dialog").close());
  $("#bulk-dialog").addEventListener("click", (e) => { if (e.target.id === "bulk-dialog") $("#bulk-dialog").close(); });
  $("#bk-go").addEventListener("click", async () => {
    const rows = bulkEligible();
    $("#bk-go").disabled = true;
    try {
      const r = await api("/api/health/fix", {
        titles: rows.map((x) => bulkMode === "orphan" ? { library: x.library, folder: x.folder } : { library: x.library, rating_key: x.rating_key }),
        mode: bulkMode, acknowledge_last_versions: bulkMode === "last" && $("#bk-ack").checked,
        acknowledge_stores: $("#bk-ack2").checked ? bulkSuspects : [],
        confirmed: true, dry_run: state.dryRun,
        redownload: !$("#bk-redownload-row").hidden && $("#bk-redownload").checked,
        refresh: $("#bk-refresh").checked,
        background: $("#bk-bg").checked,
      });
      $("#bulk-dialog").close();
      followBulk(r.job_id, r.titles, r.dry_run);
      requestAnimationFrame(() => $("#health-bulk").scrollIntoView({ block: "start", behavior: "smooth" }));
    } catch (e) { toast(e.message, true); $("#bk-go").disabled = false; }
  });
  $("#btn-bulk-stop").addEventListener("click", async () => {
    $("#btn-bulk-stop").disabled = true;
    try { await api("/api/cancel", {}); toast("Stopping after the current title."); } catch (e) { toast(e.message, true); }
  });
  $("#btn-bulk-close").addEventListener("click", () => { $("#health-bulk").hidden = true; renderHealthResults(); });

  function drawBulkCurrent() {
    if (!bulkView.title) return;
    $("#bulk-current").textContent = bulkView.title + (bulkView.text ? ` · ${bulkView.text}` : "") + elapsed(bulkView.since);
  }
  function followBulk(jobId, total, dryRun) {
    health.following = jobId;
    $("#health-bulk").hidden = false;
    $("#btn-bulk").hidden = $("#btn-bulk-last").hidden = $("#btn-bulk-orphan").hidden = $("#bulk-row").hidden = true;
    $("#btn-scan").disabled = true;
    $("#btn-bulk-stop").hidden = false;
    $("#btn-bulk-stop").disabled = false;
    $("#btn-bulk-close").hidden = true;
    $("#bulk-head").textContent = dryRun ? "Dry Run…" : "Fixing titles…";
    let runMode = bulkMode, runTitles = [];
    const draw = (ev) => {
      if (ev.mode) runMode = ev.mode;
      const pct = ev.total ? Math.round((ev.done / ev.total) * 100) : 0;
      $("#bulk-fill").style.width = pct + "%";
      $("#bulk-count").textContent = `${ev.done} of ${ev.total}`;
      $("#bulk-togo").textContent = ev.total - ev.done ? `${ev.total - ev.done} to go` : "";
      bulkView.title = ev.phase === "working" ? `${ev.title} · ${ev.library}` : "";
      bulkView.text = ""; bulkView.since = ev.phase === "working" ? Date.now() : null;
      $("#bulk-current").textContent = ev.phase === "arr" ? `Asking ${ev.arr_name || "Radarr/Sonarr"}…`
        : ev.phase === "working" ? bulkView.title : (ev.done >= ev.total ? "All titles done" : "");
      const bits = [`${plural(ev.removed, runMode === "orphan" ? "broken link" : "file")} ${dryRun ? "would be removed" : "removed"}`];
      if (ev.skipped) bits.push(`${ev.skipped} left alone after re-checking`);
      if (ev.left_other) bits.push(ev.mode === "last"
        ? `${plural(ev.left_other, "file")} with a good copy left for ⚠️`
        : `${plural(ev.left_other, "only copy", "only copies")} left for ☠️`);
      if (ev.errors) bits.push(`${plural(ev.errors, "error")}`);
      if (ev.timed_out && ev.timed_out.length) bits.push(`${plural(ev.timed_out.length, "title")} skipped, Plex didn't answer`);
      $("#bulk-stats").textContent = bits.join(" · ");
    };
    draw({ done: 0, total: total || 0, removed: 0, phase: "" });
    let lastSeq = 0, es = null, settled = false;
    const refreshList = async () => {
      try { const d = await api("/api/health"); health.latest = d.latest; renderHealthResults(); } catch (_) {}
    };
    const finish = async () => {
      if (settled) return;
      settled = true;
      if (es) es.close();
      health.following = null;
      health.finished.add(jobId);
      bulkView.title = ""; bulkView.since = null;
      $("#btn-bulk-stop").hidden = true;
      $("#btn-bulk-close").hidden = false;
      $("#btn-scan").disabled = false;
      // Back to the list straight away: it now holds only what this fix didn't touch (the other
      // button's titles included), with a note of what was done at the top.
      const head = $("#bulk-head").textContent;
      health.lastRun = {
        title: `${BULK[runMode]?.icon || ""} ${BULK[runMode]?.name || "Bulk"} fix: ${head.replace(/^(Finished|Stopped)/, (w) => w.toLowerCase())}`.trim(),
        text: $("#bulk-stats").textContent,
        titles: runTitles,
        warn: /stopped/i.test(head) || /error/i.test($("#bulk-stats").textContent),
      };
      $("#health-bulk").hidden = true;
      await refreshList();
      renderHealthResults();
      requestAnimationFrame(() => $("#health-results").scrollIntoView({ block: "start", behavior: "smooth" }));
    };
    const open = () => {
      es = new EventSource(`/api/events/${encodeURIComponent(jobId)}?after=${lastSeq}`);
      const track = (e) => { const n = parseInt(e.lastEventId, 10); if (!Number.isNaN(n)) lastSeq = n; };
      es.addEventListener("bulk_progress", (e) => {
        track(e);
        const ev = JSON.parse(e.data);
        if (dryRun !== ev.dry_run) { dryRun = ev.dry_run; $("#bulk-head").textContent = dryRun ? "Dry Run…" : "Fixing titles…"; }
        draw(ev);
        if (ev.phase === "done" && !dryRun) refreshList();     // watch fixed titles drop off
      });
      es.addEventListener("bulk_step", (e) => {
        track(e);
        const ev = JSON.parse(e.data);
        if (ev.state !== "active" || !bulkView.title) return;
        bulkView.text = ev.text || ""; bulkView.since = Date.now();
        drawBulkCurrent();
      });
      es.addEventListener("bulk_summary", (e) => {
        track(e);
        const s = JSON.parse(e.data);
        dryRun = s.dry_run;
        runTitles = (s.titles || []).map((t) => ({ ...t, dry_run: s.dry_run }));
        draw({ ...s, phase: "" });
        $("#bulk-head").textContent = s.stopped ? "Stopped" : (s.dry_run ? "Dry Run finished" : "Finished");
        const extra = [];
        if (!s.dry_run && s.fixed_titles) extra.push(`${plural(s.fixed_titles, "title")} fixed and off the list.`);
        if (s.timed_out && s.timed_out.length) extra.push(`Plex didn't answer in time for ${s.timed_out.join(", ")}; left alone, try ${s.timed_out.length === 1 ? "it" : "them"} individually later.`);
        if (s.stopped) extra.push(s.stopped);
        if (s.arr) extra.push(s.arr);
        if (extra.length) $("#bulk-stats").textContent += " · " + extra.join(" ");
      });
      es.addEventListener("log", track);
      es.addEventListener("done", (e) => { track(e); finish(); });
      es.onerror = () => {
        if (settled) return;
        es.close();
        const retry = async () => {
          if (settled) return;
          try {
            const st = await api("/api/status");
            if (!st.job || st.job.id !== jobId) { finish(); return; }
            open();
          } catch (_) { setTimeout(retry, 3000); }
        };
        setTimeout(retry, 2000);
      };
    };
    open();
  }

  $("#health-filter").addEventListener("click", (e) => {
    const b = e.target.closest("[data-hfilter]");
    if (b) { health.filter = b.dataset.hfilter; renderHealthResults(); }
  });
  $("#health-list").addEventListener("click", (e) => {
    const b = e.target.closest("[data-hkey]");
    if (b) { state.origin = "health"; navTo(`#item/${b.dataset.hkey}`); }
  });

  // ── Activity ───────────────────────────────────────────────────────
  let activityEntries = [];
  let activityFilter = "all";
  // quiet: keep what's on screen while fetching (refresh button / pull to refresh / returning to the app)
  let activityLoading = null;
  async function loadActivity(quiet = false) {
    if (activityLoading) return activityLoading;
    if (!quiet || !activityEntries.length) $("#activity-list").innerHTML = `<div class="empty">Loading…</div>`;
    const btn = $("#btn-act-refresh");
    btn.disabled = true; btn.querySelector(".ico").classList.add("spin");
    activityLoading = (async () => {
      try {
        activityEntries = (await api("/api/activity")).entries;
        renderActivity();
      } catch (e) {
        if (quiet && activityEntries.length) toast(e.message, true);
        else $("#activity-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
      } finally {
        btn.disabled = false; btn.querySelector(".ico").classList.remove("spin");
        activityLoading = null;
      }
    })();
    return activityLoading;
  }
  $("#btn-act-refresh").addEventListener("click", () => { loadActivity(true); loadQueue(); });

  // ── Radarr/Sonarr background queue (shown at the top of Activity) ──
  const Q_LABEL = { queued: "Waiting", running: "Running", done: "Done", attention: "Needs attention", failed: "Failed", cancelled: "Cancelled" };
  let queueTasks = [], queueOpenLog = null;
  function setQueueBadge(c) {
    const n = (c?.queued || 0) + (c?.running || 0);
    $$("[data-queue-badge]").forEach((b) => { b.hidden = !n; b.textContent = n ? String(n) : ""; });
  }
  async function loadQueue() {
    try {
      const d = await api("/api/queue");
      queueTasks = d.tasks || [];
      setQueueBadge(d.counts);
      if (lastStatus) lastStatus.queue = d.counts;
      renderQueue(d.counts);
    } catch (_) { /* leave as is */ }
  }
  function renderQueue(c) {
    const card = $("#queue-card");
    card.hidden = !queueTasks.length;
    if (!queueTasks.length) return;
    const parts = [c.running ? `${c.running} running` : "", c.queued ? `${c.queued} waiting` : "",
      c.attention ? `${c.attention} need${c.attention === 1 ? "s" : ""} attention` : "", c.failed ? `${c.failed} failed` : ""].filter(Boolean);
    $("#queue-count").textContent = parts.join(" · ") || "all done";
    $("#btn-queue-clear").hidden = !queueTasks.some((t) => t.status === "done" || t.status === "cancelled");
    $("#queue-list").innerHTML = queueTasks.slice(0, 40).map((t) => {
      const what = t.redownload ? "refresh and re-download" : "refresh";
      const eps = t.kind === "show" && t.episodes.length ? ` · ${plural(t.episodes.length, "episode")}` : "";
      const when = whenText(new Date(t.updated * 1000).toISOString());
      const acts = (t.status === "queued" ? `<button type="button" class="link-btn" data-qact="cancel" data-qid="${t.id}">Cancel</button>` : "")
        + (["failed", "cancelled", "attention"].includes(t.status) ? `<button type="button" class="link-btn" data-qact="retry" data-qid="${t.id}">Retry</button>` : "")
        + (["done", "failed", "attention"].includes(t.status) ? `<button type="button" class="link-btn" data-qlog="${t.id}">${queueOpenLog === t.id ? "Hide log" : "Log"}</button>` : "");
      return `<li class="qrow qrow--${t.status}">
        <span class="qrow__pill">${Q_LABEL[t.status] || t.status}</span>
        <span class="qrow__text"><span class="qrow__title">${esc(t.title)}</span>
          <span class="muted small">${esc(t.library || "")} · ${esc(t.arr || "")} ${what}${eps} · ${esc(when)}</span>
          ${t.note ? `<span class="small qrow__note">${esc(t.note)}</span>` : ""}
          ${queueOpenLog === t.id ? `<pre class="qrow__log" id="qlog-${t.id}">Loading…</pre>` : ""}</span>
        <span class="qrow__acts">${acts}</span></li>`;
    }).join("");
    if (queueOpenLog) api(`/api/queue/${queueOpenLog}/log`).then((d) => { const el = $(`#qlog-${queueOpenLog}`); if (el) el.textContent = d.log || "(no log)"; }).catch(() => {});
  }
  $("#queue-list").addEventListener("click", async (e) => {
    const a = e.target.closest("[data-qact]");
    const l = e.target.closest("[data-qlog]");
    if (l) { const id = Number(l.dataset.qlog); queueOpenLog = queueOpenLog === id ? null : id; renderQueue((await api("/api/queue")).counts); return; }
    if (!a) return;
    try { await api(`/api/queue/${a.dataset.qid}/${a.dataset.qact}`, {}); toast(a.dataset.qact === "retry" ? "Queued again." : "Cancelled."); }
    catch (err) { toast(err.message, true); }
    loadQueue();
  });
  $("#btn-queue-clear").addEventListener("click", async () => {
    try { await api("/api/queue/clear", {}); } catch (err) { toast(err.message, true); }
    loadQueue();
  });
  // Keep the badge (and the list, when Activity is open) current while work is waiting or running.
  setInterval(() => {
    const busy = (lastStatus?.queue?.queued || 0) + (lastStatus?.queue?.running || 0);
    const open = !$("#view-activity").hidden;
    if (document.visibilityState === "visible" && (open || busy || $$("[data-queue-badge]").some((b) => !b.hidden))) {
      loadQueue();
    }
  }, 5000);

  // Pull to refresh (touch). Only starts when the page is scrolled to the very top.
  (function pullToRefresh() {
    const ptr = $("#act-ptr"), label = $("#act-ptr-text");
    const THRESHOLD = 70, MAX = 96;
    let startY = null, dist = 0;
    const active = () => !$("#view-activity").hidden && !document.querySelector("dialog[open]");
    const reset = () => { ptr.classList.remove("is-pulling", "is-ready"); ptr.style.height = "0px"; dist = 0; startY = null; };
    document.addEventListener("touchstart", (e) => {
      if (!active() || window.scrollY > 0 || e.touches.length !== 1 || activityLoading) { startY = null; return; }
      startY = e.touches[0].clientY;
    }, { passive: true });
    document.addEventListener("touchmove", (e) => {
      if (startY === null) return;
      const dy = e.touches[0].clientY - startY;
      if (dy <= 0 || window.scrollY > 0) { if (dist) reset(); return; }
      dist = Math.min(MAX, dy * 0.5);
      ptr.classList.add("is-pulling");
      ptr.classList.toggle("is-ready", dist >= THRESHOLD * 0.6);
      ptr.style.height = `${dist}px`;
      label.textContent = dist >= THRESHOLD * 0.6 ? "Release to refresh" : "Pull to refresh";
    }, { passive: true });
    document.addEventListener("touchend", async () => {
      if (startY === null) return;
      const go = dist >= THRESHOLD * 0.6;
      ptr.classList.remove("is-pulling", "is-ready");
      if (!go) { reset(); return; }
      ptr.classList.add("is-loading");
      ptr.style.height = "44px";
      label.textContent = "Refreshing…";
      startY = null; dist = 0;
      await loadActivity(true);
      ptr.classList.remove("is-loading");
      reset();
    });
    document.addEventListener("touchcancel", reset);
  })();
  $$("#act-filters [data-filter]").forEach((b) => b.addEventListener("click", () => {
    activityFilter = b.dataset.filter;
    $$("#act-filters [data-filter]").forEach((x) => x.classList.toggle("is-on", x === b));
    renderActivity();
  }));

  const showName = (t) => (t || "").replace(/\s+S\d{2}E\d{2}.*$/, "");
  // One line per file: which episode, which library + version, what happened, and the part of the
  // file name that tells copies apart (same trimming as the episode cards).
  function resultText(f) {
    const r = f.plex_result || "";
    if (f.error) return `Failed: ${f.error}`;
    if (r === "deleted") return "Removed";
    if (r === "link removed (not in Plex)") return "Broken link removed (not in Plex)";
    if (r.startsWith("DRY")) return "Would remove";
    if (r.startsWith("skipped")) return `Left alone: ${r.replace(/^skipped:\s*/, "")}`;
    return r;
  }
  function activityLine(f) {
    const file = (f.part_paths || []).map(baseName)[0] || "";
    const tags = file ? midTrim(stripForActivity(file, f.item_title), 60) : "";
    const what = [f.library, f.version || null].filter(Boolean).join(" · ");
    const ep = (f.item_title || "").replace(/^(.*?)\s+(S\d{2}E\d{2})\s*/, "$2 ");
    return `<li><span class="act__ep">${esc(ep)}</span>${what ? ` <span class="act__ver">${esc(what)}</span>` : ""}
      <span class="act__res">${esc(resultText(f))}${tags ? ` · ${esc(tags)}` : ""}</span></li>`;
  }
  function stripForActivity(file, itemTitle) {
    const show = showName(itemTitle);
    const m = (itemTitle || "").match(/S(\d{2})E(\d{2})\s*(.*)$/);
    let n = file;
    const sep = "[\\s._-]*";
    if (show) n = n.replace(new RegExp(`^${reEsc(show).replace(/\\? /g, "[\\s._]")}${sep}(\\(?\\d{4}\\)?)?${sep}`, "i"), "");
    if (m) {
      n = n.replace(new RegExp(`^S0*${Number(m[1])}E0*${Number(m[2])}${sep}`, "i"), "");
      if (m[3]) n = n.replace(new RegExp(`^${reEsc(m[3]).replace(/\\? /g, "[\\s._]")}${sep}`, "i"), "");
    }
    n = n.trim().length >= 6 ? n.trim() : file;
    return n.replace(/\.(mkv|mp4|m4v|avi|ts|m2ts|mov|wmv|webm)$/i, "");
  }
  function batchSummary(entries) {
    const files = entries.filter((e) => e.plex_result !== "arr follow-up");
    const arr = entries.filter((e) => e.plex_result === "arr follow-up");
    const dry = files.length && files.every((e) => e.dry_run);
    const removedF = files.filter((e) => e.plex_result === "deleted" || e.plex_result === "link removed (not in Plex)");
    const wouldF = files.filter((e) => (e.plex_result || "").startsWith("DRY"));
    const skipped = files.filter((e) => (e.plex_result || "").startsWith("skipped")).length;
    const errors = files.filter((e) => e.error).length;
    const kind = dry ? "dry" : removedF.length ? "removed" : "skipped";
    const names = [...new Set(files.map((e) => showName(e.item_title)).filter(Boolean))];
    const title = names.length > 1 ? `${names[0]} and ${plural(names.length - 1, "other")}` : (names[0] || "Removal");
    const byLib = (list) => {
      const counts = {};
      list.forEach((e) => { const k = e.library || "?"; counts[k] = (counts[k] || 0) + 1; });
      const libs = Object.keys(counts);
      return libs.length > 1 || (libs.length === 1 && libs[0] !== "?")
        ? ` (${libs.map((l) => `${counts[l]} from ${l}`).join(", ")})` : "";
    };
    const bits = [];
    if (dry) bits.push(`Dry Run: would remove ${plural(wouldF.length, "missing file")}${byLib(wouldF)}.`);
    else if (removedF.length) bits.push(`Removed ${plural(removedF.length, "missing file")}${byLib(removedF)}.`);
    if (skipped) bits.push(`Left ${plural(skipped, "file")} alone after re-checking.`);
    if (errors) bits.push(`${plural(errors, "error")}.`);
    [...new Set(arr.map((a) => a.arr_action).filter(Boolean))].forEach((t) => bits.push(t + "."));
    files.sort((a, b) => (a.item_title || "").localeCompare(b.item_title || "", undefined, { numeric: true })
      || (a.library || "").localeCompare(b.library || ""));
    return { kind, title, detail: bits.join(" "), files, ts: entries[0].ts,
             count: dry ? wouldF.length : removedF.length || skipped };
  }
  function dayLabel(d) {
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const day = new Date(d); day.setHours(0, 0, 0, 0);
    const diff = Math.round((today - day) / 86400000);
    if (diff === 0) return "TODAY";
    if (diff === 1) return "YESTERDAY";
    return d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" }).toUpperCase();
  }
  function renderActivity() {
    const batches = new Map();
    activityEntries.forEach((e) => { if (!batches.has(e.batch_id)) batches.set(e.batch_id, []); batches.get(e.batch_id).push(e); });
    const list = [...batches.values()].map(batchSummary).filter((b) => activityFilter === "all" || b.kind === activityFilter);
    if (!list.length) { $("#activity-list").innerHTML = `<div class="empty">No activity yet.</div>`; return; }
    let lastDay = null, html = "";
    list.forEach((b) => {
      const d = new Date(b.ts);
      const label = dayLabel(d);
      if (label !== lastDay) { html += `<span class="day">${label}</span>`; lastDay = label; }
      const glyph = b.kind === "skipped" ? "!" : String(b.count);
      const lines = b.files.map(activityLine).join("");
      html += `<article class="act"><span class="act__icon act__icon--${b.kind}">${esc(glyph)}</span>
        <div class="act__body"><div class="act__top"><span class="act__title">${esc(b.title)}</span>
        <span class="act__time">${d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span></div>
        <span class="act__detail">${esc(b.detail)}</span>
        <details><summary>Details</summary><ul class="act__lines">${lines}</ul></details></div></article>`;
    });
    $("#activity-list").innerHTML = html;
  }
  $("#btn-export").addEventListener("click", () => {
    const cols = ["ts", "batch_id", "dry_run", "library", "item_title", "version", "rating_key", "media_id", "classification",
      "disk_action", "plex_result", "arr_action", "http_status", "error", "part_paths", "link_targets"];
    const q = (v) => `"${String(Array.isArray(v) ? v.join(" | ") : v ?? "").replace(/"/g, '""')}"`;
    const csv = [cols.join(",")].concat(activityEntries.map((e) => cols.map((c) => q(e[c])).join(","))).join("\n");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
    a.download = `pum-activity-${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });

  // ── Settings / status ──────────────────────────────────────────────
  let lastStatus = null;
  function plexLabel(s, ok) {
    const p = s?.plex || {};
    const who = p.name ? `${p.name}${p.version ? ` (Plex ${String(p.version).split("-")[0]})` : ""}` : "Plex";
    return ok ? `${who} · ${p.host || ""} · connected` : `${p.host || "Plex"} · offline${s?.connection_error ? ` · ${s.connection_error}` : ""}`;
  }
  function renderSettings() {
    const s = lastStatus;
    $("#set-plex").textContent = s ? (s.connected
      ? `Connected to ${s.plex?.name || "Plex"}${s.plex?.version ? ` (Plex ${String(s.plex.version).split("-")[0]})` : ""} at ${s.plex?.host || ""}`
      : `Offline · ${s.plex?.host || ""}${s.connection_error ? ` · ${s.connection_error}` : ""}`) : "…";
    $("#set-safety").textContent = s?.safety
      ? (s.safety.ok ? "Active · every link is checked against the store it points into" : `Removal disabled: ${s.safety.error}`)
      : "…";
    if (!$("#view-settings").hidden) loadStores();
  }
  const SOURCE_TEXT = {
    infinidysk_db: "InfiniDysk database (read-only)", webdav: "WebDAV listing (read-only)",
    scandir: "folder listing", retired: "retired: every link counts as broken",
  };
  let storesLoadedAt = 0;
  async function loadStores() {
    if (Date.now() - storesLoadedAt < 15000) return;
    storesLoadedAt = Date.now();
    try {
      const d = await api("/api/stores");
      $("#set-stores").innerHTML = d.stores.map((x) => `<li class="store">
        <span class="store__dot ${x.ok ? "store__dot--ok" : "store__dot--bad"}" aria-hidden="true"></span>
        <span class="store__text"><strong>${esc(x.label)}</strong> <span class="muted">${esc(x.prefix)}</span>
          <span class="muted small">${esc(SOURCE_TEXT[x.source] || x.source)}${x.url ? ` · ${esc(x.url)}` : ""}${x.ok ? "" : ` · <span class="bad">${esc(x.detail)}</span>`}</span></span></li>`).join("")
        || `<li class="muted">No stores configured.</li>`;
    } catch (e) { $("#set-stores").innerHTML = `<li class="muted">${esc(e.message)}</li>`; storesLoadedAt = 0; }
  }
  function applyConn(ok) {
    const pill = $("#conn-pill");
    pill.className = "pill " + (ok ? "pill--ok" : "pill--bad");
    $("#conn-text").textContent = ok ? "Plex connected" : "Plex offline";
    const label = plexLabel(lastStatus, ok) + (ok ? "" : " · tap to reconnect");
    pill.title = label;
    pill.setAttribute("aria-label", label);
  }
  async function refreshStatus() {
    try {
      lastStatus = await api("/api/status");
      applyConn(lastStatus.connected);
      setQueueBadge(lastStatus.queue);
      renderSettings();
      maybeAttach(lastStatus.job);
    } catch (_) {}
  }
  async function reconnect() {
    try { const r = await api("/api/reconnect", {}); toast(r.connected ? "Reconnected to Plex." : "Still can't reach Plex.", !r.connected); }
    catch (e) { toast(e.message, true); }
    refreshStatus();
  }
  $("#btn-reconnect").addEventListener("click", reconnect);

  async function loadSettings() {
    try { state.settings = { ...state.settings, ...(await api("/api/settings")).settings }; } catch (_) {}
    $("#redownload-default").checked = state.settings.redownload_default;
    $("#set-redownload-row").hidden = searchMode === "off";
    $("#refresh-default").checked = state.settings.refresh_after_removal;
    $("#bg-default").checked = state.settings.background_arr;
    $("#history-size").value = state.settings.search_history_size;
    $("#cache-hours").value = state.settings.library_cache_hours;
    syncHistoryBtn();
  }
  $("#history-size").addEventListener("change", async (e) => {
    const n = Math.max(0, Math.min(100, Math.round(Number(e.target.value) || 0)));
    e.target.value = n;
    try {
      state.settings = (await api("/api/settings", { search_history_size: n })).settings;
      await loadHistory();
      toast(n ? `Search history keeps the last ${plural(n, "search", "searches")}.` : "Search history is off.");
    } catch (err) { toast(err.message, true); }
  });
  $("#cache-hours").addEventListener("change", async (e) => {
    const n = Math.max(0, Math.min(168, Math.round(Number(e.target.value) || 0)));
    e.target.value = n;
    try {
      state.settings = (await api("/api/settings", { library_cache_hours: n })).settings;
      toast(n ? `The library list is re-read from Plex when it is ${n} h old, or when you tap refresh.`
              : "The library list is re-read from Plex every time Search opens.");
    } catch (err) { toast(err.message, true); }
  });
  $("#bg-default").addEventListener("change", async (e) => {
    const value = e.target.checked;
    try {
      state.settings = (await api("/api/settings", { background_arr: value })).settings;
      toast(value ? "Radarr/Sonarr steps will run in the background by default." : "Runs will wait for Radarr/Sonarr by default.");
    } catch (err) {
      e.target.checked = !value;
      toast(err.message, true);
    }
  });
  $("#refresh-default").addEventListener("change", async (e) => {
    const value = e.target.checked;
    try {
      state.settings = (await api("/api/settings", { refresh_after_removal: value })).settings;
      toast(value ? "Radarr/Sonarr will be refreshed after every removal." : "Radarr/Sonarr will only be contacted when re-download is on.");
    } catch (err) {
      e.target.checked = !value;
      toast(err.message, true);
    }
  });
  $("#redownload-default").addEventListener("change", async (e) => {
    const value = e.target.checked;
    try {
      state.settings = (await api("/api/settings", { redownload_default: value })).settings;
      toast(value ? "Re-download will be ticked by default." : "Re-download will be off by default.");
    } catch (err) {
      e.target.checked = !value;
      toast(err.message, true);
    }
  });
  // Connected: the pill opens Settings (full details live there; the hover title shows them too).
  // Offline: it retries the connection.
  $("#conn-pill").addEventListener("click", () => {
    if (lastStatus && !lastStatus.connected) reconnect(); else navTo("#settings");
  });

  // Follow a remove job this page did not start (reload, or iOS dropped the tab).
  let attaching = false;
  async function attachJob(job) {
    if (attaching || state.streamJobId === job.id) return;
    attaching = true;
    try {
      const labels = store.get(LABELS_KEY, {})[job.id] || { title: "", items: [], redownload: false, dryRun: false };
      beginProgress(job.id, labels);
      if (location.hash !== "#progress") navTo("#progress");
      const following = followJob(job.id, 0);
      attaching = false;
      await following;
    } finally { attaching = false; }
  }
  async function maybeAttach(job) {
    // Only a job that is still running takes over the screen; finished runs are in Activity.
    if (!job || job.kind !== "remove" || job.done || state.streamJobId) return;
    await attachJob(job);
  }
  // Landed on #progress with nothing in memory (page reloaded): show the job again, running or just
  // finished, instead of jumping to Search. No remove job at all -> Search, without a history entry.
  async function reattachProgress() {
    $("#prog-eyebrow").textContent = "";
    $("#prog-title").textContent = "Reconnecting…";
    $("#prog-items").innerHTML = "";
    $("#prog-summary").hidden = true;
    try {
      const st = await api("/api/status");
      lastStatus = st;
      if (state.progress || state.streamJobId) return;
      if (st.job && st.job.kind === "remove") { await attachJob(st.job); return; }
    } catch (_) { /* fall through */ }
    if (location.hash === "#progress" && !state.progress) history.replaceState({ pum: "#library", from: null }, "", "#library"), route();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    if (!$("#view-activity").hidden) loadActivity(true);   // back in the app: show what happened meanwhile
    if (state.resume && !state.stream && state.streamJobId) state.resume();
    else refreshStatus();
  });

  // ── Boot ───────────────────────────────────────────────────────────
  state.dryRun = store.get(DRY_RUN_KEY, appEl.dataset.defaultDryRun !== "false");
  state.sort = SORTS[store.get(SORT_KEY, "title-asc")] ? store.get(SORT_KEY, "title-asc") : "title-asc";
  syncSort();
  applyDryRun();
  renderTypeChips();
  if (!history.state?.pum) {
    const h = hereHash();
    if (h.startsWith("#item/")) {
      history.replaceState({ pum: "#library", from: null }, "", "#library");
      history.pushState({ pum: h, from: "#library" }, "", h);
    } else history.replaceState({ pum: h, from: null }, "", h);
  }
  route();
  refreshStatus();
  loadSettings();
  loadHistory();
})();
