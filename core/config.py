"""Configuration management for Plex Unavailable Manager (web edition).

The original TUI loaded everything from ``config.json``. The web edition is
12-factor: all configuration comes from environment variables (typically
provided by Docker via an ``.env`` file). Secrets (Plex token, ARR API keys,
the web UI password) therefore never live in a file committed to git.

The public ``Config`` interface (its properties) is kept identical to the
original so the carried-over ``core`` and the web layer can rely on it.
"""

import os
import json
from typing import Dict, List


def _get_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _get_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _get_list(name: str, default: List[str]) -> List[str]:
    """Parse a list from env.

    Accepts either a JSON array (``["Movies","Movies 4K"]``) or a
    comma-separated string (``Movies,Movies 4K``).
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return list(default)
    raw = raw.strip()
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in raw.split(",") if part.strip()]


def _get_mappings(name: str, default: Dict[str, str]) -> Dict[str, str]:
    """Parse library->arr mappings from env.

    Accepts JSON object (``{"Movies":"radarr"}``) or a comma-separated list of
    ``Library=arr_instance`` pairs (``Movies=radarr,Shows=sonarr``). Library
    names may contain spaces; only the first ``=`` is treated as the separator.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return dict(default)
    raw = raw.strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            pass
    mappings: Dict[str, str] = {}
    for pair in raw.split(","):
        if "=" in pair:
            key, value = pair.split("=", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                mappings[key] = value
    return mappings


class Config:
    """Environment-driven configuration manager for the web application."""

    def __init__(self):
        # Plex
        self._plex_url = os.environ.get("PLEX_URL", "http://localhost:32400")
        self._plex_token = os.environ.get("PLEX_TOKEN", "")
        # HTTP timeout (seconds) for the plexapi client. The library default is
        # 30s; a single slow request (e.g. a metadata reload) can exceed that.
        self._plex_timeout = _get_int("PLEX_TIMEOUT", 120)

        # Scanning strategy
        # Prefer a fast LOCAL filesystem check (does the symlink resolve?) over
        # Plex's slow server-side checkFiles=True. For symlink-to-WebDAV setups,
        # checkFiles forces Plex to stat every target through the remote mount,
        # which is slow and times out. A dangling symlink is detectable locally
        # and instantly. If the local check errors/times out for an item, we fall
        # back to Plex's availability flags for that item.
        self._scan_use_local_filecheck = _get_bool("SCAN_USE_LOCAL_FILECHECK", True)
        # Per-file bound (seconds) for the local check, so a healthy-but-slow
        # file on the mount can't stall the whole scan.
        self._scan_filecheck_timeout = _get_int("SCAN_FILECHECK_TIMEOUT", 5)
        # Also treat zero-byte files as broken (off by default: dangling/missing
        # target only, and getsize on a present file may touch the remote).
        self._scan_check_zero_byte = _get_bool("SCAN_CHECK_ZERO_BYTE", False)

        # Behaviour
        self._default_dry_run = _get_bool("DEFAULT_DRY_RUN", True)
        self._default_type = os.environ.get("DEFAULT_TYPE", "TV Shows")
        self._update_library_before_scanning = _get_bool("UPDATE_LIBRARY_BEFORE_SCANNING", True)
        self._plex_scan_timeout = _get_int("PLEX_SCAN_TIMEOUT", 180)
        self._refresh_arr_after_purge = _get_bool("REFRESH_ARR_AFTER_PURGE", True)
        self._search_after_purge_mode = os.environ.get("SEARCH_AFTER_PURGE_MODE", "manual")
        self._search_rate_limit_seconds = _get_int("SEARCH_RATE_LIMIT_SECONDS", 2)
        # Max seconds to wait for an *arr rescan command to complete before
        # searching. Bounded wait: returns as soon as the rescan finishes.
        self._arr_rescan_timeout = _get_int("ARR_RESCAN_TIMEOUT", 120)
        # Upper cap for the per-show scaled rescan timeout (shows multiply the
        # base timeout by their season count; this caps the result).
        self._arr_rescan_timeout_max = _get_int("ARR_RESCAN_TIMEOUT_MAX", 600)

        # Libraries
        self._movie_libraries = _get_list("MOVIE_LIBRARIES", ["Movies", "Movies 4K"])
        self._tv_libraries = _get_list("TV_LIBRARIES", ["Shows", "Shows 4K"])
        self._library_mappings = _get_mappings(
            "LIBRARY_MAPPINGS",
            {
                "Movies": "radarr",
                "Movies 4K": "radarr4k",
                "Shows": "sonarr",
                "Shows 4K": "sonarr4k",
            },
        )

        # ARR instances
        self._arr_config = {
            "radarr": {
                "url": os.environ.get("RADARR_URL", ""),
                "api_key": os.environ.get("RADARR_API_KEY", ""),
            },
            "radarr4k": {
                "url": os.environ.get("RADARR4K_URL", ""),
                "api_key": os.environ.get("RADARR4K_API_KEY", ""),
            },
            "sonarr": {
                "url": os.environ.get("SONARR_URL", ""),
                "api_key": os.environ.get("SONARR_API_KEY", ""),
            },
            "sonarr4k": {
                "url": os.environ.get("SONARR4K_URL", ""),
                "api_key": os.environ.get("SONARR4K_API_KEY", ""),
            },
        }

        # Web-specific
        self._app_password = os.environ.get("APP_PASSWORD", "")
        self._session_secret = os.environ.get(
            "SESSION_SECRET", ""
        ) or os.urandom(32).hex()
        self._port = _get_int("PORT", 8080)

        # Pushover (optional notifications)
        self._pushover_user_key = os.environ.get("PUSHOVER_USER_KEY", "")
        self._pushover_app_token = os.environ.get("PUSHOVER_APP_TOKEN", "")

    # ── Plex ──────────────────────────────────────────────────────────
    @property
    def plex_url(self) -> str:
        return self._plex_url.rstrip("/")

    @property
    def plex_token(self) -> str:
        return self._plex_token

    @property
    def plex_timeout(self) -> int:
        return self._plex_timeout

    @property
    def scan_use_local_filecheck(self) -> bool:
        return self._scan_use_local_filecheck

    @property
    def scan_filecheck_timeout(self) -> int:
        return self._scan_filecheck_timeout

    @property
    def scan_check_zero_byte(self) -> bool:
        return self._scan_check_zero_byte

    # ── Behaviour ─────────────────────────────────────────────────────
    @property
    def default_dry_run(self) -> bool:
        return self._default_dry_run

    @property
    def default_type(self) -> str:
        return self._default_type

    @property
    def update_library_before_scanning(self) -> bool:
        return self._update_library_before_scanning

    @property
    def plex_scan_timeout(self) -> int:
        return self._plex_scan_timeout

    @property
    def refresh_arr_after_purge(self) -> bool:
        return self._refresh_arr_after_purge

    @property
    def search_after_purge_mode(self) -> str:
        return self._search_after_purge_mode

    @property
    def search_rate_limit_seconds(self) -> int:
        return self._search_rate_limit_seconds

    @property
    def arr_rescan_timeout(self) -> int:
        return self._arr_rescan_timeout

    @property
    def arr_rescan_timeout_max(self) -> int:
        return self._arr_rescan_timeout_max

    # ── Libraries ─────────────────────────────────────────────────────
    @property
    def movie_libraries(self) -> List[str]:
        return self._movie_libraries

    @property
    def tv_libraries(self) -> List[str]:
        return self._tv_libraries

    @property
    def library_mappings(self) -> Dict[str, str]:
        return self._library_mappings

    @property
    def arr_config(self) -> Dict[str, Dict]:
        return self._arr_config

    # ── Web ───────────────────────────────────────────────────────────
    @property
    def app_password(self) -> str:
        return self._app_password

    @property
    def session_secret(self) -> str:
        return self._session_secret

    @property
    def port(self) -> int:
        return self._port

    # ── Pushover ──────────────────────────────────────────────────────
    @property
    def pushover_user_key(self) -> str:
        return self._pushover_user_key

    @property
    def pushover_app_token(self) -> str:
        return self._pushover_app_token

    # ── Validation ────────────────────────────────────────────────────
    def validation_errors(self) -> List[str]:
        """Return a list of human-readable configuration problems (empty if OK)."""
        errors = []
        if not self._plex_token or self._plex_token == "YOUR_PLEX_TOKEN":
            errors.append("PLEX_TOKEN is not set.")
        if not self._plex_url:
            errors.append("PLEX_URL is not set.")
        if not self._app_password:
            errors.append("APP_PASSWORD is not set (the web UI would be unprotected).")
        return errors
