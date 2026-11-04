"""Background Radarr/Sonarr queue: store behaviour, hand-off from a run, and the worker."""
import asyncio
import os
from types import SimpleNamespace

from app.arr_queue import ArrQueue
from core.safety.plex_guard import PlexItem, PlexMedia, PlexPart


def _q(tmp_path):
    return ArrQueue(str(tmp_path / "q.db"))


def _task(q, **kw):
    base = dict(library="Shows", top_key=70, kind="show", title="Mom", arr="Sonarr", redownload=False,
                target={"title": "Mom", "year": 2013, "files": []}, seasons=[1], episodes=[(1, 1)], files=1)
    base.update(kw)
    return q.enqueue(**base)


def test_merge_waiting_title_and_order(tmp_path):
    q = _q(tmp_path)
    a, merged = _task(q)
    b, merged2 = _task(q, seasons=[2], episodes=[(2, 3)], redownload=True, files=4)
    assert a == b and not merged and merged2
    t = q.get(a)
    assert t["seasons"] == [1, 2] and t["episodes"] == [[1, 1], [2, 3]] and t["redownload"] and t["files"] == 5
    c, _ = _task(q, top_key=80, title="Other")
    assert q.ahead_of(c) == 1
    claimed = q.claim()
    assert [t["id"] for t in claimed] == [a, c] and q.counts()["running"] == 2
    d, merged3 = _task(q)                          # same show while its task is running: new task
    assert d != a and not merged3


def test_restart_retry_cancel(tmp_path):
    q = _q(tmp_path)
    a, _ = _task(q)
    q.claim()
    assert ArrQueue(str(tmp_path / "q.db")).requeue_interrupted() == 1    # app restarted mid-task
    assert q.get(a)["status"] == "queued"
    assert q.cancel(a) and not q.cancel(a)
    assert q.retry(a) and q.get(a)["status"] == "queued"
    q.claim(); q.finish(a, "failed", "boom", "log")
    assert q.retry(a) and q.log_of(a) == "log"
    q.claim(); q.finish(a, "done", "ok")
    assert q.clear_finished() == 1 and q.list() == []


def _manager(monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path))
    monkeypatch.setenv("ARR_RESCAN_DEBOUNCE", "0")
    from core.config import Config
    from app.job_manager import JobManager
    return JobManager(Config())


def _ep(rk, show, season, index):
    return PlexItem(rating_key=rk, type="episode", title=f"E{index}", grandparent_title="Mom", grandparent_rating_key=show,
                    parent_index=season, index=index, library_section_id=1, library_section_title="Shows", media=[])


def test_run_hands_off_to_queue_and_worker_processes_it(monkeypatch, tmp_path):
    m = _manager(monkeypatch, tmp_path)
    m.plex = SimpleNamespace(server=SimpleNamespace(fetchItem=lambda rk: SimpleNamespace(title="Mom", year=2013)))
    calls = []

    async def refresh(job, items):
        calls.append({k: (v[0].title, v[1]) for k, v in items.items()})
        m._rescan_commands = {"sonarr:1": 9}
    monkeypatch.setattr(m, "_refresh_arr_items", refresh)
    outs = [SimpleNamespace(selection=SimpleNamespace(rating_key=100 + i, media_id=i), item=_ep(100 + i, 70, 1, i))
            for i in range(1, 4)]

    async def run():
        from app.job_manager import Job
        job = Job("j", "remove")
        note = await m._arr_enqueue(job, "b1", outs, redownload=False)
        assert calls == []                                      # nothing waited for in the run
        steps = {e["data"]["key"]: e["data"]["text"] for e in job._milestones if e["event"] == "step"}
        m.start_arr_queue()
        for _ in range(100):
            if m.arr_queue.counts()["done"]:
                break
            await asyncio.sleep(0.02)
        m._queue_task.cancel()
        return note, steps
    note, steps = asyncio.run(run())
    assert "Queued for Sonarr (refresh)" in note
    assert steps["101:1"].startswith("Queued for Sonarr") and steps["102:2"].startswith("Covered by the same queued")
    assert calls == [{70: ("Mom", "Shows")}]                     # one Sonarr refresh for the show
    t = m.arr_queue.list()[0]
    assert t["status"] == "done" and t["note"] == "Refreshed in Sonarr (no re-download requested)"
    assert t["episodes"] == [[1, 1], [1, 2], [1, 3]]


def test_background_setting_defaults_on(monkeypatch, tmp_path):
    m = _manager(monkeypatch, tmp_path)
    assert m.get_settings()["background_arr"] is True
    assert os.path.exists(tmp_path / "arr-queue.db")
