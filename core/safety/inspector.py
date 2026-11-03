"""On-request health check for one movie or show.

Cost: one Plex request for the item, one for all its episodes (no checkFiles, so Plex never touches the
WebDAV mount), lstat/readlink on local symlinks, and in-memory lookups against the target index.
"""
from __future__ import annotations

import time
from typing import Any

from .classification import VersionClass, classify_from_disk
from .fs_guard import DiskState, FsGuard
from .plex_guard import PlexClient, PlexItem, PlexMedia

_RES = {"4k": "4K", "sd": "SD"}


def version_label(m: PlexMedia) -> str:
    res = (m.video_resolution or "").lower()
    res = _RES.get(res, f"{res}p" if res.isdigit() else res.upper())
    bits = [b for b in (res, (m.container or "").upper()) if b]
    size = sum(p.size or 0 for p in m.parts)
    if size:
        bits.append(f"{size / 1_000_000_000:.1f} GB")
    return " · ".join(bits) or f"Version {m.media_id}"


_DETAIL = {
    VersionClass.AVAILABLE: "Plays fine",
    VersionClass.BROKEN_LINK: "Missing · link points to a removed download",
    VersionClass.GONE: "Missing · file is no longer on disk",
    VersionClass.MIXED: "Partly missing · needs a manual look",
}


_WHY = {
    DiskState.OUTSIDE_ROOTS: "file is outside the library folders this app manages",
    DiskState.UNMAPPABLE: "Plex reports a path this app can't see (check PATH_MAP)",
    DiskState.ROOT_UNREADABLE: "the library folder isn't readable right now",
    DiskState.UNKNOWN: "couldn't confirm whether the download still exists",
    DiskState.DIRECTORY: "Plex points at a folder, not a file",
    DiskState.OTHER: "Plex points at something that isn't a file",
}


def _version(fs: FsGuard, m: PlexMedia) -> dict[str, Any]:
    probes = [fs.probe(p.file) for p in m.parts]
    cls, reason = classify_from_disk(probes)
    detail = _DETAIL.get(cls)
    if detail is None:
        why = next((_WHY[p.state] for p in probes if p.state in _WHY), reason)
        detail = f"Can't verify · {why}"
    return {
        "media_id": m.media_id,
        "label": version_label(m),
        "class": cls.value,
        "deletable": cls.deletable,
        "detail": detail,
        "reason": reason,
        "parts": [{"file": p.plex_path, "state": p.state.value, "target": p.link_target} for p in probes],
    }


def _episode(fs: FsGuard, e: PlexItem) -> dict[str, Any]:
    versions = [_version(fs, m) for m in e.media]
    available = sum(v["class"] == VersionClass.AVAILABLE.value for v in versions)
    removable = sum(v["deletable"] for v in versions)
    if removable and available:
        state, summary = "partial", f"{removable} of {len(versions)} files missing"
    elif removable and removable == len(versions):
        state, summary = "missing", "Only file missing" if removable == 1 else "All files missing"
    elif available == len(versions):
        state, summary = "ok", "Plays fine"
    else:
        state, summary = "blocked", "Needs a manual look"
        if removable:
            summary = f"{removable} missing, others need a manual look"
    return {
        "rating_key": e.rating_key, "title": e.title, "season": e.parent_index, "index": e.index,
        "thumb": e.thumb, "state": state, "summary": summary, "versions": versions,
    }


def check_item(plex: PlexClient, fs: FsGuard, rating_key: int) -> dict[str, Any]:
    t0 = time.monotonic()
    top = plex.item(rating_key, check_files=False)
    if top.type == "show":
        leaves = plex.all_leaves(rating_key)
    elif top.type == "movie":
        leaves = [top]
    else:
        raise ValueError(f"unsupported item type {top.type!r}")

    episodes = [_episode(fs, e) for e in leaves]
    groups: dict[Any, list] = {}
    for e in episodes:
        groups.setdefault(e["season"] if top.type == "show" else 0, []).append(e)
    seasons = []
    for key in sorted(groups, key=lambda k: (k is None, k)):
        eps = sorted(groups[key], key=lambda e: e["index"] or 0)
        seasons.append({
            "season": key,
            "title": ("Specials" if key == 0 else f"Season {key}") if top.type == "show" else top.title,
            "attention": sum(e["state"] != "ok" for e in eps),
            "episodes": eps,
        })
    files = sum(len(v["parts"]) for e in episodes for v in e["versions"])
    return {
        "item": {"rating_key": top.rating_key, "type": top.type, "title": top.title, "year": top.year,
                 "thumb": top.thumb, "art": top.art, "library": top.library_section_title},
        "seasons": seasons,
        "counts": {
            "removable": sum(v["deletable"] for e in episodes for v in e["versions"]),
            "attention": sum(e["state"] != "ok" for e in episodes),
            "episodes": len(episodes),
            "files": files,
        },
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "checked_at": time.time(),
    }
