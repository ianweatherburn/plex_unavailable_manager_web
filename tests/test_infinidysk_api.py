"""InfiniDysk 2.x admin API index: existence answers, refusals, bulk load, and config wiring."""
import httpx
import pytest

from core.safety.stores import StoreRouter, StoreSpec, build_store
from core.safety.target_index import InfiniDyskApiIndex, TargetIndexError

M = "/mnt/remote/nzbdav"
URL = "http://infinidysk:3000"
LIVE = "998da719-d98e-4ecd-bc11-f59932a64834"
GONE = "4e36108b-1b55-4a9d-95cd-e93d80b06b86"
HIDDEN = "c08eafd2-89ce-4903-851e-3d4819c147d7"


def ids(g):
    return f"{M}/.ids/{g[0]}/{g[1]}/{g[2]}/{g[3]}/{g[4]}/{g}"


class FakeApi:
    def __init__(self, n_files=150, key="k", up=True, total_drift=0):
        self.key, self.up, self.requests, self.total_drift = key, up, [], total_drift
        self.files = [{"name": f"f{i}.mkv", "path": f"/content/shows/rel{i}/f{i}.mkv", "kind": "file",
                       "encrypted": False, "item_id": f"{i:08d}-0000-4000-8000-000000000000".upper()}
                      for i in range(n_files)]
        self.files.append({"name": "e.mkv", "path": "/content/shows/Rel/e.mkv", "kind": "file",
                           "encrypted": False, "item_id": LIVE.upper()})
        self.hidden = [{"name": "h.mkv", "path": "/content/shows/H/h.mkv", "kind": "file",
                        "encrypted": False, "item_id": HIDDEN, "state": "hidden"}]

    def handler(self, req: httpx.Request):
        self.requests.append((req.method, req.url.path, dict(req.url.params)))
        if not self.up:
            raise httpx.ConnectError("down", request=req)
        if req.headers.get("X-Api-Key") != self.key:
            return httpx.Response(401, json={"error": "unauthorized"})
        p = req.url.path
        if p.startswith("/api/v1/files/"):
            gid = p.rsplit("/", 1)[1].lower()
            for f in self.files + self.hidden:
                if f["item_id"].lower() == gid:
                    return httpx.Response(200, json={"entry": f, "checks": [], "links": [], "has_nzb": True})
            return httpx.Response(404, json={"error": "not found"})
        if p == "/api/v1/files":
            q = req.url.params
            pool = self.hidden if q.get("state") == "hidden" else self.files
            if q.get("path"):
                pool = [f for f in pool if f["path"].rsplit("/", 1)[0] == q["path"]]
                if not pool and q.get("state") != "hidden":
                    return httpx.Response(404, json={"error": "no such folder"})
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 100))
            total = len(pool)
            if self.total_drift and off:
                total += self.total_drift
            return httpx.Response(200, json={"entries": pool[off:off + lim], "total": total})
        return httpx.Response(404, text="<html>nope</html>")


def make(api, key="k", min_expected=100):
    client = httpx.Client(transport=httpx.MockTransport(api.handler))
    return InfiniDyskApiIndex(URL, M, key, min_expected=min_expected, client=client)


def test_direct_lookups():
    api = FakeApi()
    idx = make(api)
    assert idx.health() == (True, "")
    assert idx.exists(ids(LIVE)) is True
    assert idx.exists(ids(GONE)) is False
    assert idx.exists(ids(HIDDEN)) is True            # hidden (repairing) still counts as present
    assert idx.confirm_absent(ids(GONE)) is True
    assert idx.confirm_absent(ids(LIVE)) is False
    assert all(m == "GET" for m, _p, _q in api.requests)


def test_content_path_targets():
    idx = make(FakeApi())
    assert idx.exists(f"{M}/content/shows/Rel/e.mkv") is True
    assert idx.exists(f"{M}/content/shows/Rel/other.mkv") is False
    assert idx.exists(f"{M}/content/shows/NoSuchRelease/x.mkv") is False


def test_bad_key_wrong_url_and_outage_never_mean_absent():
    with pytest.raises(TargetIndexError, match="key rejected"):
        make(FakeApi(), key="wrong").exists(ids(GONE))
    assert make(FakeApi(), key="wrong").health()[0] is False
    with pytest.raises(TargetIndexError, match="unreachable"):
        make(FakeApi(up=False)).exists(ids(GONE))

    def html404(req):
        return httpx.Response(404, text="<html>not found</html>")
    idx = InfiniDyskApiIndex(URL, M, "k", client=httpx.Client(transport=httpx.MockTransport(html404)))
    with pytest.raises(TargetIndexError):
        idx.exists(ids(GONE))                        # a proxy's 404 page is not InfiniDysk saying "gone"
    with pytest.raises(TargetIndexError):
        idx.confirm_absent(ids(GONE))


def test_health_refuses_nearly_empty_library():
    ok, why = make(FakeApi(n_files=3)).health()
    assert not ok and "refusing" in why


def test_malformed_targets_raise():
    idx = make(FakeApi())
    for t in (f"{M}/.ids/9/9/8/{LIVE}", f"{M}/something/x", "/elsewhere/x"):
        with pytest.raises(TargetIndexError):
            idx.exists(t)


def test_only_get_leaves_the_process():
    api = FakeApi()
    idx = make(api)
    with pytest.raises(TargetIndexError, match="read-only"):
        idx.client.delete(f"{URL}/api/v1/files/{LIVE}")
    assert not any(m != "GET" for m, _p, _q in api.requests)


def test_load_pages_and_includes_hidden():
    api = FakeApi(n_files=2500)
    idx = make(api)
    assert idx.load() == 2500 + 2
    n_req = len(api.requests)
    assert idx.exists(ids(LIVE)) and idx.exists(ids(HIDDEN))
    assert len(api.requests) == n_req                 # answered from memory
    assert idx.exists(ids(GONE)) is False             # a miss is asked directly before it's believed
    assert len(api.requests) == n_req + 1
    assert idx.confirm_absent(ids(GONE))              # always fresh
    pages = [q for _m, p, q in api.requests if p == "/api/v1/files" and "path" not in q and q.get("limit") != "1"]
    assert {q.get("sort") for q in pages} == {"added"}


def test_load_refuses_tiny_list():
    with pytest.raises(TargetIndexError):
        make(FakeApi(n_files=5)).load()


def test_router_uses_api_store_and_load():
    api = FakeApi()
    store = build_store(StoreSpec("nzbdav", M, "infinidysk_api", url=URL, api_key="k"))
    store.index = make(api)
    r = StoreRouter([store])
    r.load()
    assert store.index.loaded
    assert r.exists(ids(LIVE)) and not r.exists(ids(GONE))
    assert r.status()[0]["ok"] is True
    assert "api_key" not in repr(store.spec)          # the key never shows in logs/reprs


def test_router_unhealthy_api_blocks_its_links():
    store = build_store(StoreSpec("nzbdav", M, "infinidysk_api", url=URL, api_key="k"))
    store.index = make(FakeApi(), key="wrong")
    r = StoreRouter([store])
    r.load()
    with pytest.raises(TargetIndexError, match="can't be checked"):
        r.exists(ids(GONE))


def test_spec_validation():
    from core.safety.stores import validate_specs
    errs = validate_specs([StoreSpec("nzbdav", M, "infinidysk_api")])
    assert any("needs URL" in e for e in errs) and any("needs API_KEY" in e for e in errs)


def test_config_upgrades_db_store_to_api(monkeypatch):
    from core.config import Config
    for k, v in {"TARGET_STORES": "nzbdav,local", "STORE_NZBDAV_PREFIX": M, "STORE_NZBDAV_SOURCE": "infinidysk_db",
                 "STORE_LOCAL_PREFIX": "/media/videos", "STORE_LOCAL_SOURCE": "scandir",
                 "INFINIDYSK_URL": URL + "/", "INFINIDYSK_MOUNT": M, "INFINIDYSK_API_KEY": "secret"}.items():
        monkeypatch.setenv(k, v)
    cfg = Config()
    specs = {s.name: s for s in cfg.target_stores}
    assert specs["nzbdav"].source == "infinidysk_api"
    assert specs["nzbdav"].url == URL and specs["nzbdav"].api_key == "secret"
    assert specs["nzbdav"].db == ""
    assert M in cfg.protected_paths
    banner = "\n".join(cfg.startup_summary("x"))
    assert "secret" not in banner and "INFINIDYSK_API_KEY             = <set>" in banner


def test_config_api_store_prefix_from_infinidysk_mount(monkeypatch):
    from core.config import Config
    for k, v in {"TARGET_STORES": "nzbdav", "STORE_NZBDAV_SOURCE": "infinidysk_api",
                 "INFINIDYSK_URL": URL, "INFINIDYSK_MOUNT": M, "INFINIDYSK_API_KEY": "secret"}.items():
        monkeypatch.setenv(k, v)
    s = Config().target_stores[0]
    assert (s.prefix, s.source, s.url) == (M, "infinidysk_api", URL)


def test_config_legacy_single_store(monkeypatch):
    from core.config import Config
    monkeypatch.delenv("TARGET_STORES", raising=False)
    for k, v in {"INFINIDYSK_URL": URL, "INFINIDYSK_MOUNT": M, "INFINIDYSK_API_KEY": "secret"}.items():
        monkeypatch.setenv(k, v)
    cfg = Config()
    s = cfg.target_stores[0]
    assert (s.prefix, s.source, s.url, s.api_key) == (M, "infinidysk_api", URL, "secret")
    assert not [e for e in cfg.validation_errors() if "TARGET_SOURCE" in e or "store" in e]


def test_load_reports_progress_per_page():
    api = FakeApi(n_files=2200)
    idx = make(api)
    seen = []
    idx.load(on_progress=lambda d, t: seen.append((d, t)))
    assert seen[0] == (0, 2201 + 1)
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)
    assert seen[-1] == (2202, 2202)
    assert len(seen) >= 6                             # 500-file pages, not one jump


def test_router_load_progress_events():
    store = build_store(StoreSpec("nzbdav", M, "infinidysk_api", url=URL, api_key="k"))
    store.index = make(FakeApi(n_files=1200))
    events = []
    StoreRouter([store]).load(on_progress=lambda *a: events.append(a))
    assert events[0] == ("InfiniDysk", "Connecting to InfiniDysk", None, None)
    assert any(p == "Reading InfiniDysk's file list" and t for _l, p, _d, t in events)
    assert events[-1] == ("InfiniDysk", None, 1202, 1202)


def test_router_load_progress_reports_unhealthy_store():
    store = build_store(StoreSpec("nzbdav", M, "infinidysk_api", url=URL, api_key="k"))
    store.index = make(FakeApi(), key="wrong")
    events = []
    StoreRouter([store]).load(on_progress=lambda *a: events.append(a))
    assert "can't be checked" in events[-1][1]
