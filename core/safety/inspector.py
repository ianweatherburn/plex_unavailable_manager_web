"""On-request health check for one movie or show.

Cost: one Plex request for the item, one for all its episodes (no checkFiles, so Plex never touches the
WebDAV mount), lstat/readlink on local symlinks, and in-memory lookups against the target index.
"""
from __future__ import annotations

import time
from dataclasses import replace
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


def _version(fs: FsGuard, m: PlexMedia, item: PlexItem) -> dict[str, Any]:
    probes = [fs.probe(p.file) for p in m.parts]
    cls, reason = classify_from_disk(probes)
    detail = _DETAIL.get(cls)
    if detail is None:
        why = next((_WHY[p.state] for p in probes if p.state in _WHY), reason)
        err = next((p.detail for p in probes if p.state is DiskState.UNKNOWN and p.detail), None)
        if err:
            why = f"{why} ({err})"
        detail = f"Can't verify · {why}"
    return {
        "rating_key": item.rating_key,          # the Plex item (movie/episode) this version belongs to
        "library": item.library_section_title,
        "media_id": m.media_id,
        "label": version_label(m),
        "class": cls.value,
        "deletable": cls.deletable,
        "detail": detail,
        "reason": reason,
        "parts": [{"file": p.plex_path, "state": p.state.value, "target": p.link_target} for p in probes],
    }


def _summarize(versions: list[dict]) -> tuple[str, str]:
    available = sum(v["class"] == VersionClass.AVAILABLE.value for v in versions)
    removable = sum(v["deletable"] for v in versions)
    if removable and available:
        return "partial", f"{removable} of {len(versions)} files missing"
    if removable and removable == len(versions):
        return "missing", "Only file missing" if removable == 1 else "All files missing"
    if available == len(versions):
        return "ok", "Plays fine"
    if removable:
        return "blocked", f"{removable} missing, others need a manual look"
    return "blocked", "Needs a manual look"


def _episode(fs: FsGuard, e: PlexItem, library: str | None = None) -> dict[str, Any]:
    if not e.library_section_title and library:
        e = replace(e, library_section_title=library)   # last resort: the show's library
    versions = [_version(fs, m, e) for m in e.media]
    state, summary = _summarize(versions)
    return {
        "key": str(e.rating_key), "rating_keys": [e.rating_key],
        "rating_key": e.rating_key, "title": e.title, "season": e.parent_index, "index": e.index,
        "thumb": e.thumb, "state": state, "summary": summary, "versions": versions,
    }


def _seasons(episodes: list[dict], item_type: str, title: str) -> list[dict]:
    groups: dict[Any, list] = {}
    for e in episodes:
        groups.setdefault(e["season"] if item_type == "show" else 0, []).append(e)
    seasons = []
    for key in sorted(groups, key=lambda k: (k is None, k)):
        eps = sorted(groups[key], key=lambda e: e["index"] or 0)
        seasons.append({
            "season": key,
            "title": ("Specials" if key == 0 else f"Season {key}") if item_type == "show" else title,
            "attention": sum(e["state"] != "ok" for e in eps),
            "episodes": eps,
        })
    return seasons


def _counts(episodes: list[dict]) -> dict[str, int]:
    return {
        "removable": sum(v["deletable"] for e in episodes for v in e["versions"]),
        "attention": sum(e["state"] != "ok" for e in episodes),
        "episodes": len(episodes),
        "files": sum(len(v["parts"]) for e in episodes for v in e["versions"]),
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

    episodes = [_episode(fs, e, top.library_section_title) for e in leaves]
    return {
        "item": {"rating_key": top.rating_key, "rating_keys": [top.rating_key], "type": top.type,
                 "title": top.title, "year": top.year, "thumb": top.thumb, "art": top.art,
                 "library": top.library_section_title, "libraries": [top.library_section_title]},
        "seasons": _seasons(episodes, top.type, top.title),
        "counts": _counts(episodes),
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "checked_at": time.time(),
    }


def merge_checks(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Combine checks of the same title held in several libraries (e.g. Shows + Shows 4K).

    Episodes are matched on (season, episode number); a movie becomes one entry. Every version keeps
    its own rating_key and library, so selection, removal and the Radarr/Sonarr instance stay per copy.
    """
    if len(results) == 1:
        return results[0]
    types = {r["item"]["type"] for r in results}
    if len(types) != 1:
        raise ValueError("can only combine items of the same kind")
    item_type = types.pop()
    first = results[0]["item"]

    merged: dict[Any, dict] = {}
    for r in results:
        for season in r["seasons"]:
            for e in season["episodes"]:
                if item_type == "movie":
                    k = "movie"
                elif e["season"] is not None and e["index"] is not None:
                    k = (e["season"], e["index"])
                else:
                    k = ("rk", e["rating_key"])   # unnumbered: never merged
                if k not in merged:
                    merged[k] = {**e, "versions": list(e["versions"]), "rating_keys": list(e["rating_keys"]),
                                 "key": e["key"] if item_type == "show" and k[0] == "rk"
                                 else ("movie" if item_type == "movie" else f"s{k[0]}e{k[1]}")}
                else:
                    m = merged[k]
                    m["versions"].extend(e["versions"])
                    m["rating_keys"].extend(e["rating_keys"])
                    m["thumb"] = m["thumb"] or e["thumb"]
    episodes = list(merged.values())
    for e in episodes:
        e["state"], e["summary"] = _summarize(e["versions"])

    return {
        "item": {**first,
                 "rating_keys": [r["item"]["rating_key"] for r in results],
                 "libraries": list(dict.fromkeys(r["item"]["library"] for r in results)),
                 "entries": len(results),
                 "art": first.get("art") or next((r["item"]["art"] for r in results if r["item"].get("art")), None),
                 "thumb": first.get("thumb") or next((r["item"]["thumb"] for r in results if r["item"].get("thumb")), None)},
        "seasons": _seasons(episodes, item_type, first["title"]),
        "counts": _counts(episodes),
        "duration_ms": sum(r["duration_ms"] for r in results),
        "checked_at": time.time(),
    }
