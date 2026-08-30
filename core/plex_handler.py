"""Plex API handler for media operations.

Carried over from the original TUI application unchanged in logic. This module
has no UI dependency: every long-running method accepts an optional
``log_callback`` which the web layer wires to a per-job SSE event queue.
"""

import os
import time
import asyncio
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from typing import List, Optional, Tuple
from xml.etree import ElementTree as ET
from urllib.parse import quote

from plexapi.server import PlexServer


class PlexHandler:
    """Handles all Plex server interactions."""

    def __init__(self, plex_url: str, plex_token: str, timeout: int = 120,
                 use_local_filecheck: bool = True, filecheck_timeout: int = 5,
                 check_zero_byte: bool = False):
        self.plex_url = plex_url
        self.plex_token = plex_token
        self.timeout = timeout
        self.use_local_filecheck = use_local_filecheck
        self.filecheck_timeout = filecheck_timeout
        self.check_zero_byte = check_zero_byte
        # Raise the plexapi HTTP timeout above the 30s default so a single slow
        # request (e.g. a metadata reload) doesn't abort mid-scan.
        self.server = PlexServer(plex_url, plex_token, timeout=timeout)
        # Dedicated executor for bounded per-file filesystem checks.
        self._filecheck_pool = ThreadPoolExecutor(max_workers=4)

    def ping(self) -> bool:
        """Cheap liveness check: hit the Plex root and confirm it responds.

        Used by the status endpoint to detect a server that has gone down since
        we last connected (the PlexServer handle can look valid while the box is
        actually unreachable).
        """
        try:
            url = f"{self.plex_url}/?X-Plex-Token={self.plex_token}"
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status in range(200, 400)
        except Exception:
            return False

    def get_library_sections(self, media_type: str, allowed_libraries: List[str] = None) -> Tuple[List, List]:
        """Get library sections filtered by type and allowed list.

        Returns a tuple of (filtered_sections, excluded_section_titles).
        """
        all_sections = [s for s in self.server.library.sections() if s.type == media_type]

        if allowed_libraries:
            filtered = [s for s in all_sections if s.title in allowed_libraries]
            excluded = [s.title for s in all_sections if s.title not in allowed_libraries]
            return filtered, excluded

        return all_sections, []

    def is_scanning(self) -> bool:
        """Check if Plex is currently performing any scanning operations."""
        try:
            activities_url = f"{self.plex_url}/activities?X-Plex-Token={self.plex_token}"
            req = urllib.request.Request(activities_url)

            with urllib.request.urlopen(req, timeout=5) as response:
                if response.status != 200:
                    return False

                root = ET.fromstring(response.read().decode("utf-8"))
                active_scans = root.findall(".//Activity[@type='library.update.section']")
                return len(active_scans) > 0

        except Exception:
            return False

    async def wait_for_idle(self, timeout: int, log_callback=None) -> None:
        """Wait for Plex to finish any ongoing scans."""
        start_time = time.time()
        check_count = 0

        while time.time() - start_time < timeout:
            if self.is_scanning():
                check_count += 1
                elapsed = int(time.time() - start_time)
                if check_count == 1 and log_callback:
                    log_callback(f"[WAIT] Plex is currently scanning. Waiting for completion (timeout: {timeout}s)...")
                elif check_count % 5 == 0 and log_callback:
                    log_callback(f"[WAIT] Still waiting for Plex scan to complete... ({elapsed}s elapsed)")
                await asyncio.sleep(2)
                continue

            if check_count > 0 and log_callback:
                log_callback("[OK] Plex scan completed. Proceeding...")
            return

        raise TimeoutError(f"Timed out waiting for Plex to finish scanning after {timeout} seconds")

    def get_media_path(self, media_obj) -> Optional[str]:
        """Extract the filesystem path for a media object."""
        try:
            # For Show objects
            if hasattr(media_obj, "locations") and len(media_obj.locations) > 0:
                return media_obj.locations[0]

            # For Season objects
            if hasattr(media_obj, "episodes"):
                episodes = media_obj.episodes()
                if episodes and len(episodes) > 0:
                    first_episode = episodes[0]
                    if hasattr(first_episode, "media") and len(first_episode.media) > 0:
                        if len(first_episode.media[0].parts) > 0:
                            full_path = first_episode.media[0].parts[0].file
                            return os.path.dirname(full_path)

            # For Movie/Episode objects
            if hasattr(media_obj, "media") and len(media_obj.media) > 0:
                if len(media_obj.media[0].parts) > 0:
                    full_path = media_obj.media[0].parts[0].file
                    return os.path.dirname(full_path)

        except Exception:
            pass

        return None

    async def update_library(self, media_obj, media_type: str, section_id: str,
                             timeout: int, log_callback=None) -> bool:
        """Update Plex library for a specific media item."""
        try:
            media_path = self.get_media_path(media_obj)

            if not media_path:
                if log_callback:
                    log_callback(f"[ERROR] Could not determine filesystem path for {media_type}. Aborting.")
                return False

            safe_path = quote(media_path, safe=':/?={}()"')
            refresh_url = (
                f"{self.plex_url}/library/sections/{section_id}/refresh"
                f"?path={safe_path}&X-Plex-Token={self.plex_token}"
            )

            if log_callback:
                log_callback(f"[UPDATE] Triggering Plex library update for {media_type}: {media_obj.title}")

            # Wait for idle before updating
            await self.wait_for_idle(timeout, log_callback)

            req = urllib.request.Request(refresh_url)
            with urllib.request.urlopen(req, timeout=30) as response:
                if response.status in range(200, 300):
                    if log_callback:
                        log_callback("[OK] Library update request successful")

                    await asyncio.sleep(2)
                    await self.wait_for_idle(timeout, log_callback)
                    return True
                else:
                    if log_callback:
                        log_callback(f"[ERROR] Library update failed with status: {response.status}")
                    return False

        except TimeoutError as e:
            if log_callback:
                log_callback(f"[ERROR] Timeout: {e}")
            return False
        except Exception as e:
            if log_callback:
                log_callback(f"[ERROR] Error updating library: {e}")
            return False

    def _local_file_broken(self, path: str) -> Optional[bool]:
        """Local, bounded check for whether a file/symlink is broken.

        Returns True (broken), False (present/ok), or None if the check could not
        be completed in time (so the caller can fall back to Plex's flags).

        "Broken" = the path does not resolve (dangling symlink or missing file).
        ``os.path.exists`` follows symlinks, so a dangling link returns False
        quickly (resolution fails at the local directory level without touching
        the remote). Optionally also treats zero-byte files as broken.
        """
        if not path:
            return None

        def _check() -> bool:
            # Missing target / dangling symlink -> broken.
            if not os.path.exists(path):
                return True
            if self.check_zero_byte:
                try:
                    if os.path.getsize(path) == 0:
                        return True
                except OSError:
                    return True
            return False

        future = self._filecheck_pool.submit(_check)
        try:
            return future.result(timeout=self.filecheck_timeout)
        except FutureTimeoutError:
            # Healthy-but-slow file (or a hanging mount). Don't block the scan;
            # let the caller fall back to Plex's flags.
            future.cancel()
            return None
        except Exception:
            return None

    @staticmethod
    def _plex_flags_broken(part) -> bool:
        """Whether Plex's own availability flags mark a part as broken."""
        is_unavail = getattr(part, "unavail", False)
        is_not_readable = not getattr(part, "readable", True)
        is_missing = not getattr(part, "exists", True)
        is_not_accessible = not getattr(part, "accessible", True)
        return bool(is_unavail or is_not_readable or is_missing or is_not_accessible)

    def scan_item_for_broken_files(self, media_item, log_callback=None) -> List[dict]:
        """Scan a single media item for broken files.

        Fast path (default): reload metadata WITHOUT ``checkFiles`` (so Plex does
        not stat every file through the slow WebDAV/remote mount), then check each
        part's path on the LOCAL filesystem with a bounded per-file timeout. A
        dangling symlink / missing target is detected instantly and locally. If a
        given file's local check times out or errors, we fall back to Plex's
        availability flags for that part.

        Slow path (SCAN_USE_LOCAL_FILECHECK=false): the original behaviour,
        ``reload(checkFiles=True)`` then read Plex's flags.
        """
        broken_files = []

        if not self.use_local_filecheck:
            # Original server-side behaviour.
            media_item.reload(checkFiles=True)
            for media in media_item.media:
                for part in media.parts:
                    if self._plex_flags_broken(part):
                        broken_files.append(self._broken_record(media_item, media, part))
            return broken_files

        # Fast path: cheap metadata reload (no per-file stat by Plex).
        try:
            media_item.reload(checkFiles=False)
        except Exception:
            # If even the plain reload fails, fall back to the slow path once.
            media_item.reload(checkFiles=True)
            for media in media_item.media:
                for part in media.parts:
                    if self._plex_flags_broken(part):
                        broken_files.append(self._broken_record(media_item, media, part))
            return broken_files

        for media in media_item.media:
            for part in media.parts:
                verdict = self._local_file_broken(getattr(part, "file", None))
                if verdict is None:
                    # Local check inconclusive -> trust Plex's flags for this part.
                    if log_callback:
                        log_callback(
                            f"[WARN] Local file check timed out for "
                            f"'{getattr(part, 'file', '?')}'; using Plex flags."
                        )
                    is_broken = self._plex_flags_broken(part)
                else:
                    is_broken = verdict
                if is_broken:
                    broken_files.append(self._broken_record(media_item, media, part))

        return broken_files

    def _broken_record(self, media_item, media, part) -> dict:
        """Build the broken-file info dict for a part."""
        return {
            "parent_metadata_id": media_item.ratingKey,
            "media_id": media.id,
            "part_id": part.id,
            "file_path": part.file,
            "season_number": getattr(media_item, "seasonNumber", None),
            "episode_index": getattr(media_item, "index", None),
            "title": getattr(media_item, "title", "Unknown"),
        }

    def execute_media_item_purge(self, parent_metadata_id: int, media_id: int) -> bool:
        """Delete a media item from the Plex database."""
        target_url = (
            f"{self.plex_url}/library/metadata/{parent_metadata_id}/media/{media_id}"
            f"?X-Plex-Token={self.plex_token}"
        )

        req = urllib.request.Request(target_url, method="DELETE")
        try:
            with urllib.request.urlopen(req) as response:
                if response.status in (200, 204):
                    return True
        except urllib.error.HTTPError:
            pass
        except Exception:
            pass
        return False
