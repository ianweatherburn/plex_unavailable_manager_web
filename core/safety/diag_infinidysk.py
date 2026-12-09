"""Read-only diagnostic for the InfiniDysk index. Run inside the container:

    docker exec plex-unavailable-manager python -m core.safety.diag_infinidysk [LINK-OR-TARGET ...]

InfiniDysk 2.x (INFINIDYSK_URL + INFINIDYSK_API_KEY set): checks the admin API (health, a sample of
real .ids links from the library, a full listing load), then, for each argument (a library symlink,
a /mnt/remote/... target or a bare GUID), prints what InfiniDysk knows about it: whether it exists,
its health state, latest check and which mount paths reach it.

InfiniDysk 1.x (no API settings): the old database checks against INFINIDYSK_DB.

Never writes anything: the API client refuses every method but GET.
"""
import os
import posixpath
import sqlite3
import sys
import time
import traceback

from core.config import Config
from core.safety.target_index import InfiniDyskApiIndex, InfiniDyskDbIndex, TargetIndexError, _GUID

cfg = Config()
mount = os.environ.get("INFINIDYSK_MOUNT") or os.environ.get("TARGET_MOUNT_PREFIX", "/mnt/remote/nzbdav")
min_items = int(os.environ.get("INFINIDYSK_MIN_ITEMS", "100"))


def step(name, fn):
    t = time.time()
    try:
        out = fn()
        print(f"[ok]   {name}: {out!r}  ({time.time() - t:.3f}s)")
        return out
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] {name}: {type(e).__name__}: {e}  ({time.time() - t:.3f}s)")
        traceback.print_exc(limit=2)


def sample_links(n=5):
    """A few real .ids symlink targets from the library (readlink only)."""
    out = []
    for root in cfg.library_roots:
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                p = os.path.join(dirpath, f)
                try:
                    if os.path.islink(p):
                        t = os.readlink(p)
                        if t.startswith(mount.rstrip("/") + "/.ids/"):
                            out.append((p, t))
                except OSError:
                    continue
                if len(out) >= n:
                    return out
    return out


def as_target(arg: str) -> str:
    if _GUID.match(arg.lower()):
        g = arg.lower()
        return f"{mount}/.ids/{g[0]}/{g[1]}/{g[2]}/{g[3]}/{g[4]}/{g}"
    if os.path.islink(arg):
        t = os.readlink(arg)
        return t if posixpath.isabs(t) else posixpath.normpath(posixpath.join(posixpath.dirname(arg), t))
    return arg


if cfg.infinidysk_api_configured:
    url = os.environ.get("INFINIDYSK_URL", "").rstrip("/")
    idx = InfiniDyskApiIndex(url, mount, os.environ.get("INFINIDYSK_API_KEY", ""), min_expected=min_items)
    print(f"InfiniDysk API: {url}  mount prefix: {mount}  key: set")
    step("health", idx.health)
    for p, t in sample_links():
        step(f"lookup {posixpath.basename(p)[:60]}", lambda t=t: idx.exists(t))
    step("lookup of a made-up id (expect False)", lambda: idx.exists(as_target("00000000-0000-4000-8000-000000000000")))
    n = step("full listing load", idx.load)
    if n:
        found = [t for _p, t in sample_links(50)]
        hits = sum(1 for t in found if idx.parse(t)[1] in (idx._ids or ()))
        print(f"       {hits}/{len(found)} sampled .ids links are in the listing by item_id "
              f"(low = item_id differs from the .ids name; scans then fall back to one request per file)")
    for arg in sys.argv[1:]:
        t = as_target(arg)
        print(f"\n{arg}\n  target: {t}")
        try:
            kind, key = idx.parse(t)
            if kind != "id":
                print(f"  content path; exists={idx._query(kind, key)}")
                continue
            d = idx.item(key)
            if d is None:
                print("  InfiniDysk: no such item (404) -> the link is broken and removable")
                continue
            e = d.get("entry") or {}
            h = e.get("health") or {}
            print(f"  InfiniDysk: exists  state={e.get('state')}  path={e.get('path')}")
            print(f"  latest check: {h.get('result')} / repair {h.get('repair')}  {h.get('message') or ''}")
            print(f"  reached via: {', '.join(d.get('links') or []) or '(none listed)'}")
        except TargetIndexError as ex:
            print(f"  can't check: {ex}")
else:
    db = os.environ.get("INFINIDYSK_DB", "/infinidysk")
    idx = InfiniDyskDbIndex(db, mount, min_expected=min_items)
    print("INFINIDYSK_URL / INFINIDYSK_API_KEY not set: checking the InfiniDysk 1.x database.")
    print(f"DB file: {idx.db_path}  exists={os.path.isfile(idx.db_path)}")
    for suffix in ("-wal", "-shm"):
        p = idx.db_path + suffix
        print(f"  {os.path.basename(p)}: exists={os.path.exists(p)} readable={os.access(p, os.R_OK)}")
    print(f"sqlite {sqlite3.sqlite_version}  uid={os.getuid()} gid={os.getgid()}")
    step("schema / indexes", lambda: (idx.check_schema(), idx._indexed)[1])
    step("trust check", lambda: (idx.ensure_trustworthy(), f"mixed_case_ids={idx._mixed_case_ids}")[1])
    sample = step("sample ids", lambda: [r[0] for r in sqlite3.connect(f"file:{idx.db_path}?mode=ro", uri=True)
                                          .execute("SELECT Id FROM DavItems LIMIT 3")])
    for g in (sample or []):
        step(f"direct lookup {g}", lambda g=g: idx._query(*idx.parse(as_target(str(g)))))
    step("direct lookup (missing id)", lambda: idx._query("id", "00000000-0000-0000-0000-000000000000"))
    step("full load", lambda: InfiniDyskDbIndex(db, mount, min_expected=min_items).load())
