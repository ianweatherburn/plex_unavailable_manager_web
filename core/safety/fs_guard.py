"""Disk-side classification and the only code allowed to delete anything on disk.

Rules (design.md, Safety model):
- Only symlinks are ever removed, with os.unlink. Never follow links, never rmtree, never remove regular files.
- A link is removable only if its target is absent according to the TargetIndex, re-confirmed fresh.
- The link must live inside a configured library root, both lexically and after resolving its *parent*
  directory (so a symlinked directory inside a library cannot redirect the unlink elsewhere).
- Link-side inspection uses lstat/readlink only, which never touch the FUSE mount.
"""
from __future__ import annotations

import enum
import os
import posixpath
import stat
from dataclasses import dataclass

from .target_index import TargetIndex, TargetIndexError


class DiskState(str, enum.Enum):
    DANGLING_LINK = "dangling_link"      # symlink whose target is absent -> removable
    ABSENT = "absent"                    # nothing at the path -> Plex record only
    LIVE_LINK = "live_link"              # symlink whose target exists -> blocked
    REGULAR_FILE = "regular_file"        # blocked
    DIRECTORY = "directory"              # blocked
    OTHER = "other"                      # fifo/socket/device -> blocked
    UNMAPPABLE = "unmappable"            # cannot map Plex path into the container -> blocked
    OUTSIDE_ROOTS = "outside_roots"      # blocked
    ROOT_UNREADABLE = "root_unreadable"  # library root not readable -> storage problem, blocked
    UNKNOWN = "unknown"                  # target index failed -> blocked


@dataclass(frozen=True)
class DiskProbe:
    plex_path: str
    local_path: str | None
    state: DiskState
    link_target: str | None = None
    detail: str | None = None


class PathMapper:
    """Maps a path as Plex reports it to the path inside this container. Longest prefix wins."""

    def __init__(self, pairs: list[tuple[str, str]]):
        self.pairs = sorted(((posixpath.normpath(a), posixpath.normpath(b)) for a, b in pairs),
                            key=lambda p: len(p[0]), reverse=True)

    def to_local(self, plex_path: str) -> str | None:
        p = posixpath.normpath(plex_path)
        if not self.pairs:
            return p
        for src, dst in self.pairs:
            if p == src or p.startswith(src + "/"):
                return posixpath.normpath(dst + p[len(src):])
        return None


def _within(path: str, roots: list[str]) -> str | None:
    """Return the matching root if `path` is lexically inside one of `roots`."""
    for r in roots:
        r = posixpath.normpath(r)
        if path == r or path.startswith(r.rstrip("/") + "/"):
            return r
    return None


def _root_readable(root: str) -> bool:
    try:
        with os.scandir(root) as it:
            next(it, None)
        return True
    except OSError:
        return False


class UnsafeConfiguration(ValueError):
    pass


def _overlaps(a: str, b: str) -> bool:
    a, b = posixpath.normpath(a), posixpath.normpath(b)
    return a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")


class FsGuard:
    """`forbidden` lists trees nothing may ever be removed from (the InfiniDysk/rclone mount and the
    InfiniDysk appdata). Library roots overlapping them are rejected at construction."""

    def __init__(self, roots: list[str], mapper: PathMapper, index: TargetIndex,
                 forbidden: list[str] | None = None, cache_roots: bool = False):
        self.roots = [posixpath.normpath(r) for r in roots]
        self.forbidden = [posixpath.normpath(f) for f in (forbidden or [])]
        for r in self.roots:
            for f in self.forbidden:
                if _overlaps(r, f):
                    raise UnsafeConfiguration(f"library root {r} overlaps protected tree {f}")
        self.mapper = mapper
        self.index = index
        # Read-only scans may cache "is this library root readable?" for their duration. Removal
        # never does: every unlink re-checks everything at the moment it happens.
        self._cache_roots = cache_roots
        self._root_ok: dict[str, bool] = {}

    def _root_readable(self, root: str) -> bool:
        if not self._cache_roots:
            return _root_readable(root)
        if root not in self._root_ok:
            self._root_ok[root] = _root_readable(root)
        return self._root_ok[root]

    # ----- inspection (read-only, no FUSE access) -----

    def prefetch(self, plex_paths) -> None:
        """Read the link targets of many files (local readlink only) and let the index fetch their
        folders in one go. Used by the Health scan; never changes any answer."""
        if not hasattr(self.index, "prefetch"):
            return
        targets = []
        for pp in plex_paths:
            local = self.mapper.to_local(pp)
            if not local:
                continue
            try:
                if not stat.S_ISLNK(os.lstat(local).st_mode):
                    continue
                t = os.readlink(local)
            except OSError:
                continue
            if not posixpath.isabs(t):
                t = posixpath.normpath(posixpath.join(posixpath.dirname(local), t))
            targets.append(t)
        if targets:
            try:
                self.index.prefetch(targets)
            except Exception:  # noqa: BLE001 - prefetch is an optimisation only
                pass

    def store_of(self, target: str | None) -> str | None:
        if not target or not hasattr(self.index, "store_name"):
            return None
        return self.index.store_name(target)

    def _containment_problem(self, local: str) -> str | None:
        local = posixpath.normpath(local)
        root = _within(local, self.roots)
        if root is None:
            return "path is outside configured library roots"
        for f in self.forbidden:
            if _within(local, [f]) or _within(os.path.realpath(posixpath.dirname(local)), [f]):
                return f"path is inside protected tree {f}"
        parent_real = os.path.realpath(posixpath.dirname(local))
        root_real = os.path.realpath(root)
        if parent_real != root_real and not parent_real.startswith(root_real.rstrip("/") + "/"):
            return f"parent directory resolves outside library root ({parent_real})"
        return None

    def probe(self, plex_path: str) -> DiskProbe:
        local = self.mapper.to_local(plex_path)
        if local is None:
            return DiskProbe(plex_path, None, DiskState.UNMAPPABLE, detail="no PATH_MAP entry matches")
        root = _within(local, self.roots)
        problem = self._containment_problem(local)
        if root is None or problem:
            return DiskProbe(plex_path, local, DiskState.OUTSIDE_ROOTS, detail=problem)
        if not self._root_readable(root):
            return DiskProbe(plex_path, local, DiskState.ROOT_UNREADABLE, detail=root)

        try:
            st = os.lstat(local)
        except FileNotFoundError:
            return DiskProbe(plex_path, local, DiskState.ABSENT)
        except OSError as e:
            return DiskProbe(plex_path, local, DiskState.UNKNOWN, detail=str(e))

        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(local)
            if not posixpath.isabs(target):
                target = posixpath.normpath(posixpath.join(posixpath.dirname(local), target))
            try:
                alive = self.index.exists(target)
            except TargetIndexError as e:
                return DiskProbe(plex_path, local, DiskState.UNKNOWN, target, str(e))
            state = DiskState.LIVE_LINK if alive else DiskState.DANGLING_LINK
            return DiskProbe(plex_path, local, state, target)
        if stat.S_ISREG(st.st_mode):
            return DiskProbe(plex_path, local, DiskState.REGULAR_FILE)
        if stat.S_ISDIR(st.st_mode):
            return DiskProbe(plex_path, local, DiskState.DIRECTORY)
        return DiskProbe(plex_path, local, DiskState.OTHER)

    # ----- the only destructive disk operation -----

    def unlink_dangling(self, plex_path: str, dry_run: bool) -> tuple[bool, str]:
        """Remove one dangling symlink. Returns (ok, message). Every check is repeated at call time."""
        local = self.mapper.to_local(plex_path)
        if local is None:
            return False, "unmappable path"
        problem = self._containment_problem(local)
        if problem:
            return False, problem
        try:
            st = os.lstat(local)
        except FileNotFoundError:
            return True, "already absent"
        if not stat.S_ISLNK(st.st_mode):
            return False, "refusing: not a symlink"
        target = os.readlink(local)
        if not posixpath.isabs(target):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(local), target))
        try:
            if not self.index.confirm_absent(target):
                return False, "refusing: link target exists"
        except TargetIndexError as e:
            return False, f"refusing: cannot verify target ({e})"
        if dry_run:
            return True, f"DRY: would unlink {local} -> {target}"
        os.unlink(local)  # removes the link itself; never follows it
        return True, f"unlinked {local} -> {target}"
