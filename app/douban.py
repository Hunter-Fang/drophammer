"""豆瓣条目信息：录入豆瓣影音 ID 或链接后自动带出片名 / 年份 / 类型 / 集数 / 封面。

取数顺序：移动端 rexxar 接口（带封面）→ PC 端 j/subject_abstract 兜底
（PC 端接口现在会被反爬墙 302 到 sec.douban.com，所以优先走移动端）。
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from .episode import clean_title, extract_year
from .http import UpstreamError, douban_http

REXXAR = "https://m.douban.com/rexxar/api/v2"
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


class DoubanError(Exception):
    pass


def normalize_douban_id(text: str) -> str:
    """接受各种形态的豆瓣 ID / 链接：

    - 纯数字：`36678425`
    - PC 条目页：`https://movie.douban.com/subject/36678425/`
    - 移动端 App 分享链接：`https://www.douban.com/doubanapp/dispatch/movie/36883926`
    - 移动端网页 / rexxar：`https://m.douban.com/movie/subject/36678425/`、`.../rexxar/api/v2/tv/36883926`
    """
    s = (text or "").strip()
    if not s:
        raise DoubanError("请填写豆瓣影音 ID 或豆瓣条目链接")
    m = re.search(r"subject[/=](\d{5,12})", s)
    if m:
        return m.group(1)
    if "douban" in s.lower():
        # 移动端链接的 ID 一般在路径末尾；老版 App 分享链接放在 ?uri=/movie/<id> 里。
        # 只认路径和这几个跳转参数，避免把 ?from=20260101 这种日期当成 ID。
        ids = re.findall(r"(?<!\d)(\d{5,12})(?!\d)", _link_path(s))
        if ids:
            return ids[-1]
        for value in _link_params(s):
            ids = re.findall(r"(?<!\d)(\d{5,12})(?!\d)", value)
            if ids:
                return ids[-1]
    m = re.fullmatch(r"\s*(\d{5,12})\s*", s)
    if m:
        return m.group(1)
    raise DoubanError("无法识别的豆瓣 ID（应为 5~12 位数字，或豆瓣条目链接）")


_JUMP_PARAMS = ("uri", "url", "path", "link", "redirect", "target")


def _link_path(text: str) -> str:
    if "://" in text:
        return urlparse(text).path
    return text.split("?")[0].split("#")[0]


def _link_params(text: str) -> list[str]:
    if "://" not in text:
        return []
    q = parse_qs(urlparse(text).query)
    out: list[str] = []
    for key in _JUMP_PARAMS:
        out.extend(q.get(key, []))
    return out


def _rexxar(sid: str) -> dict | None:
    """移动端接口：条目不存在返回 None；网络/反爬失败也返回 None（交给兜底）。"""
    try:
        data = douban_http().get_json(
            f"{REXXAR}/movie/{sid}",
            headers={"User-Agent": MOBILE_UA,
                     "Referer": f"https://m.douban.com/movie/subject/{sid}/",
                     "Accept": "application/json"},
        )
    except UpstreamError:
        return None
    if not isinstance(data, dict) or not data.get("title"):
        return None
    return data


def _abstract(sid: str) -> dict | None:
    """PC 端 j/subject_abstract（现在会被反爬墙挡，只作兜底）。"""
    try:
        data = douban_http().get_json(
            "https://movie.douban.com/j/subject_abstract", params={"subject_id": sid})
    except UpstreamError:
        return None
    if data.get("r") != 0 or not isinstance(data.get("subject"), dict):
        return None
    return data["subject"]


def _pubdate(d) -> str:
    """首播日期（YYYYMMDD）：跨分享命名对齐时当「第 1 集」的锚点。"""
    for raw in (d.get("pubdate") or []):
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", str(raw))
        if m:
            return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    return ""


def _duration_minutes(durations) -> int | None:
    """豆瓣 durations 形如 ['65分钟'] / ['45分钟'] / ['120分钟']；取第一个能解析的。"""
    for raw in durations or []:
        m = re.search(r"(\d{1,4})\s*分钟", str(raw))
        if m:
            return int(m.group(1))
    return None


def _aliases(d) -> list[str]:
    """条目的其它名字：aka（别名）+ original_title（原名）。用于候选相关性匹配。"""
    out: list[str] = []
    for key in ("aka", "aliases"):
        for v in (d.get(key) or []):
            s = str(v).strip()
            if s and s not in out:
                out.append(s)
    orig = str(d.get("original_title") or "").strip()
    if orig and orig not in out:
        out.append(orig)
    return out


def _from_rexxar(sid: str, d: dict) -> dict:
    genres = [str(g) for g in (d.get("genres") or [])]
    subtype = str(d.get("type") or "").lower()
    kind = "anime" if any(g in ("动画", "动漫") for g in genres) else ("tv" if subtype == "tv" else "movie")
    try:
        episodes = int(d.get("episodes_count") or 0) or None
    except (TypeError, ValueError):
        episodes = None
    pic = d.get("pic") or {}
    cover = str(pic.get("normal") or pic.get("large") or d.get("cover_url") or "")
    return {
        "douban_id": sid,
        "raw_title": str(d.get("title") or "").strip(),
        "title": clean_title(str(d.get("title") or "")),
        "year": str(d.get("year") or "") or extract_year(str(d.get("title") or "")),
        "kind": kind,
        "subtype": subtype,
        "episodes_count": episodes,
        "aliases": _aliases(d),
        "duration_minutes": _duration_minutes(d.get("durations")),
        "pubdate": _pubdate(d),
        "types": genres,
        "url": f"https://movie.douban.com/subject/{sid}/",
        "cover": cover,
        "card_subtitle": str(d.get("card_subtitle") or ""),
        "intro": str(d.get("intro") or ""),
    }


def _from_abstract(sid: str, sub: dict) -> dict:
    raw_title = str(sub.get("title") or "").strip()
    types = [str(t) for t in (sub.get("types") or [])]
    is_tv = bool(sub.get("is_tv")) or str(sub.get("subtype") or "").upper() == "TV"
    is_anime = any(t in ("动画", "动漫") for t in types) or str(sub.get("subtype") or "") in ("anime",)
    kind = "anime" if is_anime else ("tv" if is_tv else "movie")
    try:
        episodes = int(sub.get("episodes_count") or 0) or None
    except (TypeError, ValueError):
        episodes = None
    return {
        "douban_id": sid,
        "raw_title": raw_title,
        "title": clean_title(raw_title),
        "year": str(sub.get("release_year") or "") or extract_year(raw_title),
        "kind": kind,
        "subtype": str(sub.get("subtype") or ""),
        "episodes_count": episodes,
        "aliases": _aliases(sub),
        "duration_minutes": _duration_minutes(sub.get("durations")),
        "types": types,
        "url": str(sub.get("url") or f"https://movie.douban.com/subject/{sid}/"),
        "cover": "",                      # PC 端接口不给封面
        "card_subtitle": "",
        "intro": "",
    }


def lookup(subject_id: str) -> dict:
    """取条目概要。移动端接口优先（带封面），PC 端兜底。"""
    sid = normalize_douban_id(subject_id)
    data = _rexxar(sid)
    if data:
        return _from_rexxar(sid, data)
    sub = _abstract(sid)
    if sub:
        return _from_abstract(sid, sub)
    raise DoubanError("豆瓣条目不存在或暂不可用（豆瓣接口可能被限流，稍后再试）")


def fetch_cover(subject_id: str) -> str:
    """只取封面地址（给已有追更补封面用）。"""
    try:
        return lookup(subject_id).get("cover") or ""
    except DoubanError:
        return ""
