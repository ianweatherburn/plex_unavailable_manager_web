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
