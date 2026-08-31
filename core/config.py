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
        # Debounce (seconds) between the filesystem deletes and the first *arr
        # rescan, so the rescan doesn't run before the deletion has settled.
        self._arr_rescan_debounce = _get_int("ARR_RESCAN_DEBOUNCE", 5)
        # After a rescan completes, verify (Sonarr) that the purged episodes now
        # report hasFile=false. If not, wait this many seconds and rescan again,
        # up to ARR_RESCAN_VERIFY_RETRIES times. Then proceed anyway with a warning.
        self._arr_rescan_verify_retries = _get_int("ARR_RESCAN_VERIFY_RETRIES", 2)
        self._arr_rescan_retry_delay = _get_int("ARR_RESCAN_RETRY_DELAY", 5)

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
        self._app_name = os.environ.get("APP_NAME", "Plex Unavailable Manager").strip() \
            or "Plex Unavailable Manager"
        self._app_password = os.environ.get("APP_PASSWORD", "")
        self._session_secret = os.environ.get(
            "SESSION_SECRET", ""
        ) or os.urandom(32).hex()
        self._port = _get_int("PORT", 8080)

        # Pushover (optional notifications)
        self._pushover_user_key = os.environ.get("PUSHOVER_USER_KEY", "")
        self._pushover_app_token = os.environ.get("PUSHOVER_APP_TOKEN", "")

        # Logging (container / stdout verbosity only; does not affect the
        # per-job activity log shown in the browser).
        raw_level = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
        valid_levels = ("DEBUG", "INFO", "WARNING", "ERROR")
        self._log_level = raw_level if raw_level in valid_levels else "INFO"
        # Remember if the supplied value was invalid, so startup can warn.
        self._log_level_invalid = bool(raw_level) and raw_level not in valid_levels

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

    @property
    def arr_rescan_debounce(self) -> int:
        return self._arr_rescan_debounce

    @property
    def arr_rescan_verify_retries(self) -> int:
        return self._arr_rescan_verify_retries

    @property
    def arr_rescan_retry_delay(self) -> int:
        return self._arr_rescan_retry_delay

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
    def app_name(self) -> str:
        """Display name for the app: shown in the UI title, the Plex device
        identity (X-Plex-Product), and the startup banner."""
        return self._app_name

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

    # ── Logging ───────────────────────────────────────────────────
    @property
    def log_level(self) -> str:
        """Container/stdout log level: one of DEBUG, INFO, WARNING, ERROR."""
        return self._log_level

    @property
    def log_level_invalid(self) -> bool:
        return self._log_level_invalid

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

    # ── Startup summary ───────────────────────────────────────────────
    @staticmethod
    def _secret_state(value: str) -> str:
        """Presence indicator for a secret — never the value itself."""
        return "<set>" if (value and str(value).strip()) else "<not set>"

    def startup_summary(self, version: str) -> List[str]:
        """Build the startup log banner: version + all NON-SECRET settings.

        Secrets (tokens, API keys, password, session secret) are shown only as a
        presence indicator (``<set>``/``<not set>``), never as their value. The
        list of what's safe to print is explicit; anything not listed here is,
        by omission, not printed — so a secret added later can't leak by default.
        """
        L: List[str] = []
        L.append("=" * 60)
        L.append(f"  {self._app_name} — v{version}")
        L.append("=" * 60)

        L.append("Plex:")
        L.append(f"  PLEX_URL                       = {self.plex_url}")
        L.append(f"  PLEX_TOKEN                     = {self._secret_state(self._plex_token)}")
        L.append(f"  PLEX_TIMEOUT                   = {self._plex_timeout}")

        L.append("Scanning strategy:")
        L.append(f"  SCAN_USE_LOCAL_FILECHECK       = {self._scan_use_local_filecheck}")
        L.append(f"  SCAN_FILECHECK_TIMEOUT         = {self._scan_filecheck_timeout}")
        L.append(f"  SCAN_CHECK_ZERO_BYTE           = {self._scan_check_zero_byte}")

        L.append("Behaviour:")
        L.append(f"  DEFAULT_DRY_RUN                = {self._default_dry_run}")
        L.append(f"  DEFAULT_TYPE                   = {self._default_type}")
        L.append(f"  UPDATE_LIBRARY_BEFORE_SCANNING = {self._update_library_before_scanning}")
        L.append(f"  PLEX_SCAN_TIMEOUT              = {self._plex_scan_timeout}")
        L.append(f"  REFRESH_ARR_AFTER_PURGE        = {self._refresh_arr_after_purge}")
        L.append(f"  SEARCH_AFTER_PURGE_MODE        = {self._search_after_purge_mode}")
        L.append(f"  SEARCH_RATE_LIMIT_SECONDS      = {self._search_rate_limit_seconds}")
        L.append(f"  ARR_RESCAN_TIMEOUT             = {self._arr_rescan_timeout}")
        L.append(f"  ARR_RESCAN_TIMEOUT_MAX         = {self._arr_rescan_timeout_max}")
        L.append(f"  ARR_RESCAN_DEBOUNCE            = {self._arr_rescan_debounce}")
        L.append(f"  ARR_RESCAN_VERIFY_RETRIES      = {self._arr_rescan_verify_retries}")
        L.append(f"  ARR_RESCAN_RETRY_DELAY         = {self._arr_rescan_retry_delay}")

        L.append("Libraries:")
        L.append(f"  MOVIE_LIBRARIES               = {', '.join(self._movie_libraries) or '(none)'}")
        L.append(f"  TV_LIBRARIES                  = {', '.join(self._tv_libraries) or '(none)'}")
        mapping_str = ", ".join(f"{k}={v}" for k, v in self._library_mappings.items()) or "(none)"
        L.append(f"  LIBRARY_MAPPINGS              = {mapping_str}")

        L.append("ARR instances (url shown, api key presence only):")
        for name in ("radarr", "radarr4k", "sonarr", "sonarr4k"):
            cfg = self._arr_config.get(name, {})
            url = cfg.get("url") or "(not configured)"
            key_state = self._secret_state(cfg.get("api_key", ""))
            L.append(f"  {name:<9} url = {url}  |  api key = {key_state}")

        L.append("Web:")
        L.append(f"  APP_NAME                      = {self._app_name}")
        L.append(f"  PORT                          = {self._port}")
        L.append(f"  APP_PASSWORD                  = {self._secret_state(self._app_password)}")
        # SESSION_SECRET: distinguish 'provided' from 'auto-generated at startup'.
        session_env = os.environ.get("SESSION_SECRET", "")
        L.append(f"  SESSION_SECRET                = "
                 f"{'<set>' if session_env.strip() else '<auto-generated>'}")
        log_note = "  (invalid value supplied; defaulted to INFO)" if self._log_level_invalid else ""
        L.append(f"  LOG_LEVEL                     = {self._log_level}{log_note}")

        L.append("Pushover:")
        L.append(f"  PUSHOVER_USER_KEY             = {self._secret_state(self._pushover_user_key)}")
        L.append(f"  PUSHOVER_APP_TOKEN            = {self._secret_state(self._pushover_app_token)}")

        # Volume mapping is used by docker-compose, not read by the app, but it's
        # useful context and non-secret.
        media_host = os.environ.get("MEDIA_HOST_PATH", "(unset)")
        media_container = os.environ.get("MEDIA_CONTAINER_PATH", "(unset)")
        L.append("Media volume (from compose env):")
        L.append(f"  MEDIA_HOST_PATH               = {media_host}")
        L.append(f"  MEDIA_CONTAINER_PATH          = {media_container}")
        L.append(f"  PUID                          = {os.environ.get('PUID', '(unset)')}")
        L.append(f"  PGID                          = {os.environ.get('PGID', '(unset)')}")

        errors = self.validation_errors()
        if errors:
            L.append("Configuration warnings:")
            for e in errors:
                L.append(f"  [WARN] {e}")

        L.append("=" * 60)
        return L
