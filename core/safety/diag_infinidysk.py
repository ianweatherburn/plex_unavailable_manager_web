"""Read-only diagnostic for the InfiniDysk index. Run inside the container:

    docker exec plex-unavailable-manager python -m core.safety.diag_infinidysk

Prints the schema/indexes it sees, the trust check, a few direct lookups and a full load, with any
error text. Never writes anything.
"""
import os
import sqlite3
import time
import traceback

from core.safety.target_index import InfiniDyskDbIndex

db = os.environ.get("INFINIDYSK_DB", "/infinidysk")
mount = os.environ.get("TARGET_MOUNT_PREFIX", "/mnt/remote/nzbdav")
min_items = int(os.environ.get("INFINIDYSK_MIN_ITEMS", "100"))
idx = InfiniDyskDbIndex(db, mount, min_expected=min_items)
print(f"DB file: {idx.db_path}  exists={os.path.isfile(idx.db_path)}")
for suffix in ("-wal", "-shm"):
    p = idx.db_path + suffix
    print(f"  {os.path.basename(p)}: exists={os.path.exists(p)} readable={os.access(p, os.R_OK)}")
print(f"sqlite {sqlite3.sqlite_version}  uid={os.getuid()} gid={os.getgid()}")


def step(name, fn):
    t = time.time()
    try:
        out = fn()
        print(f"[ok]   {name}: {out!r}  ({time.time() - t:.3f}s)")
        return out
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] {name}: {type(e).__name__}: {e}  ({time.time() - t:.3f}s)")
        traceback.print_exc(limit=3)


step("schema / indexes", lambda: (idx.check_schema(), idx._indexed)[1])
step("trust check", lambda: (idx.ensure_trustworthy(), f"mixed_case_ids={idx._mixed_case_ids}")[1])
sample = step("sample ids", lambda: [r[0] for r in sqlite3.connect(f"file:{idx.db_path}?mode=ro", uri=True)
                                      .execute("SELECT Id FROM DavItems LIMIT 3")])
for g in (sample or []):
    gl = str(g).lower()
    tgt = f"{mount}/.ids/{gl[0]}/{gl[1]}/{gl[2]}/{gl[3]}/{gl[4]}/{gl}"
    step(f"direct lookup {g}", lambda tgt=tgt: idx._query(*idx.parse(tgt)))
missing = "00000000-0000-0000-0000-000000000000"
step("direct lookup (missing id)", lambda: idx._query("id", missing))
step("full load", lambda: InfiniDyskDbIndex(db, mount, min_expected=min_items).load())
