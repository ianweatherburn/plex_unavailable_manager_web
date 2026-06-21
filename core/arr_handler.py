"""Radarr/Sonarr API handler for media management.

Carried over from the original TUI application, extended for the web edition to
support post-purge monitoring:

  After a purge, for each affected item the job manager runs:
    1. Rescan   (RefreshMovie / RescanSeries)  -> *arr notices the file is gone
    2. Monitor  (set monitored = true)          -> movie, or only purged seasons
    3. Search   (MoviesSearch / SeriesSearch)   -> re-grab the monitored item

Monitoring in Radarr/Sonarr v3 is a state change on the resource itself, not a
/command. So steps that set monitoring GET the resource, mutate the
``monitored`` flags, and PUT it back.
"""

import os
import re
import json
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

    async def search_sonarr(self, arr_instance: str, title: str, year: str = None) -> Optional[int]:
        """Find a series in Sonarr and return its ID."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return None
        try:
            series_list = self._get_json(base_url, api_key, "/api/v3/series")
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

    # ── Rescans (step 1) ──────────────────────────────────────────────

    async def trigger_radarr_rescan(self, arr_instance: str, movie_id: int, title: str, log_callback=None) -> bool:
        """Trigger a rescan for a specific movie in Radarr."""
        return await self._post_command(
            arr_instance,
            {"name": "RefreshMovie", "movieIds": [movie_id]},
            f"[ARR] Rescan triggered for '{title}' in {arr_instance}",
            log_callback,
        )

    async def trigger_sonarr_rescan(self, arr_instance: str, series_id: int, title: str, log_callback=None) -> bool:
        """Trigger a rescan for a specific TV series in Sonarr."""
        return await self._post_command(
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
        """Set monitored on specific seasons of a Sonarr series.

        Sonarr v3: GET /series/{id}, flip ``monitored`` on the matching entries
        in ``seasons[]``, then PUT the whole series back. Only the seasons in
        ``season_numbers`` are changed; other seasons are left as-is. The series'
        own ``monitored`` flag is set true if any target season is monitored, so
        Sonarr will act on it.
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
            changed = []
            for season in series.get("seasons", []):
                if season.get("seasonNumber") in wanted:
                    if season.get("monitored") != monitored:
                        season["monitored"] = monitored
                        changed.append(season.get("seasonNumber"))
            if monitored:
                series["monitored"] = True
            ok = self._put_json(base_url, api_key, f"/api/v3/series/{series_id}", series)
            if log_callback:
                if ok:
                    season_str = ", ".join(f"S{n:02d}" for n in sorted(wanted))
                    log_callback(
                        f"[ARR-MONITOR] Set {season_str} monitored={monitored} for '{title}' in {arr_instance}"
                    )
                else:
                    log_callback(f"[ERROR] Failed to set season monitoring for '{title}'")
            return ok
        except Exception as e:
            if log_callback:
                log_callback(f"[ERROR] Season monitor update failed for '{title}': {e}")
            return False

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
        """POST a command to an ARR instance's /command endpoint."""
        base_url, api_key = self._conf(arr_instance)
        if not base_url:
            return False
        try:
            url = f"{base_url}/api/v3/command"
            headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}
            payload = json.dumps(command).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=10) as response:
                if response.status in range(200, 300):
                    if log_callback:
                        log_callback(success_msg)
                    return True
        except Exception:
            pass
        return False
