"""Read-only: show exactly how one title's files are judged. Run in the container:

    docker exec plex-unavailable-manager python -m core.safety.diag_title "Scary Movie"
    docker exec plex-unavailable-manager python -m core.safety.diag_title 271657        # a rating key

For each version Plex lists: the file path Plex has on record, what is at that path in the container
(link, target, or nothing), which store the target belongs to and what that store says, the app's
verdict, Plex's own file check, and the other files actually in that folder (to spot a Plex record
that still names an old, renamed or upgraded file). Never writes anything.
"""
import os
import posixpath
import sys

from core.config import Config
from core.plex_handler import PLEX_PRODUCT, _stable_client_id, identity_headers
from core.safety.classification import classify_from_disk
from core.safety.fs_guard import FsGuard, PathMapper
from core.safety.plex_guard import PlexClient
from core.safety.stores import StoreRouter

arg = " ".join(sys.argv[1:]).strip()
if not arg:
    sys.exit(__doc__)
cfg = Config()
plex = PlexClient(cfg.plex_url, cfg.plex_token, _stable_client_id(PLEX_PRODUCT), timeout=cfg.plex_timeout,
                  identity=identity_headers(cfg.app_name, "diag"))
router = StoreRouter.from_specs(cfg.target_stores)
guard = FsGuard(cfg.library_roots, PathMapper(cfg.path_pairs), router, forbidden=cfg.protected_paths)

if arg.isdigit():
    keys = [int(arg)]
else:
    allowed = set(cfg.movie_libraries) | set(cfg.tv_libraries)
    keys = []
    for sec in plex.libraries():
        if sec.get("title") in allowed and sec.get("type") in ("movie", "show"):
            keys += [int(m["ratingKey"]) for m in plex.search(int(sec["key"]), arg)]
    if not keys:
        sys.exit(f"No title matching {arg!r} in {', '.join(sorted(allowed))}")


def show_item(it, indent="  "):
    label = (f"{it.grandparent_title} S{(it.parent_index or 0):02d}E{(it.index or 0):02d} {it.title}"
             if it.type == "episode" else f"{it.title} ({it.year})")
    print(f"{indent}{label}  [rating key {it.rating_key}, {it.library_section_title}]")
    try:
        fresh = {m.media_id: m for m in plex.item(it.rating_key, check_files=True).media}
    except Exception as e:  # noqa: BLE001
        fresh, why = {}, e
        print(f"{indent}  (Plex file check failed: {why})")
    for m in it.media:
        probes = [guard.probe(p.file) for p in m.parts]
        cls, reason = classify_from_disk(probes)
        print(f"{indent}  version {m.media_id}: app verdict = {cls.value} ({reason})")
        for p, pr in zip(m.parts, probes):
            fp = fresh.get(m.media_id)
            fpart = next((x for x in (fp.parts if fp else []) if x.part_id == p.part_id), None)
            print(f"{indent}    Plex path : {p.file}")
            print(f"{indent}    on disk   : {pr.state.value}" + (f" -> {pr.link_target}" if pr.link_target else "")
                  + (f"  ({pr.detail})" if pr.detail else ""))
            if pr.link_target:
                st = router.store_for(pr.link_target)
                print(f"{indent}    store     : {st.spec.label() if st else '(none)'}")
            if fpart is not None:
                print(f"{indent}    Plex says : exists={fpart.exists} accessible={fpart.accessible}")
            local = pr.local_path
            if local:
                d = posixpath.dirname(local)
                try:
                    others = sorted(n for n in os.listdir(d) if n != posixpath.basename(local))
                except OSError as e:
                    others = [f"(cannot list {d}: {e.strerror})"]
                print(f"{indent}    folder has: {', '.join(others) if others else '(nothing else)'}")


for k in keys:
    top = plex.item(k, check_files=False)
    print(f"\n== {top.title} ({top.year}) [{top.type}, rating key {k}, {top.library_section_title}]")
    if top.type == "show":
        for e in plex.all_leaves(k):
            if any(classify_from_disk([guard.probe(p.file) for p in m.parts])[0].value != "available" for m in e.media):
                show_item(e)
        print("  (episodes whose files all play are not listed)")
    else:
        show_item(top)
