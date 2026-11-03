import json
import os

import httpx
import pytest

from core.safety.audit import AuditLog
from core.safety.fs_guard import FsGuard, PathMapper
from core.safety.plex_guard import PlexClient
from core.safety.target_index import SetTargetIndex

TARGET_PREFIX = "/mnt/remote/nzbdav"


class FakePlex:
    """In-memory Plex: items keyed by rating key; records every request."""

    def __init__(self):
        self.items: dict[int, dict] = {}
        self.requests: list[tuple[str, str]] = []
        self.delete_status = 200
        self.section_titles = {1: "Shows", 2: "Movies", 3: "Shows 4K"}
        self.listing_has_media = True
        self.timeout_when = None      # callable(request) -> bool: simulate Plex not answering

    def add_show(self, rk, title="Show", library="Shows"):
        self.items[rk] = {"ratingKey": str(rk), "type": "show", "title": title, "year": 2021,
                          "thumb": f"/library/metadata/{rk}/thumb/1", "librarySectionTitle": library}

    def add_movie(self, rk, media, title="Movie", library="Movies", guid=None):
        self.items[rk] = {"ratingKey": str(rk), "type": "movie", "title": title, "year": 2020,
                          "librarySectionTitle": library, "librarySectionID": self._sid(library), "Media": media,
                          **({"guid": guid} if guid else {})}

    def _sid(self, library):
        return next((k for k, v in self.section_titles.items() if v == library), None)

    def add_episode(self, rk, media, show=None, season=1, index=None, library="Shows"):
        self.items[rk] = {"ratingKey": str(rk), "type": "episode", "title": f"Ep{rk}",
                          "grandparentTitle": "Show", "parentIndex": season, "index": rk if index is None else index,
                          "grandparentRatingKey": str(show) if show else None,
                          "librarySectionID": 2, "librarySectionTitle": library, "Media": media}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if self.timeout_when and self.timeout_when(request):
            if request.method == "DELETE" and getattr(self, "delete_then_timeout", False):
                rk, mid = int(request.url.path.split("/")[3]), int(request.url.path.split("/")[5])
                self.items[rk]["Media"] = [m for m in self.items[rk]["Media"] if int(m["id"]) != mid]
            raise httpx.ReadTimeout("timed out", request=request)
        parts = request.url.path.strip("/").split("/")
        if request.method == "GET" and parts[:2] == ["library", "sections"] and len(parts) == 4 and parts[3] == "all":
            q = request.url.params
            want = {"1": "movie", "2": "show", "4": "episode"}[q.get("type")]
            lib = self.section_titles[int(parts[2])]
            items = [m for m in self.items.values() if m["type"] == want and m.get("librarySectionTitle") == lib
                     and (q.get("guid") is None or m.get("guid") == q.get("guid"))]
            start, size = int(q.get("X-Plex-Container-Start", 0)), int(q.get("X-Plex-Container-Size", 50))
            page = [{k: v for k, v in m.items() if k != "librarySectionTitle"} for m in items[start:start + size]]
            if not self.listing_has_media:
                page = [{k: v for k, v in m.items() if k != "Media"} for m in page]
            return httpx.Response(200, json={"MediaContainer": {"librarySectionTitle": lib, "totalSize": len(items),
                                                                 "size": len(page), "Metadata": page}})
        if request.method == "GET" and len(parts) == 4 and parts[3] == "allLeaves":
            show = parts[2]
            eps = [m for m in self.items.values() if m.get("grandparentRatingKey") == show]
            # Plex never reports exists/accessible without checkFiles
            # Like real Plex: no exists/accessible without checkFiles, and the library is reported
            # once on the container, not on each episode.
            stripped = [{**{k: v for k, v in e.items() if k not in ("librarySectionTitle", "librarySectionID")},
                         "Media": [{**m, "Part": [{k: v for k, v in p.items() if k not in ("exists", "accessible")}
                                                  for p in m["Part"]]} for m in e["Media"]]} for e in eps]
            lib = eps[0].get("librarySectionTitle") if eps else None
            return httpx.Response(200, json={"MediaContainer": {"librarySectionTitle": lib, "Metadata": stripped}})
        if request.method == "GET" and parts[:2] == ["library", "metadata"] and len(parts) == 3:
            meta = self.items.get(int(parts[2]))
            if meta is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"MediaContainer": {"Metadata": [meta]}})
        if request.method == "DELETE" and len(parts) == 5:
            rk, mid = int(parts[2]), int(parts[4])
            meta = self.items[rk]
            meta["Media"] = [m for m in meta["Media"] if int(m["id"]) != mid]
            return httpx.Response(self.delete_status)
        return httpx.Response(400)

    @property
    def deletes(self):
        return [r for r in self.requests if r[0] == "DELETE"]


def media(mid, *parts):
    return {"id": mid, "Part": [{"id": mid * 10 + i, "file": f, "exists": ex, "accessible": ac}
                                for i, (f, ex, ac) in enumerate(parts)]}


@pytest.fixture
def lib(tmp_path):
    """A library root with helpers to create symlinks/files. Targets live in a fake index, not on disk."""
    root = tmp_path / "plex" / "shows"
    root.mkdir(parents=True)

    class Lib:
        path = str(root)
        live_targets: set[str] = set()

        def link(self, name, target_rel, alive):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            target = f"{TARGET_PREFIX}/{target_rel}"
            os.symlink(target, p)
            if alive:
                self.live_targets.add(target)
            return str(p)

        def file(self, name):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"real media")
            return str(p)

        def guard(self):
            return FsGuard([str(root)], PathMapper([]), SetTargetIndex(self.live_targets))

    return Lib()


@pytest.fixture
def fake_plex():
    return FakePlex()


@pytest.fixture
def plex_client(fake_plex):
    return PlexClient("http://plex:32400", "tok", "test", transport=httpx.MockTransport(fake_plex.handler))


@pytest.fixture
def audit(tmp_path):
    return AuditLog(str(tmp_path / "audit.db"))
