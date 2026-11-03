import os

from core.safety.fs_guard import DiskState, FsGuard, PathMapper
from core.safety.target_index import SetTargetIndex


def test_probe_states(lib, tmp_path):
    dangling = lib.link("A/ep1.mkv", "gone/ep1.mkv", alive=False)
    live = lib.link("A/ep2.mkv", "ok/ep2.mkv", alive=True)
    real = lib.file("A/ep3.mkv")
    g = lib.guard()
    assert g.probe(dangling).state is DiskState.DANGLING_LINK
    assert g.probe(live).state is DiskState.LIVE_LINK
    assert g.probe(real).state is DiskState.REGULAR_FILE
    assert g.probe(os.path.join(lib.path, "A/missing.mkv")).state is DiskState.ABSENT
    assert g.probe(os.path.join(lib.path, "A")).state is DiskState.DIRECTORY
    assert g.probe(str(tmp_path / "elsewhere.mkv")).state is DiskState.OUTSIDE_ROOTS


def test_probe_never_stats_target(lib, monkeypatch):
    """Link-side inspection must not follow the link (that is what hits FUSE)."""
    dangling = lib.link("B/ep.mkv", "gone/ep.mkv", alive=False)
    g = lib.guard()
    real_stat = os.stat

    def no_follow(path, *a, **kw):
        if kw.get("follow_symlinks", True) and str(path) == dangling:
            raise AssertionError("followed symlink")
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(os, "stat", no_follow)
    assert g.probe(dangling).state is DiskState.DANGLING_LINK


def test_unlink_only_dangling(lib):
    dangling = lib.link("C/ep1.mkv", "gone/ep1.mkv", alive=False)
    live = lib.link("C/ep2.mkv", "ok/ep2.mkv", alive=True)
    real = lib.file("C/ep3.mkv")
    g = lib.guard()

    ok, msg = g.unlink_dangling(live, dry_run=False)
    assert not ok and "target exists" in msg and os.path.islink(live)

    ok, msg = g.unlink_dangling(real, dry_run=False)
    assert not ok and "not a symlink" in msg and os.path.isfile(real)

    ok, msg = g.unlink_dangling(dangling, dry_run=True)
    assert ok and msg.startswith("DRY") and os.path.islink(dangling)

    ok, msg = g.unlink_dangling(dangling, dry_run=False)
    assert ok and not os.path.lexists(dangling)


def test_unlink_refuses_outside_roots(lib, tmp_path):
    outside = tmp_path / "outside.mkv"
    os.symlink("/mnt/remote/nzbdav/x.mkv", outside)
    ok, msg = lib.guard().unlink_dangling(str(outside), dry_run=False)
    assert not ok and os.path.islink(outside)


def test_unlink_refuses_symlinked_parent_escape(lib, tmp_path):
    """A directory symlink inside the library must not redirect the unlink outside it."""
    victim_dir = tmp_path / "victim"
    victim_dir.mkdir()
    os.symlink("/mnt/remote/nzbdav/gone.mkv", victim_dir / "ep.mkv")
    os.symlink(victim_dir, os.path.join(lib.path, "Escape"))
    path = os.path.join(lib.path, "Escape", "ep.mkv")
    g = lib.guard()
    assert g.probe(path).state is DiskState.OUTSIDE_ROOTS
    ok, _ = g.unlink_dangling(path, dry_run=False)
    assert not ok and os.path.islink(victim_dir / "ep.mkv")


def test_path_mapping(tmp_path):
    m = PathMapper([("/data/tv", "/mnt/plex/shows"), ("/data", "/mnt/plex")])
    assert m.to_local("/data/tv/A/x.mkv") == "/mnt/plex/shows/A/x.mkv"
    assert m.to_local("/data/movies/y.mkv") == "/mnt/plex/movies/y.mkv"
    assert m.to_local("/other/z.mkv") is None
    g = FsGuard(["/mnt/plex"], m, SetTargetIndex(set()))
    assert g.probe("/other/z.mkv").state is DiskState.UNMAPPABLE


def test_roots_overlapping_infinidysk_are_rejected():
    import pytest
    from core.safety.fs_guard import UnsafeConfiguration
    for roots in (["/mnt"], ["/mnt/remote/nzbdav/content"], ["/mnt/remote"]):
        with pytest.raises(UnsafeConfiguration):
            FsGuard(roots, PathMapper([]), SetTargetIndex(set()), forbidden=["/mnt/remote/nzbdav"])
    FsGuard(["/mnt/plex"], PathMapper([]), SetTargetIndex(set()), forbidden=["/mnt/remote/nzbdav"])


def test_never_unlinks_through_link_into_protected_tree(lib, tmp_path):
    """A library sub-folder that is itself a symlink into the InfiniDysk mount must never be used."""
    mount = tmp_path / "nzbdav"
    (mount / "content").mkdir(parents=True)
    os.symlink("/does/not/exist", mount / "content" / "ep.mkv")   # pretend dangling file inside mount
    os.symlink(mount / "content", os.path.join(lib.path, "Linked"))
    g = FsGuard([lib.path], PathMapper([]), SetTargetIndex(set()), forbidden=[str(mount)])
    path = os.path.join(lib.path, "Linked", "ep.mkv")
    assert g.probe(path).state is DiskState.OUTSIDE_ROOTS
    ok, msg = g.unlink_dangling(path, dry_run=False)
    assert not ok and os.path.lexists(mount / "content" / "ep.mkv")
