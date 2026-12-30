"""豆瓣公开片单（想看 / 在看 / 看过）同步：把「在豆瓣点一下想看」变成追更计划。

设计要点（都是被真实页面逼出来的）
- **不跟随重定向**：只有这样才能分辨「被反爬墙挡了」（sec.douban.com / 验证码）、「片单不公开或要登录」
  （accounts.douban.com）和「页面异常跳转」，而不是把登录页当成片单解析。
- **宁可不更新，也不污染基线**：页面声明的总数和实际解析出的条目数对不上、出现「条目不存在/已删除/
  不可见/私密」这类墓碑条目时，只标记可见性缺口并放弃本次更新。
- **分页不许被劫持**：下一页必须是 https + movie.douban.com + 同一个人的同一个片单路径。
- **反爬就退避**：403/418/429 与验证码文案统一抛 `DoubanRateLimitError`，由调用方做指数退避。
- 响应体有大小上限；抓取走全局限速器，不给豆瓣添压力。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import httpx

from .http import douban_http

LIST_STATUSES = ("wish", "do", "collect")
_STATUS_LABEL = {"wish": "想看", "do": "在看", "collect": "看过"}
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
MAX_HTML_BYTES = 2 * 1024 * 1024
PAGE_SLEEP = 0.5

_RE_UID = re.compile(r"[A-Za-z0-9._-]{1,80}")
_RE_SUBJECT = re.compile(r"/subject/(\d+)/?")
_RE_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_RE_DECLARED = re.compile(r"(?:想看|在看|看过)[^（(]{0,12}[（(]\s*(\d+)\s*[)）]")
_RE_NICK = re.compile(r"^(.+?)\s*(?:想看|在看|看过)的(?:电影|影视|电视剧|剧集|动漫)")
_CAPTCHA = re.compile(r"captcha|安全验证|异常请求|访问豆瓣的方式有点像机器人", re.I)
_TOMBSTONE = re.compile(r"条目不存在|已不存在|已删除|不可见|私密")


class DoubanListError(ValueError):
    """可以原样展示给用户的错误。"""


class DoubanRateLimitError(DoubanListError):
    """被反爬限流或要求验证码：调用方应当退避，不要立刻重试。"""


# ------------------------------------------------------------------ 用户 ID

def is_valid_uid(uid: str) -> bool:
    if not uid or not (1 <= len(uid) <= 80):
        return False
    if uid.startswith(".") or uid.endswith(".") or ".." in uid:
        return False
    return bool(_RE_UID.fullmatch(uid))


def _resolve_shortlink(url: str) -> str:
    """展开豆瓣短链（douc.cc / v.douban.com 之类），只接受跳回 douban.com 的目标。"""
    try:
        with httpx.Client(timeout=httpx.Timeout(5.0, connect=3.0), follow_redirects=False,
                          headers={"User-Agent": BROWSER_UA}) as c:
            with c.stream("GET", url) as resp:
                loc = (resp.headers.get("location") or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    if not loc:
        return ""
    u = urlsplit(loc)
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not (host == "douban.com" or host.endswith(".douban.com")):
        raise DoubanListError("短链目标不是有效的豆瓣主页地址")
    return loc


def extract_user_id(raw: str) -> str:
    """从「豆瓣主页链接 / 手机 App 分享文本 / 短链 / 纯 ID」里取出豆瓣用户 ID。"""
    text = (raw or "").strip()
    if not text:
        raise DoubanListError("请粘贴豆瓣个人主页链接或豆瓣 ID")

    short = re.search(r"https?://(?:douc\.cc|v\.douban\.com)/[A-Za-z0-9_-]{1,32}", text)
    if short:
        expanded = _resolve_shortlink(short.group(0))
        if expanded:
            text = f"{expanded} {text}"

    # 手机 App 分享链接：douban.com/doubanapp/dispatch?uri=/user/123 或 %2Fpeople%2Fname
    for m in re.finditer(r"https?://[^\s\"'<>]+", text):
        u = urlsplit(m.group(0))
        host = (u.hostname or "").lower()
        if host == "douban.com" or host.endswith(".douban.com"):
            for uri_val in parse_qs(u.query).get("uri", []):
                dm = re.search(r"/(?:people|user)/([A-Za-z0-9._-]{1,80})", unquote(uri_val))
                if dm and is_valid_uid(dm.group(1).strip(".")):
                    return dm.group(1).strip(".")

    for target in (text, unquote(text)):
        for pat in (r"douban://douban\.com/(?:people|user)/([A-Za-z0-9._-]{1,80})",
                    r"(?:^|https?://)(?:[A-Za-z0-9-]+\.)?douban\.com/(?:people|user)/([A-Za-z0-9._-]{1,80})"):
            m = re.search(pat, target)
            if m and is_valid_uid(m.group(1).strip(".")):
                return m.group(1).strip(".")

    if "://" in text or "/" in text.strip("/"):
        raise DoubanListError("没识别出豆瓣 ID，粘贴豆瓣个人主页链接或数字 ID 就行")

    cleaned = text.strip("/@ \t\r\n")
    if is_valid_uid(cleaned):
        return cleaned
    raise DoubanListError("没识别出豆瓣 ID，粘贴豆瓣个人主页链接或数字 ID 就行")


# ------------------------------------------------------------------ 页面解析

@dataclass
class _RawItem:
    links: list[dict] = field(default_factory=list)      # {href, text, title, in_title}
    intro_text: str = ""
    date_text: str = ""
    img_src: str = ""
    img_alt: str = ""
    text: str = ""


@dataclass
class Page:
    items: list[dict] = field(default_factory=list)
    tombstones: int = 0
    next_url: str = ""
    total_pages: int | None = None
    this_page: int | None = None
    declared_total: int | None = None
    nickname: str = ""
    has_container: bool = False
    empty_hint: bool = False


# 这些标签没有结束标签，栈里不能压它们（否则嵌套会错位）
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
         "param", "source", "track", "wbr"}


class _ListParser(HTMLParser):
    """把豆瓣片单页解析成条目 + 分页信息（只用标准库，不引第三方解析器）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page = Page()
        self._items: list[_RawItem] = []
        self._cur: _RawItem | None = None
        self._cur_depth = 0
        self._stack: list[tuple[str, set[str]]] = []
        self._heading = ""
        self._in_heading = False
        self._thispage: tuple[int, dict] | None = None
        self._thispage_text = ""
        self._open_link: int | None = None

    # -- 工具
    @staticmethod
    def _classes(attrs) -> set[str]:
        for k, v in attrs:
            if k == "class" and v:
                return set(v.split())
        return set()

    @staticmethod
    def _attr(attrs, name: str) -> str:
        for k, v in attrs:
            if k == name:
                return v or ""
        return ""

    def _ancestors(self) -> set[str]:
        out: set[str] = set()
        for _, c in self._stack:
            out |= c
        return out

    # -- HTMLParser 钩子
    def handle_starttag(self, tag, attrs):
        classes = self._classes(attrs)
        if tag in ("div", "li") and "item" in classes and self._cur is None:
            self._cur = _RawItem()
            self._items.append(self._cur)
        if tag not in _VOID:
            self._stack.append((tag, classes))
        if self._cur is not None and self._cur_depth == 0:
            self._cur_depth = len(self._stack)
        if "grid-view" in classes or "list-view" in classes:
            self.page.has_container = True
        if tag in ("h1", "title") and not self._heading:
            self._in_heading = True
        if tag == "span" and "thispage" in classes:
            self._thispage = (len(self._stack), {k: (v or "") for k, v in attrs})
            self._thispage_text = ""
        if tag == "link" and self._attr(attrs, "rel") == "next" and not self.page.next_url:
            self.page.next_url = self._attr(attrs, "href")
        if tag == "img" and self._cur is not None:
            if not self._cur.img_src:
                self._cur.img_src = self._attr(attrs, "src")
            if not self._cur.img_alt:
                self._cur.img_alt = self._attr(attrs, "alt")
        if tag == "a":
            href = self._attr(attrs, "href")
            if self._cur is not None and _RE_SUBJECT.search(href or ""):
                self._cur.links.append({
                    "href": href, "text": "", "title": self._attr(attrs, "title"),
                    "in_title": "title" in self._ancestors(),
                })
                self._open_link = len(self._cur.links) - 1
            if "next" in self._ancestors() and href and not self.page.next_url:
                self.page.next_url = href

    def handle_startendtag(self, tag, attrs):
        # 自闭合标签（<img/>、<link/>）：只当开始标签处理，不能再弹栈
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break
        if tag == "a":
            self._open_link = None
        if self._cur is not None and len(self._stack) < self._cur_depth:
            self._cur = None
            self._cur_depth = 0
        if tag in ("h1", "title"):
            self._in_heading = False
        if self._thispage is not None and len(self._stack) < self._thispage[0]:
            try:
                self.page.total_pages = int(self._thispage[1].get("data-total-page") or 0) or None
                self.page.this_page = int(self._thispage_text.strip() or 0) or None
            except ValueError:
                pass
            self._thispage = None

    def handle_data(self, data):
        if self._in_heading:
            self._heading += data
        if self._thispage is not None:
            self._thispage_text += data
        if self._cur is None:
            return
        self._cur.text += data
        if self._open_link is not None:
            self._cur.links[self._open_link]["text"] += data
        anc = self._ancestors()
        if "intro" in anc:
            self._cur.intro_text += data
        elif "date" in anc:
            self._cur.date_text += data

    # -- 收尾
    def finish(self, raw_html: str) -> Page:
        page = self.page
        heading = re.sub(r"\s+", " ", self._heading).strip()
        m = _RE_DECLARED.search(heading)
        if m:
            page.declared_total = int(m.group(1))
        nm = _RE_NICK.match(heading)
        if nm and nm.group(1).strip() not in ("", "我"):
            page.nickname = nm.group(1).strip()[:60]
        page.empty_hint = ("还没有" in raw_html) or ("尚未" in raw_html)

        for raw in self._items:
            links = [x for x in raw.links if _RE_SUBJECT.search(x["href"] or "")]
            if not links:
                if _TOMBSTONE.search(raw.text) or (page.has_container and not any(x["in_title"] for x in raw.links)):
                    page.tombstones += 1
                    continue
                raise DoubanListError("豆瓣条目解析不完整，未更新片单")
            sid = _RE_SUBJECT.search(links[0]["href"]).group(1)  # type: ignore[union-attr]
            title = ""
            for link in links:
                if link["in_title"] and link["text"].strip():
                    title = link["text"].strip()
                    break
            if not title:
                for link in links:
                    if link["text"].strip():
                        title = link["text"].strip()
                        break
            if not title:
                title = links[0]["title"].strip() or raw.img_alt.strip()
            if not title:
                page.tombstones += 1
                continue
            titles = [v.strip() for v in title.split(" / ") if v.strip()]
            primary = titles[0] if titles else title
            ym = _RE_YEAR.search(raw.intro_text or "")
            page.items.append({
                "subject_id": sid,
                "title": primary,
                "year": int(ym.group(1)) if ym else None,
                "cover": raw.img_src,
                "marked_date": (raw.date_text or "").strip(),
            })
        return page


def parse_list_html(html: str) -> Page:
    p = _ListParser()
    p.feed(html)
    p.close()
    return p.finish(html)


# ------------------------------------------------------------------ 抓取

def _client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(15.0, connect=8.0),
        follow_redirects=False,                      # 关键：不跟随，才能识别反爬与登录墙
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )


def _get_html(client: httpx.Client, url: str) -> str:
    douban_http().limiter.wait()                     # 与其它豆瓣请求共用全局限速
    with client.stream("GET", url) as resp:
        if resp.status_code in (403, 418, 429):
            raise DoubanRateLimitError("豆瓣暂时限制访问（反爬保护），已自动退避，请稍后再试")
        if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
            loc = (resp.headers.get("location") or "").lower()
            if "sec.douban.com" in loc or "captcha" in loc or "misc/sorry" in loc:
                raise DoubanRateLimitError("豆瓣触发安全验证，已暂停同步并自动退避；请稍后再试")
            if "accounts.douban.com" in loc or "/login" in loc or "passport" in loc:
                raise DoubanListError("豆瓣片单需要登录或未公开，请确认豆瓣主页片单对所有人可见")
            raise DoubanListError("豆瓣页面发生异常跳转，已停止同步")
        if resp.status_code >= 400:
            raise DoubanListError(f"豆瓣返回 HTTP {resp.status_code}")
        buf = bytearray()
        for block in resp.iter_bytes():
            buf.extend(block)
            if len(buf) > MAX_HTML_BYTES:
                raise DoubanListError("豆瓣页面响应超过大小限制")
        return bytes(buf).decode("utf-8", errors="replace")


def fetch_list(user_id: str, statuses=("wish",), max_pages: int = 100, on_preview=None,
               sleep=None, client=None) -> tuple[list[dict], dict, str]:
    """拉取某人的公开片单。

    返回 (条目列表, 快照, 昵称)。快照里 visible/declared/visibility_gap/truncated
    用来判断「这次的数据到底完不完整」。
    """
    import time as _time

    if not is_valid_uid(user_id):
        raise DoubanListError("豆瓣用户 ID 格式不正确")
    sleep = sleep or _time.sleep
    statuses = [s for s in statuses if s in LIST_STATUSES] or ["wish"]

    items: dict[str, dict] = {}
    snapshot = {"visible": 0, "declared": 0, "visibility_gap": False, "truncated": False}
    nickname = ""
    preview_emitted = False
    own_client = client is None
    client = client or _client()
    try:
        for idx, status in enumerate(statuses):
            is_last_status = idx == len(statuses) - 1
            url = f"https://movie.douban.com/people/{quote(user_id)}/{status}"
            visited: set[str] = set()
            status_ids: set[str] = set()
            tombstones = 0
            declared_total = None
            verified_last_page = False
            for page_no in range(max_pages):
                if url in visited:
                    raise DoubanListError("豆瓣分页循环，结果不完整")
                visited.add(url)
                html = _get_html(client, url)
                if _CAPTCHA.search(html):
                    raise DoubanRateLimitError("豆瓣要求验证，已停止同步；请稍后在豆瓣处理")
                page = parse_list_html(html)
                if page_no == 0:
                    declared_total = page.declared_total
                    if page.nickname:
                        nickname = page.nickname
                for it in page.items:
                    it["douban_status"] = status
                    if it["subject_id"] not in items:
                        items[it["subject_id"]] = it
                    status_ids.add(it["subject_id"])
                tombstones += page.tombstones
                if page.tombstones:
                    snapshot["visibility_gap"] = True

                if not page.items and not page.tombstones and not (page.has_container or page.empty_hint):
                    raise DoubanListError("无法读取豆瓣公开片单，未更新片单")

                if on_preview and not preview_emitted and (page_no >= 2 or (not page.next_url and is_last_status)):
                    preview_emitted = True
                    on_preview(list(items.values()), dict(snapshot), nickname,
                               not page.next_url and is_last_status)

                if not page.next_url:
                    if page.total_pages and page.this_page:
                        if page.this_page != page_no + 1 or page.this_page != page.total_pages:
                            raise DoubanListError("豆瓣分页提前结束，结果不完整")
                        verified_last_page = True
                    elif page_no == 0 and tombstones > 0:
                        verified_last_page = True
                    break

                next_url = urljoin(url, page.next_url)
                u = urlsplit(next_url)
                expected = f"/people/{quote(user_id)}/{status}"
                if (u.scheme != "https" or u.netloc != "movie.douban.com"
                        or not (u.path.startswith(expected) or unquote(u.path).startswith(expected))):
                    raise DoubanListError("豆瓣分页地址异常")
                url = next_url
                if page_no + 1 == max_pages:
                    if status_ids or tombstones:
                        snapshot["visibility_gap"] = True
                        snapshot["truncated"] = True
                        verified_last_page = True
                        break
                    raise DoubanListError("豆瓣分页超过限制，结果不完整")
                sleep(PAGE_SLEEP)

            if declared_total is not None and len(status_ids) != declared_total:
                accounted = len(status_ids) + tombstones
                if not verified_last_page or len(status_ids) > declared_total or accounted == 0:
                    raise DoubanListError("豆瓣页面总数与已解析条目不一致，结果不完整；未更新片单")
                snapshot["visibility_gap"] = True
            snapshot["declared"] += declared_total if declared_total is not None else len(status_ids)
    finally:
        if own_client:
            client.close()

    snapshot["visible"] = len(items)
    return list(items.values()), snapshot, nickname
