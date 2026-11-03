import pytest

from core.safety.scanner import ScanCancelled, scan_section
from tests.conftest import media


def _library(fake_plex, lib):
    fake_plex.add_show(100, "Lantern", library="Shows")
    fake_plex.items[100]["year"] = 2021
    fake_plex.add_show(200, "Copper", library="Shows")
    ok1 = lib.link("Shows/L/e1.mkv", "ok/1", alive=True)
    bad1 = lib.link("Shows/L/e1b.mkv", "gone/1", alive=False)
    bad2 = lib.link("Shows/L/e2.mkv", "gone/2", alive=False)
    ok3 = lib.link("Shows/C/e1.mkv", "ok/3", alive=True)
    fake_plex.add_episode(101, [media(11, (ok1, True, True)), media(12, (bad1, False, False))], show=100, index=1)
    fake_plex.add_episode(102, [media(21, (bad2, False, False))], show=100, season=2, index=5)
    fake_plex.add_episode(103, [media(31, ("/elsewhere/x.mkv", False, False))], show=100, index=3)
    fake_plex.add_episode(201, [media(41, (ok3, True, True))], show=200, index=1)
    fake_plex.add_movie(500, [media(51, (lib.link("Movies/M/m.mkv", "gone/m", alive=False), False, False))], title="Gone Movie")
    fake_plex.add_movie(501, [media(61, (lib.link("Movies/N/n.mkv", "ok/n", alive=True), True, True))], title="Fine Movie")


@pytest.mark.parametrize("page_size", [1, 2, 50])
@pytest.mark.parametrize("has_media", [True, False])
def test_show_scan(fake_plex, plex_client, lib, page_size, has_media):
    _library(fake_plex, lib)
    fake_plex.listing_has_media = has_media
    progress = []
    out = scan_section(plex_client, lib.guard(), {"key": 1, "title": "Shows", "type": "show"},
                       progress.append, lambda: False, page_size=page_size)
    st = out["stats"]
    assert st["missing"] == 2 and st["titles"] == 1 and st["unverifiable"] == 1
    row = out["rows"][0]
    assert row["title"] == "Lantern" and row["year"] == 2021 and row["library"] == "Shows"
    assert row["missing_files"] == 2 and row["with_good_copy"] == 1 and row["only_copy"] == 1
    assert [e["code"] for e in row["episodes"]] == ["S01E01", "S02E05"] and row["seasons"] == [1, 2]
    assert progress and progress[-1]["problems"] == 1
    assert all("checkFiles" not in p for _, p in fake_plex.requests)
    assert not any(m == "DELETE" for m, _ in fake_plex.requests)


def test_movie_scan(fake_plex, plex_client, lib):
    _library(fake_plex, lib)
    out = scan_section(plex_client, lib.guard(), {"key": 2, "title": "Movies", "type": "movie"},
                       lambda e: None, lambda: False)
    assert [r["title"] for r in out["rows"]] == ["Gone Movie"]
    assert out["rows"][0]["only_copy"] == 1 and out["rows"][0]["episodes"] == []


def test_scan_can_be_cancelled(fake_plex, plex_client, lib):
    _library(fake_plex, lib)
    with pytest.raises(ScanCancelled):
        scan_section(plex_client, lib.guard(), {"key": 1, "title": "Shows", "type": "show"},
                     lambda e: None, lambda: True, page_size=1)
