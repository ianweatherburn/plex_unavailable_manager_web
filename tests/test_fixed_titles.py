"""Fixed titles are named, not just counted: bulk summaries and "fixed since this scan"."""
from types import SimpleNamespace

from app.job_manager import JobManager


def test_add_resolved_names_titles_newest_first_and_caps():
    prev = {"resolved": 2, "resolved_titles": [{"title": "Old", "library": "Movies"}]}
    summary = {}
    JobManager._add_resolved(summary, prev, [
        {"title": "The Morning Show", "year": 2019, "library": "Shows 4K", "rating_key": 7, "missing_files": 1}])
    assert summary["resolved"] == 3
    assert [t["title"] for t in summary["resolved_titles"]] == ["The Morning Show", "Old"]
    assert summary["resolved_titles"][0]["year"] == 2019 and summary["resolved_titles"][0]["at"]

    many = [{"title": f"T{i}", "library": "Movies", "rating_key": i} for i in range(JobManager.RESOLVED_KEEP + 5)]
    s2 = {}
    JobManager._add_resolved(s2, summary, many)
    assert len(s2["resolved_titles"]) == JobManager.RESOLVED_KEEP and s2["resolved"] == 3 + len(many)


def test_scan_summary_keeps_resolved_titles():
    result = {"rows": [], "stats": [], "summary": {"resolved": 1, "resolved_titles": [{"title": "X"}]}}
    sm = JobManager._scan_summary(result)
    assert sm["resolved"] == 1 and sm["resolved_titles"] == [{"title": "X"}]


def test_episode_codes():
    ep = lambda s, e: SimpleNamespace(item=SimpleNamespace(type="episode", parent_index=s, index=e))  # noqa: E731
    movie = SimpleNamespace(item=SimpleNamespace(type="movie", parent_index=None, index=None))
    assert JobManager._episode_codes([ep(2, 5), ep(1, 1), ep(1, 1), movie]) == ["S01E01", "S02E05"]
