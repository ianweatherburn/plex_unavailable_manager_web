"""Plex should see one named, stable device, not the container hostname / MAC-derived id."""
import httpx

from core.plex_handler import PLEX_PRODUCT, _stable_client_id, apply_plexapi_identity, identity_headers
from core.safety.plex_guard import PlexClient


def test_plexapi_base_headers_overridden_in_place():
    import plexapi
    import plexapi.server as srv
    apply_plexapi_identity(identity_headers("Plex Unavailable Manager", "9.9"))
    for h in (plexapi.BASE_HEADERS, srv.BASE_HEADERS):      # same dict object everywhere
        assert h["X-Plex-Device-Name"] == "Plex Unavailable Manager"
        assert h["X-Plex-Client-Identifier"] == _stable_client_id(PLEX_PRODUCT)
        assert h["X-Plex-Product"] == PLEX_PRODUCT


def test_guarded_client_sends_identity():
    seen = {}

    def handler(req):
        seen.update(req.headers)
        return httpx.Response(200, json={"MediaContainer": {}})
    c = PlexClient("http://plex", "tok", _stable_client_id(PLEX_PRODUCT), transport=httpx.MockTransport(handler),
                   identity=identity_headers("Plex Unavailable Manager", "9.9"))
    c.libraries()
    assert seen["x-plex-device-name"] == "Plex Unavailable Manager"
    assert seen["x-plex-client-identifier"] == _stable_client_id(PLEX_PRODUCT)
    assert seen["x-plex-token"] == "tok" and seen["accept"] == "application/json"
