"""增量规划器（纯函数，无 IO）：给定候选分享里的文件清单 + 网盘已有内容，算出这次只该转存哪些文件。

规则摘要
1. 电影：目标是"正片"一个单元；网盘目标目录已有视频 → 不重复转存。
2. 剧集：每集是一个单元 SxxEyy（季号默认 1）。
   - 候选分享可能嵌套多层目录、同一集有多个版本（如 DV 版 / HDR 版）→ 先按"版本目录"分组；
   - 优先选覆盖缺失集最多的版本目录，其余缺失再从其它版本补；
   - 网盘已有该集（按文件名解析）→ 跳过，实现"已存 1~3 集，只补 4~6 集"。
3. 候选之间排序：能补的缺失集越多越优先，其次总集数、画质、发布时间。
4. 单次转存数量有上限，超出的按集号从小到大截断（先补前面的）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .align import AlignResult, resolve
from .episode import (
    MediaInfo,
    PART_ORDER,
    dirname,
    is_junk,
    media_unit,
    parse_media,
    preference_bonus,
    pretty_unit,
)


@dataclass
class ShareFile:
    fid: str
    fid_token: str
    name: str
    path: str          # 分享内相对路径，如 "剧名/Season 1/S01E01.mkv"
    parent_fid: str    # 分享内父目录 fid（转存子目录文件时要用）
    size: int = 0


@dataclass
class Candidate:
    candidate_id: str
    title: str
    share_url: str
    pwd_id: str
    stoken: str = ""
    created_at: str = ""
    files: list[ShareFile] = field(default_factory=list)
    health: float = 0.0                    # 来源健康度 -1~1（失效过的来源自动降权）


@dataclass
class Existing:
    """网盘目标目录当前已有的内容（或本地记录兜底）。"""

    units: set[str] = field(default_factory=set)
    has_video: bool = False
    names: set[str] = field(default_factory=set)


@dataclass
class Entry:
    file: ShareFile
    unit: str
    season: int | None
    episode: int | None
    quality: int
    quality_text: str
    candidate_id: str = ""
    pwd_id: str = ""
    candidate_title: str = ""
    share_url: str = ""


@dataclass
class PreparedCandidate:
    candidate: Candidate
    editions: dict[str, dict[str, Entry]]        # 版本目录 -> {unit: Entry}
    movie_options: list[Entry]                   # kind=movie 时的候选正片
    units: set[str]                              # 该候选可提供的全部单元
    skip_reason: str = ""
    unaligned_skipped: int = 0                   # 因对不上号被跳过的文件数


def _entry(file: ShareFile, mi: MediaInfo, unit: str, pref: str, cand: Candidate) -> Entry:
    return Entry(
        file=file,
        unit=unit,
        season=mi.season if unit != "MOVIE" else None,
        episode=mi.episode if unit != "MOVIE" else None,
        quality=mi.quality + preference_bonus(file.path, pref),
        quality_text=mi.quality_text,
        candidate_id=cand.candidate_id,
        pwd_id=cand.pwd_id,
        candidate_title=cand.title,
        share_url=cand.share_url,
    )


def _better(a: Entry, b: Entry | None) -> bool:
    if b is None:
        return True
    return (a.quality, a.file.size) > (b.quality, b.file.size)


def prepare_candidate(kind: str, default_season: int, pref: str, allow_archive: bool,
                      cand: Candidate, expected_episodes: int = 0,
                      min_file_bytes: int = 0, align: AlignResult | None = None,
                      skip_units: set[str] | None = None) -> PreparedCandidate:
    editions: dict[str, dict[str, Entry]] = {}
    movies: list[Entry] = []
    distinct_eps: set[str] = set()
    usable_ext_ok = 0
    too_small = 0
    unaligned_skipped = 0

    for f in cand.files:
        if not f.name or is_junk(f.path) or is_junk(f.name):
            continue
        mi = parse_media(f.path, default_season)
        if not (mi.is_video or (allow_archive and mi.is_archive)):
            continue
        # 体积门槛：一集 65 分钟的剧不可能只有 5~17MB（那是短剧/引流片段）。
        # 门槛按豆瓣单集时长换算（见 watcher.min_file_bytes），未知大小（size=0）不拦。
        if min_file_bytes and f.size and f.size < min_file_bytes:
            too_small += 1
            continue
        usable_ext_ok += 1
        if kind == "movie":
            if mi.episode is not None:
                distinct_eps.add(f"S{mi.season or 1:02d}E{mi.episode:02d}")
            e = _entry(f, mi, "MOVIE", pref, cand)
            # movie：先收集，后面再决定是"正片"还是"其实是个剧集"
            movies.append(e)
        else:
            unit = media_unit(kind, mi)          # 集号 / 日期（综艺日更）/ 分集
            if unit is None:
                continue
            if skip_units and unit in skip_units:
                continue                      # 用户标记「已看」的集：不再转存
            if align is not None:
                # 对不上号的单元先不转存：它很可能就是已经下过的某一集，只是这次没找到规律。
                # 宁可少下一次，也不要重复下——运行详情里会列出来等人工确认。
                if unit in align.unaligned:
                    unaligned_skipped += 1
                    continue
                unit = resolve(unit, align)      # 跨分享命名对齐：同一集换种写法也落到同一个单元
            ed = dirname(f.path)
            slot = editions.setdefault(ed, {})
            e = _entry(f, mi, unit, pref, cand)
            if _better(e, slot.get(unit)):
                slot[unit] = e

    if kind == "movie":
        # 明显是剧集（>=3 个不同集号且有集号）→ 不当作电影资源
        if len(distinct_eps) >= 3:
            return PreparedCandidate(cand, {}, [], set(), "看起来是剧集资源，已跳过")
        if not movies:
            reason = "文件都小于体积门槛" if too_small else "没有可用视频文件"
            return PreparedCandidate(cand, {}, [], set(), reason)
        best = None
        for e in movies:
            if best is None or (e.quality, e.file.size) > (best.quality, best.file.size):
                best = e
        return PreparedCandidate(cand, {}, [best], {"MOVIE"})  # type: ignore[arg-type]

    units = {u for ed in editions.values() for u in ed}
    if not units:
        if too_small and not usable_ext_ok:
            reason = "文件都小于体积门槛（疑似短剧/引流片段）"
        else:
            reason = "只找到无集号的文件" if usable_ext_ok else "没有可用视频文件"
        return PreparedCandidate(cand, {}, [], set(), reason)
    # 集数门槛：豆瓣标 12 集的剧，分享里冒出 305 集 —— 那是同名短剧，不是同一部剧。
    if expected_episodes and len(units) > expected_episodes * 2 + 20:
        return PreparedCandidate(
            cand, {}, [], set(),
            f"集数远超豆瓣标注（{len(units)} 个单元 vs 豆瓣 {expected_episodes} 集），已跳过")
    return PreparedCandidate(cand, editions, [], units, unaligned_skipped=unaligned_skipped)


@dataclass
class CandidateSummary:
    candidate_id: str
    title: str
    share_url: str
    created_at: str
    units_total: int
    units_covered: int
    edition: str
    quality_text: str
    skip_reason: str
    picked_units: list[str]


@dataclass
class Plan:
    kind: str
    existing_units: list[str]
    available_units: list[str]
    missing_units: list[str]
    saves: list[Entry]
    candidate_summaries: list[CandidateSummary]
    notes: list[str]
    dropped_by_cap: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "existing_units": self.existing_units,
            "existing_pretty": [pretty_unit(u) for u in self.existing_units],
            "available_units": self.available_units,
            "available_pretty": [pretty_unit(u) for u in self.available_units],
            "missing_units": self.missing_units,
            "missing_pretty": [pretty_unit(u) for u in self.missing_units],
            "saves": [
                {
                    "unit": e.unit,
                    "unit_pretty": pretty_unit(e.unit),
                    "file_name": e.file.name,
                    "path": e.file.path,
                    "fid": e.file.fid,
                    "parent_fid": e.file.parent_fid,
                    "size": e.file.size,
                    "quality": e.quality,
                    "quality_text": e.quality_text,
                    "candidate_id": e.candidate_id,
                    "pwd_id": e.pwd_id,
                    "candidate_title": e.candidate_title,
                    "share_url": e.share_url,
                }
                for e in self.saves
            ],
            "candidates": [c.__dict__ for c in self.candidate_summaries],
            "notes": self.notes,
            "dropped_by_cap": self.dropped_by_cap,
        }


def _edition_quality(ed: dict[str, Entry]) -> float:
    if not ed:
        return 0.0
    return sum(e.quality for e in ed.values()) / len(ed)


def _edition_label(ed_path: str) -> str:
    parts = [p for p in ed_path.replace("\\", "/").split("/") if p]
    return " / ".join(parts) if parts else "分享根目录"


def _unit_sort_key(unit: str) -> tuple[int, int, int]:
    """排序：电影 → 剧集（季, 集, 分集）→ 日期单元（日期, 分集）。"""
    if unit == "MOVIE":
        return (0, 0, 0)
    m = re.match(r"S(\d+)E(\d+)(?:-(上|下|中))?$", unit)
    if m:
        return (1, int(m.group(1)) * 10000 + int(m.group(2)), PART_ORDER.get(m.group(3) or "", 0))
    m = re.match(r"D(\d{8})(?:-(上|下|中))?$", unit)
    if m:
        return (2, int(m.group(1)), PART_ORDER.get(m.group(2) or "", 0))
    return (999, 999, 0)


def build_plan(kind: str, default_season: int, pref: str, allow_archive: bool,
               candidates: list[Candidate], existing: Existing,
               max_candidates: int = 4, max_saves: int = 0,
               expected_episodes: int = 0, min_file_bytes: int = 0,
               align: AlignResult | None = None, skip_units: set[str] | None = None) -> Plan:
    notes: list[str] = []
    prepared: list[PreparedCandidate] = [
        prepare_candidate(kind, default_season, pref, allow_archive, c,
                          expected_episodes=expected_episodes, min_file_bytes=min_file_bytes,
                          align=align, skip_units=skip_units)
        for c in candidates
    ]

    available: set[str] = set()
    unaligned_skipped = 0
    for p in prepared:
        available |= p.units
        unaligned_skipped += p.unaligned_skipped
    if skip_units:
        notes.append(f"已按「已看」跳过 {len(skip_units)} 个单元，不再转存与下载")
    if align is not None and align.unaligned:
        notes.append(f"有 {len(align.unaligned)} 个单元对不上号（{'、'.join(align.unaligned[:6])}），"
                     "为避免重复转存已跳过；确认对应关系后可重新预览")
    existing_units = set(existing.units)
    if kind == "movie" and existing.has_video:
        existing_units.add("MOVIE")
    missing = sorted(available - existing_units, key=_unit_sort_key)

    def missing_now() -> set[str]:
        return set(missing)

    # 逐一评估候选能覆盖多少缺失集
    scored: list[tuple[tuple, PreparedCandidate, dict[str, Entry], str, str]] = []
    for p in prepared:
        if p.skip_reason:
            continue
        if kind == "movie":
            if not p.movie_options:
                continue
            best = p.movie_options[0]
            picks = {"MOVIE": best} if "MOVIE" in missing_now() else {}
            scored.append((_rank_key(p, picks, len(missing)), p, picks,
                           _edition_label(dirname(best.file.path)),
                           best.quality_text or "正片"))
            continue
        # 先看每个版本目录能补多少缺失集
        best_choice: tuple | None = None
        for ed_path, ed in p.editions.items():
            picks_here = {u: e for u, e in ed.items() if u in missing_now()}
            mean_q = _edition_quality(ed)
            key = (len(picks_here), mean_q, len(ed))
            if best_choice is None or key > best_choice[0]:
                best_choice = (key, ed_path, ed)
        if best_choice is None:
            continue
        _, primary_path, primary = best_choice
        picks: dict[str, Entry] = {u: e for u, e in primary.items() if u in missing_now()}
        # 主版本目录没覆盖到的缺失集，从其它版本补
        others = sorted(
            (ed for path, ed in p.editions.items() if path != primary_path),
            key=lambda ed: (_edition_quality(ed), len(ed)), reverse=True,
        )
        for ed in others:
            for u, e in ed.items():
                if u in missing_now() and u not in picks:
                    picks[u] = e
        q_label = primary_q_label(primary)
        scored.append((_rank_key(p, picks, len(missing)), p, picks,
                       _edition_label(primary_path), q_label))

    # 候选排序：覆盖缺失集数 > 总集数 > 平均画质 > 发布时间
    scored.sort(key=lambda item: item[0], reverse=True)

    planned: dict[str, Entry] = {}
    summaries: list[CandidateSummary] = []
    used_candidates = 0

    scored_ids = set()
    for _, p, picks, edition_label, q_label in scored:
        scored_ids.add(p.candidate.candidate_id)
        fresh = {u: e for u, e in picks.items() if u not in planned}
        if not fresh:
            summaries.append(CandidateSummary(
                candidate_id=p.candidate.candidate_id, title=p.candidate.title,
                share_url=p.candidate.share_url, created_at=p.candidate.created_at,
                units_total=len(p.units), units_covered=0, edition=edition_label,
                quality_text=q_label, skip_reason="缺失集已由更优候选覆盖",
                picked_units=[],
            ))
            continue
        if used_candidates >= max(1, max_candidates):
            summaries.append(CandidateSummary(
                candidate_id=p.candidate.candidate_id, title=p.candidate.title,
                share_url=p.candidate.share_url, created_at=p.candidate.created_at,
                units_total=len(p.units), units_covered=0, edition=edition_label,
                quality_text=q_label, skip_reason="超出候选数上限，本次未采用",
                picked_units=[],
            ))
            continue
        used_candidates += 1
        planned.update(fresh)
        summaries.append(CandidateSummary(
            candidate_id=p.candidate.candidate_id, title=p.candidate.title,
            share_url=p.candidate.share_url, created_at=p.candidate.created_at,
            units_total=len(p.units), units_covered=len(fresh), edition=edition_label,
            quality_text=q_label, skip_reason="", picked_units=sorted(fresh, key=_unit_sort_key),
        ))

    for p in prepared:
        if p.skip_reason and p.candidate.candidate_id not in scored_ids:
            summaries.append(CandidateSummary(
                candidate_id=p.candidate.candidate_id, title=p.candidate.title,
                share_url=p.candidate.share_url, created_at=p.candidate.created_at,
                units_total=len(p.units), units_covered=0, edition="",
                quality_text="", skip_reason=p.skip_reason, picked_units=[],
            ))

    # 按集号排序，应用于单次上限
    saves = sorted(planned.values(), key=lambda e: _unit_sort_key(e.unit))
    dropped = 0
    if max_saves and len(saves) > max_saves:
        dropped = len(saves) - max_saves
        saves = saves[:max_saves]
        notes.append(f"本次缺失 {len(planned)} 个单元，按单次上限 {max_saves} 截断，剩余 {dropped} 个下次继续")

    if not available:
        notes.append("候选分享里没有解析出可用剧集（可能是命名特殊或资源已失效）")
    if missing and not saves and not dropped:
        notes.append("本次没有可转存的新增内容")
    if kind == "movie" and existing.has_video and not dropped:
        notes.append("目标目录已有视频文件，电影不重复转存")

    existing_list = sorted(existing_units, key=_unit_sort_key)
    return Plan(
        kind=kind,
        existing_units=existing_list,
        available_units=sorted(available, key=_unit_sort_key),
        missing_units=missing,
        saves=saves,
        candidate_summaries=summaries,
        notes=notes,
        dropped_by_cap=dropped,
    )


def _rank_key(p: PreparedCandidate, picks: dict[str, Entry], total_missing: int) -> tuple:
    """候选排序分：覆盖缺失集最重要，但画质权重要够重——
    宁可用 4K 源补 15 集再拿低画质源凑余下几集，也不为多覆盖 3 集就整套用 1080p/未知画质。
    真实的集数完整性仍能翻盘：如 1080p 有 28 集 vs 4K 只有 15 集 → 先整套 1080p。"""
    cover = len(picks)
    mean_q = sum(e.quality for e in picks.values()) / cover if cover else 0.0
    score = cover * 10 + mean_q * 2 + min(len(p.units), 30) * 0.5 + getattr(p.candidate, "health", 0.0) * 5
    return (round(score, 2), cover, round(mean_q, 1), p.candidate.created_at or "")


def primary_q_label(ed: dict[str, Entry]) -> str:
    """版本目录里出现最多的清晰度标签。"""
    labels: dict[str, int] = {}
    for e in ed.values():
        if e.quality_text:
            labels[e.quality_text] = labels.get(e.quality_text, 0) + 1
    if not labels:
        return ""
    return max(labels.items(), key=lambda kv: kv[1])[0]


def existing_from_paths(paths: list[str], kind: str, default_season: int,
                        align: AlignResult | None = None) -> Existing:
    """把网盘目录里的文件「相对路径」列表变成 Existing（用于增量对比）。

    必须用完整路径而不是文件名：目录名里的 Season 2 / 第二季 决定季号，
    只看文件名会把 S02E05 误判成 S01E05（多季剧漏转存或重复转存）。
    """
    units: set[str] = set()
    has_video = False
    for path in paths:
        mi = parse_media(path, default_season)
        if mi.is_video:
            has_video = True
            unit = media_unit(kind, mi)
            if unit is not None:
                units.add(resolve(unit, align) if align is not None else unit)
    if kind == "movie" and has_video:
        units.add("MOVIE")
    return Existing(units=units, has_video=has_video, names=set(paths))
