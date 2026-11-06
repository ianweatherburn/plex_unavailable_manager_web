"""The Radarr/Sonarr follow-up must not depend on the removed item still existing in Plex."""
import asyncio
import os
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
    assert note == "Refreshed in Radarr (no re-download requested)"


def test_episode_whose_show_is_gone_falls_back_to_title(monkeypatch, tmp_path):
    m, seen = _manager(monkeypatch, tmp_path, _gone)
    ep = PlexItem(rating_key=11, type="episode", title="Pilot", grandparent_title="Copper Hollow",
                  grandparent_rating_key=10, parent_index=1, index=1, library_section_id=1,
                  library_section_title="Shows", media=[])
    outcome = SimpleNamespace(selection=SimpleNamespace(rating_key=11, media_id=5), item=ep)

    async def run():
        from app.job_manager import Job
        return await m._arr_followup(Job("j", "remove"), "b2", [outcome], redownload=False)

    note = asyncio.run(run())
    assert seen.calls == [{10: ("Copper Hollow", None, None, "Shows")}]
    assert note == "Refreshed in Sonarr (no re-download requested)"


def _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload, refresh=None, background=False):
    import time
    from app.job_manager import Job
    from core.safety.executor import BatchRequest, Selection
    from tests.conftest import media
    monkeypatch.setenv("ARR_RESCAN_DEBOUNCE", "5")
    m, _ = _manager(monkeypatch, tmp_path, _gone)
    monkeypatch.setenv("ARR_RESCAN_DEBOUNCE", "5")
    good = lib.link("S/e.good.mkv", "ok/e.mkv", alive=True)
    bad = lib.link("S/e.bad.mkv", "gone/e.mkv", alive=False)
    fake_plex.add_episode(7, [media(71, (good, True, True)), media(72, (bad, False, False))], show=70)
    monkeypatch.setattr(m, "guarded_plex", lambda: plex_client)
    monkeypatch.setattr(m, "target_index", lambda: lib.guard().index)
    monkeypatch.setattr(m, "fs_guard", lambda index=None: lib.guard())
    monkeypatch.setattr(m, "storage_ok", lambda index: (True, ""))
    called, seen_deletes = [], []
    fake_plex.seen_deletes = seen_deletes

    async def followup(*a, **k):
        called.append(a)
        seen_deletes.append(list(fake_plex.deletes))      # what Plex had been asked by then
        return "arr ran"

    monkeypatch.setattr(m, "_arr_followup", followup)

    async def enqueue(*a, **k):
        called.append(("queued",) + a)
        return "queued"
    monkeypatch.setattr(m, "_arr_enqueue", enqueue)
    req = BatchRequest([Selection(7, 72)], confirmed=True)

    async def run():
        job = Job("j", "remove")
        t0 = time.monotonic()
        await m._run_remove(job, req, dry_run=False, redownload=redownload, refresh=refresh, background=background)
        return time.monotonic() - t0

    return asyncio.run(run()), called, fake_plex


def test_switch_off_still_refreshes_arr_after_removal(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    _, called, plex = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=False)
    assert plex.deletes == [("DELETE", "/library/metadata/7/media/72")]
    assert len(called) == 1 and called[0][3] is False          # follow-up ran, without re-download
    assert plex.seen_deletes == [[("DELETE", "/library/metadata/7/media/72")]]   # only after the Plex removal
    assert not os.path.lexists(lib.path + "/S/e.bad.mkv")                        # and the broken link is gone


def test_switch_on_runs_arr(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    _, called, _ = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=True)
    assert len(called) == 1


def test_settings_persist_and_validate(monkeypatch, tmp_path):
    import json
    import pytest
    m, _ = _manager(monkeypatch, tmp_path, _gone)
    assert m.get_settings() == {"redownload_default": True, "refresh_after_removal": True, "background_arr": True, "search_history_size": 20, "library_cache_hours": 24}
    assert m.update_settings({"redownload_default": False, "unknown": 1}) == {"redownload_default": False,
                                                                              "refresh_after_removal": True,
                                                                              "background_arr": True, "search_history_size": 20, "library_cache_hours": 24}
    assert json.loads((tmp_path / "settings.json").read_text())["redownload_default"] is False
    from core.config import Config
    from app.job_manager import JobManager
    assert JobManager(Config()).get_settings()["redownload_default"] is False   # survives restart
    with pytest.raises(ValueError):
        m.update_settings({"redownload_default": "no"})
    (tmp_path / "settings.json").write_text("{broken")
    assert m.get_settings() == {"redownload_default": True, "refresh_after_removal": True, "background_arr": True, "search_history_size": 20, "library_cache_hours": 24}   # unreadable -> defaults


def test_two_versions_of_one_movie_one_arr_request(monkeypatch, tmp_path):
    m, seen = _manager(monkeypatch, tmp_path, _gone)
    tracked, searched = [], []

    async def track(job, obj, lib, key, seasons, episodes):
        tracked.append(key)
        m.purged_items = {"radarr": [key]}
    async def search(job):
        searched.append(1)
    monkeypatch.setattr(m, "_track_purged_item_for_search", track)
    monkeypatch.setattr(m, "_search_arr", search)
    monkeypatch.setattr(m, "pending_arr_count", lambda: 1)
    movie = PlexItem(rating_key=500, type="movie", title="Notting Hill", grandparent_title=None,
                     grandparent_rating_key=None, parent_index=None, index=None, library_section_id=2,
                     library_section_title="Movies", year=1999,
                     media=[PlexMedia(m_id, [PlexPart(m_id, f"/mnt/plex/movies/Notting Hill (1999) {{tmdb-509}}/{m_id}.mkv",
                                                      None, False, False)]) for m_id in (1, 2)])
    outs = [SimpleNamespace(selection=SimpleNamespace(rating_key=500, media_id=mid), item=movie) for mid in (1, 2)]
    from app.job_manager import Job
    holder = {}

    async def run():
        holder["job"] = Job("j", "remove")
        return await m._arr_followup(holder["job"], "b", outs, redownload=True)
    note = asyncio.run(run())
    final = {e["data"]["key"]: e["data"]["text"] for e in holder["job"]._milestones
             if e["event"] == "step" and e["data"]["state"] != "active"}
    assert note == "Radarr searching for replacements"
    assert final["500:1"] == note and final["500:2"] == "Covered by the same Radarr request"

    assert len(seen.calls) == 1 and list(seen.calls[0]) == [500]
    assert tracked == [500] and len(searched) == 1


def test_refresh_only_when_switch_off(monkeypatch, tmp_path):
    m, seen = _manager(monkeypatch, tmp_path, _gone)
    searched = []

    async def no_search(*a, **k):
        searched.append(a)
    monkeypatch.setattr(m, "_track_purged_item_for_search", no_search)
    monkeypatch.setattr(m, "_search_arr", no_search)
    movie = PlexItem(rating_key=5, type="movie", title="Notting Hill", grandparent_title=None,
                     grandparent_rating_key=None, parent_index=None, index=None, library_section_id=2,
                     library_section_title="Movies", year=1999,
                     media=[PlexMedia(1, [PlexPart(1, "/mnt/plex/movies/Notting Hill (1999) {tmdb-509}/a.mkv", None, False, False)])])
    out = SimpleNamespace(selection=SimpleNamespace(rating_key=5, media_id=1), item=movie)

    async def run():
        from app.job_manager import Job
        return await m._arr_followup(Job("j", "remove"), "b", [out], redownload=False)
    note = asyncio.run(run())
    assert len(seen.calls) == 1 and searched == []              # refreshed, nothing searched
    assert note == "Refreshed in Radarr (no re-download requested)"


def test_refresh_setting_off_skips_arr_when_redownload_off(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    import json
    (tmp_path / "settings.json").write_text(json.dumps({"refresh_after_removal": False}))
    _, called, plex = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=False)
    assert called == [] and plex.deletes == [("DELETE", "/library/metadata/7/media/72")]


def test_refresh_setting_off_still_refreshes_when_redownload_on(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    import json
    (tmp_path / "settings.json").write_text(json.dumps({"refresh_after_removal": False}))
    _, called, _ = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=True)
    assert len(called) == 1 and called[0][3] is True


def test_per_run_refresh_switch_overrides_setting(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    _, called, _ = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=False, refresh=False)
    assert called == []                                          # setting on, switched off for this run


def test_per_run_refresh_on_despite_setting_off(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    import json
    (tmp_path / "settings.json").write_text(json.dumps({"refresh_after_removal": False}))
    _, called, _ = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=False, refresh=True)
    assert len(called) == 1 and called[0][3] is False


def test_background_run_queues_instead_of_waiting(monkeypatch, tmp_path, fake_plex, plex_client, lib):
    _, called, plex = _run_remove(monkeypatch, tmp_path, fake_plex, plex_client, lib, redownload=True, background=True)
    assert len(called) == 1 and called[0][0] == "queued"
    assert plex.deletes == [("DELETE", "/library/metadata/7/media/72")]
