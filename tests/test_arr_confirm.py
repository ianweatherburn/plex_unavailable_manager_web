"""After a rescan, the removed files must be gone from Radarr/Sonarr's list; otherwise rescan again."""
import asyncio

import pytest


class FakeArr:
    """Sonarr stand-in: each rescan command finishes with a scripted status; the file list follows."""
    def __init__(self, script, files):
        self.script = list(script)          # per rescan: (status, message, files after it)
        self.files = list(files)
        self.triggered = 0
        self.cmds = {}

    async def trigger_sonarr_rescan(self, inst, sid, title, log=None):
        self.triggered += 1
        cid = 100 + self.triggered
        self.cmds[cid] = self.script.pop(0) if self.script else ("completed", None, self.files)
        return cid

    trigger_radarr_rescan = trigger_sonarr_rescan

    async def wait_until_done(self, inst, cid, soft, hard, label="rescan", log_callback=None):
        status, msg, files = self.cmds[cid]
        self.files = list(files)
        return status, msg

    def list_media_paths(self, inst, item_id, is_movie):
        return list(self.files)


def _m(monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path))
    from core.config import Config
    from app.job_manager import JobManager
    m = JobManager(Config())
    real_sleep = asyncio.sleep
    monkeypatch.setattr("app.job_manager.asyncio.sleep", lambda s: real_sleep(0))
    return m


REMOVED = ["/mnt/plex/shows/The Newsreader (2021)/Season 02/The Newsreader - S02E01 - Decision 87.mkv",
           "/mnt/plex/shows/The Newsreader (2021)/Season 02/The Newsreader - S02E02 - x.mkv"]
SONARR = ["/tv/The Newsreader/Season 02/The Newsreader - S02E01 - Decision 87.mkv",   # Sonarr's own mount path
          "/tv/The Newsreader/Season 02/The Newsreader - S02E02 - x.mkv",
          "/tv/The Newsreader/Season 02/The Newsreader - S02E03 - y.mkv"]
CRASH = ("failed", "System.IO.FileNotFoundException: Could not find file '/mnt/remote/realdebrid/__all__/N/S02E05.mkv'.")


def _run(m, fake, removed=REMOVED):
    m.arr = fake

    async def go():
        from app.job_manager import Job
        job = Job("j", "remove")
        m._rescan_commands = {"sonarr:7": 0}
        cid = await fake.trigger_sonarr_rescan("sonarr", 7, "The Newsreader")
        m._rescan_targets = {70: {"instance": "sonarr", "item_id": 7, "is_movie": False, "command_id": cid,
                                  "title": "The Newsreader"}}
        return await m._confirm_rescans(job, {70: removed}), job
    return asyncio.run(go())


def test_crash_then_success_retries(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    fake = FakeArr([(*CRASH, SONARR), ("completed", None, SONARR[2:])], SONARR)
    out, job = _run(m, fake)
    assert out[70] == {"ok": True, "left": [], "error": None} and fake.triggered == 2


def test_gives_up_after_retries_and_says_why(monkeypatch, tmp_path):
    monkeypatch.setenv("ARR_RESCAN_VERIFY_RETRIES", "2")
    m = _m(monkeypatch, tmp_path)
    fake = FakeArr([(*CRASH, SONARR)] * 5, SONARR)
    out, _ = _run(m, fake)
    assert fake.triggered == 3                                   # first + 2 re-runs
    assert out[70]["ok"] is False and out[70]["left"] == ["S02E01", "S02E02"]
    assert "broken link" in out[70]["error"] and "S02E05" in out[70]["error"]
    text, state = m._title_note("Refreshed in {arr}", "Sonarr", out[70])
    assert state == "attention" and text.startswith("Sonarr still lists 2 removed files (S02E01, S02E02)")


def test_good_copy_left_in_sonarr_is_fine(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    keep = ["/tv/The Newsreader/Season 02/The Newsreader - S02E01 - Decision 87 [2160p].mkv"]   # the copy that stayed
    fake = FakeArr([("completed", None, keep)], keep)
    out, _ = _run(m, fake, removed=REMOVED[:1])
    assert out[70]["ok"] and fake.triggered == 1


def test_unreadable_file_list_trusts_completed(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    fake = FakeArr([("completed", None, [])], [])
    fake.list_media_paths = lambda *a: None
    out, _ = _run(m, fake)
    assert out[70]["ok"] and fake.triggered == 1
