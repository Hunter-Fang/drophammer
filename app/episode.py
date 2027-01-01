"""从文件名 / 目录路径中解析季、集、清晰度等标签。

设计目标：对"野生"资源命名有足够容错——
    S01E27.mkv / EP28.mp4 / 第05集.mp4 / 28.mkv / 09.4K.HDR.60fps.mp4
    11素秋（五）.mp4 / 15-4K(1).mkv / 01-4K.高码率.zip / [06].mkv
以及从分享标题里读出"更新至 N 集"之类的进度信息。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts", ".mts",
    ".rmvb", ".rm", ".webm", ".m4v", ".mpg", ".mpeg", ".vob", ".iso", ".f4v",
}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz"}

# 广告 / 说明 / 引流类文件或目录
JUNK_WORDS = (
    "加群", "进群", "入群", "QQ群", "微信", "公众号", "防失联", "最新地址", "发布页",
    "扫码", "二维码", "欢迎加入", "频道号", "群号", "点击", "网址", "必看", "说明",
    "解压密码", "免费领取", "公告", "广告", "推广", "更多资源", "app下载", "APP下载",
)

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(s: str) -> int | None:
    """把 一~九百九十九 形式的数字转成 int；纯数字直接转。"""
    s = s.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if all(c in _CN_DIGITS for c in s):
        # 逐位（如 二〇二六）
        v = 0
        for c in s:
            v = v * 10 + _CN_DIGITS[c]
        return v
    total, cur = 0, 0
    for c in s:
        if c in _CN_DIGITS:
            cur = _CN_DIGITS[c]
        elif c == "十":
            total += (cur or 1) * 10
            cur = 0
        elif c == "百":
            total += (cur or 1) * 100
            cur = 0
        else:
            return None
    return total + cur


def ext_of(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1].lower()


def is_video(name: str) -> bool:
    return ext_of(name) in VIDEO_EXTS


def is_archive(name: str) -> bool:
    return ext_of(name) in ARCHIVE_EXTS


def is_junk(text: str) -> bool:
    t = text
    return any(w.lower() in t.lower() for w in JUNK_WORDS)


def basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def dirname(path: str) -> str:
    p = path.replace("\\", "/").rstrip("/")
    return p.rsplit("/", 1)[0] if "/" in p else ""


# ------------------------------------------------------------------ 集数

_RE_SXXEYY = re.compile(r"(?<![A-Z0-9])S(\d{1,2})[\s._-]*E[PX]?[\s._-]*(\d{1,4})(?![0-9])")
_RE_EP = re.compile(r"(?<![A-Z0-9])(?:EP|E)[\s._-]*(\d{1,4})(?![0-9])")
_RE_CN_EP = re.compile(r"第\s*([0-9]{1,4}|[零〇一二两三四五六七八九十百]{1,5})\s*[集话話期回]")
_RE_BRACKET_NUM = re.compile(r"[\[【(（]\s*0*(\d{1,3})\s*[\]】)）]")
_RE_LEAD_NUM = re.compile(r"^[\s\[【(（]*0*(\d{1,3})(?![0-9])")
_BAD_AFTER_NUM = ("FPS", "FRAME", "P", "K", "KBPS", "MBPS", "BIT", "HZ", "GB", "MB", "KB",
                  "BITRATE", "X", "KBS", "MBS")
_BAD_BEFORE_LEAD = ("1080", "2160", "720", "480", "2020", "2021", "2022", "2023", "2024",
                    "2025", "2026", "2027", "264", "265", "x264", "x265")

_RE_SEASON = [
    re.compile(r"(?<![A-Z0-9])S(\d{1,2})(?![0-9])"),
    re.compile(r"(?<![A-Z0-9])SEASON[\s._-]*(\d{1,2})(?![0-9])"),
    re.compile(r"第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*季"),
]


def _valid_ep(n: int) -> bool:
    return 1 <= n <= 2000


def _ep_with_src(name: str) -> tuple[int | None, str | None]:
    """从文件名解析集号，并说明它来自哪种写法。

    强：SxxEyy / EPxx / 第N集（剧集的正式编号）
    弱：第N期（综艺的「期」）、括号数字后缀（重复文件如 集结篇(1)）、裸数字开头
    ——同一个内容在不同分享里命名不一时，弱来源不可靠，有日期时应当让位给日期。
    """
    stem = name
    if "." in stem:
        stem = stem.rsplit(".", 1)[0]
    up = stem.upper()

    m = _RE_SXXEYY.search(up)
    if m and _valid_ep(int(m.group(2))):
        return int(m.group(2)), "sxxeyy"

    m = _RE_EP.search(up)
    if m and _valid_ep(int(m.group(1))):
        return int(m.group(1)), "ep"

    m = _RE_CN_EP.search(stem)
    if m:
        n = cn_to_int(m.group(1))
        if n is not None and _valid_ep(n):
            return n, ("cn_qi" if m.group(0).rstrip()[-1] in "期" else "cn_ji")

    # 纯数字或 "09.4K..." / "11素秋（五）" 这类以集号开头的文件名
    m = _RE_LEAD_NUM.match(stem)
    if m:
        head = m.group(1)
        rest = stem[m.end():].lstrip()
        rest_up = rest.upper()
        if head not in _BAD_BEFORE_LEAD and not rest_up.startswith(_BAD_AFTER_NUM):
            n = int(head)
            if _valid_ep(n):
                return n, "lead"

    # 形如 [06].mkv / (12).mp4；紧贴结尾的括号数字是重复文件后缀（集结篇(1)），不可靠
    for m in _RE_BRACKET_NUM.finditer(stem):
        n = int(m.group(1))
        if _valid_ep(n):
            return n, ("bracket_suffix" if m.end() >= len(stem) else "bracket")
    return None, None


def _ep_from_basename(name: str) -> int | None:
    """从文件名（不含扩展名）解析集号。"""
    return _ep_with_src(name)[0]


def _season_from_text(text: str) -> int | None:
    up = text.upper()
    for rx in _RE_SEASON:
        m = rx.search(up if rx is not _RE_SEASON[2] else text)
        if m:
            raw = m.group(1)
            n = cn_to_int(raw)
            if n is not None and 1 <= n <= 50:
                return n
    return None


# ------------------------------------------------------------------ 清晰度 / 版本

_Q_4K = re.compile(r"(?<![A-Z0-9])(?:4K|2160P|UHD)")
_Q_1080 = re.compile(r"(?<![A-Z0-9])(?:1080P|FHD|1080)(?![A-Z])")
_Q_720 = re.compile(r"(?<![A-Z0-9])(?:720P)(?![A-Z])")
_Q_DV = re.compile(r"(?<![A-Z])DV(?![A-Z])")


def quality_score(text: str) -> int:
    """粗略的清晰度/版本评分，仅用于同一剧集不同版本间的取舍。"""
    t = text.upper()
    s = 0
    if _Q_4K.search(t):
        s += 40
    elif _Q_1080.search(t):
        s += 30
    elif _Q_720.search(t):
        s += 20
    if "HDR" in t:
        s += 6
    if _Q_DV.search(t) or "杜比视界" in text or "DOLBY" in t:
        s += 6
    if "60FPS" in t or "60帧" in text:
        s += 5
    if "高码率" in text or "高码" in text:
        s += 4
    if "REMUX" in t or "原盘" in text or "蓝光" in text:
        s += 5
    if "中字" in text or "中文字幕" in text or "双字" in text:
        s += 3
    if "国语" in text or "国配" in text:
        s += 2
    if "臻彩" in text:
        s += 2
    return s


def quality_label(text: str) -> str:
    """生成给 UI 看的简短标签，如 '4K·60fps·DV'。"""
    t = text.upper()
    parts = []
    if _Q_4K.search(t):
        parts.append("4K")
    elif _Q_1080.search(t):
        parts.append("1080P")
    elif _Q_720.search(t):
        parts.append("720P")
    if "HDR" in t:
        parts.append("HDR")
    if _Q_DV.search(t) or "杜比视界" in text:
        parts.append("DV")
    if "60FPS" in t or "60帧" in text:
        parts.append("60fps")
    if "高码率" in text or "高码" in text:
        parts.append("高码率")
    if "REMUX" in t or "原盘" in text:
        parts.append("原盘")
    return "·".join(parts)


def preference_bonus(text: str, pref: str) -> int:
    """按用户偏好给版本加分。"""
    if pref == "4k":
        return 15 if _Q_4K.search(text.upper()) else 0
    if pref == "1080p":
        t = text.upper()
        if _Q_1080.search(t):
            return 15
        if _Q_4K.search(t):
            return -10
    return 0


# ------------------------------------------------------------------ 组合解析

_RE_DATE = re.compile(r"(?<!\d)(20\d{2})[.\-_]?(\d{2})[.\-_]?(\d{2})(?!\d)")
_RE_PART_PATTERNS = (
    re.compile(r"[（(]\s*(上|下|中)\s*[)）]"),
    re.compile(r"期\s*(上|下|中)"),
    re.compile(r"(上|下|中)集"),
    re.compile(r"[-_]\s*(上|下|中)\s*(?:$|[.\s])"),
)
PART_ORDER = {"上": 1, "中": 2, "下": 3}


def date_from_text(text: str) -> str | None:
    """从文件名里取日期单元（综艺 / 日更按日期编号）：20261226、2026.12.26、2026-12-26。"""
    for m in _RE_DATE.finditer(text or ""):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}{mo:02d}{d:02d}"
    return None


def part_from_text(text: str) -> str | None:
    """分集标记：上 / 下 / 中（(1)(2) 这类数字后缀是重复文件，不算分集）。"""
    for rx in _RE_PART_PATTERNS:
        m = rx.search(text or "")
        if m:
            return m.group(1)
    return None


@dataclass(frozen=True)
class MediaInfo:
    season: int | None
    episode: int | None
    quality: int
    quality_text: str
    is_video: bool
    is_archive: bool
    date: str | None = None          # 日期单元（综艺/日更）
    part: str | None = None          # 上/下/中
    episode_src: str | None = None  # 集号来源：sxxeyy/ep/cn_ji（强）、cn_qi/bracket_suffix/lead（弱）


def parse_media(path: str, default_season: int = 1) -> MediaInfo:
    """解析分享内相对路径。季号优先级：文件名 SxxEyy > 路径里的 Sxx/Season x/第x季 > 默认季。"""
    name = basename(path)
    parent = dirname(path)
    up_name = name.upper()
    season = None
    episode = None

    episode_src: str | None = None
    m = _RE_SXXEYY.search(up_name)
    if m:
        season = int(m.group(1))
        if _valid_ep(int(m.group(2))):
            episode = int(m.group(2))
            episode_src = "sxxeyy"

    if episode is None:
        episode, episode_src = _ep_with_src(name)

    if season is None:
        season = _season_from_text(path)
    if episode is None and parent:
        # 有的分享用目录名标集号：EP01/xxx.mkv
        episode, episode_src = _ep_with_src(basename(parent))
        if episode is None:
            m = _RE_SXXEYY.search(parent.upper())
            if m and _valid_ep(int(m.group(2))):
                episode = int(m.group(2))
                season = season or int(m.group(1))
                episode_src = "sxxeyy"

    if episode is None:
        season = None
    elif season is None:
        season = default_season or 1

    quality_path = path
    return MediaInfo(
        season=season,
        episode=episode,
        quality=quality_score(quality_path),
        quality_text=quality_label(quality_path),
        is_video=ext_of(name) in VIDEO_EXTS,
        is_archive=ext_of(name) in ARCHIVE_EXTS,
        # 日期与分集只看文件名：目录名里的日期（比如按日期归档的文件夹）不该劫持集号
        date=date_from_text(name),
        part=part_from_text(name),
        episode_src=episode_src,
    )


def unit_key(kind: str, season: int | None, episode: int | None) -> str:
    if kind == "movie" or episode is None:
        return "MOVIE"
    return f"S{int(season or 1):02d}E{int(episode):02d}"


def media_unit(kind: str, mi: MediaInfo) -> str | None:
    """一个文件属于哪个「单元」（转存/去重的最小粒度）。

    - 剧集：SxxEyy；带 上/下/中 的再拆成独立单元，避免只存一半
    - 综艺 / 日更：没有集号但有日期 → D20261226（同样支持分集）
    - 电影：MOVIE
    - 既没集号也没日期：返回 None（剧集类直接跳过）
    """
    if kind == "movie":
        return "MOVIE"
    suffix = f"-{mi.part}" if mi.part else ""
    # 弱来源的集号（综艺的「第N期」、重复文件后缀、裸数字）在有日期时让位给日期：
    # 同一个内容在不同分享里常被命名成「2026.12.26-第1期上」和「20261226(上)」，
    # 只认集号会把它们当成两集，重复转存。
    weak = mi.episode_src in ("cn_qi", "bracket_suffix", "lead")
    if mi.date and (mi.episode is None or weak):
        return f"D{mi.date}{suffix}"
    if mi.episode is not None:
        return f"S{int(mi.season or 1):02d}E{int(mi.episode):02d}{suffix}"
    if mi.date:
        return f"D{mi.date}{suffix}"
    return None


def pretty_unit(unit: str) -> str:
    if unit == "MOVIE":
        return "正片"
    m = re.match(r"S(\d+)E(\d+)(?:-(上|下|中))?$", unit)
    if m:
        s, e = int(m.group(1)), int(m.group(2))
        base = f"第{e}集" if s == 1 else f"S{s}E{e:02d}"
        return f"{base}（{m.group(3)}）" if m.group(3) else base
    m = re.match(r"D(\d{4})(\d{2})(\d{2})(?:-(上|下|中))?$", unit)
    if m:
        base = f"{int(m.group(2))}月{int(m.group(3))}日"
        return f"{base}（{m.group(4)}）" if m.group(4) else base
    return unit


# ------------------------------------------------------------------ 标题中的进度

_RE_PROGRESS = [
    re.compile(r"更新(?:至|到)?\s*(?:第)?\s*0*(\d{1,3})\s*[集话]"),
    re.compile(r"更新\s*(?:至|到)?\s*EP?\s*0*(\d{1,3})(?![0-9])"),
    re.compile(r"更(?:新)?至\s*0*(\d{1,3})(?![0-9])"),
    re.compile(r"全\s*0*(\d{1,3})\s*[集话]"),
    re.compile(r"0*(\d{1,3})\s*集全"),
    re.compile(r"S\d{1,2}E0*\d{1,3}\s*[-~至到]\s*E?0*(\d{1,3})(?![0-9])"),
    re.compile(r"[\[【(（]\s*0*(\d{1,2})\s*[-~至到]\s*0*(\d{1,3})\s*[\]】)）]"),
]


def parse_title_progress(title: str) -> int | None:
    """从分享标题里推断最新集号，如 '更新至28集' → 28。推断不出返回 None。"""
    best: int | None = None
    for i, rx in enumerate(_RE_PROGRESS):
        for m in rx.finditer(title):
            groups = [g for g in m.groups() if g is not None]
            n = int(groups[-1])
            if _valid_ep(n) and (best is None or n > best):
                best = n
    return best


# ------------------------------------------------------------------ 标题清洗

_YEAR_RE = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")


def clean_title(title: str) -> str:
    """'新聊斋‎ (2026)' → '新聊斋'；用于生成搜索关键词与目录名。"""
    t = title.replace("\u200e", "").replace("\u200f", "").strip()
    t = re.sub(r"[\s]*[\(（\[【]\s*(?:19|20)\d{2}\s*[\)）\]】]", "", t)
    t = re.sub(r"[\s]*(?:19|20)\d{2}[\s]*$", "", t)
    t = t.strip(" 《》<>《》\"'“”")
    return t.strip()


def extract_year(text: str) -> str:
    m = _YEAR_RE.search(text or "")
    return m.group(0) if m else ""


def year_matches(text: str, year: str) -> bool:
    """标题里出现 4 位年份且与目标年份不一致 → False；没出现年份 → True。"""
    if not year:
        return True
    # findall 只返回分组，重新找完整年份
    full = re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", text or "")
    if not full:
        return True
    return year in full


# ------------------------------------------------------------------ 标题主干 / 候选相关性

# 分享标题里的「噪声」：画质、编码、平台、进度、语言、类型、年份。
# 剥掉它们剩下的才是片名主干——判断「这条分享是不是我要的那部剧」必须基于主干，
# 只做子串包含会把「天赋」匹配到「词条神祇天赋无上限」「窥见众人天赋我桃李满天下」。
_TITLE_NOISE = re.compile(
    r"(?<![A-Z0-9])(?:"
    r"4K|2160P|1080[PI]?|720P|480P|UHD|FHD|HDR10\+?|HDR|DV|REMUX|BLU-?RAY|BD|WEB-?DL|WEBRIP|HDTV|"
    r"X26[45]|H\.?26[45]|HEVC|AVC|AAC|DTS|AC3|10BIT|60FPS|60帧|NF|NETFLIX|AMZN|DSNP|TVING"
    r")(?![A-Z0-9])"
    r"|S\d{1,2}E\d{1,4}(?:\s*[-~至到]\s*E?\d{1,4})?"
    r"|(?<![A-Z0-9])S\d{1,2}(?![0-9])"
    r"|SEASON\s*\d{1,2}"
    r"|(?:19|20)\d{2}"
    r"|第\s*[0-9一二三四五六七八九十]{1,3}\s*季"
    r"|(?:更新|连载|全|共|至|已|更)\s*(?:至|到)?\s*\d{1,4}\s*[集话話]?"
    r"|\d{1,4}\s*[集话話]\s*全"
    r"|\d{1,4}\s*[集话話]"
    r"|中文字幕|多国字幕|多国语字幕|中字|双字|双语|国语|国配|粤语|韩语|日语|英语|台语|泰语|"
    r"内封|外挂|简繁|字幕|杜比|环绕|立体声|臻彩|高亮"
    r"|主演|导演|剪辑版|未删减|加长版|修复版|典藏版|完整版|收藏版|抢先看|独家|首发"
    r"|夸克|网盘|资源|分享|高清|超清|蓝光|原盘|修复|重制|完结|未完结|连载中|更新中|全集|合集|新番|连载|更新|已"
    r"|韩剧|美剧|日剧|国剧|国产剧|港剧|台剧|泰剧|电视剧|剧集|电影|动漫|动画|番剧|综艺|纪录片|短剧",
    re.I,
)


def title_core(text: str) -> str:
    """把标题压成「片名主干」：剥掉画质/年份/进度/平台等噪声，再去掉所有非字母数字。

    '天赋 礼物（2026） 更至8集 4K 超清 中字资源' → '天赋礼物'
    '词条神祇天赋无上限 (305集)'                → '词条神祇天赋无上限'
    """
    t = _TITLE_NOISE.sub(" ", (text or "").upper())
    return re.sub(r"[^0-9A-Z\u4e00-\u9fff\uac00-\ud7af]+", "", t)


def title_matches_subject(title: str, names: list[str]) -> bool:
    """这条分享讲的是不是「我要的那部剧」。

    规则：把标题压成主干，再把片名/别名/原名从主干里挖掉，**剩下的必须为空**。
    ——只做子串包含会把「天赋」匹配到「词条神祇天赋无上限」「窥见众人天赋我桃李满天下」
    「天赋异禀 第二季」「用天赋打造可持续的商业模式」这些完全不同的剧。
    """
    core = title_core(title)
    if not core:
        return False
    rest = core
    hit = False
    for name in sorted({title_core(n) for n in names if title_core(n)}, key=len, reverse=True):
        if name and name in rest:
            rest = rest.replace(name, "")
            hit = True
    return hit and not rest


# ------------------------------------------------------------------ 已看集数（跳过）

_MAX_SKIP_SPAN = 500


def _skip_unit(season: int, episode: int) -> str:
    return f"S{int(season):02d}E{int(episode):02d}"


def skip_prefix_len(skip_units: str, season: int) -> int:
    """已看标记里「从第 1 集开始连续标记」的长度（0 = 没有连续前缀）。"""
    season = int(season or 1)
    nums: set[int] = set()
    for u in (skip_units or "").split(","):
        m = re.fullmatch(r"S(\d{1,4})E(\d{1,4})", u.strip())
        if m and int(m.group(1)) == season:
            nums.add(int(m.group(2)))
    n = 0
    while n + 1 in nums:
        n += 1
    return n


def apply_start_episode(skip_units: str, season: int, start: int) -> str:
    """「从第 N 集开始追」：把本季 1..N-1 集标记为已看。

    原来的前缀标记整段替换（改了起始集就真的生效），零散的已看标记原样保留。
    """
    season = int(season or 1)
    start = max(1, int(start or 1))
    old_prefix = skip_prefix_len(skip_units, season)      # 旧的前缀整段替换掉
    keep: list[str] = []
    for u in (skip_units or "").split(","):
        u = u.strip()
        if not u:
            continue
        m = re.fullmatch(r"S(\d{1,4})E(\d{1,4})", u)
        if m and int(m.group(1)) == season and 1 <= int(m.group(2)) <= old_prefix:
            continue
        keep.append(u)
    for n in range(1, start):
        keep.append(_skip_unit(season, n))
    return ",".join(keep)


def parse_skip_text(text: str, default_season: int = 1) -> list[str]:
    """把「1-10, 15, S02E01-05, 第3集」这类输入解析成单元列表（去重、按季集排序）。

    支持：1 / 01 / 1-10 / 1~10 / 1至10 / E01 / EP01 / 第1集 / S01E01 / S01E01-S01E10。
    认不出来的片段直接忽略——这里宁少不多，不会把没写的集误标成已看。
    """
    out: set[str] = set()
    for tok in re.split(r"[,，;；、\s]+", (text or "").strip()):
        if not tok:
            continue
        t = tok.upper().strip()
        m = re.fullmatch(r"S(\d{1,2})E(\d{1,4})(?:-(?:S\d{1,2})?E?(\d{1,4}))?", t)
        if m:
            season, a = int(m.group(1)), int(m.group(2))
            b = int(m.group(3)) if m.group(3) else a
            lo, hi = min(a, b), max(a, b)
            for n in range(lo, min(hi, lo + _MAX_SKIP_SPAN) + 1):
                if 1 <= n <= 2000:
                    out.add(_skip_unit(season, n))
            continue
        m = re.fullmatch(r"(?:EP|E)(\d{1,4})(?:-(?:EP|E)?(\d{1,4}))?", t)
        if m:
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else a
            lo, hi = min(a, b), max(a, b)
            for n in range(lo, min(hi, lo + _MAX_SKIP_SPAN) + 1):
                if 1 <= n <= 2000:
                    out.add(_skip_unit(default_season, n))
            continue
        m = re.fullmatch(r"第?(\d{1,4})(?:[-~至到—](\d{1,4}))?集?", t)
        if m:
            a = int(m.group(1))
            b = int(m.group(2)) if m.group(2) else a
            lo, hi = min(a, b), max(a, b)
            for n in range(lo, min(hi, lo + _MAX_SKIP_SPAN) + 1):
                if 1 <= n <= 2000:
                    out.add(_skip_unit(default_season, n))
    return sorted(out, key=lambda u: (int(u[1:3]), int(u[4:])))


def format_skip_units(units) -> str:
    return ",".join(sorted(set(units), key=lambda u: (int(u[1:3]), int(u[4:]))))


# ------------------------------------------------------------------ 本地文件命名

_RE_UNIT_EP = re.compile(r"^S(\d{2,4})E(\d{2,4})(?:-(上|中|下))?$")
_RE_UNIT_DATE = re.compile(r"^D(\d{4})(\d{2})(\d{2})(?:-(上|中|下))?$")


def canonical_file_name(title: str, year: str, unit: str, original_name: str) -> str:
    """本地落盘名：剧名 (年份) S01E01.mkv / 剧名 (年份) 2026.12.26.mkv / 剧名 (年份).mkv。

    不再沿用夸克里的原名（1.mp4、30.mp4 这种裸数字没法看，也没法被媒体库识别）。
    解析不出单元时退回原名。
    """
    ext = ext_of(original_name)
    stem = (title or "").strip()
    if not stem:
        return original_name
    prefix = f"{stem} ({year.strip()})" if (year or "").strip() else stem
    m = _RE_UNIT_EP.match(unit or "")
    if m:
        tail = f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
        if m.group(3):
            tail += f"-{m.group(3)}"
        return f"{prefix} {tail}{ext}"
    m = _RE_UNIT_DATE.match(unit or "")
    if m:
        tail = f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
        if m.group(4):
            tail += f"-{m.group(4)}"
        return f"{prefix} {tail}{ext}"
    if unit == "MOVIE":
        return f"{prefix}{ext}"
    return original_name

