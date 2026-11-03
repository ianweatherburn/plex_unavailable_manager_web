"""The Radarr/Sonarr follow-up must not depend on the removed item still existing in Plex."""
import asyncio
from types import SimpleNamespace

from core.safety.plex_guard import PlexItem, PlexMedia, PlexPart


class _Recorder:
    def __init__(self):
        self.calls = []


def _manager(monkeypatch, tmp_path, fetch):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path))
    monkeypatch.setenv("ARR_RESCAN_DEBOUNCE", "0")
    from core.config import Config
    from app.job_manager import JobManager
    m = JobManager(Config())
    m.plex = SimpleNamespace(server=SimpleNamespace(fetchItem=fetch))
    seen = _Recorder()

    async def refresh(job, items):
        seen.calls.append({k: (v[0].title, getattr(v[0], "year", None), m._tmdb_for(v[0]), v[1])
                           for k, v in items.items()})
        m._rescan_commands = {"radarr:1": 99}

    async def track(*a, **k):
        return None

    monkeypatch.setattr(m, "_refresh_arr_items", refresh)
    monkeypatch.setattr(m, "_track_purged_item_for_search", track)
    return m, seen


def _gone(rk):
    raise Exception(f"(404) not_found; /library/metadata/{rk}")


def test_movie_whose_last_file_was_removed(monkeypatch, tmp_path):
    m, seen = _manager(monkeypatch, tmp_path, _gone)
    movie = PlexItem(rating_key=271657, type="movie", title="Lucky Strike", grandparent_title=None,
                     grandparent_rating_key=None, parent_index=None, index=None, library_section_id=2,
                     library_section_title="Movies", year=2020,
                     media=[PlexMedia(397120, [PlexPart(1, "/mnt/plex/movies/Lucky Strike (2020) {tmdb-12345}/f.mkv",
                                                         None, False, False)])])
    outcome = SimpleNamespace(selection=SimpleNamespace(rating_key=271657, media_id=397120), item=movie)

    async def run():
        from app.job_manager import Job
        job = Job("j", "remove")
        return await m._arr_followup(job, "b1", [outcome], redownload=False)

    note = asyncio.run(run())
    assert seen.calls == [{271657: ("Lucky Strike", 2020, "12345", "Movies")}]
    assert note == "Rescanned in Radarr/Sonarr"


def test_episode_whose_show_is_gone_falls_back_to_title(monkeypatch, tmp_path):
    m, seen = _manager(monkeypatch, tmp_path, _gone)
    ep = PlexItem(rating_key=11, type="episode", title="Pilot", grandparent_title="Copper Hollow",
                  grandparent_rating_key=10, parent_index=1, index=1, library_section_id=1,
                  library_section_title="Shows", media=[])
    outcome = SimpleNamespace(selection=SimpleNamespace(rating_key=11, media_id=5), item=ep)

    async def run():
        from app.job_manager import Job
        return await m._arr_followup(Job("j", "remove"), "b2", [outcome], redownload=False)

    asyncio.run(run())
    assert seen.calls == [{10: ("Copper Hollow", None, None, "Shows")}]
