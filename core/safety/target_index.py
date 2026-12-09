"""Answer "does this symlink target exist?" without stat()-ing each file through the FUSE mount.

All implementations work on *target paths as written in the symlink* (e.g. /mnt/remote/nzbdav/...).

- SetTargetIndex: in-memory set (tests, and the base for bulk sources).
- InfiniDyskApiIndex: InfiniDysk 2.x admin API (GET /api/v1/files/{id}, paged listing for bulk scans).
- InfiniDyskDbIndex: one read-only query against InfiniDysk 1.x's SQLite DB (DavItems) -> full set.
- WebDavIndex: one PROPFIND Depth:1 per unique target directory, straight to InfiniDysk (bypasses rclone).
- ScandirIndex: one os.scandir per unique target directory through the FUSE mount (fallback).

Lazy per-directory indices cache each directory listing for the lifetime of the index object; build a new
index per scan.
"""
from __future__ import annotations

import logging
import os
import posixpath
import re
import sqlite3
from typing import Protocol
from urllib.parse import quote, unquote, urlparse
from xml.etree import ElementTree

import httpx

logger = logging.getLogger(__name__)


class TargetIndexError(RuntimeError):
    """The existence source is unavailable or untrustworthy. Callers must treat targets as UNKNOWN."""


class TargetIndex(Protocol):
    def exists(self, target: str) -> bool:
        """True if the target is currently served. Raises TargetIndexError if it cannot tell."""

    def confirm_absent(self, target: str) -> bool:
        """Fresh, uncached re-check used immediately before a destructive action."""


def _norm(p: str) -> str:
    return posixpath.normpath(p)


_GUID = re.compile(r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")


def parse_infinidysk_target(target: str, mount_prefix: str) -> tuple[str, str]:
    """Return ("id", guid) or ("path", "/content/..."). Raises TargetIndexError for anything else.

    Symlink targets take one of two forms under the mount prefix:
      stable:  {mount}/.ids/a/b/c/d/e/<guid>   (first five GUID chars as directories)
      content: {mount}/content/<library>/<release>/<file>
    """
    mount_prefix = _norm(mount_prefix)
    t = _norm(target)
    if not t.startswith(mount_prefix + "/"):
        raise TargetIndexError(f"target {target} is outside {mount_prefix}")
    rel = t[len(mount_prefix):]  # starts with "/"
    segs = rel.strip("/").split("/")
    if segs[0] == ".ids":
        guid = segs[-1].lower()
        if len(segs) != 7 or not _GUID.match(guid) or [s.lower() for s in segs[1:6]] != list(guid[:5]):
            raise TargetIndexError(f"malformed .ids target {target}")
        return "id", guid
    if segs[0] == "content" and len(segs) >= 3:
        return "path", rel
    raise TargetIndexError(f"unrecognised target layout {target}")


class SetTargetIndex:
    def __init__(self, existing: set[str] | frozenset[str]):
        self._paths = frozenset(_norm(p) for p in existing)

    def __len__(self) -> int:
        return len(self._paths)

    def exists(self, target: str) -> bool:
        return _norm(target) in self._paths

    def confirm_absent(self, target: str) -> bool:
        return not self.exists(target)


class InfiniDyskDbIndex:
    """Bulk index from InfiniDysk's SQLite DB (`<appdata>/db.sqlite`), opened strictly read-only.

    Schema (from infinidysk-link.sh): table `DavItems` with `Id` (GUID, EF Core text, usually upper case),
    `Path` (virtual path, e.g. "/content/shows/Release/file.mkv"), `Name`, `Type` (2 = UsenetFile).

    Symlink targets take one of two forms under the mount prefix:
      stable:  {mount}/.ids/a/b/c/d/e/<guid>   (first five GUID chars as directories)
      content: {mount}/content/<library>/<release>/<file>
    Anything else under the mount, a malformed .ids path, or a path outside the mount raises
    TargetIndexError, which classifies the link as UNVERIFIABLE (blocked).

    Two ways to answer "does this target exist?":
      * direct lookups (default): one indexed query per file. Used for single titles and bulk fixes,
        where only a handful of files are involved. A miss on the fast case-variant lookup is
        re-checked case-insensitively before "absent" is believed.
      * load(): read every row once into memory. Used by the library-wide Health scan, which looks up
        thousands of files. Also switched on automatically if the Id/Path columns have no index and
        many lookups are made.
    Before the first answer the DB is checked for the expected schema and a plausible size
    (min_expected rows); an empty or wrong DB raises instead of reporting everything as absent.

    Safety: no `Type` filter is applied. A link must never be called dangling because its target is a
    row of an unexpected type; a false "exists" only blocks a delete, a false "absent" would remove a
    valid link.
    """

    GUID = _GUID

    def __init__(self, db_path: str, mount_prefix: str, min_expected: int = 100):
        db_path = db_path.rstrip("/")
        self.db_path = db_path if not os.path.isdir(db_path) else os.path.join(db_path, "db.sqlite")
        self.mount_prefix = _norm(mount_prefix)
        self.min_expected = min_expected
        self._ids: frozenset[str] | None = None
        self._paths: frozenset[str] | None = None
        self._trusted = False
        self._indexed: dict[str, bool] | None = None   # column -> has an index (or is the PK)
        self._lookups = 0
        self._mixed_case_ids = True    # until checked: misses are re-checked case-insensitively

    AUTO_LOAD_AFTER = 60   # unindexed DB: after this many single lookups, a full load is cheaper

    def _connect(self) -> sqlite3.Connection:
        if not os.path.isfile(self.db_path):
            raise TargetIndexError(f"InfiniDysk DB not found at {self.db_path}")
        # mode=ro: never write or create. The WAL must be visible, so mount the whole appdata dir.
        try:
            return sqlite3.connect(f"file:{quote(self.db_path)}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error as e:  # pragma: no cover - environment specific
            raise TargetIndexError(f"cannot open InfiniDysk DB read-only: {e}") from e

    def check_schema(self) -> None:
        try:
            self._check_schema()
        except sqlite3.Error as e:
            raise TargetIndexError(f"InfiniDysk schema check failed: {e}") from e

    def _check_schema(self) -> None:
        with self._connect() as conn:
            info = list(conn.execute("PRAGMA table_info(DavItems)"))
            cols = {r[1] for r in info}
            missing = {"Id", "Path"} - cols
            if missing:
                raise TargetIndexError(f"InfiniDysk schema changed: DavItems lacks {sorted(missing)}")
            indexed = {r[1] for r in info if r[5] == 1}          # single-column primary key
            for idx in conn.execute("PRAGMA index_list(DavItems)"):
                first = list(conn.execute(f"PRAGMA index_info('{idx[1]}')"))
                if first:
                    indexed.add(sorted(first)[0][2])               # leading column of the index
            self._indexed = {"Id": "Id" in indexed, "Path": "Path" in indexed}

    def ensure_trustworthy(self) -> None:
        """Schema as expected and at least min_expected rows (counted cheaply, capped). Raises
        TargetIndexError otherwise, so an empty or unrelated DB can never make links look dangling."""
        self.check_schema()
        with self._connect() as conn:
            try:
                n = conn.execute("SELECT COUNT(*) FROM (SELECT 1 FROM DavItems LIMIT ?)",
                                 (max(self.min_expected, 1),)).fetchone()[0]
            except sqlite3.Error as e:
                raise TargetIndexError(f"InfiniDysk query failed: {e}") from e
        if n < self.min_expected:
            raise TargetIndexError(
                f"InfiniDysk DB returned {n} items (< {self.min_expected}); refusing to trust it")
        if self._indexed and self._indexed["Id"] and self._mixed_case_ids:
            # Ids are GUIDs stored all upper or all lower case. If no row has mixed casing, the
            # indexed IN (lower, upper) probe is complete and a miss needs no slow re-check.
            try:
                with self._connect() as conn:
                    self._mixed_case_ids = conn.execute(
                        "SELECT 1 FROM DavItems WHERE Id <> upper(Id) AND Id <> lower(Id) LIMIT 1").fetchone() is not None
            except sqlite3.Error as e:      # keep the safe (slower) re-check on misses
                logger.warning("InfiniDysk mixed-case check failed (%s); misses will be re-checked", e)
                self._mixed_case_ids = True
        self._trusted = True

    def _query(self, kind: str, key: str) -> bool:
        """Fresh lookup of one target. Fast indexed probe first; a miss is confirmed case-insensitively."""
        if not self._trusted:
            self.ensure_trustworthy()
        assert self._indexed is not None
        col = "Id" if kind == "id" else "Path"
        with self._connect() as conn:
            try:
                if kind == "id":
                    if self._indexed["Id"]:
                        try:
                            if conn.execute("SELECT 1 FROM DavItems WHERE Id IN (?, ?) LIMIT 1",
                                            (key, key.upper())).fetchone():
                                return True
                            if not self._mixed_case_ids:
                                return False
                        except sqlite3.Error as e:
                            logger.warning("InfiniDysk indexed lookup failed (%s); using the full-match query", e)
                            self._indexed["Id"] = False
                    return conn.execute("SELECT 1 FROM DavItems WHERE lower(Id) = ? LIMIT 1", (key,)).fetchone() is not None
                return conn.execute(f"SELECT 1 FROM DavItems WHERE {col} = ? LIMIT 1", (key,)).fetchone() is not None
            except sqlite3.Error as e:
                raise TargetIndexError(f"InfiniDysk query failed: {e}") from e

    def parse(self, target: str) -> tuple[str, str]:
        """Return ("id", guid) or ("path", virtual_path). Raises TargetIndexError for anything else."""
        return parse_infinidysk_target(target, self.mount_prefix)

    def load(self) -> int:
        self.check_schema()
        self._trusted = False
        with self._connect() as conn:
            try:
                rows = conn.execute("SELECT lower(Id), Path FROM DavItems").fetchall()
            except sqlite3.Error as e:
                raise TargetIndexError(f"InfiniDysk query failed: {e}") from e
        if len(rows) < self.min_expected:
            raise TargetIndexError(
                f"InfiniDysk DB returned {len(rows)} items (< {self.min_expected}); refusing to trust it")
        self._ids = frozenset(r[0] for r in rows if r[0])
        self._paths = frozenset(r[1] for r in rows if r[1])
        self._trusted = True
        return len(rows)

    @property
    def loaded(self) -> bool:
        return self._ids is not None

    def exists(self, target: str) -> bool:
        kind, key = self.parse(target)
        if self._ids is None:
            try:
                if not self._trusted:
                    self.ensure_trustworthy()
                assert self._indexed is not None
                slow = not self._indexed["Id" if kind == "id" else "Path"]
                self._lookups += 1
                if not (slow and self._lookups > self.AUTO_LOAD_AFTER):
                    return self._query(kind, key)
            except TargetIndexError as e:
                # Direct lookups don't work on this DB: fall back to reading it once (the v3.5 way).
                # load() applies the same schema and size checks and raises if it can't be trusted.
                logger.warning("InfiniDysk direct lookup failed (%s); reading the whole index instead", e)
                try:
                    self.load()
                except TargetIndexError as e2:
                    raise TargetIndexError(f"{e2} (direct lookup also failed: {e})") from e2
            else:
                self.load()
        assert self._ids is not None and self._paths is not None
        return key in (self._ids if kind == "id" else self._paths)

    def confirm_absent(self, target: str) -> bool:
        """Always a fresh query, never the loaded copy: used right before a link is removed."""
        kind, key = self.parse(target)
        try:
            return not self._query(kind, key)
        except TargetIndexError as e:
            if not self.loaded:
                raise
            # The DB was validated by a successful load(): use the plain single-row query.
            logger.warning("InfiniDysk confirm failed (%s); retrying with the plain query", e)
            sql = ("SELECT 1 FROM DavItems WHERE lower(Id) = ? LIMIT 1" if kind == "id"
                   else "SELECT 1 FROM DavItems WHERE Path = ? LIMIT 1")
            try:
                with self._connect() as conn:
                    return conn.execute(sql, (key,)).fetchone() is None
            except sqlite3.Error as e2:
                raise TargetIndexError(f"InfiniDysk query failed: {e2}") from e2


def _get_only(request: httpx.Request) -> None:
    if request.method.upper() != "GET":
        raise TargetIndexError(f"blocked InfiniDysk API {request.method} {request.url.path}: index is read-only")


class InfiniDyskApiIndex:
    """InfiniDysk 2.x: ask its admin API whether a link target exists. Read-only by construction.

    2.x replaced the 1.x `db.sqlite` (DavItems) with `infinidysk.sqlite` and a new schema, and serves
    an admin API on the same port as the UI/WebDAV (default 3000), authenticated with `X-Api-Key`.

      * `.ids/a/b/c/d/e/<guid>` targets: GET /api/v1/files/<guid>. 200 = the item exists; a JSON
        404 (`{"error": ...}`) = it does not. Any other answer (401, 5xx, HTML 404 from a proxy or a
        wrong URL, timeout) raises TargetIndexError, so the link is "Can't verify", never "missing".
      * `content/...` targets: GET /api/v1/files?path=<its folder>, then look for the entry.
      * load(): for the library-wide Health scan, page through GET /api/v1/files (every file under
        /content, flat), plus the same with state=hidden (hidden files are only listed when asked
        for), and answer from memory. A failed or implausibly small load raises.
      * confirm_absent() is always a fresh single-item request, never the loaded copy.

    Safety: the client refuses any method but GET before it leaves the process (the same API can
    DELETE /api/v1/files/{id}). A found item counts as present whatever its health state: a false
    "exists" only blocks a removal, a false "absent" would remove a valid link.
    """

    PAGE = 1000        # API maximum; used for direct folder listings
    LOAD_PAGE = 500    # bulk load: smaller pages so progress moves steadily

    def __init__(self, base_url: str, mount_prefix: str, api_key: str, min_expected: int = 100,
                 client: httpx.Client | None = None, timeout: float = 20):
        self.base_url = base_url.rstrip("/")
        self.mount_prefix = _norm(mount_prefix)
        self.min_expected = min_expected
        self.client = client or httpx.Client(timeout=timeout)
        if api_key:
            self.client.headers["X-Api-Key"] = api_key
        self.client.headers.setdefault("Accept", "application/json")
        self.client.event_hooks["request"] = [*self.client.event_hooks.get("request", []), _get_only]
        self._ids: frozenset[str] | None = None
        self._paths: frozenset[str] | None = None

    # ── HTTP ──
    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        url = f"{self.base_url}{path}"
        try:
            resp = self.client.get(url, params=params)
        except TargetIndexError:
            raise
        except httpx.HTTPError as e:
            raise TargetIndexError(f"InfiniDysk API unreachable ({type(e).__name__}: {e})") from e
        if resp.status_code == 401:
            raise TargetIndexError("InfiniDysk API key rejected (401): check INFINIDYSK_API_KEY")
        return resp

    @staticmethod
    def _json(resp: httpx.Response, what: str):
        try:
            return resp.json()
        except ValueError as e:
            raise TargetIndexError(f"{what}: HTTP {resp.status_code}, not JSON (wrong INFINIDYSK_URL?)") from e

    def _is_api_404(self, resp: httpx.Response) -> bool:
        """A 404 means "absent" only when it is InfiniDysk's own JSON error body."""
        if resp.status_code != 404:
            return False
        try:
            body = resp.json()
        except ValueError:
            return False
        return isinstance(body, dict) and "error" in body

    def _page(self, params: dict, what: str) -> dict:
        resp = self._get("/api/v1/files", params)
        if resp.status_code != 200:
            raise TargetIndexError(f"{what}: HTTP {resp.status_code}")
        body = self._json(resp, what)
        if not isinstance(body, dict) or not isinstance(body.get("entries"), list) or "total" not in body:
            raise TargetIndexError(f"{what}: unexpected response shape (API changed?)")
        return body

    # ── store contract ──
    def parse(self, target: str) -> tuple[str, str]:
        return parse_infinidysk_target(target, self.mount_prefix)

    def health(self) -> tuple[bool, str]:
        """Reachable, key accepted, and the library looks plausibly populated."""
        try:
            body = self._page({"limit": 1}, "InfiniDysk file list")
        except TargetIndexError as e:
            return False, str(e)
        if int(body["total"]) < self.min_expected:
            return False, (f"InfiniDysk lists {body['total']} files (< {self.min_expected}); refusing to trust it")
        return True, ""

    def item(self, guid: str) -> dict | None:
        """The FileDetails of one item, or None when InfiniDysk says it doesn't exist."""
        resp = self._get(f"/api/v1/files/{guid.lower()}")
        if resp.status_code == 200:
            body = self._json(resp, f"InfiniDysk item {guid}")
            if not isinstance(body, dict):
                raise TargetIndexError(f"InfiniDysk item {guid}: unexpected response shape")
            return body
        if self._is_api_404(resp):
            return None
        raise TargetIndexError(f"InfiniDysk item {guid}: HTTP {resp.status_code}")

    def _path_exists(self, rel: str) -> bool:
        folder, name = posixpath.split(rel)
        for state in (None, "hidden"):
            offset = 0
            while True:
                params = {"path": folder, "limit": self.PAGE, "offset": offset}
                if state:
                    params["state"] = state
                resp = self._get("/api/v1/files", params)
                if self._is_api_404(resp):
                    break                 # folder not listed in this state; try the next one
                if resp.status_code != 200:
                    raise TargetIndexError(f"InfiniDysk folder {folder}: HTTP {resp.status_code}")
                body = self._json(resp, f"InfiniDysk folder {folder}")
                entries = body.get("entries") if isinstance(body, dict) else None
                if not isinstance(entries, list):
                    raise TargetIndexError(f"InfiniDysk folder {folder}: unexpected response shape")
                if any(e.get("path") == rel or e.get("name") == name for e in entries):
                    return True
                offset += len(entries)
                if not entries or offset >= int(body.get("total") or 0):
                    break
        return False

    def _query(self, kind: str, key: str) -> bool:
        return self.item(key) is not None if kind == "id" else self._path_exists(key)

    def load(self, on_progress=None) -> int:
        """Read every file once (Health scan). Retried once if the list changed while paging.
        on_progress(done, total) is called after each page; total is the visible + hidden count."""
        for attempt in (1, 2):
            ids: set[str] = set()
            paths: set[str] = set()
            stable = True
            # Both totals up front, so progress has one denominator for the whole read.
            totals = {st: int(self._page({"limit": 1, **({"state": st} if st else {})},
                                         "InfiniDysk file list")["total"]) for st in (None, "hidden")}
            grand, read = sum(totals.values()), 0
            if on_progress:
                on_progress(0, grand)
            for state in (None, "hidden"):
                offset, total0 = 0, totals[state]
                while True:
                    params = {"limit": self.LOAD_PAGE, "offset": offset, "sort": "added", "order": "asc"}
                    if state:
                        params["state"] = state
                    body = self._page(params, "InfiniDysk file list")
                    total = int(body["total"])
                    stable &= total == total0
                    for e in body["entries"]:
                        if e.get("item_id"):
                            ids.add(str(e["item_id"]).lower())
                        if e.get("path"):
                            paths.add(e["path"])
                    offset += len(body["entries"])
                    read += len(body["entries"])
                    if on_progress:
                        on_progress(min(read, grand), grand)
                    if not body["entries"] or offset >= total:
                        break
            if stable or attempt == 2:
                if not stable:
                    logger.warning("InfiniDysk file list changed while it was read; a few files may show as "
                                   "missing in this scan (removals re-check each file first)")
                break
        if len(ids) < self.min_expected:
            raise TargetIndexError(f"InfiniDysk listed {len(ids)} files (< {self.min_expected}); refusing to trust it")
        self._ids, self._paths = frozenset(ids), frozenset(paths)
        return len(ids)

    @property
    def loaded(self) -> bool:
        return self._ids is not None

    def exists(self, target: str) -> bool:
        kind, key = self.parse(target)
        if self._ids is not None and self._paths is not None:
            if kind == "id":
                if key in self._ids:
                    return True
            elif key in self._paths:
                return True
            # Not in the bulk list: ask directly before believing it (files can be listed under an
            # item id that differs from the .ids name, or arrive after the list was read).
        return self._query(kind, key)

    def confirm_absent(self, target: str) -> bool:
        kind, key = self.parse(target)
        return not self._query(kind, key)


def _propfind_only(request: httpx.Request) -> None:
    if request.method.upper() != "PROPFIND":
        raise TargetIndexError(f"blocked WebDAV {request.method} {request.url.path}: index is read-only")


class _DirListingIndex:
    """Shared logic: cache one listing per directory, answer membership from it."""

    def __init__(self) -> None:
        self._cache: dict[str, frozenset[str] | None] = {}

    def _list_dir(self, directory: str) -> frozenset[str] | None:
        """Return child names, or None if the directory itself does not exist."""
        raise NotImplementedError

    def _listing(self, directory: str, fresh: bool = False) -> frozenset[str] | None:
        if fresh or directory not in self._cache:
            self._cache[directory] = self._list_dir(directory)
        return self._cache[directory]

    def exists(self, target: str) -> bool:
        t = _norm(target)
        names = self._listing(posixpath.dirname(t))
        return names is not None and posixpath.basename(t) in names

    def prefetch(self, targets, workers: int = 4) -> None:
        """List the folders of many targets concurrently (Health scan). Errors are left for exists()
        to raise when it asks again, so a failed prefetch never turns into "absent"."""
        dirs = {posixpath.dirname(_norm(t)) for t in targets} - set(self._cache)
        if not dirs:
            return
        from concurrent.futures import ThreadPoolExecutor

        def one(d):
            try:
                return d, self._list_dir(d), None
            except TargetIndexError as e:
                return d, None, e
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for d, names, err in pool.map(one, sorted(dirs)):
                if err is None:
                    self._cache[d] = names

    def confirm_absent(self, target: str) -> bool:
        t = _norm(target)
        names = self._listing(posixpath.dirname(t), fresh=True)
        return names is None or posixpath.basename(t) not in names


class ScandirIndex(_DirListingIndex):
    """Lists the target's folder directly. Meant for local disk (e.g. /media/videos); through a FUSE
    mount it is slow, and an unmounted or emptied mount would look like everything is gone, which is
    why health() requires the root to exist and contain something."""

    def __init__(self, mount_prefix: str, local_root: str | None = None):
        super().__init__()
        self.mount_prefix = _norm(mount_prefix)
        self.local_root = _norm(local_root) if local_root else self.mount_prefix

    def _local(self, directory: str) -> str:
        d = _norm(directory)
        if d != self.mount_prefix and not d.startswith(self.mount_prefix + "/"):
            raise TargetIndexError(f"{directory} is outside {self.mount_prefix}")
        return self.local_root + d[len(self.mount_prefix):]

    def health(self) -> tuple[bool, str]:
        try:
            with os.scandir(self.local_root) as it:
                if next(it, None) is None:
                    return False, f"{self.local_root} is empty (not mounted into the container?)"
        except OSError as e:
            return False, f"{self.local_root} unreadable: {e.strerror or e}"
        return True, ""

    def _list_dir(self, directory: str) -> frozenset[str] | None:
        # Health check: if the mount root itself is unreadable, never report "absent".
        ok, why = self.health()
        if not ok:
            raise TargetIndexError(why)
        directory = self._local(directory)
        try:
            with os.scandir(directory) as it:
                return frozenset(entry.name for entry in it)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise TargetIndexError(f"cannot list {directory}: {e}") from e


class WebDavIndex(_DirListingIndex):
    """PROPFIND Depth:1 directly against InfiniDysk, bypassing rclone's VFS."""

    _NS = {"d": "DAV:"}

    def __init__(self, base_url: str, mount_prefix: str, client: httpx.Client | None = None,
                 auth: tuple[str, str] | None = None):
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.mount_prefix = _norm(mount_prefix)
        self.client = client or httpx.Client(timeout=30, auth=auth)
        # Read-only by construction: anything other than PROPFIND (e.g. a WebDAV DELETE, which InfiniDysk
        # would honour) is rejected before it leaves the process.
        self.client.event_hooks["request"] = [*self.client.event_hooks.get("request", []), _propfind_only]

    def _url_for(self, directory: str) -> str:
        d = _norm(directory)
        if d != self.mount_prefix and not d.startswith(self.mount_prefix + "/"):
            raise TargetIndexError(f"{directory} is outside {self.mount_prefix}")
        rel = posixpath.relpath(d, self.mount_prefix)
        rel = "" if rel == "." else rel
        return f"{self.base_url}/{quote(rel)}/".replace("//", "/").replace(":/", "://", 1)

    def health(self) -> tuple[bool, str]:
        """The store's root must answer a listing and contain something; anything else (offline,
        wrong credentials, wrong URL giving an empty folder) means its "absent" can't be believed."""
        try:
            names = self._list_dir(self.mount_prefix)
        except TargetIndexError as e:
            return False, str(e)
        if not names:
            return False, f"{self.base_url} lists nothing (wrong URL or account?)"
        self._cache[self.mount_prefix] = names
        return True, ""

    def _list_dir(self, directory: str) -> frozenset[str] | None:
        url = self._url_for(directory)
        try:
            resp = self.client.request("PROPFIND", url, headers={"Depth": "1"})
        except httpx.HTTPError as e:
            raise TargetIndexError(f"WebDAV unreachable: {e}") from e
        if resp.status_code == 404:
            return None
        if resp.status_code != 207:
            raise TargetIndexError(f"PROPFIND {url} -> HTTP {resp.status_code}")
        try:
            root = ElementTree.fromstring(resp.content)
        except ElementTree.ParseError as e:
            raise TargetIndexError(f"bad PROPFIND XML from {url}: {e}") from e
        self_path = urlparse(url).path.rstrip("/")
        names: set[str] = set()
        for href in root.iterfind("d:response/d:href", self._NS):
            path = unquote(urlparse(href.text or "").path).rstrip("/")
            if path and path != unquote(self_path):
                names.add(posixpath.basename(path))
        return frozenset(names)

