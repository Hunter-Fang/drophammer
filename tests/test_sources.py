"""搜索源适配器：本地资源 + 全网搜（SSE）合并、取链接两种形态。"""
import json

import pytest

from app import sources
from app.sources.liumingye import LiumingyeSource, SourceItem

LOCAL = {"data": [{"id": "local-1", "title": "本地条目", "menu": "", "createdAt": "2026-12-01T00:00:00Z",
                   "type": "quark"}]}
WEB_EVENTS = [
    {"type": "result", "data": {"title": "全网条目 A", "url": "TOKEN-A", "source": "gg", "type": "quark"}},
    {"type": "result", "data": {"title": "百度条目", "url": "TOKEN-B", "source": "x", "type": "baidu"}},
    {"type": "result", "data": {"title": "全网条目 C", "url": "TOKEN-C", "source": "jnn", "type": "quark"}},
    {"type": "done"},
]


class _Stream:
    def __init__(self, events):
        self.status_code = 200
        self._lines = ["data: " + json.dumps(e, ensure_ascii=False) for e in events]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_lines(self):
        yield from self._lines


class _Raw:
    def __init__(self, events):
        self.events = events
        self.calls = []

    def stream(self, method, url, params=None, timeout=None):
        self.calls.append((url, params))
        return _Stream(self.events)


class _Limiter:
    def wait(self):
        return None


class FakeHttp:
    def __init__(self, local=None, web=None, geturl=None):
        self.local, self.web, self.geturl = local or LOCAL, web if web is not None else WEB_EVENTS, geturl
        self.raw = _Raw(self.web)
        self.limiter = _Limiter()
        self.posts = []

    def get_json(self, url, **kw):
        return self.local

    def post_json(self, url, json=None, **kw):
        self.posts.append((url, json))
        return self.geturl or {"url": "https://pan.quark.cn/s/abc123"}


@pytest.fixture
def src(monkeypatch):
    http = FakeHttp()
    monkeypatch.setattr("app.sources.liumingye.search_http", lambda: http)
    return LiumingyeSource("https://so.example"), http


def test_search_merges_local_and_web(src):
    s, http = src
    items = s.search("某剧", page=1, pan="quark", exact=True)
    assert [i.id for i in items] == ["local-1", "web:TOKEN-A", "web:TOKEN-C"]     # 非夸克的全网条目被丢掉
    assert [i.web for i in items] == [False, True, True]
    assert items[1].raw["source"] == "gg"
    assert http.raw.calls and http.raw.calls[0][1] == {"title": "某剧"}


def test_web_search_only_on_first_page(src):
    s, http = src
    s.search("某剧", page=1)
    s.search("某剧", page=2)
    assert len(http.raw.calls) == 1


def test_resolve_url_local_posts_id(src):
    s, http = src
    item = SourceItem(id="local-1", title="t", snippet="", created_at="")
    assert s.resolve_url(item) == "https://pan.quark.cn/s/abc123"
    assert http.posts[0][1] == {"id": "local-1", "type": "quark"}


def test_resolve_url_web_posts_whole_item(src):
    """全网搜结果必须整条回传（含加密 url），只传 id 会 404。"""
    s, http = src
    item = SourceItem(id="web:TOKEN-A", title="t", snippet="gg", created_at="", web=True,
                      raw={"title": "t", "url": "TOKEN-A", "source": "gg", "type": "quark"})
    assert s.resolve_url(item) == "https://pan.quark.cn/s/abc123"
    assert http.posts[0][1] == {"title": "t", "url": "TOKEN-A", "source": "gg", "type": "quark"}


def test_web_search_failure_keeps_local(src, monkeypatch):
    s, http = src
    http.raw = type("X", (), {"stream": lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))})()
    items = s.search("某剧", page=1)
    assert [i.id for i in items] == ["local-1"]


def test_resolve_rejects_non_quark_link(src, monkeypatch):
    s, http = src
    http.geturl = {"url": "https://pan.baidu.com/s/x"}
    with pytest.raises(Exception):
        s.resolve_url(SourceItem(id="x", title="t", snippet="", created_at=""))
