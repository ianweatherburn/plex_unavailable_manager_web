"""Radarr/Sonarr API handler for media management.

Carried over from the original TUI application, extended for the web edition to
support post-purge monitoring:

  After a purge, for each affected item the job manager runs:
    1. Rescan   (RefreshMovie / RescanSeries)  -> *arr notices the file is gone
    2. Monitor  (set monitored = true)          -> movie, or only purged seasons
    3. Search   (MoviesSearch / EpisodeSearch)  -> re-grab exactly what was removed

Monitoring in Radarr/Sonarr v3 is a state change on the resource itself, not a
/command. So steps that set monitoring GET the resource, mutate the
``monitored`` flags, PUT it back, and then GET again to verify it stuck. Shows
are searched per purged season via SeasonSearch, which targets the named season
directly instead of relying on the series-wide monitored flag.
"""

import os
import re
import json
import asyncio
import urllib.request
from typing import Optional, Dict, List, Iterable


class ArrHandler:
    """Handles Radarr and Sonarr API interactions."""

    def __init__(self, arr_config: Dict[str, Dict], library_mappings: Dict[str, str]):
        self.arr_config = arr_config
        self.library_mappings = library_mappings

    # ── Path parsing ──────────────────────────────────────────────────

    def extract_tmdb_from_path(self, path: str) -> tuple:
        """Extract title, year, and tmdbid from a Plex media path."""
        dir_name = os.path.basename(os.path.dirname(path))
        pattern = r"^(.+?)\s*\((\d{4})\)\s*(?:\{tmdb-(\d+)\})?"
        match = re.match(pattern, dir_name)

        if match:
            title = match.group(1).strip()
            year = match.group(2)
            tmdbid = match.group(3) if match.group(3) else None
            return (title, year, tmdbid)

        return (None, None, None)

    # ── Low-level HTTP helpers ────────────────────────────────────────

    def _conf(self, arr_instance: str):
        """Return (base_url, api_key) for an instance, or (None, None)."""
        cfg = self.arr_config.get(arr_instance, {})
        if not cfg.get("url") or not cfg.get("api_key"):
            return None, None
        return cfg["url"].rstrip("/"), cfg["api_key"]

    def _get_json(self, base_url: str, api_key: str, path: str, timeout: int = 10):
        """GET <base_url><path> and return parsed JSON, or None on failure."""
        url = f"{base_url}{path}"
        req = urllib.request.Request(url, headers={"X-Api-Key": api_key})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def _put_json(self, base_url: str, api_key: str, path: str, body: dict, timeout: int = 15) -> bool:
        """PUT a JSON body to <base_url><path>. Returns True on 2xx."""
        url = f"{base_url}{path}"
        headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status in range(200, 300)

    # ── Lookups ───────────────────────────────────────────────────────

    async def search_radarr(self, arr_instance: str, title: str, year: str, tmdbid: str = None) -> Optional[int]:
        """Find a movie in Radarr and return its ID."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return None
        try:
            movies = self._get_json(base_url, api_key, "/api/v3/movie")
            for movie in movies:
                if tmdbid and movie.get("tmdbId") == int(tmdbid):
                    return movie.get("id")
                movie_title = movie.get("title", "")
                movie_year = str(movie.get("year", ""))
                if movie_title.lower() == title.lower() and movie_year == year:
                    return movie.get("id")
            return None
        except Exception:
            return None

    async def search_sonarr(self, arr_instance: str, title: str, year: str = None,
                            folder: str = None) -> Optional[int]:
        """Find a series in Sonarr and return its ID. `folder` (the show's folder name on disk) is matched
        first when given: folder names drop characters like ":" that Sonarr's titles keep."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return None
        try:
            series_list = self._get_json(base_url, api_key, "/api/v3/series")
            if folder:
                for series in series_list:
                    path = str(series.get("path") or "").replace("\\", "/").rstrip("/")
                    if path and os.path.basename(path).casefold() == folder.casefold():
                        return series.get("id")
            for series in series_list:
                series_title = series.get("title", "")
                series_year = str(series.get("year", ""))
                title_match = series_title.lower() == title.lower()
                year_match = not year or series_year == year
                if title_match and year_match:
                    return series.get("id")
            return None
        except Exception:
            return None

    def get_series_season_count(self, arr_instance: str, series_id: int) -> int:
        """Return the number of real seasons for a Sonarr series (excluding
        season 0 / specials). Returns 0 if it can't be determined.

        Used to scale the rescan-wait timeout: RescanSeries re-reads the whole
        series, so a show with more seasons can take proportionally longer.
        """
        base_url, api_key = self._conf(arr_instance)
        if not base_url or not series_id:
            return 0
        try:
            series = self._get_json(base_url, api_key, f"/api/v3/series/{series_id}")
            seasons = series.get("seasons", [])
            return sum(1 for s in seasons if s.get("seasonNumber", 0) and s.get("seasonNumber") > 0)
        except Exception:
            return 0

    # ── Rescans (step 1) ──────────────────────────────────────────────

    async def trigger_radarr_rescan(self, arr_instance: str, movie_id: int, title: str, log_callback=None):
        """Trigger a rescan for a specific movie in Radarr. Returns the command id
        (truthy) on success, or None on failure."""
        return await self._post_command_returning_id(
            arr_instance,
            {"name": "RefreshMovie", "movieIds": [movie_id]},
            f"[ARR] Rescan triggered for '{title}' in {arr_instance}",
            log_callback,
        )

    async def trigger_sonarr_rescan(self, arr_instance: str, series_id: int, title: str, log_callback=None):
        """Trigger a rescan for a specific TV series in Sonarr. Returns the command
        id (truthy) on success, or None on failure."""
        return await self._post_command_returning_id(
            arr_instance,
            {"name": "RescanSeries", "seriesId": series_id},
            f"[ARR] Rescan triggered for '{title}' in {arr_instance}",
            log_callback,
        )

    # ── Monitoring (step 2) ───────────────────────────────────────────

    async def set_movie_monitored(self, arr_instance: str, movie_id: int, title: str,
                                  monitored: bool = True, log_callback=None) -> bool:
        """Set a Radarr movie's monitored flag.

        Radarr v3: GET /movie/{id}, set ``monitored``, PUT it back.
        """
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return False
        try:
            movie = self._get_json(base_url, api_key, f"/api/v3/movie/{movie_id}")
            if movie.get("monitored") == monitored:
                if log_callback:
                    log_callback(f"[ARR-MONITOR] '{title}' already monitored={monitored}")
                return True
            movie["monitored"] = monitored
            ok = self._put_json(base_url, api_key, f"/api/v3/movie/{movie_id}", movie)
            if log_callback:
                log_callback(
                    f"[ARR-MONITOR] Set '{title}' monitored={monitored} in {arr_instance}"
                    if ok else f"[ERROR] Failed to set monitored for '{title}'"
                )
            return ok
        except Exception as e:
            if log_callback:
                log_callback(f"[ERROR] Monitor update failed for '{title}': {e}")
            return False

    async def set_seasons_monitored(self, arr_instance: str, series_id: int, title: str,
                                    season_numbers: Iterable[int], monitored: bool = True,
                                    log_callback=None) -> bool:
        """Set monitored on specific seasons of a Sonarr series, and verify it stuck.

        Sonarr v3: GET /series/{id}, flip ``monitored`` on the matching entries
        in ``seasons[]``, set the series' own ``monitored`` true, then PUT the
        whole series back. After the PUT we GET the series again and confirm the
        target seasons report monitored=True; this catches the case where Sonarr
        silently ignored the change (e.g. an in-flight rescan). Only the seasons
        in ``season_numbers`` are touched; others are left as-is.
        """
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return False
        wanted = {int(s) for s in season_numbers}
        if not wanted:
            if log_callback:
                log_callback(f"[ARR-MONITOR] No seasons to monitor for '{title}'")
            return False
        try:
            series = self._get_json(base_url, api_key, f"/api/v3/series/{series_id}")
            found = {s.get("seasonNumber") for s in series.get("seasons", [])}
            missing = wanted - found
            if missing and log_callback:
                log_callback(
                    f"[WARN] '{title}' has no season(s) {sorted(missing)} in Sonarr; "
                    f"available: {sorted(n for n in found if n is not None)}"
                )
            for season in series.get("seasons", []):
                if season.get("seasonNumber") in wanted:
                    season["monitored"] = monitored
            if monitored:
                series["monitored"] = True
            ok = self._put_json(base_url, api_key, f"/api/v3/series/{series_id}", series)
            if not ok:
                if log_callback:
                    log_callback(f"[ERROR] PUT failed setting season monitoring for '{title}'")
                return False

            # Verify the change actually took effect.
            verify = self._get_json(base_url, api_key, f"/api/v3/series/{series_id}")
            actual = {
                s.get("seasonNumber"): s.get("monitored")
                for s in verify.get("seasons", [])
                if s.get("seasonNumber") in wanted
            }
            confirmed = sorted(n for n, m in actual.items() if m == monitored)
            not_confirmed = sorted(n for n in wanted if actual.get(n) != monitored)
            if log_callback:
                if confirmed:
                    season_str = ", ".join(f"S{n:02d}" for n in confirmed)
                    log_callback(
                        f"[ARR-MONITOR] Confirmed {season_str} monitored={monitored} "
                        f"for '{title}' in {arr_instance}"
                    )
                if not_confirmed:
                    nc = ", ".join(f"S{n:02d}" for n in not_confirmed)
                    log_callback(
                        f"[WARN] Could not confirm {nc} monitored for '{title}' "
                        f"(Sonarr may still be processing a rescan)"
                    )
            return bool(confirmed)
        except Exception as e:
            if log_callback:
                log_callback(f"[ERROR] Season monitor update failed for '{title}': {e}")
            return False

    async def set_episodes_monitored(self, arr_instance: str, series_id: int, title: str,
                                     season_episode_pairs: Iterable, monitored: bool = True,
                                     log_callback=None) -> bool:
        """Monitor specific episodes of a Sonarr series, and verify it stuck.

        Setting a *season* monitored does NOT flip already-existing episodes to
        monitored, and SeasonSearch only grabs monitored episodes. So after
        monitoring the season we must also monitor the individual episodes.

        ``season_episode_pairs`` is an iterable of (season_number, episode_number)
        tuples. This GETs the series' episodes, maps those pairs to episode ids,
        PUTs /episode/monitor for them, then GETs again to confirm.
        """
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return False
        wanted = {(int(s), int(e)) for s, e in season_episode_pairs}
        if not wanted:
            if log_callback:
                log_callback(f"[ARR-MONITOR] No episodes to monitor for '{title}'")
            return False
        try:
            episodes = self._get_json(base_url, api_key, f"/api/v3/episode?seriesId={series_id}")
            # Map (season, episode) -> episode id
            id_by_pair = {
                (ep.get("seasonNumber"), ep.get("episodeNumber")): ep.get("id")
                for ep in episodes
            }
            target_ids = [id_by_pair[p] for p in wanted if p in id_by_pair and id_by_pair[p] is not None]
            missing = sorted(p for p in wanted if p not in id_by_pair)
            if missing and log_callback:
                miss_str = ", ".join(f"S{s:02d}E{e:02d}" for s, e in missing)
                log_callback(f"[WARN] '{title}': episode(s) {miss_str} not found in Sonarr")
            if not target_ids:
                if log_callback:
                    log_callback(f"[WARN] No matching Sonarr episodes to monitor for '{title}'")
                return False

            ok = self._put_json(
                base_url, api_key, "/api/v3/episode/monitor",
                {"episodeIds": target_ids, "monitored": monitored},
            )
            if not ok:
                if log_callback:
                    log_callback(f"[ERROR] PUT failed setting episode monitoring for '{title}'")
                return False

            # Verify.
            verify = self._get_json(base_url, api_key, f"/api/v3/episode?seriesId={series_id}")
            mon_by_id = {ep.get("id"): ep.get("monitored") for ep in verify}
            confirmed = [eid for eid in target_ids if mon_by_id.get(eid) == monitored]
            not_confirmed = [eid for eid in target_ids if mon_by_id.get(eid) != monitored]
            if log_callback:
                if confirmed:
                    log_callback(
                        f"[ARR-MONITOR] Confirmed {len(confirmed)} episode(s) monitored={monitored} "
                        f"for '{title}' in {arr_instance}"
                    )
                if not_confirmed:
                    log_callback(
                        f"[WARN] Could not confirm {len(not_confirmed)} episode(s) monitored "
                        f"for '{title}' (Sonarr may still be processing a rescan)"
                    )
            return bool(confirmed)
        except Exception as e:
            if log_callback:
                log_callback(f"[ERROR] Episode monitor update failed for '{title}': {e}")
            return False

    def verify_episodes_removed(self, arr_instance: str, series_id: int,
                                season_episode_pairs: Iterable) -> tuple:
        """Check whether the given (season, episode) pairs now report hasFile=false
        in Sonarr (i.e. Sonarr's rescan has registered the deletion).

        Returns (all_removed, still_present) where still_present is the sorted
        list of (season, episode) pairs that Sonarr still thinks have a file.
        On any error, returns (True, []) so the caller doesn't block on a
        transient API problem (it will proceed and warn elsewhere).
        """
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return True, []
        wanted = {(int(s), int(e)) for s, e in season_episode_pairs}
        if not wanted:
            return True, []
        try:
            episodes = self._get_json(base_url, api_key, f"/api/v3/episode?seriesId={series_id}")
            has_file_by_pair = {
                (ep.get("seasonNumber"), ep.get("episodeNumber")): bool(ep.get("hasFile"))
                for ep in episodes
            }
            still_present = sorted(
                p for p in wanted if has_file_by_pair.get(p, False)
            )
            return (len(still_present) == 0), still_present
        except Exception:
            return True, []

    # ── Searches (step 3) ─────────────────────────────────────────────

    async def trigger_movie_search(self, arr_instance: str, movie_id: int, title: str, log_callback=None) -> bool:
        """Trigger a search for a specific (monitored) movie in Radarr."""
        return await self._post_command(
            arr_instance,
            {"name": "MoviesSearch", "movieIds": [movie_id]},
            f"[ARR-SEARCH] Search triggered for '{title}' in {arr_instance}",
            log_callback,
        )

    async def trigger_series_search(self, arr_instance: str, series_id: int, title: str, log_callback=None) -> bool:
        """Trigger a search across a series' monitored episodes in Sonarr."""
        return await self._post_command(
            arr_instance,
            {"name": "SeriesSearch", "seriesId": series_id},
            f"[ARR-SEARCH] Search triggered for '{title}' in {arr_instance}",
            log_callback,
        )

    async def trigger_episode_search(self, arr_instance: str, series_id: int, title: str,
                                     season_episode_pairs: Iterable, log_callback=None) -> bool:
        """Search for exactly these episodes in Sonarr (EpisodeSearch with their episode ids).

        Used instead of SeasonSearch for re-downloads: the series rescan has just marked EVERY broken
        file of the series missing (including episodes this run deliberately left alone, e.g. last
        copies), and SeasonSearch would grab all monitored missing episodes of the season."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return False
        wanted = {(int(s), int(e)) for s, e in season_episode_pairs}
        if not wanted:
            return False
        try:
            episodes = self._get_json(base_url, api_key, f"/api/v3/episode?seriesId={series_id}")
        except Exception as e:
            if log_callback:
                log_callback(f"[ERROR] Could not read Sonarr episodes for '{title}': {e}")
            return False
        ids = sorted({ep.get("id") for ep in episodes
                      if (ep.get("seasonNumber"), ep.get("episodeNumber")) in wanted and ep.get("id") is not None})
        if not ids:
            if log_callback:
                log_callback(f"[WARN] No matching Sonarr episodes to search for '{title}'")
            return False
        names = ", ".join(f"S{s:02d}E{e:02d}" for s, e in sorted(wanted))
        return await self._post_command(
            arr_instance,
            {"name": "EpisodeSearch", "episodeIds": ids},
            f"[ARR-SEARCH] Episode search triggered for '{title}' {names} in {arr_instance}",
            log_callback,
        )

    async def trigger_season_search(self, arr_instance: str, series_id: int, season_number: int,
                                    title: str, log_callback=None) -> bool:
        """Trigger a search for a single season in Sonarr (SeasonSearch)."""
        return await self._post_command(
            arr_instance,
            {"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": int(season_number)},
            f"[ARR-SEARCH] Season search triggered for '{title}' S{int(season_number):02d} in {arr_instance}",
            log_callback,
        )

    # ── Command helper ────────────────────────────────────────────────

    async def _post_command(self, arr_instance: str, command: dict, success_msg: str, log_callback=None) -> bool:
        """POST a command to an ARR instance's /command endpoint. Returns True on 2xx."""
        return await self._post_command_returning_id(arr_instance, command, success_msg, log_callback) is not None

    async def _post_command_returning_id(self, arr_instance: str, command: dict,
                                         success_msg: str, log_callback=None) -> Optional[int]:
        """POST a command and return its command id (for polling), or None on failure."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return None
        try:
            url = f"{base_url}/api/v3/command"
            headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}
            payload = json.dumps(command).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10) as response:
                if response.status in range(200, 300):
                    if log_callback:
                        log_callback(success_msg)
                    try:
                        body = json.loads(response.read().decode("utf-8"))
                        return body.get("id")
                    except Exception:
                        return None
        except Exception:
            pass
        return None

    def get_command_status(self, arr_instance: str, command_id: int) -> Optional[str]:
        """Return an *arr command's status string (queued/started/completed/failed),
        or None if it can't be read."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url or not command_id:
            return None
        try:
            body = self._get_json(base_url, api_key, f"/api/v3/command/{command_id}")
            return body.get("status")
        except Exception:
            return None

    def get_command(self, arr_instance: str, command_id: int) -> Optional[dict]:
        """The full command record (status, message, exception), or None if it can't be read."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url or not command_id:
            return None
        try:
            return self._get_json(base_url, api_key, f"/api/v3/command/{command_id}")
        except Exception:
            return None

    def list_media_paths(self, arr_instance: str, item_id: int, is_movie: bool) -> Optional[list]:
        """Paths of the files Radarr/Sonarr currently has on record for a movie or series
        (moviefile / episodefile). None if the API can't be read."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url or not item_id:
            return None
        try:
            path = f"/api/v3/moviefile?movieId={item_id}" if is_movie else f"/api/v3/episodefile?seriesId={item_id}"
            files = self._get_json(base_url, api_key, path)
            return [f.get("path") or f.get("relativePath") or "" for f in (files or [])]
        except Exception:
            return None

    async def wait_until_done(self, arr_instance: str, command_id: int, soft_timeout: int, hard_cap: int,
                              label: str = "rescan", log_callback=None) -> tuple:
        """Wait for a command to finish: completed, failed, aborted or cancelled. Past `soft_timeout`
        it keeps waiting while the command still reports queued/started (a big show can take a long
        time), up to `hard_cap`. Returns (status, message): status is the final status, "timeout", or
        None if the command can't be read; message is the command's error text, if any."""
        if not command_id:
            return None, None
        import time
        start, checks, warned = time.time(), 0, False
        while time.time() - start < hard_cap:
            cmd = await asyncio.to_thread(self.get_command, arr_instance, command_id)
            status = (cmd or {}).get("status")
            if status in ("completed", "failed", "aborted", "cancelled"):
                msg = None
                if status != "completed":
                    msg = (cmd or {}).get("exception") or (cmd or {}).get("message")
                if log_callback:
                    log_callback(f"[ARR] {label.capitalize()} {status} in {arr_instance} ({int(time.time() - start)}s)."
                                 + (f" {str(msg).splitlines()[0][:300]}" if msg else ""))
                return status, msg
            if cmd is None and checks > 5:
                return None, None
            checks += 1
            if checks == 1 and log_callback:
                log_callback(f"[ARR] Waiting for {label} to finish in {arr_instance}...")
            elif time.time() - start > soft_timeout and not warned and log_callback:
                warned = True
                log_callback(f"[ARR] {label.capitalize()} still running after {soft_timeout}s in {arr_instance}; "
                             f"waiting for it to finish (up to {hard_cap}s).")
            elif checks % 15 == 0 and log_callback:
                log_callback(f"[ARR] Still waiting for {label} in {arr_instance} ({int(time.time() - start)}s)...")
            await asyncio.sleep(2)
        if log_callback:
            log_callback(f"[WARN] {label.capitalize()} still not finished after {hard_cap}s in {arr_instance}.")
        return "timeout", None

    async def wait_for_command(self, arr_instance: str, command_id: int, timeout: int,
                               label: str = "rescan", log_callback=None) -> bool:
        """Poll an *arr command until it completes, fails, or the timeout elapses.

        Returns True only when the command reports ``completed``. On failure or
        timeout it returns False (the caller decides whether to proceed). This
        is a *bounded* wait: it returns the moment the command finishes, so a
        fast rescan resolves in a second or two; only a stuck command waits the
        full timeout.
        """
        if not command_id:
            return False
        import time
        start = time.time()
        checks = 0
        while time.time() - start < timeout:
            status = await asyncio.to_thread(self.get_command_status, arr_instance, command_id)
            if status == "completed":
                if log_callback:
                    log_callback(f"[ARR] {label.capitalize()} completed in {arr_instance} "
                                 f"({int(time.time() - start)}s).")
                return True
            if status in ("failed", "aborted", "cancelled"):
                if log_callback:
                    log_callback(f"[WARN] {label.capitalize()} {status} in {arr_instance}.")
                return False
            checks += 1
            if checks == 1 and log_callback:
                log_callback(f"[ARR] Waiting for {label} to complete in {arr_instance} "
                             f"(timeout {timeout}s)...")
            elif checks % 6 == 0 and log_callback:
                log_callback(f"[ARR] Still waiting for {label} in {arr_instance} "
                             f"({int(time.time() - start)}s)...")
            await asyncio.sleep(2)
        if log_callback:
            log_callback(f"[WARN] Timed out after {timeout}s waiting for {label} to complete "
                         f"in {arr_instance}; proceeding anyway.")
        return False
