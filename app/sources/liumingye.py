"""下歌吧（so.liumingye.cn）网盘资源搜索适配器。

从站点前端脚本里确认的两个接口：
  GET  /api/source/search?q=&page=&pageSize=10&pan=quark&sort=newest&exact=true
  POST /api/source/geturl {"id": "<候选id>", "type": "quark"}  ->  {"url": "https://pan.quark.cn/s/xxxx"}

注意：该站 robots.txt 对 /search 声明了 Disallow，这里只做个人低频访问（全局限速 1.3s/请求），
不要调高频率；站点改版/加验证码时本适配器会报错断开，不会硬刷。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .. import db
from ..http import UpstreamError, search_http


@dataclass
class SourceItem:
    id: str
    title: str
    snippet: str
    created_at: str
    type: str = "quark"
    source: str = "liumingye"

    def to_dict(self) -> dict:
        return asdict(self)


class LiumingyeSource:
    id = "liumingye"
    label = "下歌吧"
    url_cache_hours = 12

    def __init__(self, base: str):
        self.base = base.rstrip("/")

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
        items = []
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
        return items

    def resolve_url(self, item_id: str, pan: str = "quark", use_cache: bool = True) -> str:
        """把候选 id 换成夸克分享链接（带 12h 本地缓存）。"""
        if use_cache:
            cached = db.cache_get_url(item_id, self.url_cache_hours)
            if cached:
                return cached
        data = search_http().post_json(
            f"{self.base}/api/source/geturl",
            json={"id": item_id, "type": pan},
        )
        url = str(data.get("url") or "").strip()
        if not url.startswith("http"):
            raise UpstreamError(f"取链接失败: {data.get('message') or data.get('error') or '无返回'}")
        if "quark.cn" not in url:
            raise UpstreamError(f"返回的不是夸克链接: {url}")
        db.cache_put_url(item_id, url)
        return url
