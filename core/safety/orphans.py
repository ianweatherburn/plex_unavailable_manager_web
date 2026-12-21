"""Broken library links that Plex no longer lists ("Not in Plex").

The Health scan starts from Plex's own file list, so once Plex has dropped an episode or movie (for
example when it empties its trash) the dead symlink left on disk is invisible to it. This walks the
Plex library folders themselves and reports the links that are dangling and that Plex doesn't list.

Read-only: directory listings, lstat/readlink and target lookups, all through FsGuard.probe, so the
same rules decide "dangling" here as everywhere else. A link that can't be verified is counted, never
reported as broken. Real files are never reported.
"""
from __future__ import annotations

import os
import posixpath
import re
from typing import Callable

from .fs_guard import DiskState, FsGuard

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".webm", ".mpg", ".mpeg"}
_FOLDER = re.compile(r"^(.+?)\s*\((\d{4})\)\s*(?:\{tmdb-(\d+)\})?")
_CODE = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,4})((?:[-_. ]?[Ee]\d{1,4})+(?:-\d{1,3}(?![\dA-Za-z]))?)")
BATCH = 500


def episode_codes(name: str) -> list[tuple[int, int]]:
    """(season, episode) pairs in a file name: S03E11, S01E01E02, S01E01-E03 (a range), S01E01-03."""
    m = _CODE.search(name)
    if not m:
        return []
    season, tail = int(m.group(1)), m.group(2)
    nums = [int(n) for n in re.findall(r"\d+", tail)]
    if len(nums) == 2 and "-" in tail and nums[0] < nums[1] <= nums[0] + 30:
        nums = list(range(nums[0], nums[1] + 1))
    elif re.search(r"-\d+$", tail):
        nums = nums[:-1]              # "S01E05-02": the trailing number isn't a range end
    return [(season, n) for n in sorted(set(nums))]


def parse_folder(name: str) -> tuple[str, str | None, str | None]:
    """(title, year, tmdb id) from "Title (2025) {tmdb-123}"; the whole name when it isn't like that."""
    m = _FOLDER.match(name)
    return (m.group(1).strip(), m.group(2), m.group(3)) if m else (name, None, None)


def is_video(path: str) -> bool:
    return posixpath.splitext(path)[1].lower() in VIDEO_EXT


def _walk_links(fs: FsGuard, location: str, cancelled: Callable[[], bool], stop: type[Exception]):
    """Every symlink under one Plex library folder, as the path Plex would use for it."""
    local_root = fs.mapper.to_local(location)
    if not local_root:
        return
    for d, _dirs, files in os.walk(local_root):           # never follows symlinked folders
        if cancelled():
            raise stop()
        rel = posixpath.relpath(d, local_root)
        base = location if rel == "." else posixpath.join(location, rel)
        for f in files:
            if os.path.islink(posixpath.join(d, f)):
                yield posixpath.join(base, f)


def _has_live_copy(fs: FsGuard, folder: str, link: dict, kind: str, cache: dict) -> bool:
    """Does the title's folder hold another video of the same movie/episode that works?"""
    if folder not in cache:
        found = []
        for d, _dirs, files in os.walk(fs.mapper.to_local(folder) or ""):
            rel = posixpath.relpath(d, fs.mapper.to_local(folder))
            found += [posixpath.normpath(posixpath.join(folder, rel, f)) for f in files if is_video(f)]
        cache[folder] = {"files": found, "live": {}}
    c = cache[folder]
    want = {tuple(e) for e in link["episodes"]}
    if kind == "show" and not want:
        return False
    covered: set = set()
    for p in c["files"]:
        if p == link["path"]:
            continue
        codes = set(episode_codes(posixpath.basename(p)))
        if kind == "show" and not codes & want:
            continue
        if p not in c["live"]:
            c["live"][p] = fs.probe(p).state in (DiskState.LIVE_LINK, DiskState.REGULAR_FILE)
        if c["live"][p]:
            if kind == "movie":
                return True
            covered |= codes
    return kind == "show" and want <= covered


def find_orphans(fs: FsGuard, section: dict, known: set[str], cancelled: Callable[[], bool],
                 stop: type[Exception], on_progress: Callable[[int, int], None] | None = None) -> dict:
    """Dangling links under a library's folders that aren't in `known` (local paths Plex lists).

    section = {"title", "type", "locations"}. Returns {"titles": [...], "links": n, "unverifiable": n,
    "stores": {name: {"links", "missing"}}, "checked": n}; one title per folder, with its links.
    """
    library, kind = section["title"], section["type"]
    stores: dict[str, dict] = {}
    titles: dict[str, dict] = {}
    out = {"checked": 0, "unverifiable": 0, "links": 0}

    def flush(batch: list[tuple[str, str]]) -> None:
        fs.prefetch([p for _loc, p in batch])
        for loc, path in batch:
            if cancelled():
                raise stop()
            probe = fs.probe(path)
            out["checked"] += 1
            store = fs.store_of(probe.link_target)
            if store:
                c = stores.setdefault(store, {"links": 0, "missing": 0})
                c["links"] += 1
                c["missing"] += probe.state is DiskState.DANGLING_LINK
            if probe.state is not DiskState.DANGLING_LINK:
                out["unverifiable"] += probe.state is not DiskState.LIVE_LINK
                continue
            rel = posixpath.relpath(path, loc).split("/")
            top = rel[0] if len(rel) > 1 else posixpath.splitext(rel[0])[0]
            folder = posixpath.join(loc, rel[0]) if len(rel) > 1 else path
            title, year, tmdb = parse_folder(top)
            t = titles.setdefault(folder, {"library": library, "type": kind, "folder": folder, "title": title,
                                           "year": year, "tmdb": tmdb, "stores": [], "links": []})
            if store and store not in t["stores"]:
                t["stores"].append(store)
            t["links"].append({"path": path, "target": probe.link_target, "video": is_video(path),
                               "episodes": [list(e) for e in episode_codes(rel[-1])] if kind == "show" else []})
            out["links"] += 1
        if on_progress:
            on_progress(out["checked"], out["links"])

    seen: set[str] = set()
    for loc in section.get("locations") or []:
        loc = posixpath.normpath(loc)
        batch: list[tuple[str, str]] = []
        for path in _walk_links(fs, loc, cancelled, stop):
            if path in seen or fs.mapper.to_local(path) in known:
                continue
            seen.add(path)
            batch.append((loc, path))
            if len(batch) >= BATCH:
                flush(batch)
                batch = []
        if batch:
            flush(batch)

    cache: dict = {}
    for t in titles.values():
        for link in t["links"]:
            # A loose file directly in the library folder has no title folder to look in.
            link["good_copy"] = (link["video"] and t["folder"] != link["path"]
                                 and _has_live_copy(fs, t["folder"], link, kind, cache))
        t["links"].sort(key=lambda x: (x["episodes"], x["path"]))
    out["titles"] = sorted(titles.values(), key=lambda t: t["title"].lower())
    out["stores"] = stores
    return out
