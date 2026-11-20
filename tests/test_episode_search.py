"""Re-downloads search exactly the removed episodes, never a whole season (a season search would also
grab episodes the run deliberately left alone, e.g. last copies during a "Good Copy" fix)."""
import asyncio

from core.arr_handler import ArrHandler


def run(c):
    return asyncio.run(c)


def test_episode_search_posts_exact_episode_ids(monkeypatch):
    h = ArrHandler({}, {})
    monkeypatch.setattr(h, "_conf", lambda inst: ("http://sonarr", "key"))
    monkeypatch.setattr(h, "_get_json", lambda *a, **k: [
        {"id": 11, "seasonNumber": 1, "episodeNumber": 1}, {"id": 12, "seasonNumber": 1, "episodeNumber": 2},
        {"id": 13, "seasonNumber": 1, "episodeNumber": 12}, {"id": 21, "seasonNumber": 2, "episodeNumber": 1}])
    sent = []

    async def post(inst, cmd, msg, log=None):
        sent.append(cmd)
        return True
    monkeypatch.setattr(h, "_post_command", post)
    assert run(h.trigger_episode_search("sonarr", 5, "Hawaii Five-0", [(1, 1), (1, 12)]))
    assert sent == [{"name": "EpisodeSearch", "episodeIds": [11, 13]}]


def test_episode_search_with_no_match_sends_nothing(monkeypatch):
    h = ArrHandler({}, {})
    monkeypatch.setattr(h, "_conf", lambda inst: ("http://sonarr", "key"))
    monkeypatch.setattr(h, "_get_json", lambda *a, **k: [{"id": 11, "seasonNumber": 1, "episodeNumber": 1}])
    sent = []

    async def post(*a, **k):
        sent.append(a)
        return True
    monkeypatch.setattr(h, "_post_command", post)
    assert not run(h.trigger_episode_search("sonarr", 5, "X", [(3, 3)]))
    assert sent == []


def test_show_redownload_searches_episodes_not_seasons(monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path))
    from core.config import Config
    from app.job_manager import JobManager, Job
    m = JobManager(Config())
    calls = []

    class FakeArr:
        async def set_seasons_monitored(self, *a, **k): calls.append(("seasons", a[3])); return True
        async def set_episodes_monitored(self, *a, **k): calls.append(("monitor", sorted(a[3]))); return True
        async def trigger_episode_search(self, inst, sid, title, eps, log=None): calls.append(("episodes", sorted(eps))); return True
        async def trigger_season_search(self, *a, **k): calls.append(("SEASON", a[2])); return True
        async def trigger_series_search(self, *a, **k): calls.append(("SERIES",)); return True
        async def wait_for_command(self, *a, **k): return True
    m.arr = FakeArr()
    m._rescan_commands = {}
    m.purged_items = {"sonarr": [{"title": "Hawaii Five-0", "series_id": 5, "seasons": [1],
                                  "episodes": [[1, 1], [1, 12]]}]}
    monkeypatch.setenv("SEARCH_RATE_LIMIT_SECONDS", "0")
    async def go():
        await m._search_arr(Job("t", "bulk"))
    run(go())
    assert ("episodes", [[1, 1], [1, 12]]) in calls
    assert not any(c[0] in ("SEASON", "SERIES") for c in calls)
