"""Several link-target stores at once: InfiniDysk DB, WebDAV, local folder, retired."""
import os
import sqlite3

import httpx
import pytest

from core.safety.executor import BatchRequest, Executor, Selection
from core.safety.fs_guard import FsGuard, PathMapper, UnsafeConfiguration
from core.safety.stores import Store, StoreRouter, StoreSpec, build_store
from core.safety.target_index import TargetIndexError, WebDavIndex
from tests.conftest import media

NZB = "/mnt/remote/nzbdav"
TB = "/mnt/remote/torbox/torrents"
RD = "/mnt/remote/realdebrid"
GUID = "3f2a9c1e-0000-4000-8000-000000000001"


def ids(g):
    return f"{NZB}/.ids/{g[0]}/{g[1]}/{g[2]}/{g[3]}/{g[4]}/{g}"


def _db(tmp_path):
    db = tmp_path / "db.sqlite"
    if db.exists():
        return db
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE DavItems (Id TEXT PRIMARY KEY, Path TEXT, Name TEXT, Type INTEGER)")
        c.execute("INSERT INTO DavItems VALUES (?,?,?,2)", (GUID.upper(), "/content/a.mkv", "a"))
        c.executemany("INSERT INTO DavItems VALUES (?,?,?,1)", [(f"F{i:035d}", f"/x/{i}", str(i)) for i in range(150)])
    return db


class FakeDav:
    """Torbox-like WebDAV: folder -> file names; records requests."""
    def __init__(self, tree, up=True):
        self.tree, self.up, self.requests = tree, up, []

    def handler(self, req):
        self.requests.append((req.method, req.url.path))
        if not self.up:
            raise httpx.ConnectError("down", request=req)
        path = req.url.path.rstrip("/") or "/"
        if path not in self.tree:
            return httpx.Response(404)
        body = "".join(f"<d:response><d:href>{path.rstrip('/')}/{n}</d:href></d:response>" for n in self.tree[path])
        xml = f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response><d:href>{path}/</d:href></d:response>{body}</d:multistatus>'
        return httpx.Response(207, content=xml.encode())


def router(tmp_path, dav, local_root=None):
    specs = [StoreSpec("nzbdav", NZB, "infinidysk_db", db=str(_db(tmp_path))),
             StoreSpec("torbox", TB, "webdav", url="https://dav.example/torrents"),
             StoreSpec("realdebrid", RD, "retired")]
    stores = [build_store(s) for s in specs]
    stores[1].index = WebDavIndex("https://dav.example/torrents", TB,
                                  client=httpx.Client(transport=httpx.MockTransport(dav.handler)))
    if local_root:
        stores.append(build_store(StoreSpec("local", "/media/videos", "scandir", path=local_root)))
    return StoreRouter(stores)


def test_routes_each_target_to_its_store(tmp_path):
    dav = FakeDav({"/torrents": ["Show.S01"], "/torrents/Show.S01": ["e1.mkv"]})
    r = router(tmp_path, dav)
    assert r.exists(ids(GUID)) and not r.exists(ids("aaaaaaaa-0000-4000-8000-000000000000"))
    assert r.exists(f"{TB}/Show.S01/e1.mkv")
    assert not r.exists(f"{TB}/Show.S01/e2.mkv") and not r.exists(f"{TB}/Gone.S02/e1.mkv")
    assert r.confirm_absent(f"{TB}/Gone.S02/e1.mkv")
    assert not r.exists(f"{RD}/__all__/x/y.mkv") and r.confirm_absent(f"{RD}/__all__/x/y.mkv")
    assert all(m == "PROPFIND" for m, _ in dav.requests)
    with pytest.raises(TargetIndexError, match="not under any configured store"):
        r.exists("/somewhere/else.mkv")


def test_unreachable_store_blocks_only_its_own_links(tmp_path):
    r = router(tmp_path, FakeDav({}, up=False))
    with pytest.raises(TargetIndexError, match="can't be checked"):
        r.exists(f"{TB}/Show.S01/e1.mkv")
    with pytest.raises(TargetIndexError):
        r.confirm_absent(f"{TB}/Show.S01/e1.mkv")
    assert r.exists(ids(GUID))                                  # InfiniDysk unaffected


def test_empty_webdav_root_is_unhealthy(tmp_path):
    r = router(tmp_path, FakeDav({"/torrents": []}))           # wrong URL/account: lists nothing
    with pytest.raises(TargetIndexError, match="lists nothing"):
        r.exists(f"{TB}/Show.S01/e1.mkv")


def test_local_folder_store(tmp_path):
    root = tmp_path / "videos"
    (root / "shows").mkdir(parents=True)
    (root / "shows" / "a.mkv").write_bytes(b"x")
    r = router(tmp_path, FakeDav({"/torrents": ["x"]}), local_root=str(root))
    assert r.exists("/media/videos/shows/a.mkv") and r.confirm_absent("/media/videos/shows/b.mkv")
    empty = tmp_path / "empty"; empty.mkdir()                 # e.g. folder not mounted into the container
    r2 = router(tmp_path, FakeDav({"/torrents": ["x"]}), local_root=str(empty))
    with pytest.raises(TargetIndexError, match="empty"):
        r2.exists("/media/videos/shows/a.mkv")


@pytest.mark.parametrize("specs", [
    [StoreSpec("a", "/", "retired")],
    [StoreSpec("a", "relative", "retired")],
    [StoreSpec("a", NZB, "retired"), StoreSpec("b", NZB + "/content", "retired")],
    [StoreSpec("a", TB, "webdav")],                                     # no URL
    [StoreSpec("a", TB, "magic")],
])
def test_bad_store_config_refused(specs):
    with pytest.raises(UnsafeConfiguration):
        StoreRouter.from_specs(specs)


def test_executor_with_stores_needs_plex_to_agree(fake_plex, plex_client, lib, audit, tmp_path):
    dav = FakeDav({"/torrents": ["Show.S01"], "/torrents/Show.S01": ["e1.mkv"]})
    r = router(tmp_path, dav)
    def link(name, target):
        p = os.path.join(lib.path, name); os.makedirs(os.path.dirname(p), exist_ok=True); os.symlink(target, p); return p
    tb_gone = link("S/tb2.mkv", f"{TB}/Show.S01/e2.mkv")          # torrent file expired
    tb_live = link("S/tb1.mkv", f"{TB}/Show.S01/e1.mkv")
    rd_gone = link("S/rd.mkv", f"{RD}/__all__/Old/e3.mkv")
    rd_plays = link("S/rd2.mkv", f"{RD}/__all__/Old/e4.mkv")       # Plex still reaches it: never removed
    fake_plex.add_episode(1, [media(11, (tb_gone, False, False))])
    fake_plex.add_episode(2, [media(21, (tb_live, False, False))])
    fake_plex.add_episode(3, [media(31, (rd_gone, False, False))])
    fake_plex.add_episode(4, [media(41, (rd_plays, True, True))])
    guard = FsGuard([lib.path], PathMapper([]), r, forbidden=[NZB, TB, RD])
    ex = Executor(plex_client, guard, audit, dry_run=False, storage_ok=lambda: (True, ""))
    res = ex.run(BatchRequest([Selection(k, k * 10 + 1) for k in (1, 2, 3, 4)], confirmed=True,
                              acknowledge_last_versions=True))
    by = {o.selection.rating_key: o.status for o in res.outcomes}
    assert by == {1: "deleted", 2: "skipped", 3: "deleted", 4: "skipped"}
    assert not os.path.lexists(tb_gone) and not os.path.lexists(rd_gone)
    assert os.path.islink(tb_live) and os.path.islink(rd_plays)


def test_legacy_env_builds_stores(monkeypatch):
    from core.config import Config
    for k in ("TARGET_STORES",):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TARGET_MOUNT_PREFIX", NZB)
    monkeypatch.setenv("RETIRED_TARGET_PREFIXES", RD)
    specs = Config().target_stores
    assert [(s.name, s.prefix, s.source) for s in specs] == [("infinidysk", NZB, "infinidysk_db"), ("retired", RD, "retired")]


def test_named_env_stores(monkeypatch):
    from core.config import Config
    env = {"TARGET_STORES": "nzbdav,torbox,realdebrid,local",
           "STORE_NZBDAV_PREFIX": NZB, "STORE_NZBDAV_SOURCE": "infinidysk_db",
           "STORE_TORBOX_PREFIX": TB, "STORE_TORBOX_SOURCE": "webdav",
           "STORE_TORBOX_URL": "https://webdav.torbox.app/torrents", "STORE_TORBOX_USER": "me",
           "STORE_TORBOX_PASSWORD": "p:a;s,s", "STORE_TORBOX_MAX_MISSING_PCT": "35",
           "STORE_REALDEBRID_PREFIX": RD, "STORE_REALDEBRID_SOURCE": "retired",
           "STORE_LOCAL_PREFIX": "/media/videos", "STORE_LOCAL_SOURCE": "scandir"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    c = Config()
    specs = {s.name: s for s in c.target_stores}
    assert specs["torbox"].password == "p:a;s,s" and specs["torbox"].max_missing_pct == 35
    assert specs["nzbdav"].db                                     # falls back to INFINIDYSK_DB
    assert {NZB, TB, RD, "/media/videos"} <= set(c.protected_paths)
    assert not [e for e in c.validation_errors() if "store" in e]


def _jm(monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path / "plex"))
    monkeypatch.setenv("TARGET_STORES", "nzbdav,torbox,realdebrid")
    monkeypatch.setenv("STORE_NZBDAV_PREFIX", NZB); monkeypatch.setenv("STORE_NZBDAV_SOURCE", "infinidysk_db")
    monkeypatch.setenv("STORE_TORBOX_PREFIX", TB); monkeypatch.setenv("STORE_TORBOX_SOURCE", "webdav")
    monkeypatch.setenv("STORE_TORBOX_URL", "https://dav.example/torrents")
    monkeypatch.setenv("STORE_REALDEBRID_PREFIX", RD); monkeypatch.setenv("STORE_REALDEBRID_SOURCE", "retired")
    from core.config import Config
    from app.job_manager import JobManager
    return JobManager(Config())


def test_store_report_flags_mass_missing_but_not_retired(monkeypatch, tmp_path):
    m = _jm(monkeypatch, tmp_path)
    rep = m._store_report([{"stores": {"torbox": {"links": 100, "missing": 64}, "realdebrid": {"links": 50, "missing": 50},
                                       "nzbdav": {"links": 1000, "missing": 30}}},
                           {"stores": {"torbox": {"links": 10, "missing": 0}}}])
    assert rep["torbox"]["suspect"] and rep["torbox"]["links"] == 110 and rep["torbox"]["pct"] == 58.2
    assert not rep["realdebrid"]["suspect"] and rep["realdebrid"]["retired"]
    assert not rep["nzbdav"]["suspect"]


def test_bulk_refuses_suspect_store_without_acknowledgement(monkeypatch, tmp_path):
    import asyncio, json
    m = _jm(monkeypatch, tmp_path)
    scan = {"rows": [{"library": "Shows", "rating_key": 1, "type": "show", "title": "A", "with_good_copy": 1,
                      "only_copy": 0, "missing_files": 1, "stores": ["torbox"]}],
            "stats": [], "stores": {"torbox": {"suspect": True, "label": "Torbox"}}}
    os.makedirs(os.path.dirname(m._scan_path()), exist_ok=True)
    json.dump(scan, open(m._scan_path(), "w"))
    base = {"confirmed": True, "mode": "good", "titles": [{"library": "Shows", "rating_key": 1}], "dry_run": True}
    r = asyncio.run(m.start_bulk(base))
    assert not r["ok"] and "torbox" in r["error"]
    r = asyncio.run(m.start_bulk({**base, "acknowledge_stores": ["torbox"]}))
    assert r["ok"]
