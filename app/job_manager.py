"""Job manager: the bridge between the core logic and the web layer.

Version 3 retrofits the safety core (core/safety):

* **Check** (on request, per movie or show): one Plex request for the item and one for all its
  episodes (no ``checkFiles``), local ``lstat``/``readlink`` on the library symlinks, and an
  in-memory lookup of each link target in InfiniDysk's database (read-only). Nothing is stat-ed
  through the WebDAV/FUSE mount, which is what made the v2 scan slow.
* **Remove** (a job, streamed over SSE): the safety executor re-verifies each selected version
  with a fresh Plex ``checkFiles`` read plus the disk check, removes only the dangling symlink
  inside the library roots, then deletes only that Plex media version. Every step is written to
  the append-only audit log. Nothing under the InfiniDysk mount or appdata is ever written.
* **Radarr/Sonarr** follow-up (rescan, monitor, search) is carried over unchanged from v2 and runs
  after the removals; a failure there never undoes a removal.

Single worker process, single user, one operation at a time (as in the TUI).
"""

import os
import json
import posixpath
import re
from datetime import datetime, timezone
import time
import uuid
import zlib
import asyncio
import logging
import threading
from collections import deque
from typing import Dict, List, Optional, Any

from core.config import Config
from core.plex_handler import PlexHandler, PLEX_PRODUCT, _stable_client_id, identity_headers
from core.arr_handler import ArrHandler
from core.pushover import PushoverClient
from core.safety.audit import AuditEntry, AuditLog
from core.safety.classification import VersionClass
from core.safety.executor import BatchRequest, Executor, Selection
from core.safety.fs_guard import DiskState, FsGuard, PathMapper
from core.safety.inspector import check_item, merge_checks
from core.safety.scanner import ScanCancelled, rescan_title, row_after_removal, scan_section
from core.safety.plex_guard import PlexClient
from core.safety.stores import StoreRouter
from core.safety.target_index import (InfiniDyskDbIndex, ScandirIndex, TargetIndexError,
                                      WebDavIndex)
from app.version import __version__

logger = logging.getLogger("pum.jobs")

# Activity-log line -> container log level. The UI activity log and the container
# (stdout) log are the same stream of messages; LOG_LEVEL decides how much of it
# reaches the container log. Every job.log() line is mirrored to Python logging
# at a level chosen from its leading [TAG], so DEBUG shows everything the UI
# shows, while INFO shows high-level progress plus warnings and errors.
#
#   ERROR   : [ERROR]
#   WARNING : [WARN]
#   DEBUG   : per-item operational detail ([SCAN], [ARR], [ARR-LOOKUP],
#             [ARR-MONITOR], [ARR-SEARCH], [LIBRARY], [UPDATE], [WAIT],
#             [DRY-RUN...], [DELETING...], [INFO...], [PUSHOVER], [OK])
#   INFO    : everything else (job start/finish, phase headers, counts,
#             [CANCELLED])
_DEBUG_TAGS = (
    "[SCAN]", "[ARR]", "[ARR-LOOKUP]", "[ARR-MONITOR]", "[ARR-SEARCH]",
    "[LIBRARY]", "[UPDATE]", "[WAIT]", "[DRY-RUN", "[REMOVE", "[INFO",
    "[PUSHOVER]", "[OK]",
)


def _level_for_message(message: str) -> int:
    """Pick a container-log level from an activity-log line's leading tag."""
    m = message.lstrip()
    if m.startswith("[ERROR]"):
        return logging.ERROR
    if m.startswith("[WARN]"):
        return logging.WARNING
    if any(m.startswith(tag) for tag in _DEBUG_TAGS):
        return logging.DEBUG
    return logging.INFO


class Job:
    """A single long-running operation, decoupled from any browser connection.

    Every event (log line, result, done) is recorded with a monotonically
    increasing sequence number and fanned out to zero or more live SSE
    subscribers. A client whose connection drops (e.g. iOS Safari suspending a
    backgrounded page) reconnects with the last sequence number it saw and gets
    exactly the events it missed. A brand-new page can attach with after=0 and
    replay the whole job. The job itself never depends on anyone listening.
    """

    # Log lines retained for replay. Result and done events are never dropped.
    MAX_LOG_HISTORY = 20000

    def __init__(self, job_id: str, kind: str):
        self.id = job_id
        self.kind = kind                      # "scan" | "purge" | "arr_search" | "auto"
        self.done = False
        self.cancelled = False
        self.created_at = time.time()
        self.finished_at: Optional[float] = None
        self._loop = asyncio.get_running_loop()
        # Guards seq/history/pending/subscribers: core code logs from
        # asyncio.to_thread workers as well as from the loop.
        self._lock = threading.Lock()
        self._seq = 0
        self._logs: deque = deque(maxlen=self.MAX_LOG_HISTORY)
        self._milestones: List[dict] = []
        self._pending: List[dict] = []
        self._flush_scheduled = False
        # Live subscriber queue -> highest seq already delivered to it.
        self._subscribers: Dict[asyncio.Queue, int] = {}

    def _on_loop(self) -> bool:
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _record(self, event: str, data: Any) -> None:
        """Thread-safe. The sequence number is assigned here, at call time, so
        history order always matches call order even when the call comes from
        a worker thread. Delivery to live subscribers happens on the loop (an
        asyncio.Queue is not thread-safe), in sequence order."""
        with self._lock:
            self._seq += 1
            msg = {"seq": self._seq, "event": event, "data": data}
            (self._logs if event == "log" else self._milestones).append(msg)
            self._pending.append(msg)
            schedule = not self._flush_scheduled
            self._flush_scheduled = True
        if schedule:
            if self._on_loop():
                self._loop.call_soon(self._flush)
            else:
                self._loop.call_soon_threadsafe(self._flush)

    def _flush(self) -> None:
        """Deliver pending events to live subscribers. Runs on the loop."""
        with self._lock:
            batch, self._pending = self._pending, []
            self._flush_scheduled = False
            for q, last in list(self._subscribers.items()):
                for m in batch:
                    if m["seq"] > last:
                        q.put_nowait(m)
                        last = m["seq"]
                self._subscribers[q] = last

    def subscribe(self, after: int = 0) -> asyncio.Queue:
        """Return a queue pre-loaded with every retained event whose seq > after,
        then fed live with no gaps or duplicates. Call from the loop, and call
        unsubscribe() when the stream ends."""
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            backlog = [m for m in self._logs if m["seq"] > after]
            backlog += [m for m in self._milestones if m["seq"] > after]
            backlog.sort(key=lambda m: m["seq"])
            for m in backlog:
                q.put_nowait(m)
            self._subscribers[q] = backlog[-1]["seq"] if backlog else after
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.pop(q, None)

    def mark_done(self) -> None:
        self.done = True
        self.finished_at = time.time()
        self._record("done", {"kind": self.kind})

    async def emit(self, event: str, data: Any) -> None:
        self._record(event, data)

    def log(self, message: str) -> None:
        """Synchronous log hook passed to core as ``log_callback``.

        Two destinations from one call:
          * the SSE queue -> the browser's Activity Log (always, unfiltered), and
          * Python logging -> the container/stdout log, at a level derived from
            the message's [TAG] so LOG_LEVEL controls how much appears there.

        Core methods call this from inside ``asyncio.to_thread`` or the event
        loop; ``_record`` handles both without blocking.
        """
        self._record("log", message)
        # Mirror to the container log, gated by LOG_LEVEL via the level mapping.
        logger.log(_level_for_message(message), "[%s] %s", self.kind, message)


class JobManager:
    """Owns the Plex connection, the library cache, the safety core and operation orchestration."""

    def __init__(self, config: Config):
        self.config = config
        self.plex: Optional[PlexHandler] = None
        self.arr = ArrHandler(config.arr_config, config.library_mappings)
        self.pushover = PushoverClient(
            config.pushover_user_key, config.pushover_app_token
        )

        # Connection / load state
        self.connected = False
        self.connection_error: Optional[str] = None

        # Library list cache ({"movie": payload, "show": payload}), also kept in /config so it survives
        # restarts. See load_libraries.
        self._library_cache: Dict[str, Optional[dict]] = {"movie": None, "show": None}
        self._library_locks: Dict[str, asyncio.Lock] = {}

        # ARR purge tracking (shape used by the carried-over v2 ARR flow)
        self.purged_items: Dict[str, list] = {}
        self._rescan_commands: Dict[str, int] = {}

        # Safety core. Constructing the guard validates the configuration: library roots that
        # overlap the InfiniDysk mount or appdata raise UnsafeConfiguration and the app refuses to
        # start removing anything.
        self.safety_error: Optional[str] = None
        self.mapper = PathMapper(config.path_pairs)
        try:
            os.makedirs(os.path.dirname(config.audit_db) or ".", exist_ok=True)
            self.audit = AuditLog(config.audit_db)
        except Exception as e:  # pragma: no cover - environment specific
            self.audit = None
            self.safety_error = f"Audit log unavailable at {config.audit_db}: {e}"
        try:
            FsGuard(config.library_roots, self.mapper, _NullIndex(), forbidden=config.protected_paths)
            StoreRouter.from_specs(config.target_stores)        # validates prefixes (no overlaps, not /)
        except Exception as e:
            self.safety_error = str(e)
        self._guarded: Optional[PlexClient] = None
        from app.arr_queue import ArrQueue
        self.arr_queue = ArrQueue(os.path.join(os.path.dirname(config.audit_db) or ".", "arr-queue.db"))

        # Concurrency guard
        self._active_job: Optional[Job] = None
        self._jobs: Dict[str, Job] = {}

    # ── Connection ────────────────────────────────────────────────────

    async def connect(self) -> bool:
        """Connect to Plex. Safe to call repeatedly."""
        if self.connected:
            return True
        try:
            self.plex = await asyncio.to_thread(
                PlexHandler,
                self.config.plex_url,
                self.config.plex_token,
                self.config.plex_timeout,
                True, 5, False,  # v2 scan options; unused since v3 (checks go through core/safety)
                __version__,
                self.config.app_name,
            )
            self.connected = True
            self.connection_error = None
            logger.info("Connected to Plex at %s", self.config.plex_url)
            return True
        except Exception as e:
            self.connected = False
            self.connection_error = str(e)
            logger.error("Plex connection failed: %s", e)
            return False

    async def reconnect(self) -> bool:
        """Force a fresh Plex connection attempt, even if we currently believe we
        are connected. Used by the UI's reconnect button after the Plex server
        has gone down and come back. Drops the stale handle and re-attempts.
        """
        self.connected = False
        self.plex = None
        self.connection_error = None
        return await self.connect()

    async def check_connection(self) -> bool:
        """Verify the Plex server is actually reachable right now, updating
        ``connected``/``connection_error`` to reflect reality. This catches a
        server that has gone down since we connected (a stale handle can still
        look 'connected'). Never raises.
        """
        if not self.plex:
            self.connected = False
            return False
        alive = await asyncio.to_thread(self.plex.ping)
        self.connected = alive
        if not alive and not self.connection_error:
            self.connection_error = "Plex server is not responding."
        elif alive:
            self.connection_error = None
        return alive

    # ── Library loading ───────────────────────────────────────────────

    async def load_libraries(self, media_type: str, force: bool = False) -> dict:
        """The movie or show list for the Search grid. media_type is 'movie' or 'show'.

        Reading every title from Plex takes a while on big libraries, so the list is cached in memory
        and in /config/library-cache-<type>.json, shared by every device and kept across restarts.
        It is read from Plex again when: force=True (the refresh button), the cache is older than the
        "library_cache_hours" setting (default 24; 0 = always read from Plex), or the configured
        library names changed. Titles that leave Plex through this app are dropped from it straight away.
        The list only feeds the grid; every check and removal still reads Plex fresh."""
        lock = self._library_locks.setdefault(media_type, asyncio.Lock())
        async with lock:    # two devices opening Search at once share one Plex read
            allowed = sorted(self.config.movie_libraries if media_type == "movie" else self.config.tv_libraries)
            if not force:
                cached = self._library_cache.get(media_type) or self._read_library_cache(media_type)
                if cached and self._library_cache_fresh(cached, allowed):
                    self._library_cache[media_type] = cached
                    return self._library_payload(cached, from_cache=True)
            result = await self._read_libraries_from_plex(media_type, allowed)
            if not result.get("ok"):
                return result
            self._library_cache[media_type] = result
            self._write_library_cache(media_type, result)
            return self._library_payload(result, from_cache=False)

    async def _read_libraries_from_plex(self, media_type: str, allowed: List[str]) -> dict:
        if not self.connected and not await self.connect():
            return {"ok": False, "error": self.connection_error or "Not connected to Plex"}
        try:
            sections, excluded = await asyncio.to_thread(
                self.plex.get_library_sections, media_type, list(allowed)
            )
        except Exception as e:
            return {"ok": False, "error": f"Failed to query Plex libraries: {e}"}
        if not sections:
            return {"ok": False, "error": f"No library sections found for type '{media_type}'."}

        items: List[dict] = []
        for section in sections:
            try:
                section_items = await asyncio.to_thread(_section_items, section, media_type)
            except Exception as e:
                return {"ok": False, "error": f"Failed to load items from '{section.title}': {e}"}
            rows = [library_item(obj, section.title, media_type) for obj in section_items]
            if media_type == "show":
                try:
                    dates = await asyncio.to_thread(_recent_episode_dates, section)
                except Exception as e:      # the grid still works; only this sort falls back
                    logger.warning("could not read recent episodes for '%s' (%s)", section.title, e)
                    dates = {}
                apply_last_episode_dates(rows, dates)
            items.extend(rows)
        items.sort(key=lambda x: x["sort_key"])
        return {
            "ok": True,
            "schema": LIBRARY_CACHE_SCHEMA,
            "media_type": media_type,
            "allowed": list(allowed),
            "cached_at": time.time(),
            "excluded": excluded,
            "sections": [s.title for s in sections],
            "items": items,
        }

    def _library_cache_path(self, media_type: str) -> str:
        return os.path.join(os.path.dirname(self.config.audit_db) or ".", f"library-cache-{media_type}.json")

    def _library_cache_fresh(self, cached: dict, allowed: List[str]) -> bool:
        hours = self.get_settings().get("library_cache_hours", 24)
        if hours <= 0 or cached.get("allowed") != list(allowed):
            return False
        if cached.get("schema") != LIBRARY_CACHE_SCHEMA:     # older list without newer fields
            return False
        age = time.time() - float(cached.get("cached_at") or 0)
        return 0 <= age < hours * 3600

    @staticmethod
    def _library_payload(cached: dict, from_cache: bool) -> dict:
        items = cached.get("items") or []
        return {"ok": True, "excluded": cached.get("excluded") or [], "sections": cached.get("sections") or [],
                "count": len(items), "items": items, "cached_at": cached.get("cached_at"),
                "from_cache": from_cache}

    def _read_library_cache(self, media_type: str) -> Optional[dict]:
        try:
            with open(self._library_cache_path(media_type), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("ok") and isinstance(data.get("items"), list):
                return data
        except FileNotFoundError:
            pass
        except Exception as e:  # unreadable: read Plex again, never fail the page
            logger.warning("library cache for %s unreadable (%s); reading Plex", media_type, e)
        return None

    def _write_library_cache(self, media_type: str, data: dict) -> None:
        path = self._library_cache_path(media_type)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("could not save the library cache (%s)", e)

    def library_cache_status(self) -> dict:
        out = {}
        for t in ("show", "movie"):
            c = self._library_cache.get(t) or self._read_library_cache(t)
            allowed = sorted(self.config.movie_libraries if t == "movie" else self.config.tv_libraries)
            out[t] = ({"cached_at": c.get("cached_at"), "count": len(c.get("items") or []),
                       "fresh": self._library_cache_fresh(c, allowed)} if c else None)
        return out

    def clear_library_cache(self) -> None:
        for t in ("show", "movie"):
            self._library_cache[t] = None
            try:
                os.remove(self._library_cache_path(t))
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("could not remove the library cache (%s)", e)

    async def _prune_library_cache(self, job: "Job", removed: list) -> None:
        """After a live removal: titles (movies, or whole shows) that are no longer in Plex are dropped
        from the cached Search list, so the grid doesn't offer something that's gone. Titles still in
        Plex, and any title Plex couldn't be asked about, are left as they are."""
        tops = set()
        for o in removed:
            it = o.item
            if it is not None:
                tops.add(int(it.grandparent_rating_key or it.rating_key) if it.type == "episode" else int(it.rating_key))
        if not tops or not any(self._library_cache.get(t) for t in ("show", "movie")):
            return

        def _gone():
            out = set()
            plex = self.guarded_plex()
            for rk in tops:
                try:
                    plex.item(rk, check_files=False)
                except LookupError:
                    out.add(str(rk))
                except Exception as e:  # noqa: BLE001
                    resp = getattr(e, "response", None)
                    if getattr(resp, "status_code", None) == 404:
                        out.add(str(rk))
            return out

        try:
            gone = await asyncio.to_thread(_gone)
        except Exception as e:  # noqa: BLE001
            job.log(f"[LIBRARY] Could not update the Search list: {e}")
            return
        if not gone:
            return
        for t in ("show", "movie"):
            c = self._library_cache.get(t)
            if not c:
                continue
            before = len(c["items"])
            c["items"] = [it for it in c["items"] if str(it.get("id")) not in gone]
            if len(c["items"]) != before:
                self._write_library_cache(t, c)
                job.log(f"[LIBRARY] {before - len(c['items'])} title(s) left Plex; removed from the Search list.")

    # ── Safety core plumbing ──────────────────────────────────────────

    def guarded_plex(self) -> PlexClient:
        """httpx client with the transport allow-list (GET + single-version DELETE only)."""
        if self._guarded is None:
            self._guarded = PlexClient(
                self.config.plex_url, self.config.plex_token,
                _stable_client_id(PLEX_PRODUCT), timeout=self.config.plex_timeout,
                product=PLEX_PRODUCT, identity=identity_headers(self.config.app_name, __version__))
        return self._guarded

    def target_index(self) -> StoreRouter:
        """Fresh router over every configured store (InfiniDysk DB, WebDAV, local folders, retired).
        Each check / batch / scan gets its own, so store health is evaluated once per operation."""
        return StoreRouter.from_specs(self.config.target_stores)

    def stores_status(self) -> List[dict]:
        return self.target_index().status()

    def fs_guard(self, index=None) -> FsGuard:
        return FsGuard(self.config.library_roots, self.mapper, index or self.target_index(),
                       forbidden=self.config.protected_paths)

    def storage_ok(self, index) -> tuple:
        """Refuse to act when storage looks wrong: unreadable library roots or an untrustworthy index."""
        for root in self.config.library_roots:
            try:
                with os.scandir(root) as it:
                    next(it, None)
            except OSError as e:
                return False, f"library folder {root} is not readable ({e.strerror or e})"
        # Store health (InfiniDysk trust, WebDAV reachable, local folder present) is checked per store by
        # the router: an unhealthy store only blocks its own links ("Can't verify"), not the batch.
        return True, ""

    # ── App settings (shared by every device; stored beside the audit log) ──

    SETTINGS_DEFAULTS = {"redownload_default": True}

    def _settings_path(self) -> str:
        return os.path.join(os.path.dirname(self.config.audit_db) or ".", "settings.json")

    def _settings_defaults(self) -> dict:
        # refresh_after_removal starts from REFRESH_ARR_AFTER_PURGE (default true); the Settings page
        # then overrides it for every device.
        return {**self.SETTINGS_DEFAULTS, "refresh_after_removal": bool(self.config.refresh_arr_after_purge),
                "background_arr": True, "search_history_size": 20, "library_cache_hours": 24}

    def get_settings(self) -> dict:
        defaults = self._settings_defaults()
        settings = dict(defaults)
        try:
            with open(self._settings_path(), encoding="utf-8") as f:
                stored = json.load(f)
            settings.update({k: v for k, v in stored.items() if k in defaults})
        except FileNotFoundError:
            pass
        except Exception as e:  # unreadable file: fall back to defaults, never fail the page
            logger.warning("settings.json unreadable (%s); using defaults", e)
        return settings

    def update_settings(self, changes: dict) -> dict:
        settings = self.get_settings()
        for key, default in self._settings_defaults().items():
            if key in changes:
                v = changes[key]
                if not isinstance(v, type(default)) or (isinstance(default, int) and isinstance(v, bool)
                                                         and not isinstance(default, bool)):
                    raise ValueError(f"{key} must be {type(default).__name__}")
                if key == "search_history_size" and not 0 <= v <= 100:
                    raise ValueError("search_history_size must be between 0 and 100")
                if key == "library_cache_hours" and not 0 <= v <= 168:
                    raise ValueError("library_cache_hours must be between 0 and 168")
                settings[key] = v
        path = self._settings_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        os.replace(tmp, path)  # atomic
        return settings

    # ── Search history (shared by every device; kept beside the settings) ──
    def _history_path(self) -> str:
        return os.path.join(os.path.dirname(self.config.audit_db) or ".", "search-history.json")

    def search_history(self) -> List[str]:
        try:
            with open(self._history_path(), encoding="utf-8") as f:
                items = json.load(f)
            items = [str(x) for x in items if isinstance(x, str) and x.strip()]
        except FileNotFoundError:
            items = []
        except Exception as e:
            logger.warning("search-history.json unreadable (%s)", e)
            items = []
        return items[: self.get_settings()["search_history_size"]]

    def _save_history(self, items: List[str]) -> None:
        path = self._history_path()
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)

    def add_search(self, query: str) -> List[str]:
        """Most recent first; the same text (ignoring case and spacing) is moved to the top, not repeated."""
        q = " ".join(str(query or "").split())[:200]
        size = self.get_settings()["search_history_size"]
        if not q or size <= 0:
            return self.search_history()
        items = [x for x in self.search_history() if x.casefold() != q.casefold()]
        items = [q, *items][:size]
        self._save_history(items)
        return items

    def remove_search(self, query: str) -> List[str]:
        items = [x for x in self.search_history() if x.casefold() != str(query or "").casefold()]
        self._save_history(items)
        return items

    def clear_search_history(self) -> List[str]:
        self._save_history([])
        return []

    def plex_info(self) -> dict:
        """Server identity for the connection pill and Settings (no secrets)."""
        info = {"url": self.config.plex_url, "host": self.config.plex_url.split("//")[-1].rstrip("/"),
                "name": None, "version": None}
        if self.plex is not None:
            try:
                info["name"] = getattr(self.plex.server, "friendlyName", None)
                info["version"] = getattr(self.plex.server, "version", None)
            except Exception:
                pass
        return info

    def safety_status(self) -> dict:
        return {"ok": self.safety_error is None, "error": self.safety_error,
                "source": self.config.target_source,
                "stores": [{"name": s.name, "prefix": s.prefix, "source": s.source} for s in self.config.target_stores]}

    # ── Check (on request, one movie or show) ─────────────────────────

    MAX_CHECK_ITEMS = 4
    MAX_ENTRIES = 8          # requested keys plus other Plex entries of the same title (editions)

    @staticmethod
    def _with_siblings(plex: PlexClient, keys: List[int]) -> List[int]:
        """Add the other Plex entries of the same movie/show in the same library (same plex:// guid;
        Plex keeps {edition-…} files as separate entries), so a broken entry is judged next to the
        edition that still plays instead of looking like the last copy."""
        out = list(keys)
        for rk in keys:
            try:
                top = plex.item(rk, check_files=False)
                kind = {"movie": 1, "show": 2}.get(top.type)
                sibs = plex.same_guid(top.library_section_id, top.guid, kind) if kind else []
            except Exception as e:  # noqa: BLE001 - siblings are an aid, never required
                logger.info("sibling lookup for %s failed: %s", rk, e)
                continue
            for k in sibs:
                if k not in out and len(out) < JobManager.MAX_ENTRIES:
                    out.append(k)
        return out

    @staticmethod
    def _covered_map(check: dict, picked) -> Dict[int, List[int]]:
        """For picked versions whose entry would lose every version: other entries in the same
        library (same merged movie/episode) that keep a playable version. The executor re-verifies."""
        chosen = {(s.rating_key, s.media_id) for s in picked}
        out: Dict[int, List[int]] = {}
        for season in check.get("seasons", []):
            for ep in season["episodes"]:
                vs = ep["versions"]
                for rk in {int(v["rating_key"]) for v in vs}:
                    mine = [v for v in vs if int(v["rating_key"]) == rk]
                    if not all((rk, int(v["media_id"])) in chosen for v in mine):
                        continue
                    lib = mine[0].get("library")
                    sibs = sorted({int(v["rating_key"]) for v in vs if int(v["rating_key"]) != rk
                                   and v.get("library") == lib and v["class"] == VersionClass.AVAILABLE.value
                                   and (int(v["rating_key"]), int(v["media_id"])) not in chosen})
                    if sibs:
                        out[rk] = sibs
        return out

    async def check(self, rating_keys) -> dict:
        """Check one title. Several rating keys = the same title in several libraries (e.g. Shows and
        Shows 4K); they are checked together and merged into one result."""
        if self.safety_error:
            return {"ok": False, "error": self.safety_error}
        if not self.config.plex_token:
            return {"ok": False, "error": "PLEX_TOKEN is not set."}
        keys = [int(k) for k in (rating_keys if isinstance(rating_keys, (list, tuple)) else [rating_keys])]
        keys = list(dict.fromkeys(keys))
        if not keys or len(keys) > self.MAX_CHECK_ITEMS:
            return {"ok": False, "error": f"Check 1 to {self.MAX_CHECK_ITEMS} items at a time."}

        def _run():
            guard = self.fs_guard(self.target_index())   # direct InfiniDysk lookups per file
            plex = self.guarded_plex()
            return merge_checks([check_item(plex, guard, k) for k in self._with_siblings(plex, keys)])

        try:
            result = await asyncio.to_thread(_run)
        except TargetIndexError as e:
            return {"ok": False, "error": f"Can't read InfiniDysk: {e}"}
        except LookupError:
            return {"ok": False, "error": "That item is no longer in Plex."}
        except Exception as e:
            logger.exception("check failed")
            return {"ok": False, "error": f"Check failed: {e}"}
        result["ok"] = True
        return result

    async def image(self, src: str, width: int, height: int):
        return await asyncio.to_thread(self.guarded_plex().image, src, width, height)

    def activity(self, limit: int = 200) -> List[dict]:
        return self.audit.recent(limit) if self.audit else []

    # ── Health scan (job, read-only) ──────────────────────────────────

    def _scan_path(self) -> str:
        return os.path.join(os.path.dirname(self.config.audit_db) or ".", "scan-latest.json")

    def scan_libraries(self) -> List[dict]:
        """Plex libraries the app is allowed to scan (MOVIE_LIBRARIES / TV_LIBRARIES)."""
        allowed = set(self.config.movie_libraries) | set(self.config.tv_libraries)
        secs = self.guarded_plex().libraries()
        return [{"key": str(d["key"]), "title": d["title"], "type": d["type"],
                 "locations": [loc["path"] for loc in d.get("Location") or [] if loc.get("path")]}
                for d in secs if d.get("type") in ("movie", "show") and d.get("title") in allowed]

    def latest_scan(self) -> Optional[dict]:
        try:
            with open(self._scan_path(), encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except Exception as e:
            logger.warning("scan-latest.json unreadable (%s)", e)
            return None

    def latest_scan_csv(self) -> str:
        import csv, io
        data = self.latest_scan() or {"rows": []}
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["library", "type", "title", "year", "missing_files", "episodes_affected",
                    "seasons", "with_good_copy", "only_copy", "missing_episodes", "scanned_at", "in_plex", "files"])
        for r in data.get("rows", []):
            w.writerow([r["library"], r["type"], r["title"], r.get("year") or "", r["missing_files"],
                        len(r["episodes"]) if r["type"] == "show" else "",
                        " ".join(f"S{n:02d}" for n in r.get("seasons", [])),
                        r["with_good_copy"], r["only_copy"],
                        " ".join(e["code"] for e in r["episodes"]),
                        data.get("finished_at", ""), "yes", ""])
        for t in data.get("orphans") or []:
            eps = sorted({tuple(e) for x in t["links"] for e in x["episodes"]})
            good = sum(bool(x.get("good_copy")) for x in t["links"])
            w.writerow([t["library"], t["type"], t["title"], t.get("year") or "", len(t["links"]),
                        len(eps) if t["type"] == "show" else "",
                        " ".join(f"S{n:02d}" for n in sorted({s for s, _ in eps})),
                        good, len(t["links"]) - good, " ".join(f"S{s:02d}E{e:02d}" for s, e in eps),
                        data.get("finished_at", ""), "no", " | ".join(x["path"] for x in t["links"])])
        return out.getvalue()

    def _save_scan(self, result: dict) -> None:
        path = self._scan_path()
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(result, f)
        os.replace(path + ".tmp", path)

    @staticmethod
    def _scan_summary(result: dict) -> dict:
        return {
            "orphans": sum(len(t["links"]) for t in result.get("orphans") or []),
            "orphan_titles": len(result.get("orphans") or []),
            "titles": len(result["rows"]),
            "missing_files": sum(r["missing_files"] for r in result["rows"]),
            "unverifiable": sum(st["unverifiable"] for st in result["stats"]),
            "files": sum(st["files"] for st in result["stats"]),
            "resolved": (result.get("summary") or {}).get("resolved", 0),
            "resolved_titles": list((result.get("summary") or {}).get("resolved_titles") or []),
        }

    RESOLVED_KEEP = 200

    @classmethod
    def _add_resolved(cls, summary: dict, prev: dict, rows: List[dict]) -> None:
        """Count and name the titles that left the Health list since the scan (newest first)."""
        summary["resolved"] = prev.get("resolved", 0) + len(rows)
        now = datetime.now(timezone.utc).isoformat()
        named = [{"title": r.get("title") or "", "year": r.get("year"), "library": r.get("library"),
                  "rating_key": r.get("rating_key"), "missing_files": r.get("missing_files"), "at": now}
                 for r in rows]
        summary["resolved_titles"] = (named + list(prev.get("resolved_titles") or []))[:cls.RESOLVED_KEEP]

    MIN_LINKS_FOR_WARNING = 20

    def _store_report(self, stats: List[dict]) -> Dict[str, dict]:
        """Per store: links seen, how many look missing, and whether that share is suspicious
        (above the store's MAX_MISSING_PCT: usually an outage or a wrong URL, not real losses)."""
        specs = {s.name: s for s in self.config.target_stores}
        out: Dict[str, dict] = {}
        for st in stats:
            for name, c in (st.get("stores") or {}).items():
                o = out.setdefault(name, {"links": 0, "missing": 0})
                o["links"] += c["links"]
                o["missing"] += c["missing"]
        for name, o in out.items():
            sp = specs.get(name)
            o["label"] = sp.label() if sp else name
            o["retired"] = bool(sp and sp.retired)
            o["source"] = sp.source if sp else None
            o["pct"] = round(100.0 * o["missing"] / o["links"], 1) if o["links"] else 0.0
            o["max_missing_pct"] = sp.max_missing_pct if sp else 20.0
            o["suspect"] = (not o["retired"] and o["links"] >= self.MIN_LINKS_FOR_WARNING
                            and o["pct"] > o["max_missing_pct"])
        return out

    async def _drop_scan_rows(self, keys) -> None:
        latest = self.latest_scan()
        if not latest:
            return
        keys = set(keys)
        rows = [r for r in latest.get("rows", []) if (r["library"], int(r["rating_key"])) not in keys]
        if len(rows) != len(latest.get("rows", [])):
            dropped = [r for r in latest.get("rows", []) if (r["library"], int(r["rating_key"])) in keys]
            latest["rows"] = rows
            prev = latest.get("summary") or {}
            latest["summary"] = self._scan_summary(latest)
            self._add_resolved(latest["summary"], prev, dropped)
            try:
                self._save_scan(latest)
            except OSError:
                pass

    async def _refresh_scan(self, job: "Job", removed: list, guard: Optional[FsGuard] = None,
                            known: Optional[Dict[tuple, Optional[dict]]] = None) -> List[dict]:
        """After a live removal, re-check the affected titles that are on the saved Health list and
        drop the ones that are now clean (or update their counts). Same read-only check as the scan.
        Never adds rows: titles not on the list are left alone. Failures keep the old row.
        known: rows already worked out by the caller ({(library, rating_key): row or None}), so no
        further Plex/disk reads are needed for those titles (bulk runs)."""
        known = known or {}
        latest = self.latest_scan()
        if not latest or not latest.get("rows"):
            return []
        tops = set()
        for o in removed:
            it = o.item
            if it is not None:
                tops.add(int(it.grandparent_rating_key or it.rating_key) if it.type == "episode" else int(it.rating_key))
            tops.add(int(o.selection.rating_key))
        hits = [r for r in latest["rows"] if int(r["rating_key"]) in tops]
        if not hits:
            return []

        def _run():
            g = guard or self.fs_guard(self.target_index())
            out = []
            for r in hits:
                key = (r["library"], int(r["rating_key"]))
                if key in known:
                    out.append((r, known[key], None))
                    continue
                try:
                    out.append((r, rescan_title(self.guarded_plex(), g, r), None))
                except Exception as e:
                    out.append((r, r, str(e)))
            return out

        try:
            checked = await asyncio.to_thread(_run)
        except Exception as e:
            job.log(f"[HEALTH] Could not re-check the Health list: {e}")
            return []
        updates, replaced = [], {}
        for old, new, err in checked:
            key = (old["library"], int(old["rating_key"]))
            if err:
                job.log(f"[HEALTH] {old['title']} ({old['library']}): re-check failed ({err}); left on the list.")
                continue
            replaced[key] = new
            left = new["missing_files"] if new else 0
            updates.append({"title": old["title"], "year": old.get("year"), "library": old["library"],
                            "rating_key": old["rating_key"], "remaining": left})
            job.log(f"[HEALTH] {old['title']} ({old['library']}): "
                    + ("fixed, removed from the Health list." if not new else f"{left} missing file(s) left."))
        if replaced:
            rows = []
            for r in latest["rows"]:
                key = (r["library"], int(r["rating_key"]))
                if key not in replaced:
                    rows.append(r)
                elif replaced[key] is not None:
                    rows.append(replaced[key])
            latest["rows"] = rows
            prev = latest.get("summary") or {}
            latest["summary"] = self._scan_summary(latest)
            gone = [r for r in hits if replaced.get((r["library"], int(r["rating_key"])), r) is None]
            self._add_resolved(latest["summary"], prev, gone)
            latest["updated_at"] = datetime.now(timezone.utc).isoformat()
            try:
                self._save_scan(latest)
            except OSError as e:
                job.log(f"[WARN] Could not update the Health list: {e}")
        return updates

    async def start_scan(self, payload: dict) -> dict:
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}
        if self.safety_error:
            return {"ok": False, "error": self.safety_error}
        try:
            available = await asyncio.to_thread(self.scan_libraries)
        except Exception as e:
            return {"ok": False, "error": f"Can't list Plex libraries: {e}"}
        wanted = payload.get("libraries") or [s["title"] for s in available]
        sections = [s for s in available if s["title"] in wanted]
        if not sections:
            return {"ok": False, "error": "Choose at least one library."}
        job = self.new_job("scan")
        self._active_job = job
        asyncio.ensure_future(self._run_scan(job, sections))
        return {"ok": True, "job_id": job.id, "libraries": [s["title"] for s in sections]}

    async def _run_scan(self, job: "Job", sections: List[dict]) -> None:
        started = datetime.now(timezone.utc)
        result = {"started_at": started.isoformat(), "libraries": [s["title"] for s in sections],
                  "rows": [], "orphans": [], "stats": [], "cancelled": False, "error": None}
        try:
            job.log(f"[SCAN] Health scan of {', '.join(result['libraries'])} (read-only).")

            def _run():
                index = self.target_index()
                for sec in sections:
                    job._record("scan_progress", {"library": sec["title"], "done": 0, "total": None,
                                                  "problems": 0, "files": 0, "phase": "Queued"})
                last = [0.0]

                def store_progress(label, phase, done, total):
                    # Throttled like the library bars; the first and last step of a store always go out.
                    now = time.monotonic()
                    edge = done is None or done == total
                    if not edge and now - last[0] < 0.25:
                        return
                    last[0] = now
                    job._record("scan_progress", {"library": label, "kind": "store", "unit": "files",
                                                  "done": done or 0, "total": total, "problems": 0,
                                                  "phase": phase})

                index.load(on_progress=store_progress)   # InfiniDysk read once; WebDAV/folders are prefetched
                guard = FsGuard(self.config.library_roots, self.mapper, index,
                                forbidden=self.config.protected_paths, cache_roots=True)
                for sec in sections:
                    job._record("scan_progress", {"library": sec["title"], "done": 0, "total": None,
                                                  "problems": 0, "files": 0, "phase": "Starting"})
                    out = scan_section(self.guarded_plex(), guard, sec,
                                       on_progress=lambda ev: job._record("scan_progress", ev),
                                       cancelled=lambda: job.cancelled)
                    result["rows"].extend(out["rows"])
                    result["orphans"].extend(out["orphans"])
                    result["stats"].append(out["stats"])
                    st = out["stats"]
                    job.log(f"[SCAN] {sec['title']}: {st['files']} files in {st['items']} items; "
                            f"{st['missing']} missing in {st['titles']} titles; {st['unverifiable']} unverifiable.")
                    for label, n in sorted((st.get("unverifiable_reasons") or {}).items(), key=lambda x: -x[1]):
                        job.log(f"[SCAN] {sec['title']}: can't check {n} file(s) in {label}")
                    if "orphans" in st:
                        job.log(f"[SCAN] {sec['title']}: {st['not_in_plex']} link(s) on disk that Plex doesn't list; "
                                f"{st['orphans']} broken, {st['orphans_unverifiable']} unverifiable.")
                        for t in out["orphans"]:
                            for x in t["links"]:
                                job.log(f"[SCAN] Not in Plex, broken: {x['path']} -> {x['target']}")
                    else:
                        job.log(f"[WARN] {sec['title']}: Plex gave no folders for this library, so broken links "
                                f"Plex doesn't list weren't looked for.")

            await asyncio.to_thread(_run)
        except ScanCancelled:
            result["cancelled"] = True
            job.log("[SCAN] Stopped by user; partial results kept.")
        except TargetIndexError as e:
            result["error"] = f"Can't read InfiniDysk: {e}"
        except Exception as e:
            logger.exception("scan failed")
            result["error"] = f"Scan failed: {e}"
        finally:
            finished = datetime.now(timezone.utc)
            result["finished_at"] = finished.isoformat()
            result["duration_s"] = round((finished - started).total_seconds(), 1)
            result["summary"] = self._scan_summary(result)
            result["stores"] = self._store_report(result["stats"])
            if result["error"]:
                job.log(f"[ERROR] {result['error']}")
            if not result["error"] or result["rows"] or result["orphans"]:
                try:
                    self._save_scan(result)
                except OSError as e:
                    job.log(f"[WARN] Could not save scan results: {e}")
            await job.emit("scan_result", {k: v for k, v in result.items() if k not in ("rows", "orphans")})
            self._finish_job(job)

    # ── Remove (job) ──────────────────────────────────────────────────

    async def start_remove(self, payload: dict, actor: str = "web") -> dict:
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}
        if self.safety_error or self.audit is None:
            return {"ok": False, "error": self.safety_error or "Audit log unavailable."}
        try:
            selections = [Selection(int(s["rating_key"]), int(s["media_id"]))
                          for s in payload.get("selections", [])]
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "error": "Malformed selection."}
        if not selections:
            return {"ok": False, "error": "Nothing selected."}
        if len(set(selections)) != len(selections):
            return {"ok": False, "error": "Duplicate selection."}

        dry_run = self.config.default_dry_run if payload.get("dry_run") is None else bool(payload["dry_run"])
        covered = {}
        for k, v in (payload.get("covered_by") or {}).items():
            try:
                covered[int(k)] = [int(x) for x in v]
            except (TypeError, ValueError):
                return {"ok": False, "error": "Malformed covered_by."}
        req = BatchRequest(selections=selections,
                           confirmed=bool(payload.get("confirmed")),
                           acknowledge_last_versions=bool(payload.get("acknowledge_last_versions")),
                           actor=actor, covered_by=covered)
        redownload = bool(payload.get("redownload")) and self.config.search_after_purge_mode != "off"
        # Per-run "Refresh Radarr/Sonarr" switch; missing = the Settings default.
        refresh = (self.get_settings()["refresh_after_removal"] if payload.get("refresh") is None
                   else bool(payload.get("refresh")))
        # Per-run "Run in the background" switch; missing = the Settings default.
        background = (self.get_settings()["background_arr"] if payload.get("background") is None
                      else bool(payload.get("background")))

        job = self.new_job("remove")
        self._active_job = job
        self._log_access(job, actor)
        asyncio.ensure_future(self._run_remove(job, req, dry_run, redownload, refresh, background))
        return {"ok": True, "job_id": job.id, "count": len(selections), "dry_run": dry_run}

    @staticmethod
    def _log_access(job: "Job", actor: str) -> None:
        if actor.startswith("lan "):
            job.log(f"[ACCESS] Started from {actor[4:]} on the home network (no password; TRUSTED_NETWORKS).")

    async def _run_remove(self, job: "Job", req: BatchRequest, dry_run: bool, redownload: bool,
                          refresh: Optional[bool] = None, background: bool = False) -> None:
        if refresh is None:
            refresh = self.get_settings()["refresh_after_removal"]
        try:
            mode = "DRY RUN" if dry_run else "LIVE"
            job.log(f"[REMOVE] {mode}: {len(req.selections)} file(s) selected.")

            def _execute():
                index = self.target_index()
                ex = Executor(self.guarded_plex(), self.fs_guard(index), self.audit, dry_run=dry_run,
                              storage_ok=lambda: self.storage_ok(index),
                              on_event=lambda ev: job._record("step", ev),
                              cancelled=lambda: job.cancelled,
                              check_timeout=self.config.plex_check_timeout)
                return ex.run(req)

            result = await asyncio.to_thread(_execute)
            for o in result.outcomes:
                job.log(f"[REMOVE] {o.status.upper():8} {o.selection.rating_key}/{o.selection.media_id}: {o.message}")
            if result.aborted:
                job.log(f"[WARN] Stopped: {result.abort_reason}")

            removed = [o for o in result.outcomes if o.status == "deleted"]
            health_updates = await self._refresh_scan(job, removed) if removed and not dry_run else []
            if removed and not dry_run:
                await self._prune_library_cache(job, removed)
            arr_note = None
            # After every live removal (Plex + disk done), Radarr/Sonarr are asked to refresh the title so
            # they see the file is gone, as the TUI did. The "Re-download" switch only decides whether
            # they are also asked to monitor and search for a replacement.
            if removed and not dry_run and (redownload or refresh):
                if background:
                    arr_note = await self._arr_enqueue(job, result.batch_id, removed, redownload)
                else:
                    arr_note = await self._arr_followup(job, result.batch_id, removed, redownload)
            elif removed and not dry_run:
                job.log(f"[ARR] Refresh and re-download both switched off; "
                        f"{self._arr_names(removed)} not contacted.")
            elif dry_run and result.removed and (redownload or refresh):
                what = "rescan and search" if redownload else "rescan"
                arr_note = (f"Would {'queue' if background else 'ask'} {self._arr_names(result.removed)} to {what}"
                            + (" in the background." if background else "."))
                for o in result.removed:
                    job._record("step", {"key": f"{o.selection.rating_key}:{o.selection.media_id}",
                                         "step": "arr", "state": "done",
                                         "text": f"Would ask {self._arr_of(o.item)} to {what}"})

            await job.emit("summary", {
                "dry_run": dry_run,
                "aborted": result.aborted,
                "reason": result.abort_reason,
                "removed": sum(o.status in ("deleted", "dry_run") for o in result.outcomes),
                "skipped": sum(o.status == "skipped" and not o.timed_out for o in result.outcomes),
                "timed_out": sum(o.timed_out for o in result.outcomes),
                "errors": sum(o.status == "error" for o in result.outcomes),
                "arr": arr_note,
                "health": health_updates,
                "outcomes": [{"key": f"{o.selection.rating_key}:{o.selection.media_id}",
                              "status": o.status, "message": o.message} for o in result.outcomes],
            })
        except Exception as e:
            logger.exception("remove failed")
            job.log(f"[ERROR] Remove failed: {e}")
            await job.emit("summary", {"dry_run": dry_run, "aborted": True, "reason": str(e),
                                       "removed": 0, "skipped": 0, "errors": 1, "outcomes": []})
        finally:
            self._finish_job(job)

    # ── Bulk fix from the Health list (job) ───────────────────────────

    @staticmethod
    def _good_copy_selections(check: dict) -> tuple:
        """From a fresh check: the missing versions whose own movie/episode keeps a version that
        plays. Versions that are an item's only copy are never chosen (they'd remove it from Plex)."""
        return JobManager._bulk_selections(check, "good")

    @staticmethod
    def _bulk_selections(check: dict, mode: str) -> tuple:
        """mode "good": missing versions whose own movie/episode keeps a version that plays.
        mode "last": missing versions of movies/episodes with NO playable version (removing them takes
        the movie/episode out of Plex). Each mode returns the other mode's count as `left`."""
        picked, left = [], 0
        for season in check.get("seasons", []):
            for ep in season["episodes"]:
                for v in ep["versions"]:
                    if not v["deletable"]:
                        continue
                    keeps = any(o["class"] == VersionClass.AVAILABLE.value
                                and (o["rating_key"] == v["rating_key"] or o.get("library") == v.get("library"))
                                for o in ep["versions"])
                    if keeps == (mode == "good"):
                        picked.append(Selection(int(v["rating_key"]), int(v["media_id"])))
                    else:
                        left += 1
        return picked, left

    async def start_bulk(self, payload: dict, actor: str = "web") -> dict:
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}
        if self.safety_error or self.audit is None:
            return {"ok": False, "error": self.safety_error or "Audit log unavailable."}
        if not payload.get("confirmed"):
            return {"ok": False, "error": "Not confirmed."}
        mode = payload.get("mode", "good")
        if mode == "orphan":
            return self._start_orphans(payload, actor)
        if mode not in ("good", "last"):
            return {"ok": False, "error": "Unknown mode."}
        if mode == "last" and not payload.get("acknowledge_last_versions"):
            return {"ok": False, "error": "Removing last copies needs your acknowledgement."}
        field = "with_good_copy" if mode == "good" else "only_copy"
        latest = self.latest_scan() or {}
        wanted = {(str(t.get("library")), int(t.get("rating_key"))) for t in payload.get("titles", [])
                  if t.get("rating_key") is not None}
        rows = [r for r in latest.get("rows", []) if r.get(field)
                and (r["library"], int(r["rating_key"])) in wanted]
        if not rows:
            return {"ok": False, "error": "No matching titles to fix."}
        suspect = {n for n, o in (latest.get("stores") or {}).items() if o.get("suspect")}
        touched = sorted(suspect & {st for r in rows for st in (r.get("stores") or [])})
        acked = set(payload.get("acknowledge_stores") or [])
        if set(touched) - acked:
            return {"ok": False, "error": "Confirm you've checked " + ", ".join(touched)
                    + " is working: an unusually large share of its links look missing."}
        dry_run = self.config.default_dry_run if payload.get("dry_run") is None else bool(payload["dry_run"])
        redownload = bool(payload.get("redownload")) and self.config.search_after_purge_mode != "off"
        # Per-run "Refresh Radarr/Sonarr" switch; missing = the Settings default.
        refresh = (self.get_settings()["refresh_after_removal"] if payload.get("refresh") is None
                   else bool(payload.get("refresh")))
        # Per-run "Run in the background" switch; missing = the Settings default.
        background = (self.get_settings()["background_arr"] if payload.get("background") is None
                      else bool(payload.get("background")))
        job = self.new_job("bulk")
        self._active_job = job
        job.actor = actor
        self._log_access(job, actor)
        asyncio.ensure_future(self._run_bulk(job, rows, dry_run, redownload, mode, refresh, background))
        return {"ok": True, "job_id": job.id, "titles": len(rows), "dry_run": dry_run, "mode": mode}

    async def _run_bulk(self, job: "Job", rows: List[dict], dry_run: bool, redownload: bool,
                        mode: str = "good", refresh: Optional[bool] = None, background: bool = False) -> None:
        if refresh is None:
            refresh = self.get_settings()["refresh_after_removal"]
        total = len(rows)
        tally = {"done": 0, "total": total, "removed": 0, "skipped": 0, "errors": 0,
                 "left_other": 0, "mode": mode, "fixed_titles": 0, "nothing_to_do": 0, "dry_run": dry_run,
                 "timed_out": [], "titles": []}
        all_removed, last_batch, stop_reason = [], None, None
        what = "where a good copy remains" if mode == "good" else "with LAST copies (they leave Plex)"
        job.log(f"[BULK] {'DRY RUN' if dry_run else 'LIVE'}: fixing {total} title(s) {what}.")
        # One InfiniDysk handle for the whole run: direct per-file lookups, nothing read in bulk. Each
        # link still gets a fresh lookup (confirm_absent) immediately before it is removed.
        index = self.target_index()
        guard = self.fs_guard(index)
        try:
            for i, row in enumerate(rows):
                if job.cancelled:
                    stop_reason = "Stopped by you."
                    break
                where = f"{row['title']} ({row['library']})"
                job._record("bulk_progress", {**tally, "index": i, "title": row["title"],
                                              "library": row["library"], "phase": "working"})

                check_box = {}

                def _one(rk=int(row["rating_key"])):
                    plex = self.guarded_plex()
                    keys = self._with_siblings(plex, [rk])
                    check = merge_checks([check_item(plex, guard, k) for k in keys])
                    check_box["check"], check_box["keys"] = check, keys
                    picked, left = self._bulk_selections(check, mode)
                    if not picked:
                        return None, left
                    covered = self._covered_map(check, picked) if mode == "good" else {}
                    ex = Executor(self.guarded_plex(), guard, self.audit, dry_run=dry_run,
                                  storage_ok=lambda: self.storage_ok(index),
                                  on_event=lambda ev: job._record("bulk_step", {"state": ev.get("state"), "text": ev.get("text")}),
                                  cancelled=lambda: job.cancelled,
                                  check_timeout=self.config.plex_check_timeout)
                    return ex.run(BatchRequest(selections=picked, confirmed=True,
                                               acknowledge_last_versions=(mode == "last"),
                                               actor=f"{getattr(job, 'actor', 'web')}-bulk", covered_by=covered)), left

                try:
                    result, left = await asyncio.to_thread(_one)
                except LookupError:
                    job.log(f"[BULK] {where}: no longer in Plex; taken off the Health list.")
                    await self._drop_scan_rows([(row["library"], int(row["rating_key"]))])
                    result, left = None, 0
                except Exception as e:
                    job.log(f"[ERROR] {where}: {e}")
                    tally["errors"] += 1
                    stop_reason = f"{where}: {e}"
                    break
                tally["left_other"] += left
                if result is None:
                    tally["nothing_to_do"] += 1
                    job.log(f"[BULK] {where}: nothing of this kind to remove now.")
                else:
                    last_batch = result.batch_id
                    removed = [o for o in result.outcomes if o.status in ("deleted", "dry_run")]
                    tally["removed"] += len(removed)
                    tally["skipped"] += sum(o.status == "skipped" and not o.timed_out for o in result.outcomes)
                    if any(o.timed_out for o in result.outcomes):
                        tally["timed_out"].append(where)
                        job.log(f"[BULK] {where}: Plex didn't answer the file check in "
                                f"{self.config.plex_check_timeout}s; left alone, moving on.")
                    tally["errors"] += sum(o.status == "error" for o in result.outcomes)
                    for o in result.outcomes:
                        job.log(f"[BULK] {where}: {o.status.upper()} {o.selection.rating_key}/{o.selection.media_id}: {o.message}")
                    deleted = [o for o in result.outcomes if o.status == "deleted"]
                    all_removed.extend(deleted)
                    entry = None
                    if removed:
                        entry = {"title": row["title"], "year": row.get("year"), "library": row["library"],
                                 "rating_key": row["rating_key"], "files": len(removed),
                                 "episodes": self._episode_codes(removed), "fixed": None}
                        tally["titles"].append(entry)
                    if deleted and not dry_run:
                        job._record("bulk_step", {"state": "active", "text": "Updating the Health list"})
                        gone = {(o.selection.rating_key, o.selection.media_id) for o in deleted}
                        known = {}
                        if len(check_box.get("keys") or []) == 1:   # no sibling entries: derive the row
                            known = {(row["library"], int(row["rating_key"])):
                                     row_after_removal(check_box["check"], row, gone)}
                        updates = await self._refresh_scan(job, deleted, guard=guard, known=known)
                        await self._prune_library_cache(job, deleted)
                        tally["fixed_titles"] += sum(1 for u in updates if not u["remaining"])
                        mine = [u for u in updates if int(u["rating_key"]) == int(row["rating_key"])
                                and u["library"] == row["library"]]
                        if entry is not None and mine:
                            entry["fixed"] = not mine[0]["remaining"]
                            entry["remaining"] = mine[0]["remaining"]
                    if result.aborted or any(o.status == "error" for o in result.outcomes):
                        stop_reason = result.abort_reason or f"{where}: a removal failed, stopped to be safe."
                        if job.cancelled:
                            stop_reason = "Stopped by you."
                        break
                tally["done"] = i + 1
                job._record("bulk_progress", {**tally, "index": i + 1, "title": row["title"],
                                              "library": row["library"], "phase": "done"})

            arr_note = None
            if all_removed and not dry_run and (redownload or refresh):
                job._record("bulk_progress", {**tally, "index": tally["done"], "title": "", "library": "",
                                              "phase": "arr", "arr_name": self._arr_names(all_removed)})
                if background:
                    arr_note = await self._arr_enqueue(job, last_batch or "bulk", all_removed, redownload)
                else:
                    arr_note = await self._arr_followup(job, last_batch or "bulk", all_removed, redownload)
            if stop_reason:
                job.log(f"[WARN] Bulk fix stopped: {stop_reason}")
            await job.emit("bulk_summary", {**tally, "dry_run": dry_run, "stopped": stop_reason, "arr": arr_note})
        except Exception as e:
            logger.exception("bulk fix failed")
            job.log(f"[ERROR] Bulk fix failed: {e}")
            await job.emit("bulk_summary", {**tally, "dry_run": dry_run, "stopped": str(e), "arr": None})
        finally:
            self._finish_job(job)

    # ── Broken links Plex doesn't list (job) ──────────────────────────

    def _start_orphans(self, payload: dict, actor: str) -> dict:
        """Remove the "Not in Plex" links of the chosen titles. Only links found by the saved scan can be
        named (by library + folder), and each is checked again right before it is removed."""
        latest = self.latest_scan() or {}
        wanted = {(str(t.get("library")), str(t.get("folder"))) for t in payload.get("titles", [])}
        rows = [t for t in latest.get("orphans") or [] if (t["library"], t["folder"]) in wanted]
        if not rows:
            return {"ok": False, "error": "No matching titles to fix."}
        stores = latest.get("stores") or {}
        touched = sorted({n for t in rows for n in t.get("stores") or [] if (stores.get(n) or {}).get("suspect")})
        if set(touched) - set(payload.get("acknowledge_stores") or []):
            return {"ok": False, "error": "Confirm you've checked " + ", ".join(touched)
                    + " is working: an unusually large share of its links look missing."}
        dry_run = self.config.default_dry_run if payload.get("dry_run") is None else bool(payload["dry_run"])
        redownload = bool(payload.get("redownload")) and self.config.search_after_purge_mode != "off"
        settings = self.get_settings()
        refresh = settings["refresh_after_removal"] if payload.get("refresh") is None else bool(payload["refresh"])
        background = settings["background_arr"] if payload.get("background") is None else bool(payload["background"])
        job = self.new_job("bulk")
        self._active_job = job
        job.actor = actor
        self._log_access(job, actor)
        asyncio.ensure_future(self._run_orphans(job, rows, dry_run, redownload, refresh, background))
        return {"ok": True, "job_id": job.id, "titles": len(rows), "dry_run": dry_run, "mode": "orphan"}

    @staticmethod
    def _orphan_label(row: dict, link: dict) -> str:
        eps = link["episodes"]
        return f"{row['title']} S{eps[0][0]:02d}E{eps[0][1]:02d}" if eps else row["title"]

    async def _run_orphans(self, job: "Job", rows: List[dict], dry_run: bool, redownload: bool,
                           refresh: bool, background: bool) -> None:
        total, batch_id = len(rows), uuid.uuid4().hex[:12]
        tally = {"done": 0, "total": total, "removed": 0, "skipped": 0, "errors": 0, "left_other": 0,
                 "mode": "orphan", "fixed_titles": 0, "nothing_to_do": 0, "dry_run": dry_run,
                 "timed_out": [], "titles": []}
        cleaned, stop_reason, arr_note = [], None, None
        job.log(f"[BULK] {'DRY RUN' if dry_run else 'LIVE'}: removing broken links Plex doesn't list, {total} title(s).")
        index = self.target_index()
        guard = self.fs_guard(index)

        def _one(row):
            """Returns (links gone from disk, removed here, left alone, first error)."""
            gone, removed, skipped = [], [], 0
            for link in row["links"]:
                if job.cancelled:
                    break
                label = self._orphan_label(row, link)
                job._record("bulk_step", {"state": "active", "text": f"Checking {posixpath.basename(link['path'])}"})
                entry = AuditEntry(batch_id=batch_id, dry_run=dry_run, actor=f"{getattr(job, 'actor', 'web')}-bulk",
                                   library=row["library"], item_title=label, part_paths=[link["path"]])
                probe = guard.probe(link["path"])
                entry.classification = probe.state.value
                entry.link_targets = [probe.link_target] if probe.link_target else []
                if probe.state is DiskState.ABSENT:
                    entry.plex_result = "skipped: already gone from disk"
                    gone.append(link)
                    skipped += 1
                elif probe.state is not DiskState.DANGLING_LINK:
                    why = "the link works again" if probe.state is DiskState.LIVE_LINK else (probe.detail or probe.state.value)
                    entry.plex_result = f"skipped: {why}"
                    if probe.state is DiskState.LIVE_LINK:
                        gone.append(link)            # not broken any more: off the list
                    skipped += 1
                else:
                    # Asks the store again, uncached, right before the unlink; only symlinks are ever removed.
                    try:
                        ok, msg = guard.unlink_dangling(link["path"], dry_run)
                    except OSError as e:
                        ok, msg = False, f"{type(e).__name__}: {e.strerror or e}"
                    entry.disk_action = msg
                    if not ok:
                        entry.error, entry.plex_result = msg, "error"
                        self.audit.record(entry)
                        job.log(f"[ERROR] {label}: {msg}")
                        return gone, removed, skipped, f"{label}: {msg}"
                    entry.plex_result = "DRY: would remove link (not in Plex)" if dry_run else "link removed (not in Plex)"
                    removed.append(link)
                    gone.append(link)
                self.audit.record(entry)
                job.log(f"[BULK] {label}: {entry.disk_action or entry.plex_result}")
            return gone, removed, skipped, None

        try:
            ok, why = await asyncio.to_thread(self.storage_ok, index)
            if not ok:
                stop_reason = f"storage check failed: {why}"
            for i, row in enumerate([] if stop_reason else rows):
                if job.cancelled:
                    stop_reason = "Stopped by you."
                    break
                job._record("bulk_progress", {**tally, "index": i, "title": row["title"],
                                              "library": row["library"], "phase": "working"})
                gone, removed, skipped, error = await asyncio.to_thread(_one, row)
                tally["removed"] += len(removed)
                tally["skipped"] += skipped
                left = len(row["links"]) - len(gone)
                if removed:
                    cleaned.append((row, removed))
                    codes = sorted({f"S{s:02d}E{e:02d}" for x in removed for s, e in x["episodes"]})
                    tally["titles"].append({"title": row["title"], "year": row.get("year"), "library": row["library"],
                                            "files": len(removed), "episodes": codes,
                                            "fixed": None if dry_run else not left, "remaining": left})
                if gone and not dry_run:
                    self._drop_orphans(job, row, gone)
                    tally["fixed_titles"] += not left
                if error:
                    tally["errors"] += 1
                    stop_reason = f"{error}. Stopped to be safe."
                    break
                if job.cancelled:
                    stop_reason = "Stopped by you."
                    break
                tally["done"] = i + 1
                job._record("bulk_progress", {**tally, "index": i + 1, "title": row["title"],
                                              "library": row["library"], "phase": "done"})
            if cleaned and (redownload or refresh):
                names = " and ".join(sorted({self._orphan_arr(r) for r, _ in cleaned}))
                if dry_run:
                    arr_note = (f"Would {'queue' if background else 'ask'} {names} to "
                                f"{'rescan and search' if redownload else 'rescan'}.")
                else:
                    job._record("bulk_progress", {**tally, "index": tally["done"], "title": "", "library": "",
                                                  "phase": "arr", "arr_name": names})
                    arr_note = await self._orphans_arr(job, batch_id, cleaned, redownload, background, names)
            if stop_reason:
                job.log(f"[WARN] Bulk fix stopped: {stop_reason}")
            await job.emit("bulk_summary", {**tally, "stopped": stop_reason, "arr": arr_note})
        except Exception as e:
            logger.exception("orphan fix failed")
            job.log(f"[ERROR] Bulk fix failed: {e}")
            await job.emit("bulk_summary", {**tally, "stopped": str(e), "arr": None})
        finally:
            self._finish_job(job)

    def _drop_orphans(self, job: "Job", row: dict, links: List[dict]) -> None:
        """Take links that are no longer a problem off the saved Health list."""
        latest = self.latest_scan()
        if not latest:
            return
        gone, keep = {x["path"] for x in links}, []
        for t in latest.get("orphans") or []:
            if (t["library"], t["folder"]) == (row["library"], row["folder"]):
                t = {**t, "links": [x for x in t["links"] if x["path"] not in gone]}
                if not t["links"]:
                    continue
            keep.append(t)
        latest["orphans"] = keep
        prev = latest.get("summary") or {}
        latest["summary"] = self._scan_summary(latest)
        if not any((t["library"], t["folder"]) == (row["library"], row["folder"]) for t in keep):
            self._add_resolved(latest["summary"], prev, [{**row, "missing_files": len(row["links"])}])
        latest["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            self._save_scan(latest)
        except OSError as e:
            job.log(f"[WARN] Could not update the Health list: {e}")

    @staticmethod
    def _orphan_arr(row: dict) -> str:
        return "Sonarr" if row["type"] == "show" else "Radarr"

    @staticmethod
    def _orphan_key(row: dict) -> int:
        """Stable stand-in for the Plex rating key these titles don't have (negative: never a real one)."""
        return -1 - zlib.crc32(f"{row['library']}\n{row['folder']}".encode("utf-8"))

    async def _orphans_arr(self, job: "Job", batch_id: str, cleaned: list, redownload: bool,
                           background: bool, names: str) -> str:
        """Radarr/Sonarr follow-up. Titles are matched by their folder, as Plex can't be asked about them.
        Only what has no other working copy on disk is searched for; the rest is just refreshed."""
        groups: Dict[bool, list] = {False: [], True: []}
        for row, links in cleaned:
            lost = [x for x in links if x["video"] and not x.get("good_copy")]
            episodes = sorted({tuple(e) for x in lost for e in x["episodes"]})
            search = redownload and bool(episodes if row["type"] == "show" else lost)
            groups[search].append((row, links, episodes if search else []))
        notes = []
        for search, items in groups.items():
            if not items:
                continue
            affected, seasons, episodes, files = {}, {}, {}, {}
            for row, links, eps in items:
                key = self._orphan_key(row)
                paths = [x["path"] for x in links]
                folder = posixpath.basename(row["folder"]) if row["type"] == "show" else None
                # Movies are matched by the {tmdb-…} in their folder name, read from a file path.
                media = [] if folder else [_ArrMedia([_ArrPart(p) for p in paths])]
                affected[key] = (_ArrTarget(row["title"], row.get("year"), media, folder=folder), row["library"])
                files[key] = paths
                if eps:
                    episodes[key], seasons[key] = set(eps), {s for s, _ in eps}
                if background:
                    arr = self._orphan_arr(row)
                    tid, merged = self.arr_queue.enqueue(
                        library=row["library"], top_key=key, kind=row["type"], title=row["title"], arr=arr,
                        redownload=search, seasons=sorted(seasons.get(key, set())), episodes=eps, files=len(paths),
                        batch_id=batch_id, target={"title": row["title"], "year": row.get("year"), "folder": folder,
                                                   "files": [] if folder else paths, "removed": paths})
                    job.log(f"[QUEUE] {row['title']} ({row['library']}): {'added to the waiting' if merged else 'queued'} "
                            f"{arr} task #{tid} ({'refresh and re-download' if search else 'refresh'}).")
            if background:
                continue
            note, _state, confirmed = await self._arr_core(job, affected, seasons, episodes, search, files)
            attention = []
            for row, _links, _eps in items:
                key = self._orphan_key(row)
                text, st = self._title_note(note, self._orphan_arr(row), confirmed.get(key))
                if st == "attention":
                    attention.append(f"{row['title']}: {text}")
                self.audit.record(AuditEntry(batch_id=batch_id, dry_run=False, actor="web", library=row["library"],
                                             item_title=row["title"], arr_action=text, plex_result="arr follow-up"))
            notes.append(" ".join(attention) if attention
                         else note.replace("{arr}", " and ".join(sorted({self._orphan_arr(r) for r, _l, _e in items}))))
        if background:
            self._queue_wake()
            return (f"Queued for {names} ({'refresh and re-download' if groups[True] else 'refresh'}) · "
                    "runs in the background. Follow it in Activity.")
        return ". ".join(notes)

    @staticmethod
    def _episode_codes(outcomes) -> List[str]:
        """S01E02-style codes of the episodes behind removed files (empty for movies)."""
        codes = []
        for o in outcomes:
            it = getattr(o, "item", None)
            if getattr(it, "type", None) != "episode":
                continue
            s, e = getattr(it, "parent_index", None), getattr(it, "index", None)
            if s is not None and e is not None:
                codes.append(f"S{int(s):02d}E{int(e):02d}")
        return sorted(set(codes))

    @staticmethod
    def _arr_of(it) -> str:
        """Movies are re-requested from Radarr, episodes from Sonarr."""
        return "Sonarr" if getattr(it, "type", None) == "episode" else "Radarr"

    @classmethod
    def _arr_names(cls, outcomes) -> str:
        names = sorted({cls._arr_of(o.item) for o in outcomes if getattr(o, "item", None) is not None})
        return " and ".join(names) or "Radarr/Sonarr"

    async def _arr_target(self, job: "Job", it) -> "_ArrTarget":
        """What the v2 ARR helpers need (title, year, a file path for the TMDb id), built without
        relying on the item still existing in Plex.

        Movies: everything comes from the pre-removal read (title, year, and the file path, whose
        folder carries {tmdb-…}). Episodes: the show is looked up (it normally still exists); if it
        has gone too, fall back to the show title from the episode, matched without a year.
        """
        if it.type != "episode":
            return _ArrTarget(it.title, it.year,
                              [_ArrMedia([_ArrPart(p.file) for p in m.parts]) for m in it.media])
        try:
            show = await asyncio.to_thread(self.plex.server.fetchItem, int(it.grandparent_rating_key))
            return _ArrTarget(show.title, getattr(show, "year", None), [])
        except Exception as e:
            job.log(f"[ARR] Show '{it.grandparent_title}' is no longer in Plex ({e}); "
                    f"matching Sonarr by title only.")
            return _ArrTarget(it.grandparent_title or it.title, None, [])

    async def _arr_collect(self, job: "Job", removed: list):
        """Per title: (Radarr/Sonarr target built from the pre-removal read, library), plus the seasons and
        episodes removed. Keyed by the movie's or the show's rating key: one request per title."""
        affected: Dict[Any, tuple] = {}
        seasons: Dict[Any, set] = {}
        episodes: Dict[Any, set] = {}
        self._removed_files_last: Dict[Any, List[str]] = {}
        for o in removed:
            it = o.item
            top_key = it.grandparent_rating_key if it.type == "episode" else it.rating_key
            if top_key not in affected:
                affected[top_key] = (await self._arr_target(job, it), it.library_section_title)
            if it.type == "episode" and it.parent_index is not None:
                seasons.setdefault(top_key, set()).add(int(it.parent_index))
                if it.index is not None:
                    episodes.setdefault(top_key, set()).add((int(it.parent_index), int(it.index)))
            media = next((m for m in it.media if m.media_id == o.selection.media_id), None)
            if media is not None:
                self._removed_files_last.setdefault(top_key, []).extend(p.file for p in media.parts)
        return affected, seasons, episodes

    def _arr_lock_get(self) -> asyncio.Lock:
        # Radarr/Sonarr helpers keep per-batch state on the manager (_rescan_commands, purged_items),
        # so only one follow-up (in a run, or from the background queue) may run at a time.
        if getattr(self, "_arr_lock", None) is None:
            self._arr_lock = asyncio.Lock()
        return self._arr_lock

    @staticmethod
    def _file_key(path: str) -> str:
        """Compare files across apps that mount the library at different paths: last two parts
        ("Season 01/Show - S01E01 ….mkv", "Movie (2020)/Movie ….mkv"), case-insensitive."""
        parts = [x for x in str(path or "").replace("\\", "/").split("/") if x]
        return "/".join(parts[-2:]).casefold()

    @staticmethod
    def _short_name(path: str) -> str:
        m = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", str(path or ""))
        return f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}" if m else posixpath.basename(str(path or ""))

    async def _confirm_rescans(self, job: "Job", removed_files: Dict[Any, List[str]]) -> Dict[Any, dict]:
        """After the rescans are triggered: per title, wait for Radarr/Sonarr to say the rescan finished,
        then check that none of the files that were removed are still on its file list. If some are (the
        rescan failed or missed them), wait and rescan again, up to ARR_RESCAN_VERIFY_RETRIES times,
        then carry on. Returns {title key: {"ok", "left": [names], "error": text or None}}."""
        out: Dict[Any, dict] = {}
        retries = max(0, self.config.arr_rescan_verify_retries)
        base_delay = max(1, self.config.arr_rescan_retry_delay)
        for key, t in list(getattr(self, "_rescan_targets", {}).items()):
            wanted = {self._file_key(p): p for p in removed_files.get(key, []) if p}
            cmd, error, left = t["command_id"], None, []
            for attempt in range(retries + 1):
                status, msg = await self.arr.wait_until_done(
                    t["instance"], cmd, self.config.arr_rescan_timeout, self.config.arr_rescan_wait_max,
                    label="rescan", log_callback=job.log)
                error = None
                if status not in ("completed", None):
                    error = self._rescan_error_text(status, msg)
                paths = await asyncio.to_thread(self.arr.list_media_paths, t["instance"], t["item_id"], t["is_movie"])
                if paths is None:                       # can't read the file list: trust the status
                    left = []
                else:
                    have = {self._file_key(p) for p in paths}
                    left = [wanted[k] for k in wanted if k in have]
                if not left and not error:
                    if wanted and paths is not None:
                        job.log(f"[ARR] Confirmed: {t['instance']} no longer lists the {len(wanted)} removed "
                                f"file(s) of '{t['title']}'.")
                    break
                if not left and error and paths is not None and wanted:
                    break                               # removed files are gone despite the error
                if attempt == retries:
                    break
                delay = base_delay * (2 ** attempt)
                job.log(f"[WARN] {t['instance']} still lists {len(left)} removed file(s) of '{t['title']}'"
                        + (f" ({', '.join(self._short_name(x) for x in left[:8])}{'…' if len(left) > 8 else ''})" if left else "")
                        + (f"; {error}" if error else "")
                        + f". Rescanning again in {delay}s (attempt {attempt + 2}/{retries + 1}).")
                await asyncio.sleep(delay)
                trigger = self.arr.trigger_radarr_rescan if t["is_movie"] else self.arr.trigger_sonarr_rescan
                cmd = await trigger(t["instance"], t["item_id"], t["title"], job.log) or cmd
                if f"{t['instance']}:{t['item_id']}" in self._rescan_commands:
                    self._rescan_commands[f"{t['instance']}:{t['item_id']}"] = cmd
            out[key] = {"ok": not left, "left": [self._short_name(x) for x in left], "error": error if left else None}
            if left:
                job.log(f"[WARN] After {retries + 1} rescan(s) {t['instance']} still lists {len(left)} removed file(s) "
                        f"of '{t['title']}'; continuing anyway.")
        return out

    @staticmethod
    def _rescan_error_text(status: str, msg) -> str:
        text = str(msg or "").strip()
        m = re.search(r"Could not find file '([^']+)'", text)
        if m:
            return (f"its rescan stopped at a broken link it can't read ({JobManager._short_name(m.group(1))} → "
                    f"{m.group(1)}); fix that title's other missing files, then retry")
        if status == "timeout":
            return "its rescan didn't finish in time"
        first = text.splitlines()[0][:200] if text else ""
        return f"its rescan {status}" + (f": {first}" if first else "")

    async def _arr_core(self, job: "Job", affected: Dict, seasons: Dict, episodes: Dict, redownload: bool,
                        removed_files: Optional[Dict[Any, List[str]]] = None):
        """Refresh (and with redownload: monitor + search) the given titles. Returns (note template with
        "{arr}", state "done" | "error", per-title confirmation results). Never raises."""
        note = "{arr}: nothing matched"
        confirmed: Dict[Any, dict] = {}
        async with self._arr_lock_get():
            try:
                if affected:
                    debounce = self.config.arr_rescan_debounce
                    if debounce > 0:
                        job.log(f"[ARR] Waiting {debounce}s before rescan (debounce)...")
                        await asyncio.sleep(debounce)
                    await self._refresh_arr_items(job, affected)
                    if self._rescan_commands:
                        confirmed = await self._confirm_rescans(job, removed_files or {})
                    if not self._rescan_commands:
                        note = ("{arr} has no matching entry, so nothing was refreshed" + (" or re-downloaded" if redownload else "")
                                + ". Add it there, or check LIBRARY_MAPPINGS and the API keys")
                    else:
                        note = "Refreshed in {arr}" + ("" if redownload else " (no re-download requested)")
                    if redownload and self._rescan_commands:
                        self.purged_items = {}
                        for key, (obj, lib) in affected.items():
                            await self._track_purged_item_for_search(job, obj, lib, key, seasons, episodes)
                        if self.pending_arr_count():
                            await self._search_arr(job)
                            note = "{arr} searching for replacements"
                return note, "done", confirmed
            except Exception as e:
                logger.exception("arr follow-up failed")
                job.log(f"[ERROR] Radarr/Sonarr step failed: {e}")
                return "{arr} step failed: " + str(e), "error", confirmed

    @staticmethod
    def _title_note(note: str, arr: str, res: Optional[dict]) -> tuple:
        """(text, state) for one title: the batch note, or what Radarr/Sonarr still lists."""
        text = note.replace("{arr}", arr)
        if not res or res.get("ok"):
            return text, None
        left = res.get("left") or []
        shown = ", ".join(left[:6]) + ("…" if len(left) > 6 else "")
        return (f"{arr} still lists {len(left)} removed file{'s' if len(left) != 1 else ''} ({shown})"
                + (f": {res['error']}" if res.get("error") else "") + f". {text}."), "attention"

    async def _arr_followup(self, job: "Job", batch_id: str, removed: list, redownload: bool) -> str:
        """Rescan (and optionally monitor + search) in Radarr/Sonarr for what was removed, inside the run.

        Reuses the v2 ARR flow unchanged. The title/year/TMDb details it needs come from the Plex
        read taken just BEFORE removal (see _arr_target), because removing an item's last file
        makes Plex drop the item, so it can no longer be fetched afterwards. Failures are logged
        and audited, never raised.
        """
        verb = "refresh and re-download" if redownload else "refresh"
        for o in removed:
            job._record("step", {"key": f"{o.selection.rating_key}:{o.selection.media_id}", "step": "arr",
                                 "state": "active", "text": f"Asking {self._arr_of(o.item)} to {verb}"})
        affected, seasons, episodes = await self._arr_collect(job, removed)
        note, state, confirmed = await self._arr_core(job, affected, seasons, episodes, redownload,
                                                      dict(self._removed_files_last))

        # note is a template: "{arr}" becomes Radarr (movies) or Sonarr (shows) for each title.
        arr_by_top: Dict[Any, str] = {}
        for o in removed:
            it = o.item
            arr_by_top[it.grandparent_rating_key if it.type == "episode" else it.rating_key] = self._arr_of(it)
        fill = lambda name: note.replace("{arr}", name)  # noqa: E731
        texts: Dict[Any, tuple] = {}
        for key, (obj, lib) in affected.items():
            texts[key] = self._title_note(note, arr_by_top.get(key, "Radarr/Sonarr"), confirmed.get(key))
            self.audit.record(AuditEntry(batch_id=batch_id, dry_run=False, actor="web", library=lib,
                                         item_title=getattr(obj, "title", str(key)), rating_key=int(key),
                                         arr_action=texts[key][0], plex_result="arr follow-up"))
        top_of = lambda it: it.grandparent_rating_key if it.type == "episode" else it.rating_key  # noqa: E731
        attention = [t for t, st in texts.values() if st == "attention"]
        self._arr_steps(job, removed, lambda it: texts.get(top_of(it), (fill(self._arr_of(it)), None))[0],
                        "error" if attention and state == "done" else state,
                        lambda it: f"Covered by the same {self._arr_of(it)} request")
        return " ".join(attention) if attention else fill(self._arr_names(removed))

    def _arr_steps(self, job: "Job", removed: list, first_text, state: str, other_text) -> None:
        # One request per title: the first removed file of each title carries the result, the others
        # say they were covered by it (several missing versions of one movie = one Radarr request).
        seen = set()
        for o in removed:
            it = o.item
            top = it.grandparent_rating_key if it.type == "episode" else it.rating_key
            k = f"{o.selection.rating_key}:{o.selection.media_id}"
            text = first_text(it) if top not in seen else other_text(it)
            seen.add(top)
            job._record("step", {"key": k, "step": "arr", "state": state, "text": text})

    # ── Background queue for Radarr/Sonarr (refresh / re-download) ───

    async def _arr_enqueue(self, job: "Job", batch_id: str, removed: list, redownload: bool) -> str:
        """Hand the Radarr/Sonarr follow-up for these removals to the background queue (one task per
        title; a title already waiting is merged). The run finishes without waiting for it."""
        affected, seasons, episodes = await self._arr_collect(job, removed)
        kinds = {}
        files = {}
        for o in removed:
            it = o.item
            top = it.grandparent_rating_key if it.type == "episode" else it.rating_key
            kinds[top] = "show" if it.type == "episode" else "movie"
            files[top] = files.get(top, 0) + 1
        ahead_by_top: Dict[Any, int] = {}
        for top, (target, lib) in affected.items():
            arr = "Sonarr" if kinds[top] == "show" else "Radarr"
            tid, merged = self.arr_queue.enqueue(
                library=lib, top_key=int(top), kind=kinds[top], title=getattr(target, "title", str(top)), arr=arr,
                redownload=redownload,
                target={"title": target.title, "year": getattr(target, "year", None),
                        "files": [p.file for m in target.media for p in m.parts],
                        "removed": list(self._removed_files_last.get(top, []))},
                seasons=sorted(seasons.get(top, set())), episodes=sorted(episodes.get(top, set())),
                files=files.get(top, 0), batch_id=batch_id)
            ahead_by_top[top] = self.arr_queue.ahead_of(tid)
            job.log(f"[QUEUE] {target.title} ({lib}): {'added to the waiting' if merged else 'queued'} "
                    f"{arr} task #{tid} ({'refresh and re-download' if redownload else 'refresh'}).")
            self.audit.record(AuditEntry(batch_id=batch_id, dry_run=False, actor="web", library=lib,
                                         item_title=target.title, rating_key=int(top),
                                         arr_action=f"queued for {arr} (task {tid})", plex_result="arr follow-up queued"))
        self._queue_wake()
        what = "refresh and re-download" if redownload else "refresh"

        def first(it):
            top = it.grandparent_rating_key if it.type == "episode" else it.rating_key
            n = ahead_by_top.get(top, 0)
            return f"Queued for {self._arr_of(it)} ({what}){f' · {n} ahead' if n else ''}"
        self._arr_steps(job, removed, first, "done", lambda it: f"Covered by the same queued {self._arr_of(it)} task")
        n = max(ahead_by_top.values()) if ahead_by_top else 0
        return (f"Queued for {self._arr_names(removed)} ({what}) · runs in the background"
                + (f", {n} ahead" if n else "") + ". Follow it in Activity.")

    def _queue_wake(self) -> None:
        ev = getattr(self, "_queue_event", None)
        if ev is not None:
            ev.set()

    def start_arr_queue(self) -> None:
        """Called once at startup (on the event loop)."""
        if getattr(self, "_queue_task", None) is not None:
            return
        n = self.arr_queue.requeue_interrupted()
        if n:
            logger.info("Radarr/Sonarr queue: %d task(s) interrupted by a restart, queued again", n)
        self._queue_event = asyncio.Event()
        self._queue_task = asyncio.ensure_future(self._queue_worker())
        self._queue_event.set()

    async def _queue_worker(self) -> None:
        while True:
            try:
                try:
                    await asyncio.wait_for(self._queue_event.wait(), timeout=15)
                except asyncio.TimeoutError:
                    pass
                self._queue_event.clear()
                tasks = self.arr_queue.claim()
                if not tasks:
                    continue
                for redownload in (False, True):           # refresh-only titles first, then re-downloads
                    group = [t for t in tasks if t["redownload"] == redownload]
                    if group:
                        await self._run_queue_group(group, redownload)
                self._queue_event.set()                     # look again straight away
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the worker must never die
                logger.exception("Radarr/Sonarr queue worker error")
                await asyncio.sleep(5)

    async def _run_queue_group(self, tasks: List[dict], redownload: bool) -> None:
        job = Job("queue-" + "-".join(str(t["id"]) for t in tasks), "arr_queue")
        affected, seasons, episodes, removed_files = {}, {}, {}, {}
        for t in tasks:
            tg = t["target"] or {}
            removed_files[t["top_key"]] = list(tg.get("removed") or [])
            target = _ArrTarget(tg.get("title") or t["title"], tg.get("year"),
                                [_ArrMedia([_ArrPart(f) for f in tg.get("files") or []])] if tg.get("files") else [],
                                folder=tg.get("folder"))
            affected[t["top_key"]] = (target, t["library"])
            if t["seasons"]:
                seasons[t["top_key"]] = set(t["seasons"])
            if t["episodes"]:
                episodes[t["top_key"]] = {tuple(e) for e in t["episodes"]}
        job.log(f"[QUEUE] Running {len(tasks)} task(s): " + ", ".join(f"#{t['id']} {t['title']}" for t in tasks))
        note, state, confirmed = await self._arr_core(job, affected, seasons, episodes, redownload, removed_files)
        log = "\n".join(e["data"] for e in list(job._logs) if isinstance(e.get("data"), str))
        for t in tasks:
            text, st = self._title_note(note, t["arr"] or "Radarr/Sonarr", confirmed.get(t["top_key"]))
            final = "failed" if state != "done" else (st or "done")
            self.arr_queue.finish(t["id"], final, text, log)
            self.audit.record(AuditEntry(batch_id=t.get("batch_id") or job.id, dry_run=False, actor="queue",
                                         library=t["library"], item_title=t["title"], rating_key=int(t["top_key"]),
                                         arr_action=text, plex_result="arr follow-up (background)"))
        job.done = True

    def queue_list(self) -> dict:
        return {"tasks": self.arr_queue.list(), "counts": self.arr_queue.counts()}

    # ── Job lifecycle ─────────────────────────────────────────────────

    def is_busy(self) -> bool:
        return self._active_job is not None and not self._active_job.done

    # Finished jobs kept for replay (so a returning page can see the outcome).
    MAX_KEPT_JOBS = 5

    def new_job(self, kind: str) -> Job:
        job = Job(uuid.uuid4().hex, kind)
        # Prune old finished jobs so their event history doesn't accumulate.
        finished = sorted((j for j in self._jobs.values() if j.done), key=lambda j: j.created_at)
        for old in finished[:-self.MAX_KEPT_JOBS]:
            self._jobs.pop(old.id, None)
        self._jobs[job.id] = job
        logger.info("Job started: %s (%s)", kind, job.id)
        return job

    def get_job(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def latest_job_info(self) -> Optional[dict]:
        """Most recent job, so a (re)loaded page can attach to it or replay it."""
        if not self._jobs:
            return None
        job = max(self._jobs.values(), key=lambda j: j.created_at)
        info = {"id": job.id, "kind": job.kind, "done": job.done}
        if job.finished_at is not None:
            info["age_s"] = round(time.time() - job.finished_at)
        return info

    def _finish_job(self, job: Job) -> None:
        job.mark_done()
        if self._active_job is job:
            self._active_job = None
        logger.info("Job finished: %s (%s)", job.kind, job.id)

    # ── ARR operations (carried over from v2) ─────────────────────────

    async def _refresh_arr_items(self, job: Job, items_dict: Dict) -> None:
        """Trigger an *arr rescan for each affected item, then send one summary
        Pushover notification listing what was rescanned, grouped by the Plex
        library name the instance maps to (e.g. "Movies 4K" rather than the raw
        "radarr4k" key). Ported/extended from ArrOperationsMixin._refresh_arr_items.
        """
        job.log(f"[ARR] Triggering rescans for {len(items_dict)} item(s)...")
        # {group_label: [display_title, ...]} preserving insertion order. The
        # group label is the Plex library name (resolved from the instance),
        # falling back to the raw instance key if no mapping exists.
        rescanned: Dict[str, List[str]] = {}
        # Fresh rescan-command map for this batch.
        self._rescan_commands = {}
        self._rescan_targets: Dict[Any, dict] = {}
        for top_key, (media_obj, library_name) in items_dict.items():
            arr_instance = self.config.library_mappings.get(library_name)
            if not arr_instance:
                continue

            is_movie = arr_instance.startswith("radarr")
            title = getattr(media_obj, "title", None)
            year = str(getattr(media_obj, "year", "")) if hasattr(media_obj, "year") else None
            if not title:
                continue

            # Group by the library name we already have for this item.
            group_label = library_name or arr_instance

            job.log(f"[ARR] Searching for '{title}' in {arr_instance}...")
            if is_movie:
                tmdbid = self._tmdb_for(media_obj)
                item_id = await self.arr.search_radarr(arr_instance, title, year, tmdbid)
                if item_id:
                    command_id = await self.arr.trigger_radarr_rescan(arr_instance, item_id, title, job.log)
                    if command_id:
                        self._rescan_commands[f"{arr_instance}:{item_id}"] = command_id
                        self._rescan_targets[top_key] = {"instance": arr_instance, "item_id": item_id,
                                                         "is_movie": True, "command_id": command_id, "title": title}
                        rescanned.setdefault(group_label, []).append(
                            f"{title}{f' ({year})' if year else ''}"
                        )
            else:
                item_id = await self._find_series(arr_instance, title, year, media_obj)
                if item_id:
                    command_id = await self.arr.trigger_sonarr_rescan(arr_instance, item_id, title, job.log)
                    if command_id:
                        self._rescan_commands[f"{arr_instance}:{item_id}"] = command_id
                        self._rescan_targets[top_key] = {"instance": arr_instance, "item_id": item_id,
                                                         "is_movie": False, "command_id": command_id, "title": title}
                        rescanned.setdefault(group_label, []).append(title)
        job.log("[ARR] Rescan requests complete.")

        await self._notify_rescan(job, rescanned)

    async def _notify_rescan(self, job: Job, rescanned: Dict[str, List[str]]) -> None:
        """Send one Pushover summary for the rescans just triggered, grouped by
        Plex library name so Movies / Movies 4K / Shows / Shows 4K are
        distinguishable.

        No-op (silent) when Pushover isn't configured or nothing was rescanned.
        Runs the blocking HTTP call off the event loop and never raises.
        """
        if not self.pushover.enabled:
            return
        if not rescanned:
            return

        lines: List[str] = []
        for group_label in sorted(rescanned.keys()):
            titles = rescanned[group_label]
            if not titles:
                continue
            if lines:
                lines.append("")
            lines.append(f"{group_label}:")
            lines.extend(f"\u2022 {t}" for t in titles)
        message = "\n".join(lines)
        if not message:
            return

        sent = await asyncio.to_thread(
            self.pushover.send, "PUM Rescan", message, job.log
        )
        if sent:
            job.log("[PUSHOVER] Rescan summary notification sent.")

    async def _track_purged_item_for_search(self, job: Job, media_obj, library_name: str,
                                            rating_key=None, purged_seasons: Dict = None,
                                            purged_episodes: Dict = None) -> None:
        """Look up the purged item in the matching ARR instance and track it.

        For movies, tracks the movie id. For shows, tracks the series id, the set
        of season numbers purged, and the specific (season, episode) pairs purged
        (so Sonarr can monitor exactly the removed episodes before searching).
        """
        arr_instance = self.config.library_mappings.get(library_name)
        if not arr_instance:
            return

        is_movie = arr_instance.startswith("radarr")
        title = getattr(media_obj, "title", None)
        year = str(getattr(media_obj, "year", "")) if hasattr(media_obj, "year") else None
        if not title:
            return

        job.log(f"[ARR-LOOKUP] Looking up '{title}' in {arr_instance}...")
        if is_movie:
            tmdbid = self._tmdb_for(media_obj)
            item_id = await self.arr.search_radarr(arr_instance, title, year, tmdbid)
        else:
            item_id = await self._find_series(arr_instance, title, year, media_obj)

        if not item_id:
            job.log(f"[ARR-LOOKUP] Could not find '{title}'")
            return

        self.purged_items.setdefault(arr_instance, [])
        if is_movie:
            if not any(p.get("id") == item_id for p in self.purged_items[arr_instance]):
                self.purged_items[arr_instance].append(
                    {"id": item_id, "title": f"{title} ({year})", "type": "movie"}
                )
                job.log(f"[ARR-LOOKUP] Tracked movie ID {item_id}")
        else:
            seasons = sorted((purged_seasons or {}).get(rating_key, set()))
            # (season, episode) pairs -> list for JSON-friendliness.
            episodes = sorted((purged_episodes or {}).get(rating_key, set()))
            existing = next(
                (p for p in self.purged_items[arr_instance] if p.get("series_id") == item_id),
                None,
            )
            if existing:
                # Merge any newly-affected seasons/episodes into the existing entry.
                existing["seasons"] = sorted(set(existing.get("seasons", [])) | set(seasons))
                existing_eps = {tuple(e) for e in existing.get("episodes", [])}
                existing["episodes"] = sorted(existing_eps | set(episodes))
            else:
                # Total season count drives the rescan-wait timeout scaling
                # (RescanSeries re-reads the whole series).
                season_count = await asyncio.to_thread(
                    self.arr.get_series_season_count, arr_instance, item_id
                )
                self.purged_items[arr_instance].append(
                    {"series_id": item_id, "title": title, "type": "series",
                     "seasons": seasons, "episodes": [list(e) for e in episodes],
                     "season_count": season_count}
                )
                season_str = ", ".join(f"S{n:02d}" for n in seasons) if seasons else "(none)"
                ep_str = ", ".join(f"S{s:02d}E{e:02d}" for s, e in episodes) if episodes else "(none)"
                job.log(f"[ARR-LOOKUP] Tracked series ID {item_id} ({season_count} season(s)), "
                        f"seasons: {season_str}, episodes: {ep_str}")

    async def _find_series(self, arr_instance: str, title: str, year, media_obj) -> Optional[int]:
        folder = getattr(media_obj, "folder", None)
        if isinstance(folder, str) and folder:
            return await self.arr.search_sonarr(arr_instance, title, year, folder=folder)
        return await self.arr.search_sonarr(arr_instance, title, year)

    def _tmdb_for(self, media_obj) -> Optional[str]:
        try:
            if hasattr(media_obj, "media") and len(media_obj.media) > 0:
                if len(media_obj.media[0].parts) > 0:
                    file_path = media_obj.media[0].parts[0].file
                    _, _, tmdbid = self.arr.extract_tmdb_from_path(file_path)
                    return tmdbid
        except Exception:
            pass
        return None

    def pending_arr_count(self) -> int:
        return sum(len(v) for v in self.purged_items.values())

    @staticmethod
    def _rescan_timeout_for(is_movie: bool, season_count: int,
                            base_timeout: int, max_timeout: int) -> int:
        """Compute the rescan-wait timeout for an item.

        Movies use the flat base timeout. Shows scale by season count, because
        RescanSeries re-reads the whole series and more seasons take longer:

            factor = 1 + (season_count - 1) * 0.5

        So 1 season = 1.0x, 2 = 1.5x, 3 = 2.0x, 4 = 2.5x, ... The result is
        capped at ``max_timeout``. A show with an unknown/zero season count
        falls back to the base timeout (factor 1.0).
        """
        if is_movie or not season_count or season_count <= 1:
            return base_timeout
        factor = 1.0 + (season_count - 1) * 0.5
        scaled = int(round(base_timeout * factor))
        if max_timeout and scaled > max_timeout:
            return max_timeout
        return scaled

    async def _verify_and_reretry_rescan(self, job: Job, arr_instance: str, item: dict,
                                         rescan_timeout: int) -> None:
        """Confirm Sonarr registered the deletions; re-rescan if not.

        After the initial rescan, checks that the purged (season, episode) pairs
        now report hasFile=false in Sonarr. If any still show a file, the rescan
        ran before the deletion was visible: wait ARR_RESCAN_RETRY_DELAY seconds,
        fire RescanSeries again, wait for it, and re-verify. up to
        ARR_RESCAN_VERIFY_RETRIES times. After that, proceed anyway with a warning.
        """
        item_id = item.get("series_id")
        title = item.get("title", "Unknown")
        episodes = [tuple(e) for e in item.get("episodes", [])]
        if not item_id or not episodes:
            return

        all_removed, still_present = await asyncio.to_thread(
            self.arr.verify_episodes_removed, arr_instance, item_id, episodes
        )
        if all_removed:
            job.log(f"[ARR] Verified Sonarr sees {len(episodes)} purged episode(s) "
                    f"as missing for '{title}'.")
            return

        retries = self.config.arr_rescan_verify_retries
        delay = self.config.arr_rescan_retry_delay
        for attempt in range(1, retries + 1):
            present_str = ", ".join(f"S{s:02d}E{e:02d}" for s, e in still_present)
            job.log(f"[WARN] Sonarr still shows file(s) present for '{title}' "
                    f"({present_str}); re-rescanning (attempt {attempt}/{retries}) "
                    f"after {delay}s...")
            await asyncio.sleep(delay)
            command_id = await self.arr.trigger_sonarr_rescan(
                arr_instance, item_id, title, job.log
            )
            if command_id:
                await self.arr.wait_for_command(
                    arr_instance, command_id, rescan_timeout, label="rescan", log_callback=job.log
                )
            all_removed, still_present = await asyncio.to_thread(
                self.arr.verify_episodes_removed, arr_instance, item_id, episodes
            )
            if all_removed:
                job.log(f"[ARR] Verified after re-rescan: Sonarr sees the purged "
                        f"episode(s) as missing for '{title}'.")
                return

        present_str = ", ".join(f"S{s:02d}E{e:02d}" for s, e in still_present)
        job.log(f"[WARN] After {retries} re-rescan(s), Sonarr still shows file(s) "
                f"present for '{title}' ({present_str}); proceeding with search anyway.")

    async def _search_arr(self, job: Job) -> None:
        """Per affected item: wait for its rescan to finish, set monitored, then search.

        Step 1 (rescan) was triggered in ``_refresh_arr_items`` right after the
        purge. Here, before searching each item, we wait for that item's rescan
        command to report completed (bounded by a timeout that, for shows, scales
        with the season count), so the search isn't issued before *arr has
        finished re-reading the disk and marked the files missing. On
        timeout/failure we log a warning and search anyway. Then:
          * Movies: set the movie monitored, then MoviesSearch.
          * Shows:  monitor the purged season(s) + episodes, then EpisodeSearch for
            exactly those episodes (never a whole season: see trigger_episode_search).
        """
        total = self.pending_arr_count()
        if total == 0:
            return
        job.log(f"[ARR-SEARCH] Monitoring + searching {total} item(s)...")
        base_timeout = self.config.arr_rescan_timeout
        max_timeout = self.config.arr_rescan_timeout_max
        current = 0
        for arr_instance, items in self.purged_items.items():
            is_movie = arr_instance.startswith("radarr")
            for item in items:
                if job.cancelled:
                    job.log("[CANCELLED] ARR search cancelled by user.")
                    self.purged_items = {}
                    await job.emit("arr_search_result", {"pending_arr_search": 0})
                    return
                current += 1
                title = item.get("title", "Unknown")
                item_id = item.get("id") if is_movie else item.get("series_id")
                if not item_id:
                    continue

                # Wait for this item's rescan to complete before searching, so
                # the search sees the files as missing. For shows the timeout is
                # scaled by the season count, since RescanSeries re-reads the
                # whole series and more seasons take longer.
                command_id = self._rescan_commands.get(f"{arr_instance}:{item_id}")
                if command_id:
                    timeout = self._rescan_timeout_for(
                        is_movie, item.get("season_count", 0), base_timeout, max_timeout
                    )
                    await self.arr.wait_for_command(
                        arr_instance, command_id, timeout, label="rescan", log_callback=job.log
                    )

                # For shows, confirm Sonarr actually registered the deletions
                # (purged episodes now report hasFile=false). If not, the rescan
                # ran before the change was visible; wait and rescan again, up to
                # a bounded number of retries, then proceed anyway with a warning.
                # (The removed files were already confirmed gone from Radarr/Sonarr, with rescans re-run
                # if needed, in _confirm_rescans; the old per-episode hasFile check is not repeated, as it
                # is wrong for episodes that keep a good copy.)

                if is_movie:
                    # Step 2: monitor, Step 3: search.
                    await self.arr.set_movie_monitored(arr_instance, item_id, title, True, job.log)
                    job.log(f"[ARR-SEARCH] Searching '{title}' ({current}/{total})")
                    await self.arr.trigger_movie_search(arr_instance, item_id, title, job.log)
                else:
                    seasons = item.get("seasons", [])
                    episodes = item.get("episodes", [])  # list of [season, episode]
                    if seasons:
                        # Step 2a: monitor the affected season(s) (verified).
                        await self.arr.set_seasons_monitored(
                            arr_instance, item_id, title, seasons, True, job.log
                        )
                        # Step 2b: monitor the specific purged episodes. Season-level
                        # monitoring alone does not flip existing episodes, and
                        # SeasonSearch only grabs monitored episodes, so this is
                        # what actually makes the search find the removed files.
                        if episodes:
                            await self.arr.set_episodes_monitored(
                                arr_instance, item_id, title, episodes, True, job.log
                            )
                        # Step 3: search exactly the removed episodes (EpisodeSearch). Not
                        # SeasonSearch: the rescan marked every broken file of the series missing,
                        # including episodes this run left alone (e.g. last copies during a "Good
                        # Copy" fix), and a season search would download those too.
                        if episodes:
                            await self.arr.trigger_episode_search(
                                arr_instance, item_id, title, episodes, job.log
                            )
                        else:
                            job.log(f"[ARR-SEARCH] No specific episodes recorded for '{title}'; "
                                    f"searching season(s) {', '.join(f'S{int(s):02d}' for s in seasons)}.")
                            for sn in seasons:
                                if job.cancelled:
                                    break
                                await self.arr.trigger_season_search(
                                    arr_instance, item_id, sn, title, job.log
                                )
                    else:
                        # No specific seasons recorded: fall back to a series-wide
                        # search of whatever is already monitored.
                        job.log(f"[ARR-MONITOR] No specific seasons recorded for '{title}'; "
                                f"running a series-wide search of monitored episodes.")
                        await self.arr.trigger_series_search(arr_instance, item_id, title, job.log)

                if current < total:
                    await asyncio.sleep(self.config.search_rate_limit_seconds)
        job.log(f"[ARR-SEARCH] Complete. Processed {total} item(s).")
        self.purged_items = {}
        self._rescan_commands = {}
        await job.emit("arr_search_result", {"pending_arr_search": 0})


def _raw(obj, key):
    """Read an attribute exactly as Plex sent it in the listing.

    Never use getattr() on plexapi list items for optional fields: when a value is missing
    (e.g. originalTitle, or a title with no year/poster) plexapi silently re-fetches the whole
    item from Plex, one request per item, which made large libraries take ~10 s to load.
    """
    data = getattr(obj, "_data", None)
    if data is None:
        return None
    return data.attrib.get(key)


def library_item(obj, library_name: str, media_type: str) -> dict:
    title = _raw(obj, "title") or ""
    year = _raw(obj, "year")
    seasons = _raw(obj, "childCount") if media_type == "show" else None
    return {
        "id": str(_raw(obj, "ratingKey")),
        "title": title,
        "original_title": _raw(obj, "originalTitle"),            # also searchable
        "year": int(year) if year and str(year).isdigit() else None,
        "library_name": library_name,
        "thumb": _raw(obj, "thumb"),
        # Plex's own match id: identical for the same title in Shows and Shows 4K. Used to show
        # those twins as one poster. Unmatched/local items never merge.
        "guid": _match_guid(_raw(obj, "guid")),
        "seasons": int(seasons) if seasons and str(seasons).isdigit() else None,
        "sort_key": (_raw(obj, "titleSort") or title).lower(),
        # For the Search sort menu: Plex's release date (YYYY-MM-DD) and when it was added (epoch seconds).
        "released": _raw(obj, "originallyAvailableAt") or None,
        "added_at": int(_raw(obj, "addedAt")) if str(_raw(obj, "addedAt") or "").isdigit() else None,
    }


# Bump when the cached Search list gains fields, so lists saved by an older version are re-read.
# 2: shows carry last_episode_at / episode_rank ("Last episode added" sort).
LIBRARY_CACHE_SCHEMA = 2
# How many of each show library's most recently added episodes are read for exact dates.
RECENT_EPISODES = 5000


def _section_items(section, media_type: str):
    """All titles of a library. Shows come in Plex's "Last Episode Date Added" order (newest first),
    so each show's position in that order is known; falls back to the plain listing if this Plex
    or plexapi doesn't accept that sort."""
    if media_type == "show":
        try:
            return section.search(sort="episode.addedAt:desc")
        except Exception as e:
            logger.warning("'%s': Plex wouldn't sort by last episode added (%s); using the plain list",
                           section.title, e)
    return section.all()


def _recent_episode_dates(section, limit: int = RECENT_EPISODES) -> Dict[str, int]:
    """{show ratingKey: when its newest episode was added (epoch s)}, from the library's `limit`
    most recently added episodes, read in one light request (no media/people elements). Shows whose
    newest episode is older than that window are absent; apply_last_episode_dates fills those in."""
    path = (f"/library/sections/{section.key}/all?type=4&sort=addedAt:desc"
            f"&X-Plex-Container-Start=0&X-Plex-Container-Size={int(limit)}"
            "&excludeElements=Media,Genre,Director,Writer,Role,Country,Guid,Field,Image,UltraBlurColors,Rating")
    root = section._server.query(path)
    dates: Dict[str, int] = {}
    for el in root:
        show = el.attrib.get("grandparentRatingKey")
        added = el.attrib.get("addedAt")
        if show and added and added.isdigit():
            dates[show] = max(dates.get(show, 0), int(added))
    return dates


def apply_last_episode_dates(rows: List[dict], dates: Dict[str, int]) -> None:
    """Give each show (rows in Plex's last-episode-added order, newest first) `episode_rank` (its
    position in that order) and `last_episode_at` (epoch s): the exact date when its newest episode
    is among the recent ones read, otherwise an estimate that keeps Plex's order: no later than the
    show above it, and its own added date when that is earlier."""
    prev = None
    for rank, row in enumerate(rows):
        exact = dates.get(row["id"])
        if exact:
            val = exact
        else:
            val = row.get("added_at")
            if prev is not None and (val is None or val > prev):
                val = prev
        if prev is not None and val is not None and val > prev:
            val = prev                       # never above the show Plex puts before it
        row["episode_rank"] = rank
        row["last_episode_at"] = val
        if val is not None:
            prev = val


def _match_guid(guid):
    if not guid or not isinstance(guid, str):
        return None
    if guid.startswith(("local://", "com.plexapp.agents.none")):
        return None
    return guid


class _ArrPart:
    def __init__(self, file: str):
        self.file = file


class _ArrMedia:
    def __init__(self, parts: list):
        self.parts = parts


class _ArrTarget:
    """Minimal stand-in for a plexapi Movie/Show, carrying only what the v2 ARR flow reads."""

    def __init__(self, title: str, year, media: list, folder: Optional[str] = None):
        self.title = title
        self.folder = folder      # show folder name on disk, when that's all we know the show by
        if year:
            self.year = year  # the v2 helpers test hasattr(obj, "year")
        self.media = media


class _NullIndex:
    """Placeholder used only to validate the guard configuration at startup."""

    def exists(self, target: str) -> bool:
        raise TargetIndexError("no index")

    def confirm_absent(self, target: str) -> bool:
        raise TargetIndexError("no index")
