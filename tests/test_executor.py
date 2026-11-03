import os

import pytest

from core.safety.executor import BatchRequest, Executor, Selection
from core.safety.plex_guard import ForbiddenPlexRequest
from tests.conftest import media


def make_exec(plex_client, lib, audit, dry_run, storage=(True, "")):
    return Executor(plex_client, lib.guard(), audit, dry_run=dry_run,
                    storage_ok=lambda: storage)


def test_dry_run_has_no_side_effects(fake_plex, plex_client, lib, audit):
    good = lib.link("S/ep1.good.mkv", "ok/ep1.mkv", alive=True)
    bad = lib.link("S/ep1.bad.mkv", "gone/ep1.mkv", alive=False)
    fake_plex.add_episode(1, [media(11, (good, True, True)), media(12, (bad, False, False))])

    res = make_exec(plex_client, lib, audit, dry_run=True).run(BatchRequest([Selection(1, 12)], confirmed=True))
    assert [o.status for o in res.outcomes] == ["dry_run"]
    assert fake_plex.deletes == []
    assert os.path.islink(bad)
    assert audit.recent()[0]["dry_run"] is True


def test_live_deletes_only_missing_version(fake_plex, plex_client, lib, audit):
    good = lib.link("S/ep1.good.mkv", "ok/ep1.mkv", alive=True)
    bad = lib.link("S/ep1.bad.mkv", "gone/ep1.mkv", alive=False)
    fake_plex.add_episode(1, [media(11, (good, True, True)), media(12, (bad, False, False))])

    res = make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest([Selection(1, 12)], confirmed=True))
    assert [o.status for o in res.outcomes] == ["deleted"]
    assert fake_plex.deletes == [("DELETE", "/library/metadata/1/media/12")]
    assert not os.path.lexists(bad) and os.path.islink(good)


def test_selected_available_version_is_skipped(fake_plex, plex_client, lib, audit):
    good = lib.link("S/ep2.mkv", "ok/ep2.mkv", alive=True)
    other = lib.link("S/ep2.b.mkv", "ok/ep2b.mkv", alive=True)
    fake_plex.add_episode(2, [media(21, (good, True, True)), media(22, (other, True, True))])
    res = make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest([Selection(2, 21)], confirmed=True))
    assert res.outcomes[0].status == "skipped"
    assert fake_plex.deletes == [] and os.path.islink(good)


def test_contradiction_blocks(fake_plex, plex_client, lib, audit):
    """Plex says missing but a real file is on disk: never delete."""
    real = lib.file("S/ep3.mkv")
    keep = lib.link("S/ep3.b.mkv", "ok/ep3.mkv", alive=True)
    fake_plex.add_episode(3, [media(31, (real, False, False)), media(32, (keep, True, True))])
    res = make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest([Selection(3, 31)], confirmed=True))
    assert res.outcomes[0].status == "skipped" and res.outcomes[0].classification == "contradiction"
    assert fake_plex.deletes == [] and os.path.isfile(real)


def test_last_version_requires_acknowledgement(fake_plex, plex_client, lib, audit):
    bad = lib.link("S/ep4.mkv", "gone/ep4.mkv", alive=False)
    fake_plex.add_episode(4, [media(41, (bad, False, False))])
    ex = make_exec(plex_client, lib, audit, dry_run=False)

    res = ex.run(BatchRequest([Selection(4, 41)]))
    assert res.aborted and "not confirmed" in res.abort_reason

    res = ex.run(BatchRequest([Selection(4, 41)], confirmed=True))
    assert res.aborted and "acknowledgement required" in res.abort_reason
    assert fake_plex.deletes == [] and os.path.islink(bad)

    res = ex.run(BatchRequest([Selection(4, 41)], confirmed=True, acknowledge_last_versions=True))
    assert res.outcomes[0].status == "deleted"


def test_large_batch_needs_only_a_tap(fake_plex, plex_client, lib, audit):
    sels = []
    for rk in range(10, 22):
        good = lib.link(f"T/{rk}.good.mkv", f"ok/{rk}.mkv", alive=True)
        bad = lib.link(f"T/{rk}.bad.mkv", f"gone/{rk}.mkv", alive=False)
        fake_plex.add_episode(rk, [media(rk * 10, (good, True, True)), media(rk * 10 + 1, (bad, False, False))])
        sels.append(Selection(rk, rk * 10 + 1))
    res = make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest(sels, confirmed=True))
    assert [o.status for o in res.outcomes] == ["deleted"] * 12


def test_storage_guard_aborts_before_any_request(fake_plex, plex_client, lib, audit):
    res = make_exec(plex_client, lib, audit, dry_run=False, storage=(False, "mount offline")).run(
        BatchRequest([Selection(1, 1)], confirmed=True))
    assert res.aborted and fake_plex.requests == []


def test_plex_error_aborts_batch(fake_plex, plex_client, lib, audit):
    sels = []
    for rk in (20, 21):
        good = lib.link(f"U/{rk}.good.mkv", f"ok/{rk}.mkv", alive=True)
        bad = lib.link(f"U/{rk}.bad.mkv", f"gone/{rk}.mkv", alive=False)
        fake_plex.add_episode(rk, [media(rk * 10, (good, True, True)), media(rk * 10 + 1, (bad, False, False))])
        sels.append(Selection(rk, rk * 10 + 1))
    fake_plex.delete_status = 500
    res = make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest(sels, confirmed=True))
    assert res.aborted and len(res.outcomes) == 1 and res.outcomes[0].status == "error"


def test_item_level_delete_is_impossible(plex_client):
    with pytest.raises(ForbiddenPlexRequest):
        plex_client._http.delete("/library/metadata/1")
    with pytest.raises(ForbiddenPlexRequest):
        plex_client._http.put("/library/sections/1/refresh")


def test_audit_is_append_only(audit):
    import sqlite3

    from core.safety.audit import AuditEntry
    audit.record(AuditEntry(batch_id="b", dry_run=True))
    with pytest.raises(sqlite3.DatabaseError):
        audit._conn.execute("DELETE FROM audit")


def test_audit_records_version_and_library(fake_plex, plex_client, lib, audit):
    good = lib.link("S/v.good.mkv", "ok/v.mkv", alive=True)
    bad = lib.link("S/v.bad.mkv", "gone/v.mkv", alive=False)
    fake_plex.add_episode(9, [media(91, (good, True, True)), media(92, (bad, False, False))], library="Shows 4K")
    fake_plex.items[9]["Media"][1].update(videoResolution="4k", container="mkv")
    make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest([Selection(9, 92)], confirmed=True))
    e = audit.recent()[0]
    assert e["library"] == "Shows 4K" and e["version"].startswith("4K · MKV")


def test_audit_migrates_old_log(tmp_path):
    import sqlite3
    from core.safety.audit import AuditEntry, AuditLog
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as c:   # v3.0 schema: no "version" column
        c.execute("CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT, "
                  "dry_run INTEGER NOT NULL, batch_id TEXT NOT NULL, library TEXT, item_title TEXT, rating_key INTEGER, "
                  "media_id INTEGER, part_paths TEXT, classification TEXT, disk_action TEXT, link_targets TEXT, "
                  "arr_action TEXT, plex_result TEXT, http_status INTEGER, error TEXT)")
        c.execute("INSERT INTO audit (ts, dry_run, batch_id, part_paths, link_targets) VALUES ('t', 0, 'old', '[]', '[]')")
    log = AuditLog(str(db))
    log.record(AuditEntry(batch_id="new", dry_run=True, version="1080p"))
    rows = log.recent()
    assert [r["batch_id"] for r in rows] == ["new", "old"] and rows[0]["version"] == "1080p" and rows[1]["version"] is None


# ── Plex slow to answer ───────────────────────────────────────────────

def _two_eps(fake_plex, lib):
    out = {}
    for rk in (1, 2):
        good = lib.link(f"S/ep{rk}.good.mkv", f"ok/ep{rk}.mkv", alive=True)
        bad = lib.link(f"S/ep{rk}.bad.mkv", f"gone/ep{rk}.mkv", alive=False)
        fake_plex.add_episode(rk, [media(rk * 10 + 1, (good, True, True)), media(rk * 10 + 2, (bad, False, False))])
        out[rk] = bad
    return out


def test_check_timeout_leaves_item_alone_and_continues(fake_plex, plex_client, lib, audit):
    bad = _two_eps(fake_plex, lib)
    fake_plex.timeout_when = lambda r: r.method == "GET" and r.url.path.endswith("/metadata/1") \
        and r.url.params.get("checkFiles") == "1"
    events = []
    ex = Executor(plex_client, lib.guard(), audit, dry_run=False, storage_ok=lambda: (True, ""),
                  on_event=events.append, check_timeout=5)
    res = ex.run(BatchRequest([Selection(1, 12), Selection(2, 22)], confirmed=True))
    assert not res.aborted
    by = {o.selection.rating_key: o for o in res.outcomes}
    assert by[1].status == "skipped" and by[1].timed_out and "didn't answer" in by[1].message
    assert by[2].status == "deleted"
    assert fake_plex.deletes == [("DELETE", "/library/metadata/2/media/22")]
    assert os.path.islink(bad[1]) and not os.path.lexists(bad[2])
    assert any(e["key"] == "1:12" and e["state"] == "active" and "Waiting for Plex" in e["text"] for e in events)


def test_delete_timeout_confirmed_by_reread(fake_plex, plex_client, lib, audit):
    _two_eps(fake_plex, lib)
    fake_plex.timeout_when = lambda r: r.method == "DELETE"
    fake_plex.delete_then_timeout = True           # Plex did it, just answered too late
    res = make_exec(plex_client, lib, audit, dry_run=False).run(BatchRequest([Selection(1, 12)], confirmed=True))
    assert [o.status for o in res.outcomes] == ["deleted"]
    assert "confirmed" in audit.recent()[0]["plex_result"]


def test_delete_timeout_still_listed_is_error(fake_plex, plex_client, lib, audit):
    _two_eps(fake_plex, lib)
    fake_plex.timeout_when = lambda r: r.method == "DELETE"
    events = []
    ex = Executor(plex_client, lib.guard(), audit, dry_run=False, storage_ok=lambda: (True, ""), on_event=events.append)
    res = ex.run(BatchRequest([Selection(1, 12), Selection(2, 22)], confirmed=True))
    assert res.aborted and [o.status for o in res.outcomes] == ["error"]
    assert events[-1]["step"] == "plex" and events[-1]["state"] == "error"


def test_retired_store_link_removed_only_when_plex_agrees(fake_plex, plex_client, lib, audit, tmp_path):
    from core.safety.fs_guard import FsGuard
    from core.safety.target_index import RetiredTargets
    rd = "/mnt/remote/realdebrid/__all__/Rel/ep.mkv"
    gone = os.path.join(lib.path, "S/ep9.rd.mkv"); os.makedirs(os.path.dirname(gone), exist_ok=True); os.symlink(rd, gone)
    plays = os.path.join(lib.path, "S/ep8.rd.mkv"); os.symlink(rd, plays)
    fake_plex.add_episode(9, [media(91, (gone, False, False))])
    fake_plex.add_episode(8, [media(81, (plays, True, True))])          # Plex still reaches this one
    base = lib.guard()
    guard = FsGuard(base.roots, base.mapper, RetiredTargets(base.index, ["/mnt/remote/realdebrid"]),
                    forbidden=base.forbidden)
    ex = Executor(plex_client, guard, audit, dry_run=False, storage_ok=lambda: (True, ""))
    res = ex.run(BatchRequest([Selection(9, 91), Selection(8, 81)], confirmed=True, acknowledge_last_versions=True))
    by = {o.selection.rating_key: o.status for o in res.outcomes}
    assert by == {9: "deleted", 8: "skipped"}
    assert not os.path.lexists(gone) and os.path.islink(plays)
