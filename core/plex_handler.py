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
from typing import List, Optional, Tuple
from xml.etree import ElementTree as ET
from urllib.parse import quote

from plexapi.server import PlexServer


class PlexHandler:
    """Handles all Plex server interactions."""

    def __init__(self, plex_url: str, plex_token: str):
        self.plex_url = plex_url
        self.plex_token = plex_token
        self.server = PlexServer(plex_url, plex_token)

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

    def scan_item_for_broken_files(self, media_item) -> List[dict]:
        """Scan a single media item for broken files.

        Returns a list of broken-file info dicts. A part is considered broken if
        Plex reports it as unavailable, not readable, missing, or not accessible.
        """
        broken_files = []
        media_item.reload(checkFiles=True)

        for media in media_item.media:
            for part in media.parts:
                is_unavail = getattr(part, "unavail", False)
                is_not_readable = not getattr(part, "readable", True)
                is_missing = not getattr(part, "exists", True)
                is_not_accessible = not getattr(part, "accessible", True)

                if is_unavail or is_not_readable or is_missing or is_not_accessible:
                    broken_files.append({
                        "parent_metadata_id": media_item.ratingKey,
                        "media_id": media.id,
                        "part_id": part.id,
                        "file_path": part.file,
                        "season_number": getattr(media_item, "seasonNumber", None),
                        "episode_index": getattr(media_item, "index", None),
                        "title": getattr(media_item, "title", "Unknown"),
                    })

        return broken_files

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
