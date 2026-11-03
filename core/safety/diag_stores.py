"""Read-only check of every link-target store, using real links from your library. Run in the container:

    docker exec plex-unavailable-manager python -m core.safety.diag_stores [samples-per-store]

For each store: its health, then a sample of real symlinks from LIBRARY_ROOTS pointing into it and
whether the store says each target exists. A store whose sample comes back all "missing" while Plex
plays those titles has the wrong URL/PREFIX. Also lists link targets that match no store.
Never writes anything; only lstat/readlink on the library (no reads through any mount).
"""
import os
import posixpath
import random
import sys
import time
from collections import Counter

from core.config import Config
from core.safety.stores import StoreRouter

per_store = int(sys.argv[1]) if len(sys.argv) > 1 else 8
cfg = Config()
router = StoreRouter.from_specs(cfg.target_stores)
print("Stores:")
for st in router.status():
    print(f"  {'OK  ' if st['ok'] else 'FAIL'} {st['label']:<14} {st['prefix']:<32} {st['source']}"
          + (f" {st['url']}" if st.get("url") else "") + (f"  -> {st['detail']}" if not st["ok"] else ""))

samples, unrouted, total = {}, Counter(), 0
for root in cfg.library_roots:
    for dirpath, dirnames, filenames in os.walk(root):
        for f in filenames:
            p = os.path.join(dirpath, f)
            try:
                if not os.path.islink(p):
                    continue
                t = os.readlink(p)
            except OSError:
                continue
            total += 1
            if not posixpath.isabs(t):
                t = posixpath.normpath(posixpath.join(dirpath, t))
            name = router.store_name(t)
            if name is None:
                unrouted["/".join(t.split("/")[:4])] += 1
            else:
                samples.setdefault(name, []).append((p, t))
print(f"\n{total} symlinks under {', '.join(cfg.library_roots)}")
for name, items in sorted(samples.items()):
    pick = random.sample(items, min(per_store, len(items)))
    found = missing = errors = 0
    t0 = time.time()
    print(f"\n{name}: {len(items)} links; checking {len(pick)}")
    for p, t in pick:
        try:
            ok = router.exists(t)
            found += ok
            missing += not ok
            print(f"  {'exists ' if ok else 'MISSING'} {t}")
        except Exception as e:  # noqa: BLE001
            errors += 1
            print(f"  ERROR   {t}: {e}")
    print(f"  -> {found} exist, {missing} missing, {errors} errors ({time.time() - t0:.1f}s)")
if unrouted:
    print("\nLinks pointing outside every store (shown as \"Can't verify\"):")
    for prefix, n in unrouted.most_common():
        print(f"  {n:>7}  {prefix}")
