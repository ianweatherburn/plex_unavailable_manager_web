"""Bulk fix from the Health list: only versions whose own item keeps a playable copy are chosen."""
from app.job_manager import JobManager
from core.safety.inspector import check_item
from tests.conftest import media


def test_good_copy_selection_skips_only_copies(fake_plex, plex_client, lib):
    fake_plex.add_show(100, "Lantern")
    ok = lib.link("Shows/L/e1.mkv", "ok/1", alive=True)
    bad = lib.link("Shows/L/e1b.mkv", "gone/1", alive=False)
    only = lib.link("Shows/L/e2.mkv", "gone/2", alive=False)
    fake_plex.add_episode(101, [media(11, (ok, True, True)), media(12, (bad, False, False))], show=100, index=1)
    fake_plex.add_episode(102, [media(21, (only, False, False))], show=100, index=2)
    check = check_item(plex_client, lib.guard(), 100)
    picked, left = JobManager._good_copy_selections(check)
    assert [(s.rating_key, s.media_id) for s in picked] == [(101, 12)]
    assert left == 1


def test_good_copy_selection_movie(fake_plex, plex_client, lib):
    ok = lib.link("Movies/M/a.mkv", "ok/m", alive=True)
    bad = lib.link("Movies/M/b.mkv", "gone/m", alive=False)
    fake_plex.add_movie(500, [media(51, (ok, True, True)), media(52, (bad, False, False))])
    picked, left = JobManager._good_copy_selections(check_item(plex_client, lib.guard(), 500))
    assert [(s.rating_key, s.media_id) for s in picked] == [(500, 52)] and left == 0
    fake_plex.add_movie(501, [media(61, (lib.link("Movies/N/a.mkv", "gone/n", alive=False), False, False))])
    picked, left = JobManager._good_copy_selections(check_item(plex_client, lib.guard(), 501))
    assert picked == [] and left == 1


def test_last_copy_selection_is_the_complement(fake_plex, plex_client, lib):
    fake_plex.add_show(100, "Lantern")
    ok = lib.link("Shows/L/e1.mkv", "ok/1", alive=True)
    bad = lib.link("Shows/L/e1b.mkv", "gone/1", alive=False)
    only_a = lib.link("Shows/L/e2a.mkv", "gone/2a", alive=False)
    only_b = lib.link("Shows/L/e2b.mkv", "gone/2b", alive=False)
    fake_plex.add_episode(101, [media(11, (ok, True, True)), media(12, (bad, False, False))], show=100, index=1)
    fake_plex.add_episode(102, [media(21, (only_a, False, False)), media(22, (only_b, False, False))], show=100, index=2)
    check = check_item(plex_client, lib.guard(), 100)
    picked, left = JobManager._bulk_selections(check, "last")
    assert sorted((s.rating_key, s.media_id) for s in picked) == [(102, 21), (102, 22)] and left == 1
    picked, left = JobManager._bulk_selections(check, "good")
    assert [(s.rating_key, s.media_id) for s in picked] == [(101, 12)] and left == 2
