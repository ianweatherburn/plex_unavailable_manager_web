import os
import sqlite3

import httpx
import pytest

from core.safety.target_index import (InfiniDyskDbIndex, ScandirIndex, TargetIndexError, WebDavIndex)


M = "/mnt/remote/nzbdav"
GUID = "3f2a9c1e-0b4d-4e8f-9a6b-7c5d1e2f3a4b"


def ids_target(guid):
    return f"{M}/.ids/{guid[0]}/{guid[1]}/{guid[2]}/{guid[3]}/{guid[4]}/{guid}"


def make_db(tmp_path, rows, filler=0):
    db = tmp_path / "db.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE DavItems (Id TEXT, Path TEXT, Name TEXT, Type INTEGER)")
        c.executemany("INSERT INTO DavItems VALUES (?,?,?,?)", rows)
        c.executemany("INSERT INTO DavItems VALUES (?,?,?,?)",
                      [(f"FILLER-{i}", f"/content/x/{i}", str(i), 1) for i in range(filler)])
    return db


def test_db_index_ids_and_content_paths(tmp_path):
    db = make_db(tmp_path, [
        (GUID.upper(), "/content/shows/Rel/ep1.mkv", "ep1.mkv", 2),
        ("AAAAAAAA-0000-0000-0000-000000000000", "/content/shows/Rel/ep2.mkv", "ep2.mkv", 5),
    ], filler=5)
    idx = InfiniDyskDbIndex(str(tmp_path), M, min_expected=3)  # directory form -> db.sqlite
    assert idx.exists(ids_target(GUID))                       # upper-case Id matched case-insensitively
    assert idx.exists(f"{M}/content/shows/Rel/ep1.mkv")
    # Non-UsenetFile Type still counts as existing (safe direction).
    assert idx.exists(ids_target("aaaaaaaa-0000-0000-0000-000000000000"))
    missing = "bbbbbbbb-1111-1111-1111-111111111111"
    assert not idx.exists(ids_target(missing))
    assert idx.confirm_absent(ids_target(missing))
    assert not idx.confirm_absent(ids_target(GUID))
    assert idx.confirm_absent(f"{M}/content/shows/Rel/gone.mkv")


@pytest.mark.parametrize("target", [
    "/elsewhere/file.mkv",
    f"{M}/.ids/3/f/2/a/X/{GUID}",            # prefix dirs do not match the GUID
    f"{M}/.ids/3/f/2/a/9/not-a-guid",
    f"{M}/completed-symlinks/Rel/ep.mkv",     # unrecognised layout
])
def test_db_index_unknown_layouts_are_blocked(tmp_path, target):
    db = make_db(tmp_path, [(GUID, "/content/shows/a.mkv", "a.mkv", 2)], filler=5)
    idx = InfiniDyskDbIndex(str(db), M, min_expected=1)
    with pytest.raises(TargetIndexError):
        idx.exists(target)


def test_db_index_refuses_tiny_or_wrong_db(tmp_path):
    db = make_db(tmp_path, [(GUID, "/content/shows/a.mkv", "a.mkv", 2)])
    with pytest.raises(TargetIndexError):
        InfiniDyskDbIndex(str(db), M, min_expected=100).exists(ids_target(GUID))
    other = tmp_path / "other.sqlite"
    with sqlite3.connect(other) as c:
        c.execute("CREATE TABLE Nope (x)")
    with pytest.raises(TargetIndexError):
        InfiniDyskDbIndex(str(other), M, min_expected=0).exists(ids_target(GUID))


def test_db_index_never_writes(tmp_path):
    db = make_db(tmp_path, [(GUID, "/content/shows/a.mkv", "a.mkv", 2)], filler=5)
    os.chmod(db, 0o444)
    before = db.stat().st_mtime_ns
    idx = InfiniDyskDbIndex(str(db), M, min_expected=1)
    idx.exists(ids_target(GUID)); idx.confirm_absent(ids_target(GUID))
    assert db.stat().st_mtime_ns == before


def test_scandir_index_one_listing_per_dir(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    (mount / "A").mkdir(parents=True)
    for n in ("1.mkv", "2.mkv"):
        (mount / "A" / n).write_text("x")
    calls = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p: (calls.append(p), real(p))[1])
    idx = ScandirIndex(str(mount))
    assert idx.exists(f"{mount}/A/1.mkv") and idx.exists(f"{mount}/A/2.mkv")
    assert not idx.exists(f"{mount}/A/3.mkv")
    assert not idx.exists(f"{mount}/Gone/1.mkv")
    assert calls.count(f"{mount}/A") == 1


def test_webdav_index(monkeypatch):
    body = b"""<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">
      <d:response><d:href>/content/A/</d:href></d:response>
      <d:response><d:href>/content/A/ep%201.mkv</d:href></d:response>
    </d:multistatus>"""
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == "/content/A/":
            return httpx.Response(207, content=body)
        return httpx.Response(404)

    idx = WebDavIndex("http://dav:8080", "/mnt/remote/nzbdav",
                      client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert idx.exists("/mnt/remote/nzbdav/content/A/ep 1.mkv")
    assert not idx.exists("/mnt/remote/nzbdav/content/A/ep 2.mkv")
    assert not idx.exists("/mnt/remote/nzbdav/content/B/x.mkv")
    assert seen.count("/content/A/") == 1


def test_webdav_unreachable_is_unknown_not_absent():
    def handler(req):
        raise httpx.ConnectError("down")
    idx = WebDavIndex("http://dav:8080", "/mnt/remote/nzbdav",
                      client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(TargetIndexError):
        idx.exists("/mnt/remote/nzbdav/content/A/x.mkv")


def test_webdav_client_cannot_delete():
    def handler(req):
        return httpx.Response(204)
    idx = WebDavIndex("http://dav:8080", "/mnt/remote/nzbdav",
                      client=httpx.Client(transport=httpx.MockTransport(handler)))
    for method in ("DELETE", "PUT", "MOVE", "GET"):
        with pytest.raises(TargetIndexError):
            idx.client.request(method, "http://dav:8080/content/x.mkv")


def _pk_db(tmp_path, rows, filler=200):
    db = tmp_path / "pk.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE DavItems (Id TEXT PRIMARY KEY, Path TEXT, Name TEXT, Type INTEGER)")
        c.execute("CREATE INDEX IX_Path ON DavItems(Path)")
        c.executemany("INSERT INTO DavItems VALUES (?,?,?,?)", rows)
        c.executemany("INSERT INTO DavItems VALUES (?,?,?,?)",
                      [(f"F{i:035d}", f"/content/x/{i}", str(i), 1) for i in range(filler)])
    return db


def test_db_index_direct_lookups_without_full_load(tmp_path, monkeypatch):
    mixed = "Cccccccc-2222-2222-2222-222222222222"          # odd casing: must still be found
    db = _pk_db(tmp_path, [(GUID.upper(), "/content/shows/a.mkv", "a", 2), (mixed, "/content/b.mkv", "b", 2)])
    idx = InfiniDyskDbIndex(str(db), M, min_expected=100)
    monkeypatch.setattr(idx, "load", lambda: (_ for _ in ()).throw(AssertionError("full load")))
    for _ in range(100):                                    # indexed: never falls back to a full load
        assert idx.exists(ids_target(GUID))
    assert idx.exists(ids_target(mixed.lower()))
    assert idx.exists(f"{M}/content/shows/a.mkv")
    assert not idx.exists(ids_target("dddddddd-3333-3333-3333-333333333333"))
    assert idx.confirm_absent(ids_target("dddddddd-3333-3333-3333-333333333333"))
    assert not idx.confirm_absent(ids_target(mixed.lower()))
    assert not idx.loaded


def test_db_index_direct_lookup_refuses_tiny_db(tmp_path):
    db = _pk_db(tmp_path, [(GUID.upper(), "/content/shows/a.mkv", "a", 2)], filler=3)
    idx = InfiniDyskDbIndex(str(db), M, min_expected=100)
    with pytest.raises(TargetIndexError):
        idx.exists(ids_target("dddddddd-3333-3333-3333-333333333333"))
    with pytest.raises(TargetIndexError):
        idx.confirm_absent(ids_target(GUID))


def test_db_index_unindexed_switches_to_full_load(tmp_path):
    db = make_db(tmp_path, [(GUID.upper(), "/content/shows/a.mkv", "a", 2)], filler=5)
    idx = InfiniDyskDbIndex(str(db), M, min_expected=1)
    for _ in range(idx.AUTO_LOAD_AFTER + 2):
        assert idx.exists(ids_target(GUID))
    assert idx.loaded


def test_db_index_falls_back_to_full_load_when_direct_lookups_fail(tmp_path, monkeypatch):
    db = _pk_db(tmp_path, [(GUID.upper(), "/content/shows/a.mkv", "a", 2)])
    idx = InfiniDyskDbIndex(str(db), M, min_expected=100)

    def broken():
        raise TargetIndexError("InfiniDysk query failed: simulated")
    monkeypatch.setattr(idx, "ensure_trustworthy", broken)
    assert idx.exists(ids_target(GUID)) and idx.loaded
    assert not idx.exists(ids_target("dddddddd-3333-3333-3333-333333333333"))
    assert idx.confirm_absent(ids_target("dddddddd-3333-3333-3333-333333333333"))
    assert not idx.confirm_absent(ids_target(GUID))


def test_db_index_reports_both_errors_when_everything_fails(tmp_path):
    db = _pk_db(tmp_path, [(GUID.upper(), "/content/shows/a.mkv", "a", 2)], filler=3)
    with pytest.raises(TargetIndexError, match="refusing to trust"):
        InfiniDyskDbIndex(str(db), M, min_expected=100).exists(ids_target(GUID))


def test_retired_targets_are_broken_without_lookup(tmp_path):
    from core.safety.fs_guard import UnsafeConfiguration
    from core.safety.target_index import RetiredTargets

    class Boom:
        def exists(self, t): raise AssertionError("looked up")
        def confirm_absent(self, t): raise AssertionError("looked up")
    idx = RetiredTargets(Boom(), ["/mnt/remote/realdebrid"], [M])
    t = "/mnt/remote/realdebrid/__all__/Rel/ep.mkv"
    assert idx.exists(t) is False and idx.confirm_absent(t) is True
    with pytest.raises(AssertionError):
        idx.exists(f"{M}/.ids/a/b/c/d/e/x")                 # active store still goes to the real index
    assert not idx.retired("/mnt/remote/realdebrid2/x")      # prefix match is per folder
    for bad in (["/"], ["relative/path"], [M], ["/mnt/remote"], [M + "/content"]):
        with pytest.raises(UnsafeConfiguration):
            RetiredTargets(Boom(), bad, [M])
