"""Link-target stores: where the Plex library symlinks point, and how to tell if a target still exists.

A library can link into several stores at once, e.g.

    /mnt/remote/nzbdav           InfiniDysk 2.x  -> its admin API (GET only), no mount access
                                 (InfiniDysk 1.x -> its database, read-only)
    /mnt/remote/torbox/torrents  Torbox          -> WebDAV listing of that torrent's folder
    /mnt/remote/realdebrid       Zurg/Real-Debrid -> retired (gone), or WebDAV when it's back
    /media/videos                local disk      -> folder listing

StoreRouter sends each target to the store with the longest matching prefix. Safety rules:

* a target under no configured store raises TargetIndexError (blocked, "Can't verify");
* a store whose health check fails (unreachable, empty, untrusted DB) raises for all its targets, so an
  outage never looks like "everything is gone";
* a retired store answers "absent" with no lookup (opt-in, for services that no longer exist);
* the fresh Plex check before every removal still has to agree, and nothing under any store is ever
  written (all prefixes are protected paths).

A router is created per check / batch / scan; health is evaluated once per router.
"""
from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass, field
from typing import Any

from .fs_guard import UnsafeConfiguration
from .target_index import (InfiniDyskApiIndex, InfiniDyskDbIndex, ScandirIndex, TargetIndexError, WebDavIndex)

logger = logging.getLogger(__name__)

SOURCES = ("infinidysk_api", "infinidysk_db", "webdav", "scandir", "retired")


def _norm(p: str) -> str:
    return posixpath.normpath(p)


@dataclass
class StoreSpec:
    name: str
    prefix: str
    source: str
    url: str = ""                 # webdav: URL of the folder that `prefix` is mounted from; infinidysk_api: server URL
    user: str = ""
    password: str = ""
    path: str = ""                # scandir: where `prefix` is visible inside the container (default: prefix)
    db: str = ""                  # infinidysk_db: db file or appdata dir
    api_key: str = field(default="", repr=False)   # infinidysk_api: admin API key (secret)
    min_items: int = 100
    max_missing_pct: float = 20.0  # Health scan warns when more than this share of the store's links look missing
    display: str = ""             # optional STORE_<NAME>_LABEL

    @property
    def retired(self) -> bool:
        return self.source == "retired"

    KNOWN = {"nzbdav": "InfiniDysk", "infinidysk": "InfiniDysk", "torbox": "Torbox", "realdebrid": "Real-Debrid",
             "real_debrid": "Real-Debrid", "zurg": "Zurg", "local": "Local disk", "retired": "Retired store"}

    def label(self) -> str:
        if self.display:
            return self.display
        return self.KNOWN.get(self.name.lower()) or (self.name.replace("_", " ").title() if self.name.islower() else self.name)


def validate_specs(specs: list[StoreSpec]) -> list[str]:
    errors = []
    seen = set()
    for s in specs:
        if s.name in seen:
            errors.append(f"store {s.name} is listed twice")
        seen.add(s.name)
        p = _norm(s.prefix or "")
        if not s.prefix or not posixpath.isabs(p) or p == "/":
            errors.append(f"store {s.name}: PREFIX must be an absolute folder (not /), got {s.prefix!r}")
        if s.source not in SOURCES:
            errors.append(f"store {s.name}: SOURCE must be one of {', '.join(SOURCES)}, got {s.source!r}")
        if s.source == "webdav" and not s.url:
            errors.append(f"store {s.name}: SOURCE=webdav needs URL")
        if s.source == "infinidysk_api" and not s.url:
            errors.append(f"store {s.name}: SOURCE=infinidysk_api needs URL (or INFINIDYSK_URL)")
        if s.source == "infinidysk_api" and not s.api_key:
            errors.append(f"store {s.name}: SOURCE=infinidysk_api needs API_KEY (or INFINIDYSK_API_KEY)")
        if s.source == "infinidysk_db" and not s.db:
            errors.append(f"store {s.name}: SOURCE=infinidysk_db needs DB (or INFINIDYSK_DB)")
    for i, a in enumerate(specs):
        for b in specs[i + 1:]:
            pa, pb = _norm(a.prefix or "/"), _norm(b.prefix or "/")
            if pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                errors.append(f"stores {a.name} and {b.name} overlap ({pa} / {pb})")
    return errors


@dataclass
class Store:
    spec: StoreSpec
    index: Any = None             # None for retired
    _health: tuple[bool, str] | None = field(default=None, repr=False)

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def prefix(self) -> str:
        return _norm(self.spec.prefix)

    def health(self, fresh: bool = False) -> tuple[bool, str]:
        if self._health is None or fresh:
            self._health = self._check()
        return self._health

    def _check(self) -> tuple[bool, str]:
        if self.spec.retired:
            return True, ""
        idx = self.index
        if isinstance(idx, InfiniDyskDbIndex):
            try:
                idx.ensure_trustworthy()
                return True, ""
            except TargetIndexError as e:
                try:                       # 3.6.1 behaviour: a full read can still work
                    idx.load()
                    return True, ""
                except TargetIndexError as e2:
                    return False, f"{e2} (direct lookup also failed: {e})"
        try:
            return idx.health()
        except Exception as e:  # noqa: BLE001 - any failure means "can't trust its answers"
            return False, f"{type(e).__name__}: {e}"


def build_store(spec: StoreSpec) -> Store:
    if spec.source == "retired":
        return Store(spec)
    if spec.source == "infinidysk_api":
        return Store(spec, InfiniDyskApiIndex(spec.url, spec.prefix, spec.api_key, min_expected=spec.min_items))
    if spec.source == "infinidysk_db":
        return Store(spec, InfiniDyskDbIndex(spec.db, spec.prefix, min_expected=spec.min_items))
    if spec.source == "webdav":
        auth = (spec.user, spec.password) if spec.user else None
        return Store(spec, WebDavIndex(spec.url, spec.prefix, auth=auth))
    if spec.source == "scandir":
        return Store(spec, ScandirIndex(spec.prefix, spec.path or spec.prefix))
    raise UnsafeConfiguration(f"store {spec.name}: unknown source {spec.source}")


class StoreRouter:
    """TargetIndex over several stores (see module docstring)."""

    def __init__(self, stores: list[Store]):
        errors = validate_specs([s.spec for s in stores])
        if errors:
            raise UnsafeConfiguration("; ".join(errors))
        self.stores = sorted(stores, key=lambda s: len(s.prefix), reverse=True)

    @classmethod
    def from_specs(cls, specs: list[StoreSpec]) -> "StoreRouter":
        return cls([build_store(s) for s in specs])

    def store_for(self, target: str) -> Store | None:
        t = _norm(target)
        return next((s for s in self.stores if t == s.prefix or t.startswith(s.prefix + "/")), None)

    def store_name(self, target: str) -> str | None:
        s = self.store_for(target)
        return s.name if s else None

    def _route(self, target: str) -> Store:
        s = self.store_for(target)
        if s is None:
            raise TargetIndexError(f"target {target} is not under any configured store "
                                   f"({', '.join(x.prefix for x in self.stores)})")
        ok, why = s.health()
        if not ok:
            raise TargetIndexError(f"{s.spec.label()} can't be checked right now: {why}")
        return s

    def exists(self, target: str) -> bool:
        s = self._route(target)
        return False if s.spec.retired else s.index.exists(target)

    def confirm_absent(self, target: str) -> bool:
        s = self._route(target)
        return True if s.spec.retired else s.index.confirm_absent(target)

    # ── bulk helpers (Health scan) ──
    def load(self, on_progress=None) -> None:
        """Read InfiniDysk stores (DB or API) in full (thousands of lookups follow). Unhealthy stores
        are skipped: their targets will raise when asked. on_progress(label, phase, done, total)
        reports each step (done/total are None while there is nothing to count)."""
        for s in self.stores:
            if not isinstance(s.index, (InfiniDyskDbIndex, InfiniDyskApiIndex)) or s.index.loaded:
                continue
            label = s.spec.label()
            if on_progress:
                on_progress(label, f"Connecting to {label}", None, None)
            if not s.health()[0]:
                if on_progress:
                    on_progress(label, f"{label} can't be checked: {s.health()[1]}", None, None)
                continue
            try:
                if isinstance(s.index, InfiniDyskApiIndex):
                    s.index.load(on_progress=(lambda d, t, label=label: on_progress(
                        label, f"Reading {label}'s file list", d, t)) if on_progress else None)
                else:
                    if on_progress:
                        on_progress(label, f"Reading {label}'s database", None, None)
                    s.index.load()
            except TargetIndexError as e:
                s._health = (False, str(e))
                if on_progress:
                    on_progress(label, f"{label} can't be checked: {e}", None, None)
                continue
            if on_progress:
                n = len(s.index._ids or ())
                on_progress(label, None, n, n)

    def prefetch(self, targets) -> None:
        by_store: dict[str, list[str]] = {}
        for t in targets:
            s = self.store_for(t)
            if s and not s.spec.retired and hasattr(s.index, "prefetch") and s.health()[0]:
                by_store.setdefault(s.name, []).append(t)
        for s in self.stores:
            if s.name in by_store:
                s.index.prefetch(by_store[s.name])

    def status(self) -> list[dict]:
        out = []
        for s in sorted(self.stores, key=lambda x: x.prefix):
            ok, why = s.health()
            out.append({"name": s.name, "label": s.spec.label(), "prefix": s.prefix, "source": s.spec.source,
                        "url": s.spec.url or None, "ok": ok, "detail": why,
                        "max_missing_pct": s.spec.max_missing_pct})
        return out
