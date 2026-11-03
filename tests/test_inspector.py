import httpx
import pytest

from core.safety.inspector import check_item
from core.safety.plex_guard import ForbiddenPlexRequest
from tests.conftest import media


def test_show_check_groups_and_states(fake_plex, plex_client, lib):
    good = lib.link("Show/S01E01.2160p.mkv", "ok/e1.mkv", alive=True)
    bad = lib.link("Show/S01E01.1080p.mkv", "gone/e1.mkv", alive=False)
    only = lib.link("Show/S01E02.mkv", "gone/e2.mkv", alive=False)
    fine = lib.link("Show/S02E01.mkv", "ok/s2e1.mkv", alive=True)
    real = lib.file("Show/S02E02.mkv")
    fake_plex.add_show(100)
    fake_plex.add_episode(1, [media(11, (good, True, True)), media(12, (bad, False, False))], show=100)
    fake_plex.add_episode(2, [media(21, (only, False, False))], show=100)
    fake_plex.add_episode(3, [media(31, (fine, True, True))], show=100, season=2)
    fake_plex.add_episode(4, [media(41, (real, True, True))], show=100, season=2)

    r = check_item(plex_client, lib.guard(), 100)
    assert r["item"]["title"] == "Show"
    assert [s["season"] for s in r["seasons"]] == [1, 2]
    s1 = {e["rating_key"]: e for e in r["seasons"][0]["episodes"]}
    assert s1[1]["state"] == "partial" and s1[2]["state"] == "missing"
    v = {x["media_id"]: x for x in s1[1]["versions"]}
    assert v[11]["class"] == "available" and not v[11]["deletable"]
    assert v[12]["class"] == "broken_link" and v[12]["deletable"]
    assert r["seasons"][1]["attention"] == 0
    assert r["counts"]["removable"] == 2
    # the check never asked Plex to stat files
    assert all("checkFiles" not in p for _, p in fake_plex.requests)


def test_movie_check(fake_plex, plex_client, lib):
    bad = lib.link("Movie (2020)/m.mkv", "gone/m.mkv", alive=False)
    fake_plex.add_movie(500, [media(51, (bad, False, False))])
    r = check_item(plex_client, lib.guard(), 500)
    ep = r["seasons"][0]["episodes"][0]
    assert ep["state"] == "missing" and ep["versions"][0]["deletable"]


def test_image_proxy_allowlist(plex_client):
    for bad in ("/library/sections/1/all", "/:/prefs", "http://evil/x", "/library/metadata/1/thumb/2?x=1"):
        with pytest.raises(ForbiddenPlexRequest):
            plex_client.image(bad, 100, 100)


def test_twins_merge_by_episode_and_keep_their_own_keys(fake_plex, plex_client, lib):
    from core.safety.inspector import merge_checks
    hd_bad = lib.link("Shows/X/S01E01.mkv", "gone/hd1.mkv", alive=False)
    hd_ok = lib.link("Shows/X/S01E02.mkv", "ok/hd2.mkv", alive=True)
    uhd_ok = lib.link("Shows4K/X/S01E01.mkv", "ok/uhd1.mkv", alive=True)
    uhd_bad = lib.link("Shows4K/X/S01E03.mkv", "gone/uhd3.mkv", alive=False)
    fake_plex.add_show(10, "X", library="Shows")
    fake_plex.add_show(20, "X", library="Shows 4K")
    fake_plex.add_episode(11, [media(111, (hd_bad, False, False))], show=10, index=1)
    fake_plex.add_episode(12, [media(121, (hd_ok, True, True))], show=10, index=2)
    fake_plex.add_episode(21, [media(211, (uhd_ok, True, True))], show=20, index=1, library="Shows 4K")
    fake_plex.add_episode(23, [media(231, (uhd_bad, False, False))], show=20, index=3, library="Shows 4K")

    g = lib.guard()
    r = merge_checks([check_item(plex_client, g, 10), check_item(plex_client, g, 20)])
    assert r["item"]["rating_keys"] == [10, 20] and r["item"]["libraries"] == ["Shows", "Shows 4K"]
    eps = {e["index"]: e for e in r["seasons"][0]["episodes"]}
    assert sorted(eps) == [1, 2, 3]
    e1 = eps[1]
    assert e1["state"] == "partial" and sorted(e1["rating_keys"]) == [11, 21]
    by_lib = {v["library"]: v for v in e1["versions"]}
    assert by_lib["Shows"]["deletable"] and by_lib["Shows"]["rating_key"] == 11
    assert by_lib["Shows 4K"]["class"] == "available" and by_lib["Shows 4K"]["rating_key"] == 21
    assert eps[3]["state"] == "missing" and eps[3]["versions"][0]["library"] == "Shows 4K"
    assert r["counts"]["removable"] == 2


def test_movie_twins_become_one_entry(fake_plex, plex_client, lib):
    from core.safety.inspector import merge_checks
    a = lib.link("Movies/M/m.mkv", "gone/m.mkv", alive=False)
    b = lib.link("Movies4K/M/m.mkv", "ok/m4k.mkv", alive=True)
    fake_plex.add_movie(30, [media(301, (a, False, False))], title="M")
    fake_plex.add_movie(40, [media(401, (b, True, True))], title="M", library="Movies 4K")
    g = lib.guard()
    r = merge_checks([check_item(plex_client, g, 30), check_item(plex_client, g, 40)])
    eps = r["seasons"][0]["episodes"]
    assert len(eps) == 1 and eps[0]["state"] == "partial"
    assert {v["rating_key"] for v in eps[0]["versions"]} == {30, 40}
