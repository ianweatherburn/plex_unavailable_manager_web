"""Plex Media Server client with a transport-level allowlist.

Every request passes through `_guard`. Only GET is allowed, plus exactly one destructive call shape:
    DELETE /library/metadata/{ratingKey}/media/{mediaId}
Item-level deletes (DELETE /library/metadata/{ratingKey}) and anything else are rejected before they leave
the process, regardless of which code path issued them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx

MEDIA_DELETE_PATH = re.compile(r"^/library/metadata/(\d+)/media/(\d+)$")
IMAGE_PATH = re.compile(r"^/library/metadata/\d+/(thumb|art|banner|clearLogo)/\d+$")


class ForbiddenPlexRequest(RuntimeError):
    pass


def _guard(request: httpx.Request) -> None:
    method = request.method.upper()
    path = request.url.path
    if method == "GET":
        return
    if method == "DELETE" and MEDIA_DELETE_PATH.match(path):
        return
    raise ForbiddenPlexRequest(f"blocked {method} {path}")


def _as_bool(v: Any) -> bool | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true")
    return None


@dataclass(frozen=True)
class PlexPart:
    part_id: int
    file: str
    size: int | None
    exists: bool | None
    accessible: bool | None


@dataclass(frozen=True)
class PlexMedia:
    media_id: int
    parts: list[PlexPart]
    video_resolution: str | None = None
    container: str | None = None
    bitrate: int | None = None


@dataclass(frozen=True)
class PlexItem:
    rating_key: int
    type: str
    title: str
    grandparent_title: str | None
    grandparent_rating_key: int | None
    parent_index: int | None
    index: int | None
    library_section_id: int | None
    library_section_title: str | None
    media: list[PlexMedia]
    year: int | None = None
    thumb: str | None = None
    art: str | None = None
    guid: str | None = None              # Plex's match id (plex://movie/…): shared by editions/duplicates
    grandparent_guid: str | None = None  # episodes: the show's guid


def _with_section(meta: dict[str, Any], container: dict[str, Any]) -> dict[str, Any]:
    """Plex often reports the library only on the MediaContainer (e.g. allLeaves): copy it down."""
    out = dict(meta)
    for k in ("librarySectionTitle", "librarySectionID"):
        if out.get(k) is None and container.get(k) is not None:
            out[k] = container[k]
    return out


def parse_item(meta: dict[str, Any]) -> PlexItem:
    media = []
    for m in meta.get("Media", []) or []:
        parts = [PlexPart(part_id=int(p["id"]), file=p.get("file", ""), size=p.get("size"),
                          exists=_as_bool(p.get("exists")), accessible=_as_bool(p.get("accessible")))
                 for p in m.get("Part", []) or []]
        media.append(PlexMedia(media_id=int(m["id"]), parts=parts, video_resolution=m.get("videoResolution"),
                               container=m.get("container"), bitrate=m.get("bitrate")))
    return PlexItem(
        rating_key=int(meta["ratingKey"]), type=meta.get("type", ""), title=meta.get("title", ""),
        grandparent_title=meta.get("grandparentTitle"),
        grandparent_rating_key=int(meta["grandparentRatingKey"]) if meta.get("grandparentRatingKey") else None,
        parent_index=meta.get("parentIndex"), index=meta.get("index"),
        library_section_id=meta.get("librarySectionID"), library_section_title=meta.get("librarySectionTitle"),
        media=media, year=meta.get("year"), thumb=meta.get("thumb"), art=meta.get("art"),
        guid=meta.get("guid"), grandparent_guid=meta.get("grandparentGuid"))


class PlexClient:
    def __init__(self, base_url: str, token: str, client_identifier: str,
                 transport: httpx.BaseTransport | None = None, timeout: float = 60,
                 product: str = "Plex Unavailable Manager", identity: dict[str, str] | None = None):
        headers = {"X-Plex-Client-Identifier": client_identifier, "X-Plex-Product": product,
                   "X-Plex-Device-Name": product}
        headers.update(identity or {})
        headers.update({"Accept": "application/json", "X-Plex-Token": token})
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
            headers=headers,
            event_hooks={"request": [_guard]})

    def close(self) -> None:
        self._http.close()

    def _get(self, path: str, _timeout: float | None = None, **params: Any) -> dict[str, Any]:
        r = (self._http.get(path, params=params, timeout=_timeout) if _timeout
             else self._http.get(path, params=params))
        r.raise_for_status()
        return r.json().get("MediaContainer", {})

    def libraries(self) -> list[dict[str, Any]]:
        return self._get("/library/sections").get("Directory", [])

    def item(self, rating_key: int, check_files: bool = True, timeout: float | None = None) -> PlexItem:
        params = {"checkFiles": 1} if check_files else {}
        mc = self._get(f"/library/metadata/{int(rating_key)}", _timeout=timeout, **params)
        meta = (mc.get("Metadata") or [None])[0]
        if meta is None:
            raise LookupError(f"rating key {rating_key} not found")
        return parse_item(_with_section(meta, mc))

    def children(self, rating_key: int) -> list[dict[str, Any]]:
        return self._get(f"/library/metadata/{int(rating_key)}/children").get("Metadata", [])

    def all_leaves(self, rating_key: int) -> list[PlexItem]:
        """Every episode of a show (or season) with Media/Part paths, in ONE request, no checkFiles."""
        mc = self._get(f"/library/metadata/{int(rating_key)}/allLeaves")
        return [parse_item(_with_section(m, mc)) for m in mc.get("Metadata", []) or []]

    def image(self, src: str, width: int, height: int) -> tuple[bytes, str]:
        """Transcoded poster/still for an allow-listed Plex image path. Token never leaves the server."""
        if not IMAGE_PATH.match(src):
            raise ForbiddenPlexRequest(f"image path not allowed: {src}")
        r = self._http.get("/photo/:/transcode", params={
            "url": src, "width": int(width), "height": int(height), "minSize": 1, "upscale": 1})
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "image/jpeg")

    def section_page(self, section_id: int, item_type: int, start: int, size: int) -> tuple[list[dict[str, Any]], int]:
        """One page of a library listing (1=movie, 2=show, 4=episode) with Media/Part paths, no checkFiles.
        Returns (raw metadata dicts with the library copied down, total item count)."""
        mc = self._get(f"/library/sections/{int(section_id)}/all", type=int(item_type), includeGuids=1,
                       **{"X-Plex-Container-Start": int(start), "X-Plex-Container-Size": int(size)})
        items = [_with_section(m, mc) for m in mc.get("Metadata", []) or []]
        total = mc.get("totalSize", mc.get("size", len(items)))
        return items, int(total or 0)

    def same_guid(self, section_id: int, guid: str, item_type: int) -> list[int]:
        """Rating keys of every entry in one library matched to the same Plex guid (e.g. the editions
        Plex keeps as separate entries). Only plex:// guids are used: local/unmatched ids are unique."""
        if not section_id or not guid or not str(guid).startswith("plex://"):
            return []
        mc = self._get(f"/library/sections/{int(section_id)}/all", type=int(item_type), guid=guid)
        return [int(m["ratingKey"]) for m in mc.get("Metadata", []) or [] if m.get("guid") == guid]

    def search(self, section_id: int, title: str) -> list[dict[str, Any]]:
        return self._get(f"/library/sections/{int(section_id)}/all", title=title).get("Metadata", [])

    def delete_media_version(self, rating_key: int, media_id: int) -> int:
        """The only destructive Plex call. Returns HTTP status."""
        r = self._http.delete(f"/library/metadata/{int(rating_key)}/media/{int(media_id)}")
        return r.status_code
