"""Library-wide health scan (read-only).

Per library: page through Plex's listing of every movie (or every episode) with its file paths,
then classify each file from the disk exactly as the per-title check does: lstat/readlink on the
library symlink plus an in-memory lookup in the InfiniDysk index. Plex is never asked to check
files and nothing is read through the WebDAV mount. Nothing is changed.

Only files confirmed missing (broken link, or nothing on disk) become result rows; files that
cannot be verified are counted separately, by reason, so a configuration problem is still visible.

Then the library's own folders are walked for broken links Plex doesn't list at all (see orphans.py).
"""
from __future__ import annotations

import time
from typing import Any, Callable

from .classification import VersionClass, classify_from_disk
from .fs_guard import DiskState, FsGuard
from .orphans import find_orphans
from .plex_guard import PlexClient, parse_item

PAGE_SIZE = 200   # Plex items per request: small enough that the bar moves every second or so
PROGRESS_EVERY_S = 0.25   # progress events while a page is being checked, at most this often
TYPE_MOVIE, TYPE_SHOW, TYPE_EPISODE = 1, 2, 4

ProgressFn = Callable[[dict], None]
_VERIFIED = (DiskState.LIVE_LINK, DiskState.REGULAR_FILE, DiskState.DANGLING_LINK, DiskState.ABSENT)


class ScanCancelled(Exception):
    pass


_REASONS = {
    DiskState.OUTSIDE_ROOTS: "outside your library folders",
    DiskState.UNMAPPABLE: "no PATH_MAP entry for this path",
    DiskState.ROOT_UNREADABLE: "library folder not readable",
    DiskState.UNKNOWN: "link target can't be checked",
}


def _unverifiable_reason(probe) -> str:
    """Grouping label, e.g. "/mnt/ISENGARD/media: outside your library folders"."""
    path = (probe.link_target if probe.state is DiskState.UNKNOWN else None) or probe.plex_path
    folder = "/".join(path.split("/")[:-1][:4]) or "/"
    return f"{folder}: {_REASONS.get(probe.state, 'not a file')}"


def _media_verdicts(fs: FsGuard, item, reasons: dict | None = None) -> list[tuple[VersionClass, list[str | None]]]:
    """Per version: its class and the store each of its parts links into (None = not a link)."""
    out = []
    for m in item.media:
        probes = [fs.probe(p.file) for p in m.parts]
        if reasons is not None:
            bad = next((p for p in probes if p.state not in _VERIFIED), None)
            if bad is not None:
                label = _unverifiable_reason(bad)
                reasons[label] = reasons.get(label, 0) + 1
        out.append((classify_from_disk(probes)[0], [fs.store_of(p.link_target) for p in probes if p.link_target]))
    return out


class _Tally:
    """Accumulates result rows (one per top-level title) and file statistics for one library."""

    def __init__(self, fs: FsGuard, library: str, kind: str):
        self.fs, self.library, self.kind = fs, library, kind
        self.rows: dict[int, dict] = {}
        # Other Plex entries of the same title (editions, duplicates: same plex:// guid) can hold the
        # good copy. ident -> entries with a playable version; and the only-copy entries to revisit.
        self._avail: dict[Any, set] = {}
        self._only: list[tuple[int, Any, str | None]] = []
        self.stats = {"library": library, "type": kind, "items": 0, "files": 0, "missing": 0, "unverifiable": 0,
                      "unverifiable_reasons": {}, "stores": {}}

    def _ident(self, item, top: dict):
        if item.type == "episode":
            g = item.grandparent_guid or top.get("guid")
            if g and str(g).startswith("plex://") and item.parent_index is not None and item.index is not None:
                return (g, int(item.parent_index), int(item.index))
            return None
        return item.guid if item.guid and str(item.guid).startswith("plex://") else None

    def record(self, item, top_key: int, top: dict, code: str | None) -> None:
        pairs = _media_verdicts(self.fs, item, self.stats["unverifiable_reasons"])
        ident = self._ident(item, top)
        if ident is not None and any(v is VersionClass.AVAILABLE for v, _ in pairs):
            self._avail.setdefault(ident, set()).add(top_key)
        verdicts = [v for v, _ in pairs]
        missing_stores = set()
        for v, stores in pairs:
            for st in stores:
                if st is None:
                    continue
                c = self.stats["stores"].setdefault(st, {"links": 0, "missing": 0})
                c["links"] += 1
                if v.deletable:
                    c["missing"] += 1
                    missing_stores.add(st)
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
        row.setdefault("stores", [])
        row["stores"] = sorted(set(row["stores"]) | missing_stores)
        row["with_good_copy" if good_copy else "only_copy"] += 1
        if code:
            row["episodes"].append({"code": code, "good_copy": good_copy})
        if not good_copy and ident is not None:
            self._only.append((top_key, ident, code))

    def record_raw(self, raw: dict, tops: dict[int, dict]) -> None:
        self.record_item(parse_item(raw), tops)

    def record_item(self, item, tops: dict[int, dict]) -> None:
        self.stats["items"] += 1
        if self.kind == "movie":
            self.record(item, item.rating_key, {"title": item.title, "year": item.year, "thumb": item.thumb}, None)
        else:
            code = (f"S{int(item.parent_index):02d}E{int(item.index):02d}"
                    if item.parent_index is not None and item.index is not None else item.title)
            top_key = item.grandparent_rating_key or item.rating_key
            self.record(item, top_key, tops.get(top_key) or {"title": item.grandparent_title}, code)

    def finish(self) -> list[dict]:
        # An "only copy" whose movie/episode plays in another entry of this library isn't the last copy.
        for top_key, ident, code in self._only:
            if not (self._avail.get(ident, set()) - {top_key}):
                continue
            r = self.rows.get(top_key)
            if r is None or r["only_copy"] <= 0:
                continue
            r["only_copy"] -= 1
            r["with_good_copy"] += 1
            r["other_entry"] = r.get("other_entry", 0) + 1
            for e in r["episodes"]:
                if e["code"] == code and not e["good_copy"]:
                    e["good_copy"] = True
                    e["other_entry"] = True
                    break
        self._only = []
        for r in self.rows.values():
            r["episodes"].sort(key=lambda e: e["code"])
            r["seasons"] = sorted({int(e["code"][1:3]) for e in r["episodes"]
                                   if e["code"][:1] == "S" and e["code"][1:3].isdigit()})
        self.stats["titles"] = len(self.rows)
        return self.finish_rows()

    def finish_rows(self) -> list[dict]:
        return sorted(self.rows.values(), key=lambda r: (-r["missing_files"], r["title"].lower()))


def scan_section(plex: PlexClient, fs: FsGuard, section: dict, on_progress: ProgressFn,
                 cancelled: Callable[[], bool], page_size: int = PAGE_SIZE) -> dict[str, Any]:
    """Scan one library. section = {"key", "title", "type": "movie"|"show", "locations": [folders]}."""
    sid, library, kind = int(section["key"]), section["title"], section["type"]
    tally = _Tally(fs, library, kind)
    rows, stats = tally.rows, tally.stats

    known: set = set()      # every file Plex lists here, as a local path
    last_emit = [0.0]

    def emit(done, total, unit="items", phase=None, force=False):
        now = time.monotonic()
        if not force and now - last_emit[0] < PROGRESS_EVERY_S:
            return
        last_emit[0] = now
        ev = {"library": library, "done": done, "total": total, "problems": len(rows), "files": stats["files"],
              "phase": phase}
        if unit != "items":
            ev["unit"] = unit
        on_progress(ev)

    tops: dict[int, dict] = {}
    if kind == "show":   # one listing for show titles/years/posters
        start = 0
        while True:
            emit(start, None, phase=f"Reading show titles from Plex ({start:,} so far)", force=True)
            page, total = plex.section_page(sid, TYPE_SHOW, start, page_size)
            for m in page:
                tops[int(m["ratingKey"])] = {"title": m.get("title"), "year": m.get("year"), "thumb": m.get("thumb"),
                                             "guid": m.get("guid")}
            start += len(page)
            if not page or start >= total:
                break

    def scan_items(raw_items, base=0, total=None, per_item=True):
        items = [parse_item(raw) for raw in raw_items]
        known.update(fs.mapper.to_local(p.file) for it in items for m in it.media for p in m.parts)
        if per_item:
            emit(base, total, phase="Looking up link targets", force=True)
        fs.prefetch([p.file for it in items for m in it.media for p in m.parts])   # WebDAV folders in parallel
        for i, item in enumerate(items, 1):
            if cancelled():
                raise ScanCancelled()
            tally.record_item(item, tops)
            if per_item:
                emit(base + i, total, phase="Checking files")

    start, total, per_show = 0, None, False
    item_type = TYPE_MOVIE if kind == "movie" else TYPE_EPISODE
    while True:
        emit(start, total, phase="Reading the library from Plex", force=True)
        page, total = plex.section_page(sid, item_type, start, page_size)
        if page and start == 0 and not any(p.get("Media") for p in page):
            per_show = True     # this Plex omits file paths in library listings: go show by show
            break
        scan_items(page, start, total)
        start += len(page)
        emit(min(start, total), total, force=True)
        if not page or start >= total:
            break

    if per_show:
        keys = list(tops)
        for i, show_key in enumerate(keys, 1):
            if cancelled():
                raise ScanCancelled()
            mc_items = plex._get(f"/library/metadata/{int(show_key)}/allLeaves")
            scan_items([{**m, "librarySectionTitle": library} for m in mc_items.get("Metadata", []) or []],
                       per_item=False)
            emit(i, len(keys), unit="shows", force=i == len(keys))

    result = {"stats": stats, "rows": tally.finish(), "orphans": []}
    if section.get("locations"):
        phase = "Looking for broken links Plex doesn't list"
        done = stats["items"] if not per_show else len(tops)
        emit(done, done, phase=phase, force=True)
        found = find_orphans(fs, section, known, cancelled, ScanCancelled,
                             on_progress=lambda n, bad: emit(done, done, phase=f"{phase} ({n:,} checked, {bad:,} found)"))
        for name, c in found["stores"].items():      # they count towards a store's "looks missing" share
            s = stats["stores"].setdefault(name, {"links": 0, "missing": 0})
            s["links"] += c["links"]
            s["missing"] += c["missing"]
        stats["orphans"] = found["links"]
        stats["not_in_plex"] = found["checked"]
        stats["orphans_unverifiable"] = found["unverifiable"]
        result["orphans"] = found["titles"]
        emit(done, done, force=True)
    return result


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
    try:
        sibs = [k for k in plex.same_guid(top.library_section_id, top.guid, 1 if kind == "movie" else 2) if k != rk]
    except Exception:  # noqa: BLE001 - other entries are an aid only
        sibs = []
    for key in [rk, *sibs]:
        it = top if key == rk else plex.item(key, check_files=False)
        info = {"title": it.title, "year": it.year, "thumb": it.thumb, "guid": it.guid}
        if kind == "movie":
            tally.record(it, key, info, None)
        else:
            tops = {key: info}
            for raw in plex._get(f"/library/metadata/{key}/allLeaves").get("Metadata", []) or []:
                tally.record_item(parse_item({**raw, "grandparentRatingKey": raw.get("grandparentRatingKey") or key}), tops)
    return next((r for r in tally.finish() if r["rating_key"] == rk), None)


def row_after_removal(check: dict, old_row: dict, removed: set) -> dict | None:
    """The Health row for a title, worked out from the check taken just before a removal minus the
    versions that were removed (removed = {(rating_key, media_id)}). Same counting as the scan, with
    no further Plex or disk reads. Returns None when nothing missing is left."""
    row = {k: old_row.get(k) for k in ("library", "type", "rating_key", "title", "year", "thumb", "stores")}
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
