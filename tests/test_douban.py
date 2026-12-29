from app.douban import DoubanError, lookup, normalize_douban_id
from app import douban as douban_mod
from app.http import UpstreamError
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


class RouteHttp:
    """按 URL 分流：移动端 rexxar 与 PC 端 abstract 各返回一个载荷。"""

    def __init__(self, rexxar=None, abstract=None):
        self.rexxar, self.abstract = rexxar, abstract
        self.calls = []

    def get_json(self, url, **kw):
        self.calls.append(url)
        if "rexxar" in url:
            if self.rexxar is None:
                raise UpstreamError("HTTP 403", status=403, url=url)
            return self.rexxar
        if self.abstract is None:
            raise UpstreamError("HTTP 403", status=403, url=url)
        return self.abstract


def test_lookup_prefers_mobile_api_with_cover(monkeypatch):
    """移动端接口优先：带封面，type=tv 判成剧集，genres 含动画判成动漫。"""
    http = RouteHttp(rexxar={
        "title": "心诉", "year": "2026", "type": "tv", "episodes_count": 30,
        "genres": ["剧情", "悬疑"],
        "pic": {"normal": "https://img9.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg",
                "large": "https://img9.doubanio.com/view/photo/m_ratio_poster/public/p1.jpg"},
        "card_subtitle": "2026 / 中国大陆 / 剧情 悬疑",
    })
    monkeypatch.setattr(douban_mod, "douban_http", lambda: http)
    d = lookup("https://www.douban.com/doubanapp/dispatch/movie/36883926")
    assert d["douban_id"] == "36883926"
    assert d["title"] == "心诉" and d["year"] == "2026" and d["kind"] == "tv"
    assert d["episodes_count"] == 30
    assert d["cover"].endswith("p1.jpg")
    assert http.calls[0].endswith("/movie/36883926")


def test_lookup_anime_from_genres(monkeypatch):
    http = RouteHttp(rexxar={"title": "某动画", "year": "2024", "type": "tv", "genres": ["动画"]})
    monkeypatch.setattr(douban_mod, "douban_http", lambda: http)
    assert lookup("23456")["kind"] == "anime"


def test_lookup_falls_back_to_pc_api(monkeypatch):
    """移动端接口挂了就退到 PC 端（没有封面）。"""
    http = RouteHttp(rexxar=None, abstract={"r": 0, "subject": {
        "id": "36678425", "subtype": "TV", "title": "新聊斋 (2026)", "release_year": "2026",
        "types": ["剧情"], "is_tv": True, "episodes_count": "40"}})
    monkeypatch.setattr(douban_mod, "douban_http", lambda: http)
    d = lookup("36678425")
    assert d["title"] == "新聊斋" and d["kind"] == "tv" and d["cover"] == ""
    assert len(http.calls) == 2


def test_lookup_both_fail(monkeypatch):
    monkeypatch.setattr(douban_mod, "douban_http", lambda: RouteHttp())
    with pytest.raises(DoubanError):
        lookup("99999999")


@pytest.mark.parametrize("raw", [
    "https://www.douban.com/doubanapp/dispatch/movie/36883926",
    "https://www.douban.com/doubanapp/dispatch/tv/36883926",
    "https://m.douban.com/movie/subject/36883926/",
    "https://m.douban.com/rexxar/api/v2/tv/36883926",
    "https://www.douban.com/doubanapp/dispatch?uri=/movie/36883926",
    "https://www.douban.com/doubanapp/dispatch/movie/36883926?from=group",
])
def test_mobile_links(raw):
    assert normalize_douban_id(raw) == "36883926"
