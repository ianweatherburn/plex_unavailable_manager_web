"""Library-wide health scan (read-only).

Per library: page through Plex's listing of every movie (or every episode) with its file paths,
then classify each file from the disk exactly as the per-title check does: lstat/readlink on the
library symlink plus an in-memory lookup in the InfiniDysk index. Plex is never asked to check
files and nothing is read through the WebDAV mount. Nothing is changed.

Only files confirmed missing (broken link, or nothing on disk) become result rows; files that
cannot be verified are counted separately so a configuration problem is still visible.
"""
from __future__ import annotations

from typing import Any, Callable

from .classification import VersionClass, classify_from_disk
from .fs_guard import FsGuard
from .plex_guard import PlexClient, parse_item

PAGE_SIZE = 2000
TYPE_MOVIE, TYPE_SHOW, TYPE_EPISODE = 1, 2, 4

ProgressFn = Callable[[dict], None]


class ScanCancelled(Exception):
    pass


def _media_verdicts(fs: FsGuard, item) -> list[VersionClass]:
    return [classify_from_disk([fs.probe(p.file) for p in m.parts])[0] for m in item.media]


class _Tally:
    """Accumulates result rows (one per top-level title) and file statistics for one library."""

    def __init__(self, fs: FsGuard, library: str, kind: str):
        self.fs, self.library, self.kind = fs, library, kind
        self.rows: dict[int, dict] = {}
        self.stats = {"library": library, "type": kind, "items": 0, "files": 0, "missing": 0, "unverifiable": 0}

    def record(self, item, top_key: int, top: dict, code: str | None) -> None:
        verdicts = _media_verdicts(self.fs, item)
        self.stats["files"] += sum(len(m.parts) for m in item.media)
        missing = sum(v.deletable for v in verdicts)
        self.stats["unverifiable"] += sum(
            v in (VersionClass.UNVERIFIABLE, VersionClass.UNVERIFIED, VersionClass.MIXED) for v in verdicts)
        if not missing:
            return
        self.stats["missing"] += missing
        good_copy = any(v is VersionClass.AVAILABLE for v in verdicts)
        row = self.rows.setdefault(top_key, {
            "library": self.library, "type": self.kind, "rating_key": top_key, "title": top.get("title") or "",
            "year": top.get("year"), "thumb": top.get("thumb"),
            "missing_files": 0, "episodes": [], "with_good_copy": 0, "only_copy": 0,
        })
        row["missing_files"] += missing
        row["with_good_copy" if good_copy else "only_copy"] += 1
        if code:
            row["episodes"].append({"code": code, "good_copy": good_copy})

    def record_raw(self, raw: dict, tops: dict[int, dict]) -> None:
        item = parse_item(raw)
        self.stats["items"] += 1
        if self.kind == "movie":
            self.record(item, item.rating_key, {"title": item.title, "year": item.year, "thumb": item.thumb}, None)
        else:
            code = (f"S{int(item.parent_index):02d}E{int(item.index):02d}"
                    if item.parent_index is not None and item.index is not None else item.title)
            top_key = item.grandparent_rating_key or item.rating_key
            self.record(item, top_key, tops.get(top_key) or {"title": item.grandparent_title}, code)

    def finish(self) -> list[dict]:
        for r in self.rows.values():
            r["episodes"].sort(key=lambda e: e["code"])
            r["seasons"] = sorted({int(e["code"][1:3]) for e in r["episodes"]
                                   if e["code"][:1] == "S" and e["code"][1:3].isdigit()})
        self.stats["titles"] = len(self.rows)
        return sorted(self.rows.values(), key=lambda r: (-r["missing_files"], r["title"].lower()))


def scan_section(plex: PlexClient, fs: FsGuard, section: dict, on_progress: ProgressFn,
                 cancelled: Callable[[], bool], page_size: int = PAGE_SIZE) -> dict[str, Any]:
    """Scan one library. section = {"key", "title", "type": "movie"|"show"}."""
    sid, library, kind = int(section["key"]), section["title"], section["type"]
    tally = _Tally(fs, library, kind)
    rows, stats = tally.rows, tally.stats

    tops: dict[int, dict] = {}
    if kind == "show":   # one listing for show titles/years/posters
        start = 0
        while True:
            page, total = plex.section_page(sid, TYPE_SHOW, start, page_size)
            for m in page:
                tops[int(m["ratingKey"])] = {"title": m.get("title"), "year": m.get("year"), "thumb": m.get("thumb")}
            start += len(page)
            if not page or start >= total:
                break

    def scan_items(raw_items):
        for raw in raw_items:
            if cancelled():
                raise ScanCancelled()
            tally.record_raw(raw, tops)

    start, total, per_show = 0, None, False
    item_type = TYPE_MOVIE if kind == "movie" else TYPE_EPISODE
    while True:
        page, total = plex.section_page(sid, item_type, start, page_size)
        if page and start == 0 and not any(p.get("Media") for p in page):
            per_show = True     # this Plex omits file paths in library listings: go show by show
            break
        scan_items(page)
        start += len(page)
        on_progress({"library": library, "done": min(start, total), "total": total,
                     "problems": len(rows), "files": stats["files"]})
        if not page or start >= total:
            break

    if per_show:
        keys = list(tops)
        for i, show_key in enumerate(keys, 1):
            if cancelled():
                raise ScanCancelled()
            mc_items = plex._get(f"/library/metadata/{int(show_key)}/allLeaves")
            scan_items([{**m, "librarySectionTitle": library} for m in mc_items.get("Metadata", []) or []])
            on_progress({"library": library, "done": i, "total": len(keys), "unit": "shows",
                         "problems": len(rows), "files": stats["files"]})

    return {"stats": stats, "rows": tally.finish()}


def rescan_title(plex: PlexClient, fs: FsGuard, row: dict) -> dict | None:
    """Re-check one title from a saved scan the same way the scan did (disk + index, no checkFiles).

    Returns the refreshed row, or None when nothing is missing any more (or the title has left Plex
    because its last file was removed). Raises on any other error so the caller keeps the old row.
    """
    rk, library, kind = int(row["rating_key"]), row["library"], row["type"]
    try:
        top = plex.item(rk, check_files=False)
    except LookupError:
        return None
    except Exception as e:
        if getattr(getattr(e, "response", None), "status_code", None) == 404:
            return None
        raise
    tally = _Tally(fs, library, kind)
    if kind == "movie":
        tally.record(top, rk, {"title": top.title, "year": top.year, "thumb": top.thumb}, None)
    else:
        tops = {rk: {"title": top.title, "year": top.year, "thumb": top.thumb}}
        for raw in plex._get(f"/library/metadata/{rk}/allLeaves").get("Metadata", []) or []:
            tally.record_raw({**raw, "grandparentRatingKey": raw.get("grandparentRatingKey") or rk}, tops)
    rows = tally.finish()
    return rows[0] if rows else None


def row_after_removal(check: dict, old_row: dict, removed: set) -> dict | None:
    """The Health row for a title, worked out from the check taken just before a removal minus the
    versions that were removed (removed = {(rating_key, media_id)}). Same counting as the scan, with
    no further Plex or disk reads. Returns None when nothing missing is left."""
    row = {k: old_row.get(k) for k in ("library", "type", "rating_key", "title", "year", "thumb")}
    row.update(missing_files=0, episodes=[], with_good_copy=0, only_copy=0)
    for season in check.get("seasons", []):
        for ep in season["episodes"]:
            left = [v for v in ep["versions"] if (int(v["rating_key"]), int(v["media_id"])) not in removed]
            missing = sum(1 for v in left if v["deletable"])
            if not missing:
                continue
            good = any(v["class"] == VersionClass.AVAILABLE.value for v in left)
            row["missing_files"] += missing
            row["with_good_copy" if good else "only_copy"] += 1
            if old_row.get("type") != "movie":
                code = (f"S{int(ep['season']):02d}E{int(ep['index']):02d}"
                        if ep.get("season") is not None and ep.get("index") is not None else ep.get("title") or "")
                row["episodes"].append({"code": code, "good_copy": good})
    if not row["missing_files"]:
        return None
    row["episodes"].sort(key=lambda e: e["code"])
    row["seasons"] = sorted({int(e["code"][1:3]) for e in row["episodes"]
                             if e["code"][:1] == "S" and e["code"][1:3].isdigit()})
    return row
