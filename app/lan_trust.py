"""Optional password-free access for devices on the home network (TRUSTED_NETWORKS).

Off unless TRUSTED_NETWORKS lists one or more private subnets, e.g. ``192.168.0.0/24``. A request
skips the password only when ALL of these hold; otherwise the normal login applies:

* its source address is inside a trusted subnet and is not excluded (by default the first address of
  each subnet, which is normally the router: with a port-forward, many routers relay internet traffic
  so it appears to come from the router itself);
* it carries no proxy headers (X-Forwarded-For, X-Real-IP, Forwarded, CF-Connecting-IP...). A reverse
  proxy in front would make every request look local, including ones from the internet;
* the address typed in the browser (the Host header) is an IP address or a name in TRUSTED_HOSTNAMES.
  This blocks DNS rebinding, where a malicious website points its own domain at a LAN address.

Why there is no ``auto``: the container runs on Docker's bridge network, so from inside it the only
"local" subnet visible is Docker's own (172.x). Trusting that would let every other container in
without a password and still not cover the LAN. The subnet has to be listed. For the same reason a
trusted subnet may not overlap the container's own network.

Requests from WEATHERTOP itself, from other containers, and over Tailscale/WireGuard arrive from
other addresses, so they still need the password.

Separately (and always on, with or without this feature): every state-changing /api request must come
from the app's own pages (custom header + Sec-Fetch-Site check), so another website open in the same
browser can't trigger a removal; see ``api_request_allowed``.
"""
from __future__ import annotations

import ipaddress
import logging
import os
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded", "cf-connecting-ip",
                 "true-client-ip", "x-client-ip", "x-cluster-client-ip")
API_HEADER = "x-pum-request"       # set by app.js on every API call; a plain cross-site form can't set it
DEFAULT_HOSTNAMES = "weathertop,weathertop.local,weathertop.lan"

Net = ipaddress.IPv4Network | ipaddress.IPv6Network


def _split(raw: str) -> List[str]:
    return [x.strip() for x in (raw or "").replace(";", ",").split(",") if x.strip()]


def container_networks(route_file: str = "/proc/net/route") -> List[ipaddress.IPv4Network]:
    """Subnets this container is directly connected to (Docker's bridge network, in normal use)."""
    nets = []
    try:
        with open(route_file) as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) < 8 or parts[0] == "lo":
                    continue
                dest, gw, mask = (int(parts[1], 16), int(parts[2], 16), int(parts[7], 16))
                if dest == 0 or gw != 0:          # default route / via a gateway: not directly connected
                    continue
                d = ipaddress.IPv4Address(dest.to_bytes(4, "little"))
                m = ipaddress.IPv4Address(mask.to_bytes(4, "little"))
                nets.append(ipaddress.IPv4Network(f"{d}/{m}", strict=False))
    except OSError:
        pass
    return nets


@dataclass
class LanTrust:
    networks: List[Net] = field(default_factory=list)
    excluded: List[Net] = field(default_factory=list)
    hostnames: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return bool(self.networks) and not self.errors

    @classmethod
    def from_env(cls, env=None, docker_nets: Optional[Iterable[Net]] = None) -> "LanTrust":
        env = os.environ if env is None else env
        raw = (env.get("TRUSTED_NETWORKS") or "").strip()
        hostnames = [h.lower().rstrip(".") for h in _split(env.get("TRUSTED_HOSTNAMES", DEFAULT_HOSTNAMES))]
        t = cls(hostnames=hostnames)
        if not raw or raw.lower() in ("off", "none", "false", "0", "no"):
            return t
        if raw.lower() == "auto":
            t.errors.append("TRUSTED_NETWORKS=auto isn't supported here: the container is on Docker's bridge "
                            "network and can't see your LAN. List the subnet instead, e.g. "
                            "TRUSTED_NETWORKS=192.168.0.0/24. Password-free access is off until then.")
            return t
        docker_nets = list(container_networks() if docker_nets is None else docker_nets)
        for item in _split(raw):
            try:
                net = ipaddress.ip_network(item, strict=False)
            except ValueError:
                t.errors.append(f"TRUSTED_NETWORKS: {item!r} is not a subnet (use e.g. 192.168.0.0/24)")
                continue
            if not net.is_private or net.is_loopback or net.prefixlen < (8 if net.version == 4 else 48):
                t.errors.append(f"TRUSTED_NETWORKS: {net} is not a private home-network subnet")
                continue
            clash = next((d for d in docker_nets if d.version == net.version and d.overlaps(net)), None)
            if clash is not None:
                t.errors.append(f"TRUSTED_NETWORKS: {net} overlaps the container's own Docker network {clash}; "
                                f"that would let other containers in without a password")
                continue
            t.networks.append(net)
        ex_raw = env.get("TRUSTED_EXCLUDE")
        if ex_raw is None or ex_raw.strip().lower() == "auto":
            # default: the first address of each subnet (normally the router)
            t.excluded = [ipaddress.ip_network(f"{n.network_address + 1}/{n.max_prefixlen}")
                          for n in t.networks if n.num_addresses > 2]
        elif ex_raw.strip().lower() not in ("none", "off", ""):
            for item in _split(ex_raw):
                try:
                    t.excluded.append(ipaddress.ip_network(item, strict=False))
                except ValueError:
                    t.errors.append(f"TRUSTED_EXCLUDE: {item!r} is not an address or subnet")
        if t.errors:
            t.networks = []          # fail closed: any mistake turns the feature off
        return t

    # ── request checks ──
    @staticmethod
    def _host_name(host_header: str) -> str:
        h = (host_header or "").strip().lower()
        if h.startswith("["):                       # [ipv6]:port
            return h[1:h.find("]")] if "]" in h else h
        if h.count(":") == 1:
            h = h.split(":", 1)[0]
        return h.rstrip(".")

    def _host_ok(self, host_header: str) -> bool:
        name = self._host_name(host_header)
        if not name:
            return False
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return name in self.hostnames

    def check(self, client_ip: Optional[str], headers) -> Tuple[bool, str]:
        """(trusted, reason). headers: a case-insensitive mapping (Starlette Headers)."""
        if not self.enabled:
            return False, "off"
        if not client_ip:
            return False, "no client address"
        try:
            ip = ipaddress.ip_address(client_ip)
        except ValueError:
            return False, "unreadable client address"
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not any(ip in n for n in self.networks):
            return False, f"{ip} is outside {', '.join(map(str, self.networks))}"
        if any(ip in n for n in self.excluded):
            return False, f"{ip} is excluded (router)"
        if any(h in headers for h in PROXY_HEADERS):
            return False, "request came through a proxy"
        if not self._host_ok(headers.get("host", "")):
            return False, f"address {headers.get('host', '')!r} isn't an IP or a TRUSTED_HOSTNAMES name"
        return True, str(ip)

    def describe(self) -> str:
        if self.errors:
            return "Password-free access: OFF (" + "; ".join(self.errors) + ")"
        if not self.networks:
            return "Password-free access: off (TRUSTED_NETWORKS not set)"
        ex = ", ".join(str(n.network_address) if n.num_addresses == 1 else str(n) for n in self.excluded) or "none"
        return (f"Password-free access: ON for {', '.join(map(str, self.networks))} (excluded: {ex}; "
                f"names: {', '.join(self.hostnames) or 'IP addresses only'})")


def _netloc(url: str) -> str:
    u = (url or "").strip().lower()
    if "://" in u:
        u = u.split("://", 1)[1]
    return u.split("/", 1)[0]


def api_request_allowed(method: str, path: str, headers) -> Tuple[bool, str]:
    """Cross-site request guard for state-changing API calls (always on).

    Refused outright when the browser says the request came from another site (Sec-Fetch-Site:
    cross-site or same-site; "same-site" covers other apps on WEATHERTOP on other ports), or when an
    Origin header names a different host than the one the app was opened on.

    Otherwise accepted if it shows any one of: the app's X-PUM-Request header; a JSON Content-Type
    (every UI call sends one; a plain HTML form on another site can't); or Sec-Fetch-Site: same-origin
    (set by the browser itself). A malicious page can't produce any of these without a CORS
    preflight, which this app never approves. Relying on the custom header alone was too brittle:
    content blockers / privacy extensions can strip it, and a cached old page doesn't send it."""
    if method in ("GET", "HEAD", "OPTIONS") or not path.startswith("/api/"):
        return True, ""
    site = (headers.get("sec-fetch-site") or "").lower()
    if site in ("cross-site", "same-site"):
        return False, f"request came from another site (Sec-Fetch-Site: {site})"
    origin = headers.get("origin")
    if origin and origin.lower() != "null":
        hosts = {_netloc(headers.get("host", ""))} | {_netloc(h) for h in (headers.get("x-forwarded-host") or "").split(",") if h.strip()}
        if _netloc(origin) not in hosts:
            return False, f"Origin {origin} doesn't match this app's address"
    elif origin and origin.lower() == "null":
        return False, "Origin null (sandboxed or file page)"
    ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if headers.get(API_HEADER) == "1" or ctype == "application/json" or site == "same-origin":
        return True, ""
    return False, "no sign it came from the app's own page (no app header, JSON body or same-origin marker)"
