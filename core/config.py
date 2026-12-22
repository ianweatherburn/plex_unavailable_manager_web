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
        # Timeout for the fresh "check the files" read Plex does just before each removal. Plex reads
        # every file of the item through the storage mount there, which can stall. On timeout the
        # item is left alone (nothing has changed) and the run carries on.
        self._plex_check_timeout = _get_int("PLEX_CHECK_TIMEOUT", 60)

        # Safety core: where the Plex library symlinks live, and how link targets are verified.
        # Comma-separated library roots as seen inside the container. Only symlinks under these
        # roots can ever be removed.
        self._library_roots = _get_list("LIBRARY_ROOTS", ["/mnt/plex"])
        # Optional "plexPrefix=containerPrefix" pairs when Plex reports different paths than the
        # container sees. Empty = identical paths (recommended).
        self._path_map = os.environ.get("PATH_MAP", "")
        # Where symlink targets point (the rclone/WebDAV mount on the host). Protected: nothing under
        # it is ever written, and library roots overlapping it are refused at startup.
        # InfiniDysk 2.x admin API (replaces reading 1.x's db.sqlite). With URL + key set, every
        # infinidysk_db store is served by the API instead.
        self._infinidysk_url = os.environ.get("INFINIDYSK_URL", "").strip().rstrip("/")
        self._infinidysk_mount = os.environ.get("INFINIDYSK_MOUNT", "").strip()
        self._infinidysk_api_key = os.environ.get("INFINIDYSK_API_KEY", "").strip()
        self._target_mount_prefix = os.environ.get("TARGET_MOUNT_PREFIX", self._infinidysk_mount or "/mnt/remote/nzbdav")
        # Stores that are no longer used (e.g. an old Real-Debrid mount). Links pointing under these
        # are treated as broken without a lookup. Comma-separated; empty = none.
        self._retired_target_prefixes = [p.strip() for p in os.environ.get("RETIRED_TARGET_PREFIXES", "").split(",")
                                         if p.strip()]
        # How "does the target exist?" is answered: infinidysk_db (default, one read-only query),
        # webdav (PROPFIND per folder, straight to InfiniDysk) or scandir (one listing per folder
        # through the FUSE mount; needs the mount inside the container).
        self._target_source = os.environ.get("TARGET_SOURCE", "infinidysk_db").strip().lower()
        if self._target_source == "infinidysk_db" and self.infinidysk_api_configured:
            self._target_source = "infinidysk_api"
        self._infinidysk_db = os.environ.get("INFINIDYSK_DB", "/infinidysk")
        self._infinidysk_min_items = _get_int("INFINIDYSK_MIN_ITEMS", 100)
        self._infinidysk_webdav_url = os.environ.get("INFINIDYSK_WEBDAV_URL", "")
        self._infinidysk_webdav_user = os.environ.get("INFINIDYSK_WEBDAV_USER", "")
        self._infinidysk_webdav_password = os.environ.get("INFINIDYSK_WEBDAV_PASSWORD", "")
        self._store_specs = self._parse_stores()
        # Append-only audit log (SQLite). Mount /config to keep it across rebuilds.
        self._audit_db = os.environ.get("AUDIT_DB", "/config/audit.db")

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
        # First wait before re-running a rescan that didn't register the removals; doubles each time.
        self._arr_rescan_retry_delay = _get_int("ARR_RESCAN_RETRY_DELAY", 30)
        # Longest wait for one Radarr/Sonarr rescan that is still running (seconds).
        self._arr_rescan_wait_max = _get_int("ARR_RESCAN_WAIT_MAX", 3600)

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
        # Arya (artwork app): when set, a title's page gets an "Artwork" link to it.
        # TMDB_SEARCH_URL is this setting's old name and still works if ARYA_URL is empty.
        self._arya_url = (os.environ.get("ARYA_URL", "").strip()
                          or os.environ.get("TMDB_SEARCH_URL", "").strip()).rstrip("/")
        self._app_name = os.environ.get("APP_NAME", "Plex Unavailable Manager").strip() \
            or "Plex Unavailable Manager"
        self._app_password = os.environ.get("APP_PASSWORD", "")
        self._session_secret = os.environ.get(
            "SESSION_SECRET", ""
        ) or os.urandom(32).hex()
        self._port = _get_int("PORT", 33400)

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

    # ── Safety core ──────────────────────────────────────────────────
    @property
    def library_roots(self) -> List[str]:
        return self._library_roots

    @property
    def path_pairs(self) -> List[tuple]:
        pairs = []
        for chunk in self._path_map.split(","):
            if "=" in chunk:
                src, dst = chunk.split("=", 1)
                pairs.append((src.strip(), dst.strip()))
        return pairs

    @property
    def target_mount_prefix(self) -> str:
        return self._target_mount_prefix

    @property
    def retired_target_prefixes(self) -> List[str]:
        return list(self._retired_target_prefixes)

    # ── Link-target stores ────────────────────────────────────────────
    def _parse_stores(self):
        """TARGET_STORES=name1,name2 with STORE_<NAME>_PREFIX / _SOURCE / _URL / _USER / _PASSWORD /
        _PATH / _DB / _MIN_ITEMS / _MAX_MISSING_PCT per store. Without TARGET_STORES the pre-3.8
        settings (TARGET_MOUNT_PREFIX + TARGET_SOURCE, RETIRED_TARGET_PREFIXES) are used."""
        from core.safety.stores import StoreSpec
        names = [n.strip() for n in os.environ.get("TARGET_STORES", "").split(",") if n.strip()]
        specs = []
        if names:
            for n in names:
                key = "STORE_" + "".join(ch if ch.isalnum() else "_" for ch in n.upper()) + "_"
                env = lambda k, d="": os.environ.get(key + k, d).strip()  # noqa: E731
                source = env("SOURCE", "").lower()
                if source == "infinidysk_db" and self.infinidysk_api_configured:
                    source = "infinidysk_api"      # InfiniDysk 2.x: same store, answered by its API
                api = source == "infinidysk_api"
                try:
                    pct = float(env("MAX_MISSING_PCT", "20") or 20)
                except ValueError:
                    pct = 20.0
                specs.append(StoreSpec(
                    name=n, prefix=env("PREFIX") or (self._infinidysk_mount if api else ""), source=source,
                    url=env("URL") or (self._infinidysk_url if api else ""), user=env("USER"),
                    api_key=(os.environ.get(key + "API_KEY", "").strip() or self._infinidysk_api_key) if api else "",
                    password=os.environ.get(key + "PASSWORD", ""), path=env("PATH"),
                    db=env("DB") or (self._infinidysk_db if source == "infinidysk_db" else ""),
                    min_items=_get_int(key + "MIN_ITEMS", self._infinidysk_min_items),
                    max_missing_pct=pct, display=env("LABEL")))
            return specs
        legacy = self._target_source
        specs.append(StoreSpec(
            name="infinidysk", prefix=self._target_mount_prefix, source=legacy,
            url=(self._infinidysk_webdav_url if legacy == "webdav"
                 else self._infinidysk_url if legacy == "infinidysk_api" else ""),
            api_key=self._infinidysk_api_key if legacy == "infinidysk_api" else "",
            user=self._infinidysk_webdav_user, password=self._infinidysk_webdav_password,
            db=self._infinidysk_db if legacy == "infinidysk_db" else "", min_items=self._infinidysk_min_items))
        for i, p in enumerate(self._retired_target_prefixes, 1):
            specs.append(StoreSpec(name=f"retired{i}" if len(self._retired_target_prefixes) > 1 else "retired",
                                   prefix=p, source="retired"))
        return specs

    @property
    def infinidysk_api_configured(self) -> bool:
        return bool(self._infinidysk_url and self._infinidysk_api_key)

    @property
    def target_stores(self):
        return list(self._store_specs)

    @property
    def target_source(self) -> str:
        return self._target_source

    @property
    def infinidysk_db(self) -> str:
        return self._infinidysk_db

    @property
    def infinidysk_min_items(self) -> int:
        return self._infinidysk_min_items

    @property
    def infinidysk_webdav_url(self) -> str:
        return self._infinidysk_webdav_url

    @property
    def infinidysk_webdav_auth(self):
        if self._infinidysk_webdav_user:
            return (self._infinidysk_webdav_user, self._infinidysk_webdav_password)
        return None

    @property
    def protected_paths(self) -> List[str]:
        paths = []
        for s in self._store_specs:
            paths += [s.prefix, s.path]
            if s.db:
                db = s.db.rstrip("/")
                paths.append(db if not db.endswith(".sqlite") else os.path.dirname(db))
        return list(dict.fromkeys(p for p in paths if p))

    @property
    def audit_db(self) -> str:
        return self._audit_db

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
    def plex_check_timeout(self) -> int:
        return self._plex_check_timeout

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

    @property
    def arr_rescan_wait_max(self) -> int:
        return self._arr_rescan_wait_max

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
    def arya_url(self) -> str:
        """Arya's address (e.g. http://192.168.1.10:9292), or "" for no Artwork link.
        Only http(s) addresses are used."""
        url = self._arya_url
        return url if url.lower().startswith(("http://", "https://")) else ""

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
        from core.safety.stores import validate_specs
        if not os.environ.get("TARGET_STORES", "").strip():
            if self._target_source not in ("infinidysk_api", "infinidysk_db", "webdav", "scandir"):
                errors.append("TARGET_SOURCE must be infinidysk_api, infinidysk_db, webdav or scandir.")
            if self._target_source == "webdav" and not self._infinidysk_webdav_url:
                errors.append("TARGET_SOURCE=webdav needs INFINIDYSK_WEBDAV_URL.")
        errors += validate_specs(self._store_specs)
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
        L.append(f"  PLEX_CHECK_TIMEOUT             = {self._plex_check_timeout}")

        L.append("Safety core:")
        L.append(f"  LIBRARY_ROOTS                  = {', '.join(self._library_roots)}")
        L.append(f"  PATH_MAP                       = {self._path_map or '(identity)'}")
        L.append(f"  TARGET_MOUNT_PREFIX (protected)= {self._target_mount_prefix}")
        L.append(f"  RETIRED_TARGET_PREFIXES        = {', '.join(self._retired_target_prefixes) or '(none)'}")
        for st in self._store_specs:
            L.append(f"  store {st.name:<12} {st.prefix} -> {st.source}"
                     + (f" {st.url}" if st.url else "") + (f" (user {st.user}, password {'set' if st.password else 'unset'})" if st.user else "")
                     + (f" path {st.path}" if st.path else ""))
        L.append(f"  TARGET_SOURCE                  = {self._target_source}")
        L.append(f"  INFINIDYSK_URL                 = {self._infinidysk_url or '(unset)'}")
        L.append(f"  INFINIDYSK_MOUNT               = {self._infinidysk_mount or '(unset)'}")
        L.append(f"  INFINIDYSK_API_KEY             = {self._secret_state(self._infinidysk_api_key)}")
        L.append(f"  INFINIDYSK_DB (read-only)      = {self._infinidysk_db}")
        L.append(f"  INFINIDYSK_WEBDAV_URL          = {self._infinidysk_webdav_url or '(unset)'}")
        L.append(f"  AUDIT_DB                       = {self._audit_db}")

        L.append("Behaviour:")
        L.append(f"  DEFAULT_DRY_RUN                = {self._default_dry_run}")
        L.append(f"  DEFAULT_TYPE                   = {self._default_type}")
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
        L.append("Container user (from compose env):")
        L.append(f"  PUID                          = {os.environ.get('PUID', '(unset)')}")
        L.append(f"  PGID                          = {os.environ.get('PGID', '(unset)')}")

        errors = self.validation_errors()
        if errors:
            L.append("Configuration warnings:")
            for e in errors:
                L.append(f"  [WARN] {e}")

        L.append("=" * 60)
        return L
