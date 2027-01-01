"""跨分享命名对齐：同一集在不同分享里命名不同，也必须落到同一个单元。

为什么需要
- 增量比对靠的是「从文件名解析出的单元」，而单元会随命名变：集号 vs 日期、季号写法、
  上/下分集、目录里干脆解析不出集号——同一集被判成两套单元，就会重复转存。

做法（全部是纯函数，可单独测试）
1. **结构归一**：季号、分集先按「这一季/这一集到底有没有分集」收敛。
2. **找锚点**：
   - 同一个文件名里同时有日期和集号（`2026.12.26-第1期上.mp4`）；
   - 同一目录/同一分享里日期命名与集号命名两批数量一致 → 按顺序配对；
   - 豆瓣首播日期 = 第 1 集。
3. **推规律**：用锚点算出播出节奏（日更 1 天 / 隔日 2 天 / 周更 7 天），
   再把剩下的纯日期（或纯集号）按这个规律换算过去；换算必须整除、不越界、不与已知冲突。
4. **只对有把握的**：拿不准的单元不做别名，交给调用方标记成「对不上号」。

canonical 恒为**集号**（`SxxEyy`）：剧集的正式编号最稳定，日期只是别名。
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import timedelta

from .episode import media_unit, parse_media

_RE_EP_UNIT = re.compile(r"^S(\d{2,4})E(\d{2,4})(?:-(上|中|下))?$")
_RE_DATE_UNIT = re.compile(r"^D(\d{8})(?:-(上|中|下))?$")
PARTS = ("上", "中", "下")


# ------------------------------------------------------------------ 数据结构

@dataclass
class Item:
    """一个文件解析出来的身份信息。"""
    path: str
    unit: str                 # 原始单元（SxxEyy / DYYYYMMDD，可带 -上/中/下）
    kind: str                 # "episode" | "date"
    season: int
    episode: int | None
    date: str | None          # YYYYMMDD
    part: str
    group: str                # 所在目录（版本目录），用于「同一批」配对
    origin: str               # existing / 候选 id
    strong: bool              # 集号是否来自强来源（SxxEyy / EPxx / 第N集）
    season_explicit: bool     # 季号是否来自文件名或路径里的显式标记


@dataclass
class AlignResult:
    mode: str = "episode"                       # canonical 制式：episode | date
    aliases: dict[str, str] = field(default_factory=dict)      # alias 单元 -> canonical 单元
    learned: list[tuple[str, str, str]] = field(default_factory=list)   # (alias, canonical, 依据)
    anchors: list[tuple[str, int]] = field(default_factory=list)        # (日期, 集号)
    step_days: int = 0                          # 推出来的播出节奏（0 = 没推出来）
    unaligned: list[str] = field(default_factory=list)         # 对不上号的单元
    notes: list[str] = field(default_factory=list)
    structure: dict[str, str] = field(default_factory=dict)    # 原始单元 -> 结构归一（季号/分集）后的单元

    def add(self, alias: str, canonical: str, why: str) -> None:
        if alias == canonical or alias in self.aliases:
            return
        self.aliases[alias] = canonical
        self.learned.append((alias, canonical, why))


# ------------------------------------------------------------------ 解析

def _unit_kind(unit: str) -> str:
    return "date" if unit.startswith("D") else "episode"


def _split_part(unit: str) -> tuple[str, str]:
    for p in PARTS:
        if unit.endswith("-" + p):
            return unit[: -len(p) - 1], p
    return unit, ""


def items_from_paths(paths, kind: str, default_season: int, origin: str) -> list[Item]:
    """把一批文件路径解析成 Item（解析不出单元的文件直接丢掉）。"""
    out: list[Item] = []
    for path in paths:
        mi = parse_media(path, default_season)
        unit = media_unit(kind, mi)
        if not unit:
            continue
        base, part = _split_part(unit)
        m_ep, m_dt = _RE_EP_UNIT.match(unit), _RE_DATE_UNIT.match(unit)
        out.append(Item(
            path=path, unit=unit, kind=_unit_kind(unit),
            season=int(m_ep.group(1)) if m_ep else (int(mi.season or default_season)),
            episode=int(m_ep.group(2)) if m_ep else mi.episode,
            date=m_dt.group(1) if m_dt else mi.date,
            part=part,
            group=path.rsplit("/", 1)[0] if "/" in path else "",
            origin=origin,
            strong=mi.episode_src in ("sxxeyy", "ep", "cn_ji"),
            season_explicit=mi.episode_src == "sxxeyy" or _has_season_marker(path),
        ))
        del base
    return out


def _has_season_marker(path: str) -> bool:
    up = path.upper()
    return bool(re.search(r"(?<![A-Z0-9])S\d{1,2}(?![0-9])", up)
                or re.search(r"SEASON\s*\d{1,2}", up)
                or re.search(r"第\s*[0-9一二三四五六七八九十]{1,3}\s*季", path))


# ------------------------------------------------------------------ 日期工具

def _to_date(s: str) -> _date | None:
    try:
        return _date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
    except (ValueError, IndexError):
        return None


def _days(a: str, b: str) -> int | None:
    da, db = _to_date(a), _to_date(b)
    if not da or not db:
        return None
    return (db - da).days


def _shift(day: str, days: int) -> str | None:
    d = _to_date(day)
    if not d:
        return None
    return (d + timedelta(days=days)).strftime("%Y%m%d")


# ------------------------------------------------------------------ 结构归一（季号 / 分集）

def normalize_structure(items: list[Item], default_season: int) -> tuple[list[Item], list[str], dict[str, str]]:
    """季号与分集收敛：只在这一季/这一集「确实这么写」时才保留。

    - 只有一个显式季号且不是默认季 → 裸数字文件（没写季号）归到那一季；
    - 某一集只有一边标了 上/下、另一边是整集 → 分集单元归到整集（避免重复转存）。
    """
    notes: list[str] = []
    mapping: dict[str, str] = {}
    explicit_seasons = {i.season for i in items if i.season_explicit}
    season_hint = 0
    if len(explicit_seasons) == 1:
        only = next(iter(explicit_seasons))
        if only != default_season:
            season_hint = only

    bare_bases: set[str] = set()
    part_bases: set[str] = set()
    for it in items:
        base, part = _split_part(it.unit)
        (part_bases if part else bare_bases).add(base)

    out: list[Item] = []
    for it in items:
        base, part = _split_part(it.unit)
        unit = it.unit
        season = it.season
        if season_hint and not it.season_explicit and it.kind == "episode" and season == default_season:
            season = season_hint
            unit = f"S{season:02d}E{int(it.episode or 0):02d}" + (f"-{part}" if part else "")
            notes.append(f"未写季号的文件按已出现的第 {season_hint} 季归一")
        elif part and base in bare_bases and base not in part_bases:
            unit = base                      # 只有这一边标了分集 → 收敛成整集
        elif part and base in bare_bases:
            unit = base                      # 另一边是整集：整集优先，分集不再另算
            notes.append(f"{base} 一边是整集、一边标了分集，按整集对齐")
        if unit != it.unit:
            mapping.setdefault(it.unit, unit)
        out.append(Item(**{**it.__dict__, "unit": unit, "season": season, "part": _split_part(unit)[1]}))
    return out, sorted(set(notes)), mapping


# ------------------------------------------------------------------ 锚点与规律

def _pair(d_unit: str, e_unit: str) -> tuple[str, str]:
    return d_unit, e_unit


def _collect_anchors(items: list[Item]) -> dict[str, int]:
    """日期 -> 集号。同一个文件里既有日期又有集号，就是最硬的锚点。"""
    anchors: dict[str, int] = {}
    for it in items:
        if it.date and it.episode:
            anchors[it.date] = int(it.episode)
    return anchors


def _ep_sort_key(unit: str) -> tuple[int, int]:
    m = _RE_EP_UNIT.match(unit)
    return (int(m.group(1)), int(m.group(2))) if m else (10 ** 6, 0)


def _order_pair(items: list[Item], res: AlignResult, scope: str) -> None:
    """同一批里日期命名与集号命名数量一致 → 按顺序一一配对。"""
    dates = sorted({i.unit for i in items if i.kind == "date"})
    # 只拿真正的集号单元参与配对：电影单元是 "MOVIE"，它不是 SxxEyy，
    # 直接丢进排序键会让 _RE_EP_UNIT.match(u) 返回 None 再 .group() → 整次巡检崩掉
    # （用户反馈过：巡检失败: 'NoneType' object has no attribute 'group'）。
    eps = sorted({i.unit for i in items if i.kind == "episode" and _RE_EP_UNIT.match(i.unit)},
                 key=_ep_sort_key)
    if not dates or not eps or len(dates) != len(eps):
        return
    d_matches = [_RE_DATE_UNIT.match(u) for u in dates]
    if any(m is None for m in d_matches):
        return
    d_nums = [int(m.group(1)) for m in d_matches if m]
    if len(set(d_nums)) != len(d_nums):
        return
    e_nums = [int(_RE_EP_UNIT.match(u).group(2)) for u in eps]   # eps 已保证全部匹配
    if e_nums != list(range(e_nums[0], e_nums[0] + len(e_nums))):
        return                                    # 集号不连续（有缺集）→ 不硬配
    for d, e in zip(dates, eps):
        res.add(d, e, f"{scope}里日期与集号数量一致，按顺序配对")


def _infer_step(anchors: dict[str, int], items: list[Item], expected: int) -> int:
    """用锚点推播出节奏（天/集）。常见：1 日更、2 隔日、7 周更。"""
    pts = sorted((d, e) for d, e in anchors.items())
    if len(pts) >= 2:
        steps = set()
        for (d1, e1), (d2, e2) in zip(pts, pts[1:]):
            gap = _days(d1, d2)
            if gap is None or e2 == e1:
                return 0
            if gap % (e2 - e1):
                return 0                           # 不是整除 → 不是固定节奏
            steps.add(gap // (e2 - e1))
        return steps.pop() if len(steps) == 1 else 0

    if not pts:
        return 0
    # 只有一个锚点：用候选日期序列自己试，1/2/7 里挑能把所有日期落进合法集号的那个
    d0, e0 = pts[0]
    dates = sorted({i.date for i in items if i.date and i.date not in anchors})
    for step in (1, 2, 7):
        ok = True
        for d in dates:
            gap = _days(d0, d)
            if gap is None or gap % step:
                ok = False
                break
            ep = e0 + gap // step
            if ep < 1 or (expected and ep > expected + 2):
                ok = False
                break
        if ok:
            return step
    return 0


def align(items: list[Item], *, default_season: int = 1, pubdate: str = "",
          expected_episodes: int = 0, stored_aliases: dict[str, str] | None = None,
          stored_mode: str = "") -> AlignResult:
    """把一批文件（已存 + 候选）归一到同一套单元。"""
    res = AlignResult(mode=stored_mode if stored_mode in ("episode", "date") else "episode")
    if stored_aliases:
        for a, c in stored_aliases.items():
            res.aliases[a] = c

    items, notes, structure = normalize_structure(items, default_season)
    res.notes.extend(notes)
    res.structure.update(structure)

    # 1) 同一个文件里既有日期又有集号
    anchors = _collect_anchors(items)
    for it in items:
        if it.date and it.episode:
            d_unit = f"D{it.date}" + (f"-{it.part}" if it.part else "")
            e_unit = f"S{it.season:02d}E{it.episode:02d}" + (f"-{it.part}" if it.part else "")
            res.add(d_unit, e_unit, "同一个文件名里同时有日期和集号")

    # 2) 同一目录 / 同一来源里两批数量一致 → 顺序配对
    by_group: dict[str, list[Item]] = defaultdict(list)
    for it in items:
        by_group[(it.origin, it.group)].append(it)
    for (origin, group), group_items in by_group.items():
        _order_pair(group_items, res, "同一目录" if group else "同一来源")
    _order_pair(items, res, "全部文件")

    # 3) 豆瓣首播日期 = 第 1 集（只在没有冲突时采用）
    if pubdate and _to_date(pubdate) and pubdate not in anchors:
        if not any(e == 1 for e in anchors.values()):
            anchors[pubdate] = 1
            res.anchors.append((pubdate, 1))
            res.notes.append(f"用豆瓣首播日期 {pubdate} 作为第 1 集")
    for d, e in anchors.items():
        res.anchors.append((d, e))

    # 4) 按规律把剩下的换算过去
    step = _infer_step(anchors, items, expected_episodes)
    res.step_days = step
    if step and anchors:
        d0, e0 = sorted(anchors.items())[0]
        for it in items:
            if it.kind == "date" and it.date and it.unit not in res.aliases:
                gap = _days(d0, it.date)
                if gap is None or gap % step:
                    continue
                ep = e0 + gap // step
                if ep < 1 or (expected_episodes and ep > expected_episodes + 2):
                    continue
                e_unit = f"S{it.season:02d}E{ep:02d}" + (f"-{it.part}" if it.part else "")
                res.add(it.unit, e_unit, f"按 {step} 天/集的播出节奏从 {d0}=第{e0}集 换算")
            elif it.kind == "episode" and it.episode and res.mode == "date":
                day = _shift(d0, (int(it.episode) - e0) * step)
                if day:
                    d_unit = f"D{day}" + (f"-{it.part}" if it.part else "")
                    res.add(it.unit, d_unit, f"按 {step} 天/集的播出节奏换算成日期")

    # 5) 对不上号的：制式与 canonical 不一致、又没换算出来的
    known = set(res.aliases)
    for it in items:
        if it.kind != res.mode and it.unit not in known:
            if it.unit not in res.unaligned:
                res.unaligned.append(it.unit)
    return res


def resolve(unit: str, res: AlignResult) -> str:
    """原始单元 → canonical 单元：先做结构归一（季号/分集），再跟着别名表走。"""
    u = res.structure.get(unit, unit)
    seen = {u}
    while u in res.aliases and res.aliases[u] not in seen:
        u = res.aliases[u]
        seen.add(u)
    return u


def apply_aliases(units, res: AlignResult) -> list[str]:
    return [resolve(u, res) for u in units]
