"""Plex API handler for media operations.

Carried over from the original TUI application unchanged in logic. This module
has no UI dependency: every long-running method accepts an optional
``log_callback`` which the web layer wires to a per-job SSE event queue.
"""

import os
import time
import hashlib
import asyncio
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from typing import List, Optional, Tuple, Dict
from xml.etree import ElementTree as ET
from urllib.parse import quote

import requests
from plexapi.server import PlexServer


# Product identity shown to Plex (appears in Plex's device/access list instead of
# the bare container hostname). X-Plex-Product is the app name; a STABLE
# X-Plex-Client-Identifier (derived from the product name) means Plex registers
# this as one consistent device rather than logging a "new device" every run.
PLEX_PRODUCT = "Plex Unavailable Manager"


def _stable_client_id(product: str) -> str:
    """Deterministic client identifier derived from the product name.

    Stable across restarts and rebuilds (no random component), so Plex treats
    every connection as the same device.
    """
    return hashlib.sha1(f"pum:{product}".encode("utf-8")).hexdigest()


def identity_headers(product: str = PLEX_PRODUCT, version: str = "") -> Dict[str, str]:
    """How this app introduces itself to Plex (device list, "new device" notifications)."""
    return {
        "X-Plex-Product": PLEX_PRODUCT,
        "X-Plex-Version": str(version or "0"),
        "X-Plex-Client-Identifier": _stable_client_id(PLEX_PRODUCT),
        "X-Plex-Device": "Docker",
        "X-Plex-Device-Name": (product or "").strip() or PLEX_PRODUCT,
        "X-Plex-Platform": "Linux",
        "X-Plex-Provides": "controller",
    }


def apply_plexapi_identity(headers: Dict[str, str]) -> None:
    import plexapi
    plexapi.BASE_HEADERS.update({k: v for k, v in headers.items() if k != "X-Plex-Token"})


class PlexHandler:
    """Handles all Plex server interactions."""

    def __init__(self, plex_url: str, plex_token: str, timeout: int = 120,
                 use_local_filecheck: bool = True, filecheck_timeout: int = 5,
                 check_zero_byte: bool = False, version: str = "",
                 product: str = ""):
        self.plex_url = plex_url
        self.plex_token = plex_token
        self.timeout = timeout
        self.use_local_filecheck = use_local_filecheck
        self.filecheck_timeout = filecheck_timeout
        self.check_zero_byte = check_zero_byte
        self.version = version or "0"
        self.product = (product or "").strip() or PLEX_PRODUCT

        # Identity headers so Plex shows this app by name, not the container
        # hostname. Sent on BOTH the plexapi client (via a requests.Session) and
        # the raw urllib calls below. The X-Plex-Client-Identifier stays derived
        # from the DEFAULT product name so renaming the app via APP_NAME doesn't
        # register a brand-new Plex device each time.
        self._identity_headers: Dict[str, str] = identity_headers(self.product, self.version)

        # plexapi adds its own BASE_HEADERS to every request, and those override session headers:
        # device name = container hostname, identifier = MAC-derived (changes when the container is
        # recreated, so Plex announces a "new device"). Overwrite them in place (other plexapi modules
        # hold a reference to the same dict).
        apply_plexapi_identity(self._identity_headers)

        # plexapi client with our identity headers baked into its session.
        session = requests.Session()
        session.headers.update(self._identity_headers)
        # Raise the plexapi HTTP timeout above the 30s default so a single slow
        # request (e.g. a metadata reload) doesn't abort mid-scan.
        self.server = PlexServer(plex_url, plex_token, session=session, timeout=timeout)
        # Dedicated executor for bounded per-file filesystem checks.
        self._filecheck_pool = ThreadPoolExecutor(max_workers=4)

    def _plex_headers(self) -> Dict[str, str]:
        """Identity headers (plus the auth token) for raw urllib requests."""
        headers = dict(self._identity_headers)
        headers["X-Plex-Token"] = self.plex_token
        return headers

    def ping(self) -> bool:
        """Cheap liveness check: hit the Plex root and confirm it responds.

        Used by the status endpoint to detect a server that has gone down since
        we last connected (the PlexServer handle can look valid while the box is
        actually unreachable).
        """
        try:
            req = urllib.request.Request(f"{self.plex_url}/", headers=self._plex_headers())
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
            req = urllib.request.Request(
                f"{self.plex_url}/activities", headers=self._plex_headers()
            )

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
                f"?path={safe_path}"
            )

            if log_callback:
                log_callback(f"[UPDATE] Triggering Plex library update for {media_type}: {media_obj.title}")

            # Wait for idle before updating
            await self.wait_for_idle(timeout, log_callback)

            req = urllib.request.Request(refresh_url, headers=self._plex_headers())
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
        """Local, bounded check for whether a symlink/file is *definitively* broken.

        Returns:
          True  -> positively confirmed broken (the target does not exist:
                   a dangling symlink, or a missing file). ENOENT only.
          False -> present and resolvable (healthy).
          None  -> INCONCLUSIVE (any other error, or a timeout). The caller must
                   NOT purge on None; it falls back to Plex's flags.

        Why this is strict: ``os.path.exists()`` returns False for *any* failure
        to resolve the target, not just genuine absence. On a WebDAV/remote mount
        a transient error (permission blip, I/O timeout, momentary unavailability)
        would then be misread as "broken" and a healthy file could be purged. To
        avoid false positives we only report broken on a definitive ENOENT
        (FileNotFoundError); every other error is inconclusive.
        """
        if not path:
            return None

        def _check() -> Optional[bool]:
            # 1) Does the link (or file) itself exist? lstat does NOT follow the
            #    symlink, so this never touches the remote target.
            try:
                os.lstat(path)
            except FileNotFoundError:
                # The path itself is gone entirely -> definitively broken.
                return True
            except OSError:
                # Can't even stat the link -> inconclusive, don't purge.
                return None

            # 2) The link exists. Resolve the target, distinguishing "genuinely
            #    gone" (ENOENT) from "some other error" (inconclusive).
            try:
                st = os.stat(path)  # follows the symlink
            except FileNotFoundError:
                # Dangling symlink: target confirmed absent -> broken.
                return True
            except OSError:
                # Permission/I/O/timeout error resolving the target. We cannot
                # confirm it's gone, so do NOT flag broken.
                return None

            # 3) Target resolved. Optionally treat a zero-byte file as broken,
            #    but only when we could positively read its size.
            if self.check_zero_byte:
                try:
                    if st.st_size == 0:
                        return True
                except Exception:
                    return None
            return False

        future = self._filecheck_pool.submit(_check)
        try:
            return future.result(timeout=self.filecheck_timeout)
        except FutureTimeoutError:
            # Healthy-but-slow file (or a hanging mount): inconclusive, not broken.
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
                        if log_callback:
                            log_callback(
                                f"[SCAN] Broken (Plex checkFiles): '{part.file}'"
                            )
                        broken_files.append(self._broken_record(media_item, media, part))
            return broken_files

        # Track whether we've already done a real (checkFiles=True) reload for
        # this item, so an inconclusive result triggers it at most once.
        did_server_check = False

        for media in media_item.media:
            for part in media.parts:
                file_path = getattr(part, "file", None)
                verdict = self._local_file_broken(file_path)

                if verdict is True:
                    # Positively confirmed missing/dangling locally (ENOENT).
                    if log_callback:
                        log_callback(f"[SCAN] Broken (local: target missing): '{file_path}'")
                    broken_files.append(self._broken_record(media_item, media, part))
                    continue

                if verdict is False:
                    # Healthy: resolved fine. Nothing to do.
                    continue

                # verdict is None -> INCONCLUSIVE. Do a real Plex checkFiles=True
                # for this item (once) and trust Plex's fresh flags, rather than
                # deleting on an ambiguous local error.
                if not did_server_check:
                    if log_callback:
                        log_callback(
                            f"[SCAN] Local check inconclusive for '{file_path}'; "
                            f"running Plex checkFiles for this item..."
                        )
                    try:
                        media_item.reload(checkFiles=True)
                        did_server_check = True
                    except Exception as e:
                        if log_callback:
                            log_callback(
                                f"[WARN] Plex checkFiles failed for '{file_path}' "
                                f"({e}); leaving item as NOT broken."
                            )
                        # Cannot confirm -> do not flag (avoid false positive).
                        continue

                if self._plex_flags_broken(part):
                    if log_callback:
                        log_callback(f"[SCAN] Broken (Plex checkFiles): '{file_path}'")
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
        )

        req = urllib.request.Request(
            target_url, method="DELETE", headers=self._plex_headers()
        )
        try:
            with urllib.request.urlopen(req) as response:
                if response.status in (200, 204):
                    return True
        except urllib.error.HTTPError:
            pass
        except Exception:
            pass
        return False
