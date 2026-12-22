import pytest

from core.config import Config


@pytest.mark.parametrize("env, expected", [
    ({"ARYA_URL": "http://192.168.1.10:9292/"}, "http://192.168.1.10:9292"),
    ({"TMDB_SEARCH_URL": "http://192.168.1.10:9292"}, "http://192.168.1.10:9292"),     # old name
    ({"ARYA_URL": " ", "TMDB_SEARCH_URL": "http://old:1"}, "http://old:1"),            # new name left empty
    ({"ARYA_URL": "http://new:1", "TMDB_SEARCH_URL": "http://old:1"}, "http://new:1"),
    ({"ARYA_URL": "javascript:alert(1)"}, ""),
    ({}, ""),
])
def test_arya_url(monkeypatch, env, expected):
    for name in ("ARYA_URL", "TMDB_SEARCH_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert Config().arya_url == expected
