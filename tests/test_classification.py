import pytest

from core.safety.classification import PartView, VersionClass, classify
from core.safety.fs_guard import DiskProbe, DiskState


def pv(exists, accessible=True, state=None):
    probe = DiskProbe("/p", "/p", state) if state else None
    return PartView("/p", exists, accessible, probe)


@pytest.mark.parametrize("parts,expected", [
    ([pv(True)], VersionClass.AVAILABLE),
    ([pv(True, accessible=False)], VersionClass.INACCESSIBLE),
    ([pv(True), pv(False, state=DiskState.DANGLING_LINK)], VersionClass.MIXED),
    ([pv(False, state=DiskState.DANGLING_LINK)], VersionClass.BROKEN_LINK),
    ([pv(False, state=DiskState.ABSENT)], VersionClass.GONE),
    ([pv(False, state=DiskState.DANGLING_LINK), pv(False, state=DiskState.ABSENT)], VersionClass.BROKEN_LINK),
    ([pv(False, state=DiskState.REGULAR_FILE)], VersionClass.CONTRADICTION),
    ([pv(False, state=DiskState.LIVE_LINK)], VersionClass.CONTRADICTION),
    ([pv(False, state=DiskState.DIRECTORY)], VersionClass.CONTRADICTION),
    ([pv(False, state=DiskState.UNMAPPABLE)], VersionClass.UNVERIFIABLE),
    ([pv(False, state=DiskState.OUTSIDE_ROOTS)], VersionClass.UNVERIFIABLE),
    ([pv(False, state=DiskState.ROOT_UNREADABLE)], VersionClass.UNVERIFIABLE),
    ([pv(False, state=DiskState.UNKNOWN)], VersionClass.UNVERIFIABLE),
    ([pv(False)], VersionClass.UNVERIFIABLE),
    ([pv(None)], VersionClass.UNVERIFIED),
    ([], VersionClass.UNVERIFIED),
    ([pv(False, state=DiskState.DANGLING_LINK), pv(False, state=DiskState.REGULAR_FILE)],
     VersionClass.CONTRADICTION),
])
def test_truth_table(parts, expected):
    cls, _ = classify(parts)
    assert cls is expected
    assert cls.deletable == (expected in (VersionClass.BROKEN_LINK, VersionClass.GONE))
