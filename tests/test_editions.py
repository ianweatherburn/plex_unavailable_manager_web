"""Plex keeps {edition-…} files (and accidental duplicates) as separate entries of one movie/show.
A broken entry whose title still plays through another entry is not a "last copy"."""
import os

from app.job_manager import JobManager
from core.safety.executor import BatchRequest, Executor, Selection
from core.safety.inspector import check_item, merge_checks
from core.safety.scanner import rescan_title, scan_section
from tests.conftest import media

G = "plex://movie/scary-2026"


def _scary(fake_plex, lib, theatrical_alive=True):
    ext = lib.link("Movies/Scary/ext.mkv", "gone/ext", alive=False)          # Extended Cut: file gone
    plain = lib.link("Movies/Scary/plain.mkv", "gone/plain", alive=False)    # plain entry: dangling
    thea = lib.link("Movies/Scary/thea.mkv", "ok/thea", alive=theatrical_alive)
    fake_plex.add_movie(1, [media(11, (ext, False, False))], title="Scary Movie", guid=G)
    fake_plex.add_movie(2, [media(21, (plain, False, False))], title="Scary Movie", guid=G)
    fake_plex.add_movie(3, [media(31, (thea, theatrical_alive, theatrical_alive))], title="Scary Movie", guid=G)
    fake_plex.add_movie(9, [media(91, (lib.link("Movies/Other/o.mkv", "gone/o", alive=False), False, False))],
                        title="Other", guid="plex://movie/other")
    return ext, plain, thea


def _ex(plex_client, lib, audit, **kw):
    return Executor(plex_client, lib.guard(), audit, dry_run=False, storage_ok=lambda: (True, ""), **kw)


def test_covered_entries_removed_without_leave_ack(fake_plex, plex_client, lib, audit):
    ext, plain, thea = _scary(fake_plex, lib)
    res = _ex(plex_client, lib, audit).run(BatchRequest([Selection(1, 11), Selection(2, 21)], confirmed=True,
                                                        covered_by={1: [3], 2: [3]}))
    assert not res.aborted and [o.status for o in res.outcomes] == ["deleted", "deleted"]
    assert os.path.islink(thea)


def test_cover_claim_is_verified(fake_plex, plex_client, lib, audit):
    _scary(fake_plex, lib, theatrical_alive=False)                           # the "good" edition is broken too
    res = _ex(plex_client, lib, audit).run(BatchRequest([Selection(1, 11)], confirmed=True, covered_by={1: [3]}))
    assert res.aborted and "acknowledgement" in res.abort_reason and fake_plex.deletes == []


def test_cover_claim_needs_same_title_and_library(fake_plex, plex_client, lib, audit):
    _scary(fake_plex, lib)
    fake_plex.items[3]["guid"] = "plex://movie/something-else"
    res = _ex(plex_client, lib, audit).run(BatchRequest([Selection(1, 11)], confirmed=True, covered_by={1: [3]}))
    assert res.aborted and fake_plex.deletes == []


def test_cover_claim_rejected_when_sibling_also_emptied(fake_plex, plex_client, lib, audit):
    _scary(fake_plex, lib)
    res = _ex(plex_client, lib, audit).run(BatchRequest([Selection(1, 11), Selection(2, 21)], confirmed=True,
                                                        covered_by={1: [2], 2: [1]}))
    assert res.aborted and fake_plex.deletes == []


def test_siblings_found_and_checked_together(fake_plex, plex_client, lib):
    _scary(fake_plex, lib)
    keys = JobManager._with_siblings(plex_client, [1])
    assert sorted(keys) == [1, 2, 3]
    check = merge_checks([check_item(plex_client, lib.guard(), k) for k in keys])
    assert check["item"]["entries"] == 3 and check["item"]["libraries"] == ["Movies"]
    picked, left = JobManager._bulk_selections(check, "good")
    assert sorted((s.rating_key, s.media_id) for s in picked) == [(1, 11), (2, 21)] and left == 0
    assert JobManager._covered_map(check, picked) == {1: [3], 2: [3]}
    assert JobManager._bulk_selections(check, "last") == ([], 2)


def test_health_scan_counts_other_entry_as_good_copy(fake_plex, plex_client, lib):
    _scary(fake_plex, lib)
    out = scan_section(plex_client, lib.guard(), {"key": 2, "title": "Movies", "type": "movie"},
                       lambda e: None, lambda: False)
    rows = {r["rating_key"]: r for r in out["rows"]}
    assert rows[1]["only_copy"] == 0 and rows[1]["with_good_copy"] == 1 and rows[1]["other_entry"] == 1
    assert rows[2]["only_copy"] == 0 and rows[2]["other_entry"] == 1
    assert rows[9]["only_copy"] == 1 and "other_entry" not in rows[9]                # a real last copy
    again = rescan_title(plex_client, lib.guard(), rows[1])
    assert again["only_copy"] == 0 and again["other_entry"] == 1
