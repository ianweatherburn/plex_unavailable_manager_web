"""Combine Plex's view (checkFiles) with the disk probe into one verdict per Media version."""
from __future__ import annotations

import enum
from dataclasses import dataclass

from .fs_guard import DiskProbe, DiskState


class VersionClass(str, enum.Enum):
    AVAILABLE = "available"          # never touched
    BROKEN_LINK = "broken_link"      # unlink dangling link(s), then delete Plex record
    GONE = "gone"                    # delete Plex record only
    CONTRADICTION = "contradiction"  # Plex says missing, disk has something live
    INACCESSIBLE = "inaccessible"    # exists but Plex cannot read it
    MIXED = "mixed"                  # some parts present, some missing
    UNVERIFIABLE = "unverifiable"    # cannot map / outside roots / storage or index failure
    UNVERIFIED = "unverified"        # no checkFiles data

    @property
    def deletable(self) -> bool:
        return self in (VersionClass.BROKEN_LINK, VersionClass.GONE)


@dataclass(frozen=True)
class PartView:
    plex_path: str
    exists: bool | None       # None when checkFiles data absent
    accessible: bool | None
    probe: DiskProbe | None   # None for available parts (not probed)


_BLOCKING_DISK = {
    DiskState.LIVE_LINK: VersionClass.CONTRADICTION,
    DiskState.REGULAR_FILE: VersionClass.CONTRADICTION,
    DiskState.DIRECTORY: VersionClass.CONTRADICTION,
    DiskState.OTHER: VersionClass.CONTRADICTION,
    DiskState.UNMAPPABLE: VersionClass.UNVERIFIABLE,
    DiskState.OUTSIDE_ROOTS: VersionClass.UNVERIFIABLE,
    DiskState.ROOT_UNREADABLE: VersionClass.UNVERIFIABLE,
    DiskState.UNKNOWN: VersionClass.UNVERIFIABLE,
}


def classify(parts: list[PartView]) -> tuple[VersionClass, str]:
    if not parts:
        return VersionClass.UNVERIFIED, "version has no parts"
    if any(p.exists is None for p in parts):
        return VersionClass.UNVERIFIED, "Plex returned no file-check data"

    present = [p for p in parts if p.exists]
    missing = [p for p in parts if not p.exists]

    if present and missing:
        return VersionClass.MIXED, f"{len(present)} part(s) present, {len(missing)} missing"
    if present:
        if any(p.accessible is False for p in present):
            return VersionClass.INACCESSIBLE, "file exists but Plex cannot read it"
        return VersionClass.AVAILABLE, "all parts present"

    # Every part missing according to Plex: the disk must agree, part by part.
    states: list[DiskState] = []
    for p in missing:
        if p.probe is None:
            return VersionClass.UNVERIFIABLE, f"no disk probe for {p.plex_path}"
        blocked = _BLOCKING_DISK.get(p.probe.state)
        if blocked:
            return blocked, f"{p.plex_path}: {p.probe.state.value}" + (
                f" ({p.probe.detail})" if p.probe.detail else "")
        states.append(p.probe.state)

    if DiskState.DANGLING_LINK in states:
        return VersionClass.BROKEN_LINK, "symlink target missing"
    return VersionClass.GONE, "file absent on disk"


def classify_from_disk(probes: list[DiskProbe]) -> tuple[VersionClass, str]:
    """Verdict from the disk alone (used for the fast on-request check; no Plex checkFiles).

    The executor repeats the full Plex + disk classification immediately before acting, so a
    version shown here as removable is re-verified before anything is touched.
    """
    if not probes:
        return VersionClass.UNVERIFIED, "version has no files"
    blocked = [p for p in probes if p.state in (DiskState.UNMAPPABLE, DiskState.OUTSIDE_ROOTS,
                                                 DiskState.ROOT_UNREADABLE, DiskState.UNKNOWN,
                                                 DiskState.DIRECTORY, DiskState.OTHER)]
    if blocked:
        p = blocked[0]
        return VersionClass.UNVERIFIABLE, f"{p.state.value}" + (f" ({p.detail})" if p.detail else "")
    present = [p for p in probes if p.state in (DiskState.LIVE_LINK, DiskState.REGULAR_FILE)]
    missing = [p for p in probes if p.state in (DiskState.DANGLING_LINK, DiskState.ABSENT)]
    if present and missing:
        return VersionClass.MIXED, f"{len(present)} part(s) present, {len(missing)} missing"
    if present:
        return VersionClass.AVAILABLE, "all parts present"
    if any(p.state is DiskState.DANGLING_LINK for p in missing):
        return VersionClass.BROKEN_LINK, "symlink target missing"
    return VersionClass.GONE, "file absent on disk"
