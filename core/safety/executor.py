"""Ordered, dry-run-aware execution of a confirmed removal batch.

Per selected media version, in order:
  1. fresh Plex read with checkFiles=1 (never cached check data). If Plex doesn't answer within
     check_timeout the item is left alone (nothing has changed yet) and the batch carries on
  2. disk probe of every missing part + classification; anything not BROKEN_LINK/GONE is skipped
  3. unlink the dangling symlink(s) in the Plex library (fs_guard re-checks everything again)
  4. Plex DELETE /library/metadata/{rk}/media/{mediaId}; if that times out, Plex is asked again
     (no file check) whether the version is gone before it is reported as removed or failed
Radarr/Sonarr follow-up runs afterwards at batch level (see app.job_manager); a failure there never
undoes a removal. Execution is sequential and stops at the first unexpected result.

Before anything runs the batch must be confirmed, and if any item would lose its last file the
"leaves Plex" acknowledgement must be set. Both are enforced here, not only in the UI.
"""
from __future__ import annotations

import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Callable

import httpx

from .audit import AuditEntry, AuditLog
from .classification import PartView, VersionClass, classify
from .fs_guard import DiskState, FsGuard
from .inspector import version_label
from .plex_guard import PlexClient, PlexItem, PlexMedia

EventFn = Callable[[dict], None]


@dataclass(frozen=True)
class Selection:
    rating_key: int
    media_id: int


@dataclass
class BatchRequest:
    selections: list[Selection]
    confirmed: bool = False                  # the user pressed Remove on the review sheet
    acknowledge_last_versions: bool = False  # required when any item loses its last file
    actor: str | None = None
    # Entries that lose their last file but whose movie/show stays in the same library through another
    # Plex entry (same plex:// guid, e.g. another edition): {rating_key: [sibling rating keys]}.
    # Each claim is re-checked fresh here; only verified ones skip the acknowledgement.
    covered_by: dict = field(default_factory=dict)


@dataclass
class ItemOutcome:
    selection: Selection
    status: str                      # "deleted" | "dry_run" | "skipped" | "error"
    classification: str | None
    message: str
    item: PlexItem | None = None
    last_version: bool = False
    timed_out: bool = False          # Plex didn't answer the fresh read in time; nothing was changed


@dataclass
class BatchResult:
    batch_id: str
    dry_run: bool
    aborted: bool = False
    abort_reason: str | None = None
    outcomes: list[ItemOutcome] = field(default_factory=list)

    @property
    def removed(self) -> list[ItemOutcome]:
        return [o for o in self.outcomes if o.status in ("deleted", "dry_run")]


def describe(item: PlexItem) -> str:
    if item.type == "episode":
        return f"{item.grandparent_title} S{(item.parent_index or 0):02d}E{(item.index or 0):02d} {item.title}"
    return item.title


def _key(sel: Selection) -> str:
    return f"{sel.rating_key}:{sel.media_id}"


class Executor:
    def __init__(self, plex: PlexClient, fs: FsGuard, audit: AuditLog, *, dry_run: bool,
                 storage_ok: Callable[[], tuple[bool, str]],
                 on_event: EventFn | None = None, cancelled: Callable[[], bool] | None = None,
                 check_timeout: float | None = None):
        self.plex = plex
        self.fs = fs
        self.audit = audit
        self.dry_run = dry_run
        self.storage_ok = storage_ok
        self.on_event = on_event or (lambda e: None)
        self.cancelled = cancelled or (lambda: False)
        self.check_timeout = check_timeout

    def _step(self, sel: Selection, step: str, state: str, text: str = "") -> None:
        self.on_event({"key": _key(sel), "step": step, "state": state, "text": text})

    def evaluate(self, item: PlexItem, media: PlexMedia) -> tuple[VersionClass, str, list[PartView]]:
        views: list[PartView] = []
        for p in media.parts:
            probe = self.fs.probe(p.file) if p.exists is False else None
            views.append(PartView(p.file, p.exists, p.accessible, probe))
        cls, reason = classify(views)
        return cls, reason, views

    def run(self, req: BatchRequest) -> BatchResult:
        result = BatchResult(batch_id=uuid.uuid4().hex[:12], dry_run=self.dry_run)

        if not req.confirmed:
            result.aborted, result.abort_reason = True, "not confirmed by the user"
            return result

        ok, why = self.storage_ok()
        if not ok:
            result.aborted, result.abort_reason = True, f"storage check failed: {why}"
            return result

        by_item: dict[int, set[int]] = defaultdict(set)
        for s in req.selections:
            by_item[s.rating_key].add(s.media_id)

        # Fresh reads up front so last-version status is known before anything is touched.
        # Plex checks every file of the item (good copies included) through the storage mount here,
        # which can be slow; the step is shown as active so the wait is visible.
        items: dict[int, PlexItem] = {}
        timed_out: set[int] = set()
        sels_of = defaultdict(list)
        for s in req.selections:
            sels_of[s.rating_key].append(s)
        for rk in by_item:
            for s in sels_of[rk]:
                self._step(s, "check", "active", "Waiting for Plex to check the files")
            try:
                items[rk] = self.plex.item(rk, check_files=True, timeout=self.check_timeout)
            except httpx.TimeoutException:
                # Nothing has been changed for this item: leave it alone and carry on with the rest.
                timed_out.add(rk)
                secs = int(self.check_timeout) if self.check_timeout else None
                msg = f"Plex didn't answer{f' within {secs} s' if secs else ''}; left alone"
                for s in sels_of[rk]:
                    self.audit.record(AuditEntry(batch_id=result.batch_id, dry_run=self.dry_run, actor=req.actor,
                                                 item_title=str(rk), rating_key=s.rating_key, media_id=s.media_id,
                                                 plex_result=f"skipped: {msg}"))
                    self._step(s, "check", "skipped", msg)
                    result.outcomes.append(ItemOutcome(s, "skipped", None, msg, None, timed_out=True))
            except Exception as e:  # noqa: BLE001 - any other read failure aborts the whole batch
                result.aborted, result.abort_reason = True, f"cannot read item {rk} from Plex: {e}"
                return result

        last_version_items = {rk for rk, ids in by_item.items()
                              if rk in items and {m.media_id for m in items[rk].media} <= ids}
        uncovered = {rk for rk in last_version_items
                     if not self._covered(items[rk], req.covered_by.get(rk) or req.covered_by.get(str(rk)) or [],
                                          last_version_items)}
        if uncovered and not req.acknowledge_last_versions:
            result.aborted, result.abort_reason = True, (
                f"{len(uncovered)} item(s) would leave Plex; acknowledgement required")
            return result

        for sel in req.selections:
            if sel.rating_key in timed_out:
                continue
            if self.cancelled():
                result.aborted, result.abort_reason = True, "stopped by user"
                break
            outcome = self._one(result.batch_id, req.actor, items[sel.rating_key], sel)
            outcome.last_version = sel.rating_key in last_version_items
            result.outcomes.append(outcome)
            if outcome.status == "error":
                result.aborted, result.abort_reason = True, outcome.message
                break
        return result

    def _covered(self, item: PlexItem, siblings, leaving: set) -> bool:
        """True if one of `siblings` is, right now, another entry of the same movie/show in the same
        library (same plex:// guid) that keeps a version that plays and isn't itself being emptied."""
        if not item.guid or not str(item.guid).startswith("plex://"):
            return False
        for sib in siblings:
            try:
                sib = int(sib)
            except (TypeError, ValueError):
                continue
            if sib == item.rating_key or sib in leaving:
                continue
            try:
                other = self.plex.item(sib, check_files=True, timeout=self.check_timeout)
            except Exception:  # noqa: BLE001 - can't verify: not covered
                continue
            if other.guid != item.guid or other.library_section_id != item.library_section_id:
                continue
            if any(self.evaluate(other, m)[0] is VersionClass.AVAILABLE for m in other.media):
                return True
        return False

    def _one(self, batch_id: str, actor: str | None, item: PlexItem, sel: Selection) -> ItemOutcome:
        entry = AuditEntry(batch_id=batch_id, dry_run=self.dry_run, actor=actor, item_title=describe(item),
                           library=item.library_section_title or str(item.library_section_id),
                           rating_key=sel.rating_key, media_id=sel.media_id)
        self._step(sel, "check", "active", "Confirming the file is gone")
        media = next((m for m in item.media if m.media_id == sel.media_id), None)
        if media is None:
            entry.plex_result = "skipped: version no longer exists"
            self.audit.record(entry)
            self._step(sel, "check", "skipped", "Already removed")
            return ItemOutcome(sel, "skipped", None, entry.plex_result, item)

        cls, reason, views = self.evaluate(item, media)
        entry.classification = cls.value
        entry.version = version_label(media)
        entry.part_paths = [v.plex_path for v in views]
        entry.link_targets = [v.probe.link_target for v in views if v.probe and v.probe.link_target]
        if not cls.deletable:
            entry.plex_result = f"skipped: {reason}"
            self.audit.record(entry)
            self._step(sel, "check", "skipped", f"Left alone: {reason}")
            return ItemOutcome(sel, "skipped", cls.value, reason, item)
        self._step(sel, "check", "done", "File confirmed missing")

        try:
            disk_msgs = []
            dangling = [v for v in views if v.probe and v.probe.state is DiskState.DANGLING_LINK]
            if dangling:
                self._step(sel, "unlink", "active", "Removing broken link")
            for v in dangling:
                ok, msg = self.fs.unlink_dangling(v.plex_path, self.dry_run)
                disk_msgs.append(msg)
                if not ok:
                    entry.disk_action = "; ".join(disk_msgs)
                    self._step(sel, "unlink", "error", msg)
                    return self._fail(entry, sel, cls, f"disk step refused: {msg}", item)
            entry.disk_action = "; ".join(disk_msgs) or "none"
            self._step(sel, "unlink", "done",
                       ("Would remove broken link" if self.dry_run else "Broken link removed")
                       if dangling else "No link on disk")

            self._step(sel, "plex", "active", "Clearing from Plex")
            if self.dry_run:
                entry.plex_result = f"DRY: would DELETE media {sel.media_id} of {sel.rating_key}"
                self.audit.record(entry)
                self._step(sel, "plex", "done", "Would clear from Plex")
                return ItemOutcome(sel, "dry_run", cls.value, entry.plex_result, item)

            try:
                status = self.plex.delete_media_version(sel.rating_key, sel.media_id)
            except httpx.TimeoutException:
                status = self._verify_after_timeout(sel)
                if status is None:
                    self._step(sel, "plex", "error", "Plex didn't answer and the file is still listed")
                    return self._fail(entry, sel, cls, "Plex didn't answer the removal and still lists the file", item)
                entry.plex_result = "deleted (confirmed after Plex was slow to answer)"
            entry.http_status = status
            if status not in (200, 204):
                self._step(sel, "plex", "error", f"Plex answered HTTP {status}")
                return self._fail(entry, sel, cls, f"Plex delete returned HTTP {status}", item)
            entry.plex_result = entry.plex_result or "deleted"
            self.audit.record(entry)
            self._step(sel, "plex", "done", "Cleared from Plex")
            return ItemOutcome(sel, "deleted", cls.value, "deleted", item)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
            self._step(sel, "plex" if entry.disk_action else "unlink", "error", msg)
            return self._fail(entry, sel, cls, msg, item)

    def _verify_after_timeout(self, sel: Selection) -> int | None:
        """The DELETE timed out, which doesn't mean Plex didn't do it. Ask again (no file check).
        Returns 200 when the version is gone, None when it is still listed or Plex can't say."""
        self._step(sel, "plex", "active", "Plex is slow to answer; checking whether it was cleared")
        for _ in range(3):
            try:
                it = self.plex.item(sel.rating_key, check_files=False)
            except LookupError:
                return 200                    # item gone: its last version was removed
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    return 200
                return None
            except httpx.TimeoutException:
                time.sleep(2)
                continue
            return 200 if all(m.media_id != sel.media_id for m in it.media) else None
        return None

    def _fail(self, entry: AuditEntry, sel: Selection, cls: VersionClass, msg: str,
              item: PlexItem | None) -> ItemOutcome:
        entry.error = msg
        entry.plex_result = entry.plex_result or "error"
        self.audit.record(entry)
        return ItemOutcome(sel, "error", cls.value, msg, item)
