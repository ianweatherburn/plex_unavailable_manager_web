"""Shows: "Last episode added" sort data (Plex's episode.addedAt order + recent episode dates)."""
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from app.job_manager import apply_last_episode_dates, _recent_episode_dates, _section_items


def rows(*specs):
    # (id, show added_at), in Plex's last-episode-added order (newest first)
    return [{"id": i, "added_at": a} for i, a in specs]


def test_exact_dates_used_and_order_kept():
    r = rows(("a", 100), ("b", 50), ("c", 10))
    apply_last_episode_dates(r, {"a": 900, "b": 800, "c": 700})
    assert [x["last_episode_at"] for x in r] == [900, 800, 700]
    assert [x["episode_rank"] for x in r] == [0, 1, 2]


def test_shows_outside_the_recent_window_never_jump_above_plex_order():
    # c's own added date (950) is later than b's last episode: it must not outrank b
    r = rows(("a", 100), ("b", 50), ("c", 950), ("d", 20))
    apply_last_episode_dates(r, {"a": 900, "b": 800})
    vals = [x["last_episode_at"] for x in r]
    assert vals == [900, 800, 800, 20]
    assert vals == sorted(vals, reverse=True)


def test_no_dates_at_all_falls_back_to_added_dates_in_plex_order():
    r = rows(("a", 30), ("b", None), ("c", 10))
    apply_last_episode_dates(r, {})
    assert [x["last_episode_at"] for x in r] == [30, 30, 10]


def test_recent_episode_dates_takes_newest_per_show():
    xml = ET.fromstring('<MediaContainer>'
                        '<Video grandparentRatingKey="1" addedAt="300"/>'
                        '<Video grandparentRatingKey="2" addedAt="250"/>'
                        '<Video grandparentRatingKey="1" addedAt="100"/>'
                        '<Video addedAt="999"/></MediaContainer>')
    seen = {}
    server = SimpleNamespace(query=lambda path: seen.setdefault("path", path) and xml)
    section = SimpleNamespace(key=7, _server=server)
    assert _recent_episode_dates(section, limit=50) == {"1": 300, "2": 250}
    assert "/library/sections/7/all?type=4&sort=addedAt:desc" in seen["path"]
    assert "X-Plex-Container-Size=50" in seen["path"]


def test_section_items_falls_back_when_sort_is_refused():
    def bad_search(**kw):
        raise ValueError("unknown sort")
    section = SimpleNamespace(title="Shows", search=bad_search, all=lambda: ["plain"])
    assert _section_items(section, "show") == ["plain"]
    ok = SimpleNamespace(title="Shows", search=lambda **kw: [kw["sort"]], all=lambda: ["plain"])
    assert _section_items(ok, "show") == ["episode.addedAt:desc"]
    assert _section_items(ok, "movie") == ["plain"]
