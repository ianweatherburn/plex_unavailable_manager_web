"""Broken links Plex no longer lists: found by the Health scan, removed by their own bulk fix."""
import asyncio
import os

import pytest

from core.safety.orphans import episode_codes, parse_folder
from core.safety.scanner import scan_section
from core.safety.target_index import SetTargetIndex, TargetIndexError
from tests.conftest import TARGET_PREFIX, media

SHOW = "Baylen Out Loud (2025) {tmdb-279644}"
EP = f"{SHOW}/Season 03/Baylen Out Loud (2025) - S03E11 - Dance Now or Forever Hold Your Peace.mkv"


def _section(lib, kind="show"):
    return {"key": 1, "title": "Shows", "type": kind, "locations": [lib.path]}


def _scan(plex_client, lib, guard=None, section=None):
    return scan_section(plex_client, guard or lib.guard(), section or _section(lib), lambda e: None, lambda: False)


@pytest.mark.parametrize("name,want", [
    ("Show (2025) - S03E11 - Dance.mkv", [(3, 11)]),
    ("Show - S01E01E02 - Pilot.mkv", [(1, 1), (1, 2)]),
    ("Show - S01E01-E03 - Pilot.mkv", [(1, 1), (1, 2), (1, 3)]),
    ("Show - S01E01-03 - Pilot.mkv", [(1, 1), (1, 2), (1, 3)]),
    ("Show.S01E05-1080p.mkv", [(1, 5)]),
    ("Show.S01E05-02.mkv", [(1, 5)]),
    ("Show - Special.mkv", []),
])
def test_episode_codes(name, want):
    assert episode_codes(name) == want


def test_parse_folder():
    assert parse_folder(SHOW) == ("Baylen Out Loud", "2025", "279644")
    assert parse_folder("Odd name") == ("Odd name", None, None)


def test_link_plex_dropped_is_reported(fake_plex, plex_client, lib):
    fake_plex.add_show(100, "Baylen Out Loud")
    ok = lib.link(f"{SHOW}/Season 03/Baylen Out Loud (2025) - S03E10 - Fine.mkv", "content/shows/a/a.mkv", True)
    fake_plex.add_episode(110, [media(1, (ok, True, True))], show=100, season=3, index=10)
    dead = lib.link(EP, "content/shows/b/b.mkv", False)
    lib.link(f"{SHOW}/Season 03/Baylen Out Loud (2025) - S03E12 - New.mkv", "content/shows/c/c.mkv", True)
    lib.file(f"{SHOW}/Season 03/Baylen Out Loud (2025) - S03E13 - Real.mkv")
    out = _scan(plex_client, lib)
    assert out["rows"] == [] and out["stats"]["missing"] == 0        # Plex's own list looks perfect
    assert out["stats"]["orphans"] == 1 and out["stats"]["not_in_plex"] == 2
    t, = out["orphans"]
    assert (t["title"], t["year"], t["tmdb"], t["library"]) == ("Baylen Out Loud", "2025", "279644", "Shows")
    link, = t["links"]
    assert link["path"] == dead and link["episodes"] == [[3, 11]] and link["good_copy"] is False


def test_files_plex_lists_are_not_reported_twice(fake_plex, plex_client, lib):
    fake_plex.add_show(100, "Baylen Out Loud")
    fake_plex.add_episode(111, [media(1, (lib.link(EP, "gone/1", False), False, False))], show=100, season=3, index=11)
    out = _scan(plex_client, lib)
    assert len(out["rows"]) == 1 and out["orphans"] == []


def test_good_copy_needs_a_working_file_of_the_same_episode(fake_plex, plex_client, lib):
    d = f"{SHOW}/Season 03"
    lib.link(f"{d}/x S03E01 old.mkv", "gone/1", False)
    lib.link(f"{d}/x S03E01 new.mkv", "ok/1", True)
    lib.link(f"{d}/x S03E02 old.mkv", "gone/2", False)
    lib.link(f"{d}/x S03E02 older.mkv", "gone/2b", False)
    lib.link(f"{d}/x S03E03E04.mkv", "gone/3", False)
    lib.link(f"{d}/x S03E03.mkv", "ok/3", True)                       # covers only half of it
    links = _scan(plex_client, lib)["orphans"][0]["links"]
    assert {os.path.basename(x["path"]): x["good_copy"] for x in links} == {
        "x S03E01 old.mkv": True, "x S03E02 old.mkv": False, "x S03E02 older.mkv": False, "x S03E03E04.mkv": False}


def test_unverifiable_links_are_never_called_broken(fake_plex, plex_client, lib):
    from core.safety.fs_guard import FsGuard, PathMapper

    class Down(SetTargetIndex):
        def exists(self, target):
            raise TargetIndexError("store is down")
    lib.link(EP, "gone/1", False)
    out = _scan(plex_client, lib, guard=FsGuard([lib.path], PathMapper([]), Down(set())))
    assert out["orphans"] == [] and out["stats"]["orphans_unverifiable"] == 1


def test_path_map_paths_are_plex_paths(fake_plex, plex_client, lib):
    from core.safety.fs_guard import FsGuard, PathMapper
    lib.link(EP, "gone/1", False)
    guard = FsGuard([lib.path], PathMapper([("/data/shows", lib.path)]), SetTargetIndex(set()))
    out = _scan(plex_client, lib, guard=guard, section={**_section(lib), "locations": ["/data/shows"]})
    assert out["orphans"][0]["links"][0]["path"] == f"/data/shows/{EP}"


def test_reasons_for_unverifiable_files(fake_plex, plex_client, lib):
    fake_plex.add_show(100, "S")
    fake_plex.add_episode(101, [media(1, ("/mnt/ISENGARD/media/videos/x.mkv", False, False))], show=100)
    st = _scan(plex_client, lib)["stats"]
    assert st["unverifiable"] == 1
    assert st["unverifiable_reasons"] == {"/mnt/ISENGARD/media: outside your library folders": 1}


# ── the fix ──

@pytest.fixture
def mgr(monkeypatch, tmp_path, lib, plex_client):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "cfg" / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", lib.path)
    monkeypatch.setenv("ARR_RESCAN_DEBOUNCE", "0")
    monkeypatch.setenv("LIBRARY_MAPPINGS", "Shows=sonarr,Movies=radarr")
    from app.job_manager import JobManager
    from core.config import Config
    m = JobManager(Config())
    m.alive = set()

    class Index(SetTargetIndex):
        def exists(self, target):
            return target in m.alive
    monkeypatch.setattr(m, "target_index", lambda: Index(set()))
    m.scan = lambda: m._save_scan({"rows": [], "stats": [], "stores": {}, "summary": {},
                                   "orphans": _scan(plex_client, lib)["orphans"]})
    return m


def _fix(m, **kw):
    async def go():
        titles = [{"library": t["library"], "folder": t["folder"]} for t in m.latest_scan()["orphans"]]
        r = await m.start_bulk({"mode": "orphan", "confirmed": True, "titles": titles, "dry_run": False,
                                "refresh": True, "redownload": True, "background": False, **kw})
        if not r["ok"]:
            return r, None
        job = m.get_job(r["job_id"])
        while not job.done:
            await asyncio.sleep(0.01)
        return r, next(e["data"] for e in job._milestones if e["event"] == "bulk_summary")
    return asyncio.run(go())


@pytest.fixture
def core_calls(mgr, monkeypatch):
    calls = []

    async def core(job, affected, seasons, episodes, redownload, removed_files=None):
        calls.append({"titles": [(t.title, t.folder, lib) for t, lib in affected.values()], "search": redownload,
                      "episodes": sorted(e for s in episodes.values() for e in s)})
        return "Refreshed in {arr}", "done", {}
    monkeypatch.setattr(mgr, "_arr_core", core)
    return calls


def test_fix_removes_link_and_asks_sonarr_for_that_episode(mgr, lib, core_calls):
    dead = lib.link(EP, "gone/1", False)
    mgr.scan()
    _r, s = _fix(mgr)
    assert not os.path.lexists(dead) and os.path.isdir(os.path.dirname(dead))
    assert s["removed"] == 1 and s["fixed_titles"] == 1 and s["stopped"] is None and s["arr"] == "Refreshed in Sonarr"
    assert s["titles"][0]["episodes"] == ["S03E11"]
    assert core_calls == [{"titles": [("Baylen Out Loud", SHOW, "Shows")], "search": True, "episodes": [(3, 11)]}]
    latest = mgr.latest_scan()
    assert latest["orphans"] == [] and latest["summary"]["orphans"] == 0 and latest["summary"]["resolved"] == 1
    entry = next(e for e in mgr.activity() if e["part_paths"])
    assert entry["plex_result"] == "link removed (not in Plex)" and entry["disk_action"].startswith("unlinked")


def test_dry_run_changes_nothing(mgr, lib, core_calls):
    dead = lib.link(EP, "gone/1", False)
    mgr.scan()
    _r, s = _fix(mgr, dry_run=True)
    assert os.path.islink(dead) and s["removed"] == 1 and s["dry_run"] and core_calls == []
    assert mgr.latest_scan()["orphans"] and mgr.activity()[0]["dry_run"]


def test_link_that_came_back_is_left_alone(mgr, lib, core_calls):
    dead = lib.link(EP, "gone/1", False)
    mgr.scan()
    mgr.alive.add(f"{TARGET_PREFIX}/gone/1")
    _r, s = _fix(mgr)
    assert os.path.islink(dead) and s["removed"] == 0 and s["skipped"] == 1 and core_calls == []
    assert mgr.latest_scan()["orphans"] == []


def test_replaced_by_a_real_file_is_left_alone(mgr, lib, core_calls):
    dead = lib.link(EP, "gone/1", False)
    mgr.scan()
    os.unlink(dead)
    lib.file(EP)
    _r, s = _fix(mgr)
    assert os.path.isfile(dead) and s["removed"] == 0 and core_calls == []


def test_episode_with_a_working_copy_is_not_searched(mgr, lib, core_calls):
    lib.link(f"{SHOW}/Season 03/x S03E01 old.mkv", "gone/1", False)
    lib.link(f"{SHOW}/Season 03/x S03E01 new.mkv", "ok/1", True)
    mgr.scan()
    _fix(mgr)
    assert [(c["search"], c["episodes"]) for c in core_calls] == [(False, [])]


def test_only_scanned_titles_and_suspect_stores_need_ack(mgr, lib, core_calls):
    lib.link(EP, "gone/1", False)
    mgr.scan()
    assert not _fix(mgr, titles=[{"library": "Shows", "folder": "/etc"}])[0]["ok"]
    assert not _fix(mgr, confirmed=False)[0]["ok"]
    d = mgr.latest_scan()
    d["orphans"][0]["stores"], d["stores"] = ["nzbdav"], {"nzbdav": {"suspect": True}}
    mgr._save_scan(d)
    assert "unusually large share" in _fix(mgr)[0]["error"]
    assert _fix(mgr, acknowledge_stores=["nzbdav"])[1]["removed"] == 1


def test_background_queue_keeps_the_folder(mgr, lib, monkeypatch):
    lib.link(EP, "gone/1", False)
    mgr.scan()
    _r, s = _fix(mgr, background=True)
    t, = mgr.arr_queue.list()
    assert "Queued for Sonarr" in s["arr"] and t["top_key"] < 0 and t["redownload"]
    assert t["target"]["folder"] == SHOW and t["episodes"] == [[3, 11]]
    seen = []

    async def core(job, affected, *a):
        seen.extend(x.folder for x, _lib in affected.values())
        return "x", "done", {}
    monkeypatch.setattr(mgr, "_arr_core", core)
    asyncio.run(mgr._run_queue_group(mgr.arr_queue.claim(), True))
    assert seen == [SHOW]


def test_sonarr_matched_by_folder_when_titles_differ(monkeypatch):
    from core.arr_handler import ArrHandler
    a = ArrHandler({"sonarr": {"url": "http://s", "api_key": "k"}}, {})
    monkeypatch.setattr(a, "_get_json", lambda *x, **k: [
        {"id": 1, "title": "Law & Order", "year": 1990, "path": "/tv/Law & Order (1990)"},
        {"id": 2, "title": "Law & Order: SVU", "year": 1999, "path": "/tv/Law & Order SVU (1999) {tmdb-2734}/"}])
    find = lambda **k: asyncio.run(a.search_sonarr("sonarr", "Law & Order SVU", "1999", **k))  # noqa: E731
    assert find() is None and find(folder="Law & Order SVU (1999) {tmdb-2734}") == 2


def test_csv_lists_orphans(mgr, lib):
    lib.link(EP, "gone/1", False)
    mgr.scan()
    assert "S03E11" in mgr.latest_scan_csv() and ",no," in mgr.latest_scan_csv()
