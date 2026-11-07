import ipaddress

from starlette.datastructures import Headers

from app.lan_trust import LanTrust, api_request_allowed

DOCKER = [ipaddress.ip_network("172.18.0.0/16")]


def t(env):
    return LanTrust.from_env(env, docker_nets=DOCKER)


def H(host="192.168.0.10:33400", **extra):
    return Headers({"host": host, **{k.replace("_", "-"): v for k, v in extra.items()}})


def test_off_by_default_and_auto_refused():
    assert not t({}).enabled and not t({"TRUSTED_NETWORKS": "off"}).enabled
    a = t({"TRUSTED_NETWORKS": "auto"})
    assert not a.enabled and "bridge" in a.errors[0]
    assert a.check("192.168.0.5", H()) == (False, "off")


def test_lan_device_trusted():
    lt = t({"TRUSTED_NETWORKS": "192.168.0.0/24"})
    assert lt.enabled and lt.check("192.168.0.23", H()) == (True, "192.168.0.23")
    assert lt.check("::ffff:192.168.0.23", H())[0]                            # IPv4-mapped
    assert lt.check("192.168.0.23", H("weathertop.local:33400"))[0]
    assert lt.check("192.168.0.23", H("WEATHERTOP."))[0]


def test_untrusted_cases():
    lt = t({"TRUSTED_NETWORKS": "192.168.0.0/24"})
    assert not lt.check("192.168.1.5", H())[0]                                # other subnet
    assert not lt.check("192.168.0.1", H())[0]                                # router excluded by default
    assert not lt.check("172.18.0.1", H())[0]                                 # docker gateway / host itself
    assert not lt.check("100.101.1.2", H())[0]                                # tailscale
    assert not lt.check("192.168.0.23", H(x_forwarded_for="8.8.8.8"))[0]      # through a proxy
    assert not lt.check("192.168.0.23", H(forwarded="for=1.2.3.4"))[0]
    assert not lt.check("192.168.0.23", H("evil.example.com"))[0]             # DNS rebinding
    assert not lt.check("192.168.0.23", H(""))[0]
    assert not lt.check(None, H())[0] and not lt.check("garbage", H())[0]


def test_exclusions_and_hostnames():
    lt = t({"TRUSTED_NETWORKS": "192.168.0.0/24", "TRUSTED_EXCLUDE": "none"})
    assert lt.check("192.168.0.1", H())[0]
    lt = t({"TRUSTED_NETWORKS": "192.168.0.0/24", "TRUSTED_EXCLUDE": "192.168.0.254, 192.168.0.128/28"})
    assert lt.check("192.168.0.1", H())[0] and not lt.check("192.168.0.254", H())[0]
    assert not lt.check("192.168.0.130", H())[0]
    lt = t({"TRUSTED_NETWORKS": "192.168.0.0/24", "TRUSTED_HOSTNAMES": "plexmgr.lan"})
    assert lt.check("192.168.0.9", H("plexmgr.lan"))[0] and not lt.check("192.168.0.9", H("weathertop"))[0]


def test_bad_config_fails_closed():
    for bad in ("8.8.8.0/24", "0.0.0.0/0", "nonsense", "172.18.5.0/24", "10.0.0.0/7", "127.0.0.0/8"):
        lt = t({"TRUSTED_NETWORKS": f"192.168.0.0/24,{bad}"})
        assert not lt.enabled and lt.errors, bad
        assert not lt.check("192.168.0.23", H())[0]
    assert not t({"TRUSTED_NETWORKS": "192.168.0.0/24", "TRUSTED_EXCLUDE": "x"}).enabled


def test_api_guard():
    ok = lambda m, p, **h: api_request_allowed(m, p, Headers({k.replace("_", "-"): v for k, v in h.items()}))[0]  # noqa: E731
    assert ok("GET", "/api/status") and ok("POST", "/login")
    assert ok("POST", "/api/remove", x_pum_request="1", sec_fetch_site="same-origin")
    assert ok("POST", "/api/remove", x_pum_request="1")                       # older browsers send no Sec-Fetch-Site
    assert not ok("POST", "/api/remove")                                       # plain form from another site
    assert not ok("POST", "/api/remove", x_pum_request="1", sec_fetch_site="cross-site")
