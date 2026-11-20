"""Search-grid library cache: reused until it expires, refreshed on request, survives restarts,
invalidated by a library-name change, and pruned when a title leaves Plex."""
import asyncio
import time
from types import SimpleNamespace

import pytest


def _m(monkeypatch, tmp_path, tv="Shows"):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path))
    monkeypatch.setenv("TV_LIBRARIES", tv)
    from core.config import Config
    from app.job_manager import JobManager, LIBRARY_CACHE_SCHEMA
    m = JobManager(Config())
    m.reads = 0

    async def fake_read(media_type, allowed):
        m.reads += 1
        return {"ok": True, "schema": LIBRARY_CACHE_SCHEMA, "media_type": media_type, "allowed": list(allowed),
                "cached_at": time.time(),
                "excluded": [], "sections": list(allowed),
                "items": [{"id": "1", "title": "Mom"}, {"id": "2", "title": "Velvet Static"}]}
    m._read_libraries_from_plex = fake_read
    return m


def run(c):
    return asyncio.run(c)


def test_reused_until_expiry_and_forced(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    a = run(m.load_libraries("show"))
    b = run(m.load_libraries("show"))
    assert m.reads == 1 and not a["from_cache"] and b["from_cache"] and b["count"] == 2 and b["cached_at"]
    run(m.load_libraries("show", force=True))
    assert m.reads == 2
    m._library_cache["show"]["cached_at"] -= 25 * 3600            # older than a day
    assert not run(m.load_libraries("show"))["from_cache"] and m.reads == 3


def test_survives_restart_and_library_change(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    run(m.load_libraries("show"))
    m2 = _m(monkeypatch, tmp_path)
    assert run(m2.load_libraries("show"))["from_cache"] and m2.reads == 0
    m3 = _m(monkeypatch, tmp_path, tv="Shows,Shows 4K")
    assert not run(m3.load_libraries("show"))["from_cache"] and m3.reads == 1


def test_setting_zero_means_always_read(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    m.update_settings({"library_cache_hours": 0})
    run(m.load_libraries("show")); run(m.load_libraries("show"))
    assert m.reads == 2
    for bad in (-1, 169, True, "24"):
        with pytest.raises(ValueError):
            m.update_settings({"library_cache_hours": bad})


def test_corrupt_file_reads_plex(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    (tmp_path / "library-cache-show.json").write_text("{nope")
    assert not run(m.load_libraries("show"))["from_cache"]


def test_titles_that_leave_plex_are_pruned(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    run(m.load_libraries("show"))

    class Plex:
        def item(self, rk, check_files=False):
            if rk == 1:
                raise LookupError("gone")
            return object()
    m.guarded_plex = lambda: Plex()
    ep = lambda rk, show: SimpleNamespace(item=SimpleNamespace(type="episode", rating_key=rk, grandparent_rating_key=show))  # noqa: E731
    job = SimpleNamespace(log=lambda *_: None)
    run(m._prune_library_cache(job, [ep(11, 1), ep(21, 2)]))
    assert [i["id"] for i in m._library_cache["show"]["items"]] == ["2"]
    m2 = _m(monkeypatch, tmp_path)
    assert [i["id"] for i in run(m2.load_libraries("show"))["items"]] == ["2"]   # saved to disk too


def test_list_saved_by_an_older_version_is_read_again(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    run(m.load_libraries("show"))
    m._library_cache["show"].pop("schema")                       # as saved before "last episode added"
    assert not run(m.load_libraries("show"))["from_cache"] and m.reads == 2
