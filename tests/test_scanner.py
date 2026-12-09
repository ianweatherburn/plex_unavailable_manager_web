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


# ── Re-checking one title after a removal (Health list refresh) ─────────

def _row(plex_client, lib, key, title, kind):
    out = scan_section(plex_client, lib.guard(), {"key": key, "title": title, "type": kind},
                       lambda e: None, lambda: False)
    return out["rows"][0]


def _drop(fake_plex, rk, mid):
    fake_plex.items[rk]["Media"] = [m for m in fake_plex.items[rk]["Media"] if m["id"] != mid]


def test_rescan_title_partial_fix_updates_counts(fake_plex, plex_client, lib):
    from core.safety.scanner import rescan_title
    _library(fake_plex, lib)
    row = _row(plex_client, lib, 1, "Shows", "show")
    _drop(fake_plex, 101, 12)                      # fixed S01E01 only
    new = rescan_title(plex_client, lib.guard(), row)
    assert new["missing_files"] == 1 and [e["code"] for e in new["episodes"]] == ["S02E05"]
    assert new["library"] == "Shows" and new["title"] == "Lantern" and new["seasons"] == [2]
    assert all("checkFiles" not in p for _, p in fake_plex.requests)


def test_rescan_title_clean_show_returns_none(fake_plex, plex_client, lib):
    from core.safety.scanner import rescan_title
    _library(fake_plex, lib)
    row = _row(plex_client, lib, 1, "Shows", "show")
    _drop(fake_plex, 101, 12)
    del fake_plex.items[102]                       # last copy removed: episode left Plex
    assert rescan_title(plex_client, lib.guard(), row) is None


def test_rescan_title_movie_gone_from_plex_returns_none(fake_plex, plex_client, lib):
    from core.safety.scanner import rescan_title
    _library(fake_plex, lib)
    row = _row(plex_client, lib, 2, "Movies", "movie")
    del fake_plex.items[500]
    assert rescan_title(plex_client, lib.guard(), row) is None


def test_rescan_title_other_errors_raise(fake_plex, plex_client, lib, monkeypatch):
    import httpx
    from core.safety.scanner import rescan_title
    _library(fake_plex, lib)
    row = _row(plex_client, lib, 2, "Movies", "movie")

    def boom(*a, **k):
        req = httpx.Request("GET", "http://plex/x")
        raise httpx.HTTPStatusError("server error", request=req, response=httpx.Response(500, request=req))
    monkeypatch.setattr(plex_client, "_get", boom)
    with pytest.raises(httpx.HTTPStatusError):
        rescan_title(plex_client, lib.guard(), row)


def test_row_after_removal_matches_a_rescan(fake_plex, plex_client, lib):
    from core.safety.inspector import check_item
    from core.safety.scanner import rescan_title, row_after_removal
    _library(fake_plex, lib)
    row = _row(plex_client, lib, 1, "Shows", "show")
    check = check_item(plex_client, lib.guard(), 100)
    assert row_after_removal(check, row, set()) == row                         # nothing removed: unchanged
    partial = row_after_removal(check, row, {(101, 12)})
    _drop(fake_plex, 101, 12)
    assert partial == rescan_title(plex_client, lib.guard(), row)              # same as asking again
    assert row_after_removal(check, row, {(101, 12), (102, 21)}) is None


def test_progress_moves_within_a_page(fake_plex, plex_client, lib, monkeypatch):
    """One big Plex page still reports item-by-item progress (throttled), with a phase label."""
    import core.safety.scanner as scanner
    monkeypatch.setattr(scanner, "PROGRESS_EVERY_S", 0)
    _library(fake_plex, lib)
    progress = []
    scan_section(plex_client, lib.guard(), {"key": 1, "title": "Shows", "type": "show"},
                 progress.append, lambda: False, page_size=50)
    counted = [p["done"] for p in progress if p.get("total")]
    assert len(set(counted)) >= 4                        # 4 episodes, each reported
    assert counted == sorted(counted)
    assert {p.get("phase") for p in progress} >= {"Reading the library from Plex", "Checking files"}
    assert progress[-1]["done"] == progress[-1]["total"] and progress[-1]["phase"] is None


def test_default_plex_page_is_small():
    import core.safety.scanner as scanner
    assert scanner.PAGE_SIZE <= 250
