import pytest


def _m(monkeypatch, tmp_path):
    monkeypatch.setenv("AUDIT_DB", str(tmp_path / "audit.db"))
    monkeypatch.setenv("LIBRARY_ROOTS", str(tmp_path))
    from core.config import Config
    from app.job_manager import JobManager
    return JobManager(Config())


def test_history_order_dedupe_and_size(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    assert m.get_settings()["search_history_size"] == 20 and m.search_history() == []
    for q in ["mom", "Scary Movie", "  the   lantern coast ", "MOM"]:
        m.add_search(q)
    assert m.search_history() == ["MOM", "the lantern coast", "Scary Movie"]     # newest first, no repeats
    m.update_settings({"search_history_size": 2})
    assert m.search_history() == ["MOM", "the lantern coast"]
    m.add_search("glass")
    assert m.search_history() == ["glass", "MOM"]
    assert m.remove_search("mom") == ["glass"]
    from core.config import Config
    from app.job_manager import JobManager
    assert JobManager(Config()).search_history() == ["glass"]                     # survives a restart
    assert m.clear_search_history() == [] and m.search_history() == []


def test_history_off_and_validation(monkeypatch, tmp_path):
    m = _m(monkeypatch, tmp_path)
    m.update_settings({"search_history_size": 0})
    assert m.add_search("mom") == []
    for bad in (101, -1, True, "5"):
        with pytest.raises(ValueError):
            m.update_settings({"search_history_size": bad})
