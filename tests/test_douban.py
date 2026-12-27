from app.douban import DoubanError, lookup, normalize_douban_id
from app.http import HttpClient
from app import douban as douban_mod
import pytest


@pytest.mark.parametrize("raw,expected", [
    ("36678425", "36678425"),
    (" https://movie.douban.com/subject/36678425/ ", "36678425"),
    ("https://movie.douban.com/subject/36678425/?from=search", "36678425"),
    ("subject/36678425", "36678425"),
])
def test_normalize(raw, expected):
    assert normalize_douban_id(raw) == expected


@pytest.mark.parametrize("raw", ["", "abc", "123", "https://example.com/x"])
def test_normalize_invalid(raw):
    with pytest.raises(DoubanError):
        normalize_douban_id(raw)


class StubHttp:
    def __init__(self, payload):
        self.payload = payload

    def get_json(self, url, **kw):
        return self.payload


def test_lookup_tv(monkeypatch):
    payload = {"r": 0, "subject": {
        "id": "36678425", "subtype": "TV", "title": "新聊斋‎ (2026)", "release_year": "2026",
        "types": ["剧情", "奇幻"], "is_tv": True, "episodes_count": "40",
        "url": "https://movie.douban.com/subject/36678425/"}}
    monkeypatch.setattr(douban_mod, "douban_http", lambda: StubHttp(payload))
    d = lookup("https://movie.douban.com/subject/36678425/")
    assert d["title"] == "新聊斋"
    assert d["year"] == "2026"
    assert d["kind"] == "tv"
    assert d["episodes_count"] == 40


def test_lookup_movie_and_anime(monkeypatch):
    movie = {"r": 0, "subject": {"id": "12345", "subtype": "movie", "title": "某电影 (2025)", "release_year": "2025", "types": ["科幻"]}}
    monkeypatch.setattr(douban_mod, "douban_http", lambda: StubHttp(movie))
    d = lookup("12345")
    assert d["kind"] == "movie" and d["episodes_count"] is None and d["year"] == "2025"

    anime = {"r": 0, "subject": {"id": "23456", "subtype": "TV", "title": "某动画 (2024)", "types": ["动画"], "is_tv": True}}
    monkeypatch.setattr(douban_mod, "douban_http", lambda: StubHttp(anime))
    assert lookup("23456")["kind"] == "anime"


def test_lookup_not_found(monkeypatch):
    monkeypatch.setattr(douban_mod, "douban_http", lambda: StubHttp({"r": 1, "msg": "not found"}))
    with pytest.raises(DoubanError):
        lookup("99999999")
