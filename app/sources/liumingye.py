"""下歌吧（so.liumingye.cn）网盘资源搜索适配器。

站点有两路结果，缺一不可：
1. **本地资源**：`GET /api/source/search`，站点自建索引；
2. **全网搜**：`GET /api/other/web_search`（SSE 流式），聚合 finder-夸克 / gg / jnn / xiaokupan 等外部来源。
   很多资源只在全网搜里有——只查本地资源会「明明搜得到却搜不到」。

取链接统一走 `POST /api/source/geturl`：本地资源传 `{"id": ...}`，
全网搜要把整条结果（含加密 url 字段）原样回传才给真链接。

注意：该站 robots.txt 对 /search 声明了 Disallow，这里只做低频访问（全局限速 1.3s/请求），
不要调高频率；站点改版/加验证码时本适配器会报错断开，不会硬刷。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .. import db
from ..http import UpstreamError, search_http

WEB_SEARCH_PATH = "/api/other/web_search"
WEB_MAX_ITEMS = 40          # 单个关键词最多收多少条全网搜结果
WEB_TIMEOUT = 25.0


@dataclass
class SourceItem:
    id: str
    title: str
    snippet: str
    created_at: str
    type: str = "quark"
    source: str = "liumingye"
    web: bool = False                 # 来自全网搜
    raw: dict = field(default_factory=dict)   # 全网搜结果原样保留，取链接时要整条回传


class LiumingyeSource:
    id = "liumingye"
    label = "下歌吧"
    url_cache_hours = 12

    def __init__(self, base: str):
        self.base = base.rstrip("/")

    # ------------------------------------------------------------------ 本地资源
    def search(self, keyword: str, page: int = 1, pan: str = "quark",
               sort: str = "newest", exact: bool = True, page_size: int = 10) -> list[SourceItem]:
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        params = {
            "q": keyword,
            "page": str(max(1, int(page))),
            "pageSize": str(page_size),
            "pan": pan,
            "sort": sort,
        }
        if exact:
            params["exact"] = "true"
        data = search_http().get_json(f"{self.base}/api/source/search", params=params)
        rows = data.get("data")
        if not isinstance(rows, list):
            raise UpstreamError("搜索站返回结构异常")
        items: list[SourceItem] = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            items.append(SourceItem(
                id=str(r.get("id")),
                title=str(r.get("title") or ""),
                snippet=str(r.get("menu") or ""),
                created_at=str(r.get("createdAt") or ""),
                type=str(r.get("type") or "quark"),
            ))
        if int(page) == 1:                      # 全网搜只在第一页做一次，避免重复请求
            items.extend(self.web_search(keyword, pan=pan))
        return items

    # ------------------------------------------------------------------ 全网搜（SSE）
    def web_search(self, keyword: str, pan: str = "quark") -> list[SourceItem]:
        """流式读取全网搜结果。失败不影响本地资源的结果。"""
        keyword = (keyword or "").strip()
        if not keyword:
            return []
        http = search_http()
        http.limiter.wait()
        items: list[SourceItem] = []
        try:
            with http.raw.stream("GET", f"{self.base}{WEB_SEARCH_PATH}", params={"title": keyword},
                                 timeout=WEB_TIMEOUT) as r:
                if r.status_code != 200:
                    return []
                for line in r.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    try:
                        ev = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    kind = ev.get("type")
                    if kind == "result":
                        d = ev.get("data") or {}
                        token = str(d.get("url") or "")
                        if str(d.get("type")) != pan or not token:
                            continue
                        items.append(SourceItem(
                            id="web:" + token,
                            title=str(d.get("title") or ""),
                            snippet=str(d.get("source") or ""),
                            created_at="",
                            type=pan,
                            source=str(d.get("source") or "web"),
                            web=True,
                            raw=dict(d),
                        ))
                        if len(items) >= WEB_MAX_ITEMS:
                            break
                    elif kind in ("done", "error"):
                        break
        except Exception:  # noqa: BLE001
            return items
        return items

    # ------------------------------------------------------------------ 取链接
    def resolve_url(self, item, pan: str = "quark", use_cache: bool = True) -> str:
        """把候选换成夸克分享链接。本地资源传 id；全网搜要把整条结果回传。"""
        if isinstance(item, SourceItem):
            item_id, raw, web = item.id, item.raw, item.web
        else:
            item_id, raw, web = str(item), None, str(item).startswith("web:")
        if use_cache:
            cached = db.cache_get_url(item_id, self.url_cache_hours)
            if cached:
                return cached
        body = dict(raw) if (web and raw) else {"id": item_id, "type": pan}
        data = search_http().post_json(
            f"{self.base}/api/source/geturl",
            json=body,
        )
        url = str(data.get("url") or "").strip()
        if not url.startswith("http"):
            raise UpstreamError(f"取链接失败: {data.get('message') or data.get('error') or '无返回'}")
        if "quark.cn" not in url:
            raise UpstreamError(f"返回的不是夸克链接: {url}")
        db.cache_put_url(item_id, url)
        return url
