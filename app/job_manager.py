"""Job manager: the bridge between the carried-over core logic and the web layer.

The original TUI kept all state in the ``App`` instance and pushed progress to a
Textual ``Log`` widget via ``log_callback``. Here, the same orchestration logic
lives in ``JobManager``; progress is recorded on each ``Job`` (with replayable
history) and fanned out to any SSE subscribers. Jobs never depend on a browser
being connected.

Design notes
------------
* Single worker process, single user. State is held in memory, mirroring the
  TUI. No database, no Celery/Redis. This matches the original tool's scope.
* One operation (scan or purge) runs at a time. ``start_job`` refuses to start a
  second while one is running, exactly like the TUI's ``operation_in_progress``.
* ``dry_run`` is resolved per-purge from the request, defaulting to the config
  value, so the UI's dry-run toggle is authoritative.
"""

import os
import time
import uuid
import asyncio
import logging
import threading
from collections import deque
from typing import Dict, List, Optional, Any

from core.config import Config
from core.plex_handler import PlexHandler
from core.arr_handler import ArrHandler
from core.pushover import PushoverClient
from models.types import ScanTarget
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
    "[LIBRARY]", "[UPDATE]", "[WAIT]", "[DRY-RUN", "[DELETING", "[INFO",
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
    """Owns the Plex connection, the library cache, and operation orchestration."""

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

        # Library cache: {"movie": [items...], "show": [items...]}
        # Each item: {id, title, year, library_name, display_string, plex_obj, section}
        self._library_cache: Dict[str, List[dict]] = {"movie": [], "show": []}
        self._sections_cache: Dict[str, list] = {"movie": [], "show": []}

        # Broken-item working set, keyed by part_id (string), mirrors the TUI.
        self.broken_items_cache: Dict[str, dict] = {}
        # Most recent scan's broken file list, for the UI to render.
        self.last_broken_files: List[dict] = []

        # ARR purge tracking
        self.purged_items: Dict[str, list] = {}
        # Rescan command ids captured during the post-purge refresh, keyed by
        # "<arr_instance>:<item_id>", so the search step can wait for the
        # matching rescan to complete before searching that item.
        self._rescan_commands: Dict[str, int] = {}

        # Concurrency guard
        self._active_job: Optional[Job] = None
        self._jobs: Dict[str, Job] = {}
        self._lock = asyncio.Lock()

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
                self.config.scan_use_local_filecheck,
                self.config.scan_filecheck_timeout,
                self.config.scan_check_zero_byte,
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

    async def load_libraries(self, media_type: str) -> dict:
        """Load (and cache) the movie or show list. media_type is 'movie' or 'show'."""
        if not self.connected and not await self.connect():
            return {"ok": False, "error": self.connection_error or "Not connected to Plex"}

        allowed = (
            self.config.movie_libraries if media_type == "movie"
            else self.config.tv_libraries
        )

        try:
            sections, excluded = await asyncio.to_thread(
                self.plex.get_library_sections, media_type, allowed
            )
        except Exception as e:
            return {"ok": False, "error": f"Failed to query Plex libraries: {e}"}

        if not sections:
            return {"ok": False, "error": f"No library sections found for type '{media_type}'."}

        items: List[dict] = []
        for section in sections:
            library_name = section.title
            try:
                section_items = await asyncio.to_thread(section.all)
            except Exception as e:
                return {"ok": False, "error": f"Failed to load items from '{library_name}': {e}"}

            for obj in section_items:
                year = getattr(obj, "year", None)
                year_str = f" ({year})" if year else ""
                items.append({
                    "id": str(obj.ratingKey),
                    "title": obj.title,
                    "year": year,
                    "library_name": library_name,
                    "display_string": f"{obj.title}{year_str} [{library_name}]",
                    "sort_key": obj.title.lower(),
                    "plex_obj": obj,
                    "section": section,
                })

        items.sort(key=lambda x: x["sort_key"])
        self._library_cache[media_type] = items
        self._sections_cache[media_type] = sections

        return {
            "ok": True,
            "excluded": excluded,
            "sections": [s.title for s in sections],
            "count": len(items),
            # Strip non-serialisable plex objects for the client payload.
            "items": [
                {
                    "id": it["id"],
                    "title": it["title"],
                    "year": it["year"],
                    "library_name": it["library_name"],
                    "display_string": it["display_string"],
                }
                for it in items
            ],
        }

    def get_cached_item(self, media_type: str, item_id: str) -> Optional[dict]:
        for it in self._library_cache.get(media_type, []):
            if it["id"] == item_id:
                return it
        return None

    def get_all_cached(self, media_type: str) -> List[dict]:
        return list(self._library_cache.get(media_type, []))

    async def get_seasons(self, show_id: str) -> dict:
        """Return the season list for a show (plus an [All Seasons] sentinel)."""
        item = self.get_cached_item("show", show_id)
        if not item:
            return {"ok": False, "error": "Show not found in cache. Reload the library."}

        show = item["plex_obj"]
        try:
            seasons = await asyncio.to_thread(show.seasons)
        except Exception as e:
            return {"ok": False, "error": f"Failed to load seasons for '{show.title}': {e}"}

        result = [{"id": "all", "title": "[All Seasons]", "type": "entire_show"}]
        for season in seasons:
            s_title = getattr(season, "title", None)
            s_index = getattr(season, "index", None)
            if not s_title or s_index is None:
                continue
            display = s_title if str(s_title).strip() else f"Season {s_index}"
            result.append({
                "id": str(season.ratingKey),
                "index": s_index,
                "title": display,
                "type": "season",
            })
        return {"ok": True, "seasons": result}

    def _get_season_obj(self, show_item: dict, season_id: str):
        """Resolve a season id back to a Plex Season object (or the show for 'all')."""
        show = show_item["plex_obj"]
        if season_id == "all":
            return show
        for season in show.seasons():
            if str(season.ratingKey) == season_id:
                return season
        return None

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

    # ── Scan ──────────────────────────────────────────────────────────

    async def start_scan(self, media_type: str, selection: dict) -> dict:
        """Validate and launch a scan job. Returns {ok, job_id} or {ok:False,error}."""
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}

        targets, error = self._build_scan_targets(media_type, selection)
        if error:
            return {"ok": False, "error": error}
        if not targets:
            return {"ok": False, "error": "Nothing selected to scan."}

        job = self.new_job("scan")
        self._active_job = job
        season_obj = selection.get("_resolved_season")  # only set for single-show scans
        asyncio.ensure_future(self._run_scan(job, media_type, targets, season_obj))
        return {"ok": True, "job_id": job.id, "target_count": len(targets)}

    def _build_scan_targets(self, media_type: str, selection: dict):
        """Translate a UI selection into ScanTarget objects.

        selection = {
          "mode": "items",           # always item-based now
          "item_ids": [...],          # the exact ids to scan
          "season_id": "all"|"<id>",  # shows only, single-show scans
        }

        Note: there is deliberately no "scan the whole library" branch. The
        client always sends the explicit set of ids to scan, including for its
        "All" checkbox (which sends every id currently visible under the active
        filter). This is a safety measure: a stale/old client that somehow asked
        to scan everything gets "No items selected" instead of silently scanning
        (and potentially later purging) the entire library.
        """
        targets: List[ScanTarget] = []

        item_ids = selection.get("item_ids", [])
        if not item_ids:
            return [], "No items selected."

        # TV single-show scan with a specific season is handled specially: we
        # resolve the season object and stash it on the selection for the runner.
        if media_type == "show" and len(item_ids) == 1:
            show_item = self.get_cached_item("show", item_ids[0])
            if not show_item:
                return [], "Selected show not found in cache. Reload the library."
            season_id = selection.get("season_id", "all")
            season_obj = self._get_season_obj(show_item, season_id)
            if season_obj is None:
                return [], "Selected season could not be resolved."
            selection["_resolved_season"] = season_obj
            targets.append(ScanTarget(
                plex_obj=show_item["plex_obj"],
                library_section=show_item["section"],
                library_name=show_item["library_name"],
                display_title=show_item["title"],
            ))
            return targets, None

        for item_id in item_ids:
            it = self.get_cached_item(media_type, item_id)
            if not it:
                return [], "A selected item was not found in cache. Reload the library."
            targets.append(ScanTarget(
                plex_obj=it["plex_obj"],
                library_section=it["section"],
                library_name=it["library_name"],
                display_title=it["title"],
            ))
        return targets, None

    async def _run_scan(self, job: Job, media_type: str, targets: List[ScanTarget], season_obj,
                        finish: bool = True) -> bool:
        """Execute a scan, emitting log + result events. Ported from ScanningMixin.

        Returns True if the scan ran to completion (or was cancelled cleanly),
        False on error. ``finish=False`` lets the automatic chain reuse this
        inside its own job without ending it.
        """
        ok = False
        try:
            self.broken_items_cache.clear()
            self.last_broken_files = []
            broken_payload: List[dict] = []

            total = len(targets)
            job.log(f"Starting scan of {total} {'item' if total == 1 else 'items'} "
                    f"({'TV' if media_type == 'show' else 'Movies'})...")

            for idx, target in enumerate(targets, start=1):
                if job.cancelled:
                    job.log("[CANCELLED] Scan cancelled by user.")
                    break

                job.log(f"[SCAN] Scanning {idx}/{total}: {target.display_title}")
                await asyncio.sleep(0)

                if media_type == "show":
                    await self._scan_one_show(job, target, season_obj, broken_payload)
                else:
                    await self._scan_one_movie(job, target, broken_payload)

            self.last_broken_files = broken_payload
            job.log(f"Scan complete. Found {len(broken_payload)} unavailable media entries.")
            await job.emit("scan_result", {"broken_files": broken_payload})
            ok = True
        except Exception as e:
            job.log(f"[ERROR] Scan failed: {e}")
        finally:
            if finish:
                self._finish_job(job)
        return ok

    async def _scan_one_movie(self, job: Job, target: ScanTarget, broken_payload: List[dict]) -> None:
        if self.config.update_library_before_scanning:
            ok = await self.plex.update_library(
                target.plex_obj, "movie", target.library_section.key,
                self.config.plex_scan_timeout, job.log,
            )
            if not ok:
                job.log(f"[WARN] Library update failed for {target.display_title}, continuing...")

        broken_files = await asyncio.to_thread(
            self.plex.scan_item_for_broken_files, target.plex_obj, job.log
        )
        for broken in broken_files:
            self._record_broken(target, broken, broken_payload,
                                 label=f"[{target.display_title}] Movie")

    async def _scan_one_show(self, job: Job, target: ScanTarget, season_obj, broken_payload: List[dict]) -> None:
        # season_obj is set only for single-show scans; for multi/all, scan whole show.
        scan_obj = season_obj if season_obj is not None else target.plex_obj
        is_all_seasons = hasattr(scan_obj, "seasons")

        if self.config.update_library_before_scanning:
            if is_all_seasons:
                job.log(f"[LIBRARY] Updating entire show: '{target.display_title}'")
                await self.plex.update_library(
                    scan_obj, "show", target.library_section.key,
                    self.config.plex_scan_timeout, job.log,
                )
            else:
                job.log(f"[LIBRARY] Updating season: '{getattr(scan_obj, 'title', '')}'")
                await self.plex.update_library(
                    scan_obj, "season", target.library_section.key,
                    self.config.plex_scan_timeout, job.log,
                )

        try:
            episodes = await asyncio.to_thread(scan_obj.episodes)
        except Exception as e:
            job.log(f"[ERROR] Failed to load episodes for '{target.display_title}': {e}")
            return

        total_eps = len(episodes)
        for ep_idx, episode in enumerate(episodes, start=1):
            if job.cancelled:
                return
            job.log(f"[SCAN] [{target.display_title}] "
                    f"[{ep_idx}/{total_eps}] S{episode.seasonNumber:02d}E{episode.index:02d} - {episode.title}")
            await asyncio.sleep(0)
            broken_files = await asyncio.to_thread(
                self.plex.scan_item_for_broken_files, episode, job.log
            )
            for broken in broken_files:
                sn = broken["season_number"]
                en = broken["episode_index"]
                self._record_broken(
                    target, broken, broken_payload,
                    label=f"[{target.display_title}] S{sn:02d}E{en:02d}",
                )

    def _record_broken(self, target: ScanTarget, broken: dict, broken_payload: List[dict], label: str) -> None:
        part_id = str(broken["part_id"])
        self.broken_items_cache[part_id] = {
            "parent_metadata_id": broken["parent_metadata_id"],
            "media_id": broken["media_id"],
            "part_id": broken["part_id"],
            "file_path": broken["file_path"],
            "season_number": broken.get("season_number"),    # None for movies
            "episode_index": broken.get("episode_index"),    # None for movies
            "media_obj": target.plex_obj,
            "library_section": target.library_section,
        }
        broken_payload.append({
            "part_id": part_id,
            "file_path": broken["file_path"],
            "label": label,
            "display": f"{label} - Part {part_id}: {broken['file_path']}",
        })

    # ── Purge ─────────────────────────────────────────────────────────

    async def start_purge(self, part_ids: Optional[List[str]], dry_run: Optional[bool]) -> dict:
        """Launch a purge job. If part_ids is None, purge all from the last scan."""
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}
        if not self.broken_items_cache:
            return {"ok": False, "error": "No broken files to purge. Run a scan first."}

        if part_ids is None:
            part_ids = list(self.broken_items_cache.keys())
        else:
            part_ids = [pid for pid in part_ids if pid in self.broken_items_cache]
        if not part_ids:
            return {"ok": False, "error": "None of the requested items are in the current scan set."}

        effective_dry_run = self.config.default_dry_run if dry_run is None else bool(dry_run)

        job = self.new_job("purge")
        self._active_job = job
        asyncio.ensure_future(self._run_purge(job, part_ids, effective_dry_run))
        return {"ok": True, "job_id": job.id, "count": len(part_ids), "dry_run": effective_dry_run}

    async def _run_purge(self, job: Job, part_ids: List[str], dry_run: bool,
                         finish: bool = True) -> bool:
        """Execute a purge. Ported from PurgingMixin.

        Returns True on completion, False on error. See _run_scan for ``finish``.
        """
        ok = False
        try:
            job.log(f"Starting purge ({'DRY-RUN' if dry_run else 'LIVE'})...")
            media_items_to_refresh: Dict[Any, tuple] = {}
            self.purged_items = {}
            # Track which season numbers were purged per show (by ratingKey),
            # so Sonarr monitors only the affected seasons.
            purged_seasons: Dict[Any, set] = {}
            # Track the specific (season, episode) pairs purged per show, so
            # Sonarr monitors exactly the removed episodes (season-level monitoring
            # alone does not flip existing episodes to monitored).
            purged_episodes: Dict[Any, set] = {}
            # Per show/movie (by ratingKey): (media_obj, library_name). The ARR
            # lookup is done once per item AFTER the purge loop, when the full
            # set of affected seasons is known.
            affected_items: Dict[Any, tuple] = {}

            total = len(part_ids)
            purged_count = 0
            removed_part_ids: List[str] = []

            for index, part_id in enumerate(part_ids, start=1):
                if job.cancelled:
                    job.log("[CANCELLED] Purge cancelled by user.")
                    break

                cache_data = self.broken_items_cache.get(part_id, {})
                parent_metadata_id = cache_data.get("parent_metadata_id")
                media_id = cache_data.get("media_id")
                file_path = cache_data.get("file_path")

                if not (parent_metadata_id and media_id):
                    continue

                # 1) Filesystem removal (this is the broken-symlink / missing-file cleanup)
                if file_path and os.path.lexists(file_path):
                    if dry_run:
                        job.log(f"[DRY-RUN: {index} of {total}] Would delete: {file_path}")
                    else:
                        try:
                            os.remove(file_path)
                            job.log(f"[DELETING: {index} of {total}] Deleted: {file_path}")
                            purged_count += 1
                        except Exception as e:
                            job.log(f"[WARN] Failed to remove '{file_path}': {e}")
                    await asyncio.sleep(0)
                elif file_path:
                    if dry_run:
                        job.log(f"[DRY-RUN: {index} of {total}] Path not present on disk: {file_path}")
                    else:
                        job.log(f"[INFO: {index} of {total}] Path already gone: {file_path}")

                # 2) Plex DB removal + ARR tracking (live only)
                if not dry_run:
                    if await asyncio.to_thread(
                        self.plex.execute_media_item_purge, parent_metadata_id, media_id
                    ):
                        removed_part_ids.append(part_id)
                        media_obj = cache_data.get("media_obj")
                        section = cache_data.get("library_section")
                        season_number = cache_data.get("season_number")
                        episode_index = cache_data.get("episode_index")
                        if media_obj and section:
                            key = media_obj.ratingKey
                            # Accumulate affected seasons + the specific episodes,
                            # and remember the object/library for this show. The
                            # ARR lookup is deferred until after the loop, once ALL
                            # purged seasons/episodes are known, so a show with
                            # broken episodes across several seasons monitors every
                            # affected season and episode (not just the first seen).
                            if season_number is not None:
                                purged_seasons.setdefault(key, set()).add(int(season_number))
                                if episode_index is not None:
                                    purged_episodes.setdefault(key, set()).add(
                                        (int(season_number), int(episode_index))
                                    )
                            if self.config.refresh_arr_after_purge and key not in media_items_to_refresh:
                                media_items_to_refresh[key] = (media_obj, section.title)
                            if key not in affected_items:
                                affected_items[key] = (media_obj, section.title)
                    else:
                        job.log("[ERROR] Failed to purge item from Plex database.")
                    await asyncio.sleep(0)

            if dry_run:
                job.log("Dry-run complete. No changes made.")
                await job.emit("purge_result", {"dry_run": True, "removed": []})
            else:
                for pid in removed_part_ids:
                    self.broken_items_cache.pop(pid, None)
                job.log(f"Purge complete. {purged_count} file(s) purged.")

                if media_items_to_refresh and self.config.refresh_arr_after_purge:
                    # Debounce: give the filesystem deletions a moment to settle
                    # before asking *arr to rescan, so the rescan doesn't read the
                    # pre-delete state. (Firing the rescan immediately was landing
                    # before the deletion registered, so a single rescan missed it
                    # and a later manual refresh was needed.)
                    debounce = self.config.arr_rescan_debounce
                    if debounce > 0:
                        job.log(f"[ARR] Waiting {debounce}s before rescan (debounce)...")
                        await asyncio.sleep(debounce)
                    await self._refresh_arr_items(job, media_items_to_refresh)

                # ARR lookup, deferred until here so every affected season is
                # known. Builds self.purged_items (movie ids / series ids + the
                # full set of purged season numbers per show).
                if self.config.search_after_purge_mode != "off":
                    for key, (media_obj, library_name) in affected_items.items():
                        await self._track_purged_item_for_search(
                            job, media_obj, library_name, key, purged_seasons, purged_episodes
                        )

                pending = sum(len(v) for v in self.purged_items.values())
                await job.emit("purge_result", {
                    "dry_run": False,
                    "removed": removed_part_ids,
                    "pending_arr_search": pending,
                })

                if self.config.search_after_purge_mode == "all" and self.purged_items:
                    job.log("[ARR-SEARCH] Auto-triggering search (mode=all)...")
                    await self._search_arr(job)
            ok = True
        except Exception as e:
            job.log(f"[ERROR] Purge failed: {e}")
        finally:
            if finish:
                self._finish_job(job)
        return ok

    # ── ARR operations ────────────────────────────────────────────────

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
        for media_obj, library_name in items_dict.values():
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
                        rescanned.setdefault(group_label, []).append(
                            f"{title}{f' ({year})' if year else ''}"
                        )
            else:
                item_id = await self.arr.search_sonarr(arr_instance, title, year)
                if item_id:
                    command_id = await self.arr.trigger_sonarr_rescan(arr_instance, item_id, title, job.log)
                    if command_id:
                        self._rescan_commands[f"{arr_instance}:{item_id}"] = command_id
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
            item_id = await self.arr.search_sonarr(arr_instance, title, year)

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

    async def start_arr_search(self) -> dict:
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}
        if not self.purged_items:
            return {"ok": False, "error": "No purged items to search for."}
        job = self.new_job("arr_search")
        self._active_job = job
        asyncio.ensure_future(self._run_arr_search(job))
        return {"ok": True, "job_id": job.id, "count": self.pending_arr_count()}

    async def _run_arr_search(self, job: Job) -> None:
        try:
            await self._search_arr(job)
        finally:
            self._finish_job(job)

    # ── Automatic chain: Scan -> Purge -> Search ARR ──────────────────
    #
    # Runs entirely server-side as ONE job, so it completes regardless of
    # whether any browser is connected. Previously the browser orchestrated the
    # three steps, so backgrounding the page (iOS Safari drops the EventSource)
    # broke the chain after whichever step was running.

    async def start_auto(self, media_type: str, selection: dict, dry_run: Optional[bool]) -> dict:
        if self.is_busy():
            return {"ok": False, "error": "Another operation is already running."}
        targets, error = self._build_scan_targets(media_type, selection)
        if error:
            return {"ok": False, "error": error}
        if not targets:
            return {"ok": False, "error": "Nothing selected to scan."}

        effective_dry_run = self.config.default_dry_run if dry_run is None else bool(dry_run)
        job = self.new_job("auto")
        self._active_job = job
        season_obj = selection.get("_resolved_season")
        asyncio.ensure_future(self._run_auto(job, media_type, targets, season_obj, effective_dry_run))
        return {"ok": True, "job_id": job.id, "target_count": len(targets),
                "dry_run": effective_dry_run}

    async def _run_auto(self, job: Job, media_type: str, targets: List[ScanTarget],
                        season_obj, dry_run: bool) -> None:
        try:
            job.log(f">> AUTOMATIC: starting ({'DRY-RUN' if dry_run else 'LIVE'}).")

            # Step 1: scan
            if not await self._run_scan(job, media_type, targets, season_obj, finish=False):
                job.log("[ERROR] Automatic stopped: scan failed.")
                return
            if job.cancelled:
                job.log("[CANCELLED] Automatic stopped after scan.")
                return
            if not self.broken_items_cache:
                job.log(">> AUTOMATIC: no broken files found. Nothing to purge. Done.")
                return

            # Step 2: purge everything found by this scan
            if not await self._run_purge(job, list(self.broken_items_cache.keys()), dry_run,
                                         finish=False):
                job.log("[ERROR] Automatic stopped: purge failed.")
                return
            if job.cancelled:
                job.log("[CANCELLED] Automatic stopped after purge.")
                return
            if dry_run:
                job.log(">> AUTOMATIC: dry-run complete. No files deleted, no ARR search performed.")
                return

            # Step 3: ARR monitor + search
            if self.config.search_after_purge_mode == "off":
                job.log(">> AUTOMATIC: ARR search is disabled (SEARCH_AFTER_PURGE_MODE=off). Done.")
                return
            if self.pending_arr_count() == 0:
                # Either nothing matched in Radarr/Sonarr, or mode=all already
                # searched inside the purge step.
                job.log(">> AUTOMATIC: nothing pending for Radarr/Sonarr search. Done.")
                return
            await self._search_arr(job)
            job.log(">> AUTOMATIC: sequence complete.")
        except Exception as e:
            job.log(f"[ERROR] Automatic failed: {e}")
        finally:
            self._finish_job(job)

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
          * Shows:  monitor the purged season(s) + episodes, then per-season
            SeasonSearch.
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
                if not is_movie:
                    rescan_timeout = self._rescan_timeout_for(
                        is_movie, item.get("season_count", 0), base_timeout, max_timeout
                    )
                    await self._verify_and_reretry_rescan(job, arr_instance, item, rescan_timeout)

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
                        # Step 3: search each affected season. SeasonSearch now
                        # picks up the episodes we just monitored.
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
