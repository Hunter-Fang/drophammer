"""豆瓣公开片单同步：解析、用户 ID 识别、反爬/登录墙识别、分页校验。"""
import httpx
import pytest

from app.douban_list import (
    DoubanListError,
    DoubanRateLimitError,
    extract_user_id,
    fetch_list,
    parse_list_html,
)

FIXTURE = "tests/fixtures/douban_wish_page1.html"


def _fixture() -> str:
    with open(FIXTURE, encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------ 用户 ID

@pytest.mark.parametrize("raw,expect", [
    ("ahbei", "ahbei"),
    (" 1234567 ", "1234567"),
    ("https://www.douban.com/people/ahbei/", "ahbei"),
    ("https://movie.douban.com/people/ahbei/wish", "ahbei"),
    ("https://m.douban.com/user/123456", "123456"),
    ("https://www.douban.com/doubanapp/dispatch?uri=/user/123456", "123456"),
    ("https://www.douban.com/doubanapp/dispatch?uri=%2Fpeople%2Fmy.name", "my.name"),
    ("douban://douban.com/people/someone", "someone"),
    ("我在豆瓣标记了想看 https://www.douban.com/people/ahbei/ 快看", "ahbei"),
])
def test_extract_user_id(raw, expect):
    assert extract_user_id(raw) == expect


@pytest.mark.parametrize("raw", ["", "   ", "https://example.com/people/ahbei", "https://www.douban.com/subject/123"])
def test_extract_user_id_rejects_garbage(raw):
    with pytest.raises(DoubanListError):
        extract_user_id(raw)


# ------------------------------------------------------------------ 页面解析

def test_parse_real_page():
    page = parse_list_html(_fixture())
    assert len(page.items) == 15
    assert page.declared_total == 77
    assert page.nickname == "阿北"
    assert page.next_url and "start=15" in page.next_url
    assert page.total_pages == 6 and page.this_page == 1
    first = page.items[0]
    assert first["subject_id"] == "26647117"
    assert first["title"] == "暴裂无声"          # 「主标题 / 别名」只取主标题
    assert first["year"] == 2017
    assert first["marked_date"] == "2018-04-06"
    assert first["cover"].startswith("https://img")


def test_parse_counts_tombstones():
    html = """<div class="grid-view">
      <div class="item"><div class="info"><ul><li class="title"><a href="https://movie.douban.com/subject/1/">A</a></li>
        <li class="intro">2020 / 中国</li><li><span class="date">2026-12-01</span></li></ul></div></div>
      <div class="item"><div class="info"><ul><li>条目不存在</li></ul></div></div>
    </div>"""
    page = parse_list_html(html)
    assert len(page.items) == 1 and page.tombstones == 1


# ------------------------------------------------------------------ 抓取（假客户端）

class FakeClient:
    """按 URL 返回预设响应；stream() 模拟 httpx 的流式上下文。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def stream(self, method, url):
        self.calls.append(url)
        status, headers, body = self.routes[url]
        resp = httpx.Response(status_code=status, headers=headers, content=body.encode("utf-8"),
                              request=httpx.Request(method, url))
        return _Ctx(resp)

    def close(self):
        pass


class _Ctx:
    def __init__(self, resp):
        self.resp = resp

    def __enter__(self):
        return self.resp

    def __exit__(self, *a):
        return False


def _ok(body):
    return (200, {}, body)


BASE = "https://movie.douban.com/people/ahbei/wish"


def test_fetch_merges_pages_and_reports_snapshot():
    page1 = _fixture()
    page2 = """<div class="grid-view"><div class="item"><div class="info"><ul>
        <li class="title"><a href="https://movie.douban.com/subject/999/">新片</a></li>
        <li class="intro">2026 / 中国</li><li><span class="date">2026-12-29</span></li>
        </ul></div></div></div><div class="paginator"><span class="thispage" data-total-page="2">2</span></div>"""
    client = FakeClient({
        BASE: _ok(page1),
        BASE + "?start=15&sort=time&mode=grid&filter=all&type=all": _ok(page2),
    })
    items, snap, nick = fetch_list("ahbei", ("wish",), client=client, sleep=lambda _: None)
    assert nick == "阿北"
    assert snap["visible"] == 16
    assert any(i["subject_id"] == "999" for i in items)
    assert snap["declared"] == 77                 # 页面声明 77 条
    assert snap["visibility_gap"] is True         # 实际只拿到 16 条 → 标记缺口，不当成完整片单


def test_rate_limit_and_login_wall_are_told_apart():
    with pytest.raises(DoubanRateLimitError):
        fetch_list("ahbei", client=FakeClient({BASE: (403, {}, "")}), sleep=lambda _: None)
    with pytest.raises(DoubanRateLimitError):
        fetch_list("ahbei", client=FakeClient({BASE: (302, {"location": "https://sec.douban.com/b"}, "")}),
                   sleep=lambda _: None)
    with pytest.raises(DoubanListError) as e:
        fetch_list("ahbei", client=FakeClient({BASE: (302, {"location": "https://accounts.douban.com/passport/login"}, "")}),
                   sleep=lambda _: None)
    assert "登录" in str(e.value) or "未公开" in str(e.value)


def test_captcha_page_stops_sync():
    body = "<html><body>访问豆瓣的方式有点像机器人，请完成安全验证</body></html>"
    with pytest.raises(DoubanRateLimitError):
        fetch_list("ahbei", client=FakeClient({BASE: _ok(body)}), sleep=lambda _: None)


def test_hijacked_next_link_is_rejected():
    body = """<div class="grid-view"><div class="item"><div class="info"><ul>
      <li class="title"><a href="https://movie.douban.com/subject/1/">A</a></li></ul></div></div></div>
      <span class="next"><a href="https://evil.example.com/steal">后页</a></span>"""
    with pytest.raises(DoubanListError) as e:
        fetch_list("ahbei", client=FakeClient({BASE: _ok(body)}), sleep=lambda _: None)
    assert "分页地址异常" in str(e.value)


def test_count_mismatch_refuses_to_update():
    """页面说 5 条，实际只有 1 条且没到最后一页 → 拒绝更新片单。"""
    body = """<h1>某人想看的电影(5)</h1><div class="grid-view"><div class="item"><div class="info"><ul>
      <li class="title"><a href="https://movie.douban.com/subject/1/">A</a></li></ul></div></div></div>"""
    with pytest.raises(DoubanListError) as e:
        fetch_list("ahbei", client=FakeClient({BASE: _ok(body)}), sleep=lambda _: None)
    assert "不一致" in str(e.value)


def test_empty_public_list_is_not_an_error():
    body = "<h1>某人想看的电影(0)</h1><div class='grid-view'></div><p>还没有标记</p>"
    items, snap, _ = fetch_list("ahbei", client=FakeClient({BASE: _ok(body)}), sleep=lambda _: None)
    assert items == [] and snap["visible"] == 0
