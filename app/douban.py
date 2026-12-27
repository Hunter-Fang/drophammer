"""豆瓣条目信息：录入豆瓣影音 ID 后自动带出片名 / 年份 / 类型 / 集数。"""
from __future__ import annotations

import re

from .episode import clean_title, extract_year
from .http import UpstreamError, douban_http


class DoubanError(Exception):
    pass


def normalize_douban_id(text: str) -> str:
    """接受 '36678425'、'https://movie.douban.com/subject/36678425/'、'subject/36678425' 等。"""
    s = (text or "").strip()
    if not s:
        raise DoubanError("请填写豆瓣影音 ID 或豆瓣条目链接")
    m = re.search(r"subject[/=](\d{5,12})", s)
    if m:
        return m.group(1)
    m = re.fullmatch(r"\s*(\d{5,12})\s*", s)
    if m:
        return m.group(1)
    raise DoubanError("无法识别的豆瓣 ID（应为 7~9 位数字，或包含 /subject/<id>/ 的链接）")


def lookup(subject_id: str) -> dict:
    """调豆瓣 j/subject_abstract 取条目概要。"""
    sid = normalize_douban_id(subject_id)
    try:
        data = douban_http().get_json(
            "https://movie.douban.com/j/subject_abstract", params={"subject_id": sid}
        )
    except UpstreamError as e:
        raise DoubanError(f"豆瓣接口请求失败: {e}") from e
    if data.get("r") != 0 or not isinstance(data.get("subject"), dict):
        raise DoubanError("豆瓣条目不存在或暂不可用")
    sub = data["subject"]
    raw_title = str(sub.get("title") or "").strip()
    year = str(sub.get("release_year") or "") or extract_year(raw_title)
    types = [str(t) for t in (sub.get("types") or [])]
    is_tv = bool(sub.get("is_tv")) or str(sub.get("subtype") or "").upper() == "TV"
    is_anime = any(t in ("动画", "动漫") for t in types) or str(sub.get("subtype") or "") in ("anime",)
    if is_anime:
        kind = "anime"
    elif is_tv:
        kind = "tv"
    else:
        kind = "movie"
    episodes_count = sub.get("episodes_count") or ""
    try:
        episodes_count = int(episodes_count)
    except (TypeError, ValueError):
        episodes_count = None
    return {
        "douban_id": sid,
        "raw_title": raw_title,
        "title": clean_title(raw_title),
        "year": year,
        "kind": kind,
        "subtype": str(sub.get("subtype") or ""),
        "episodes_count": episodes_count,
        "types": types,
        "url": str(sub.get("url") or f"https://movie.douban.com/subject/{sid}/"),
    }
