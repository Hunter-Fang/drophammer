"""增量规划器测试：真实夹具 + 合成候选。"""
import json
from pathlib import Path

from app.planner import (
    Candidate,
    Existing,
    ShareFile,
    build_plan,
    existing_from_paths,
)

FIXTURE = Path(__file__).parent / "fixtures" / "quark_share_demo.json"


def fixture_candidate(cid="demo", title="新聊斋 (2026) 4K 60FPS 高码率 [更新28集]"):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    files = [
        ShareFile(fid=f["fid"], fid_token=f["token"], name=f["name"], path=f["path"],
                  parent_fid=f["parent"], size=f["size"])
        for f in raw
    ]
    return Candidate(
        candidate_id=cid, title=title, share_url="https://pan.quark.cn/s/c2c8044e601d",
        pwd_id="c2c8044e601d", stoken="stoken-demo", created_at="2026-12-27T06:29:19.000Z",
        files=files,
    )


def sf(name, path=None, fid=None, parent="0", size=1000, token=None):
    path = path or name
    return ShareFile(fid=fid or ("fid-" + name), fid_token=token or ("tok-" + name),
                     name=name, path=path, parent_fid=parent, size=size)


def test_existing_1_to_3_only_saves_rest():
    """用户核心诉求：网盘里已有 1~3 集，只补后面的。"""
    cand = fixture_candidate()
    existing = existing_from_paths(
        ["新聊斋.S01E01.1080p.mp4", "新聊斋.S01E02.1080p.mp4", "新聊斋.S01E03.1080p.mp4"], "tv", 1
    )
    plan = build_plan("tv", 1, "auto", False, [cand], existing, max_candidates=4, max_saves=30)
    units = [e.unit for e in plan.saves]
    assert "S01E01" not in units and "S01E03" not in units
    assert "S01E02" not in units       # 夹具分享本身缺第 2 集（27/28），不会凭空补出来
    assert "S01E04" in units and "S01E28" in units
    assert len(units) == len(set(units)) == 25
    # 每一个缺失集只有一个版本，不会把 DV 和 HDR.Vivid 两套都存下来
    paths = [e.file.path for e in plan.saves]
    assert len({p.split("/")[-1] for p in paths}) == len(paths)
    # saves 按集号升序
    assert units == [f"S01E{n:02d}" for n in range(4, 29)]
    # 主版本目录是一个，个别它缺的集才从备用版本补
    editions = {e.file.path.split("/Season 1")[1].split("/")[0] for e in plan.saves}
    assert len(editions) <= 2
    assert plan.missing_units == [f"S01E{n:02d}" for n in range(4, 29)]


def test_all_episodes_saved_nothing_to_do():
    cand = fixture_candidate()
    existing = existing_from_paths([f"S01E{n:02d}.mkv" for n in range(1, 29)], "tv", 1)
    plan = build_plan("tv", 1, "auto", False, [cand], existing)
    assert plan.saves == []
    assert plan.missing_units == []


def test_max_saves_cap_takes_lowest_episodes_first():
    cand = fixture_candidate()
    plan = build_plan("tv", 1, "auto", False, [cand], Existing(), max_saves=5)
    # 夹具覆盖第 1、3~28 集（缺第 2 集）：截断时取集号最小的 5 个
    assert [e.unit for e in plan.saves] == ["S01E01", "S01E03", "S01E04", "S01E05", "S01E06"]
    assert plan.dropped_by_cap == 22
    assert any("截断" in n for n in plan.notes)


def test_quality_pref_1080_picks_1080_edition():
    files = []
    for n in range(1, 5):
        files.append(sf(f"剧.1080p.S01E{n:02d}.mkv", path=f"剧/1080p/S01E{n:02d}.mkv", fid=f"h{n}"))
        files.append(sf(f"剧.4K.S01E{n:02d}.mkv", path=f"剧/4K/S01E{n:02d}.mkv", fid=f"k{n}"))
    cand = Candidate("c1", "某剧 4K 1080P 全4集", "https://pan.quark.cn/s/x1", "x1", "st", files=files)
    p4k = build_plan("tv", 1, "4k", False, [cand], Existing())
    assert all("4K/" in e.file.path for e in p4k.saves)
    p1080 = build_plan("tv", 1, "1080p", False, [cand], Existing())
    assert all("1080p/" in e.file.path for e in p1080.saves)


def test_multi_candidate_merge_by_coverage():
    a = Candidate("a", "剧A 更新至10集", "https://pan.quark.cn/s/a", "a", "s1", created_at="2026-12-20T00:00:00Z", files=[
        sf(f"A.S01E{n:02d}.mkv", fid=f"a{n}") for n in range(1, 11)
    ])
    b = Candidate("b", "剧A 更新至20集", "https://pan.quark.cn/s/b", "b", "s2", created_at="2026-12-19T00:00:00Z", files=[
        sf(f"B.S01E{n:02d}.mkv", fid=f"b{n}") for n in range(11, 21)
    ])
    plan = build_plan("tv", 1, "auto", False, [a, b], Existing(), max_candidates=4)
    assert len(plan.saves) == 20
    by_unit = {e.unit: e for e in plan.saves}
    assert by_unit["S01E01"].candidate_id == "a"
    assert by_unit["S01E20"].candidate_id == "b"
    assert by_unit["S01E05"].file.parent_fid == "0"


def test_candidate_limit():
    a = Candidate("a", "A", "https://pan.quark.cn/s/a", "a", "s1", files=[sf(f"{n:02d}.mkv", fid=f"a{n}") for n in range(1, 6)])
    b = Candidate("b", "B", "https://pan.quark.cn/s/b", "b", "s2", files=[sf(f"{n:02d}.mkv", fid=f"b{n}") for n in range(6, 11)])
    plan = build_plan("tv", 1, "auto", False, [a, b], Existing(), max_candidates=1)
    assert len(plan.saves) == 5
    skipped = [c for c in plan.candidate_summaries if c.skip_reason]
    assert skipped and "上限" in skipped[0].skip_reason


def test_single_episode_share_does_not_double_save():
    """同一集一周目里出现两次（不同目录），只保留质量更好的那个。"""
    files = [
        sf("S01E01.1080p.mkv", path="剧/1080p/S01E01.1080p.mkv", fid="q1", parent="d1"),
        sf("S01E01.4K.HDR.mkv", path="剧/4K/S01E01.4K.HDR.mkv", fid="q2", parent="d2"),
    ]
    cand = Candidate("c", "剧 4K 更新1集", "https://pan.quark.cn/s/c", "c", "st", files=files)
    plan = build_plan("tv", 1, "auto", False, [cand], Existing())
    assert len(plan.saves) == 1
    assert plan.saves[0].file.fid == "q2"
    assert plan.saves[0].file.parent_fid == "d2"


def test_junk_and_archive_filter():
    files = [
        sf("01.mkv", fid="v1"),
        sf("02.zip", fid="v2"),
        sf("欢迎加入QQ群.jpg", fid="j1"),
        sf("加群看更多资源.mp4", fid="j2"),
        sf("剧名/03.mkv", fid="v3", parent="d3"),
    ]
    cand = Candidate("c", "剧 全3集", "https://pan.quark.cn/s/c", "c", "st", files=files)
    plan_no_zip = build_plan("tv", 1, "auto", False, [cand], Existing())
    assert [e.unit for e in plan_no_zip.saves] == ["S01E01", "S01E03"]
    plan_zip = build_plan("tv", 1, "auto", True, [cand], Existing())
    assert [e.unit for e in plan_zip.saves] == ["S01E01", "S01E02", "S01E03"]


def test_rank_prefers_4k_over_slightly_more_low_quality():
    """4K 15 集 vs 未知画质 18 集：主源选 4K，余下 3 集再拿另一个源补。"""
    hi = Candidate("hi", "剧 4K 更新15集", "https://pan.quark.cn/s/hi", "hi", "s1", files=[
        sf(f"S01E{n:02d}.2160p.HDR.mkv", path=f"剧/4K/S01E{n:02d}.2160p.HDR.mkv", fid=f"h{n}")
        for n in range(1, 16)
    ])
    lo = Candidate("lo", "剧 更新18集", "https://pan.quark.cn/s/lo", "lo", "s2", files=[
        sf(f"{n:02d}.mkv", path=f"剧/{n:02d}.mkv", fid=f"l{n}") for n in range(1, 19)
    ])
    plan = build_plan("tv", 1, "auto", False, [lo, hi], Existing())
    by_unit = {e.unit: e for e in plan.saves}
    assert len(by_unit) == 18
    assert all(by_unit[f"S01E{n:02d}"].candidate_id == "hi" for n in range(1, 16))
    assert all(by_unit[f"S01E{n:02d}"].candidate_id == "lo" for n in range(16, 19))


def test_rank_complete_1080_beats_partial_4k():
    """1080p 有全 28 集 vs 4K 只有 15 集：整套 1080p 优先。"""
    lo = Candidate("lo", "剧 1080P 全28集", "https://pan.quark.cn/s/lo", "lo", "s1", files=[
        sf(f"S01E{n:02d}.1080p.mkv", path=f"剧/1080p/S01E{n:02d}.1080p.mkv", fid=f"l{n}") for n in range(1, 29)
    ])
    hi = Candidate("hi", "剧 4K 更新15集", "https://pan.quark.cn/s/hi", "hi", "s2", files=[
        sf(f"S01E{n:02d}.2160p.HDR.mkv", path=f"剧/4K/S01E{n:02d}.2160p.HDR.mkv", fid=f"h{n}") for n in range(1, 16)
    ])
    plan = build_plan("tv", 1, "auto", False, [hi, lo], Existing())
    assert len(plan.saves) == 28
    assert all(e.candidate_id == "lo" for e in plan.saves)


def test_movie_single_file():
    cand = Candidate("m", "某电影 2026 4K", "https://pan.quark.cn/s/m", "m", "st", files=[
        sf("某电影.2026.4K.HDR.mkv", fid="m4k", size=9000),
        sf("某电影.2026.1080p.mkv", fid="m1080", size=4000),
        sf("预告.mp4", fid="tr"),          # 没有集号，作为正片候选但画质低
    ])
    plan = build_plan("movie", 1, "auto", False, [cand], Existing())
    assert len(plan.saves) == 1
    assert plan.saves[0].unit == "MOVIE"
    assert plan.saves[0].file.fid == "m4k"

    # 网盘里已经有视频 → 不重复保存
    plan2 = build_plan("movie", 1, "auto", False, [cand], existing_from_paths(["某电影.2026.1080p.mp4"], "movie", 1))
    assert plan2.saves == []


def test_movie_rejects_series_candidate():
    cand = Candidate("m", "某剧", "https://pan.quark.cn/s/m", "m", "st", files=[
        sf(f"S01E{n:02d}.mkv", fid=f"e{n}") for n in range(1, 6)
    ])
    plan = build_plan("movie", 1, "auto", False, [cand], Existing())
    assert plan.saves == []
    assert any("剧集资源" in c.skip_reason for c in plan.candidate_summaries)


def test_empty_files_no_crash():
    cand = Candidate("x", "空", "https://pan.quark.cn/s/x", "x", "st", files=[sf("说明.txt"), sf("cover.jpg")])
    plan = build_plan("tv", 1, "auto", False, [cand], Existing())
    assert plan.saves == []
    assert plan.to_dict()["notes"]


def test_existing_uses_directory_season():
    """多季剧：已存判断必须看目录名里的季号，否则 Season 2/EP05 会被当成 S01E05（漏转存或重复转存）。"""
    cand = Candidate("c", "某剧 第二季", "https://pan.quark.cn/s/c", "c", "st", files=[
        sf("EP05.mkv", path="Season 2/EP05.mkv", fid="s2e5"),
        sf("S02E06.mkv", path="Season 2/S02E06.mkv", fid="s2e6"),
    ])
    existing = existing_from_paths(["Season 2/EP05.mkv"], "tv", 1)
    assert existing.units == {"S02E05"}
    plan = build_plan("tv", 1, "auto", False, [cand], existing)
    assert [e.unit for e in plan.saves] == ["S02E06"]


def test_existing_chinese_season_dir():
    existing = existing_from_paths(["第二季/第05集.mkv"], "tv", 1)
    assert existing.units == {"S02E05"}


def test_skipped_units_are_never_planned():
    """标记「已看」的集：不进候选、不算缺失、更不会转存。"""
    cand = Candidate("c", "某剧", "https://pan.quark.cn/s/c", "c", "st",
                     files=[sf(f"S01E{n:02d}.mkv", fid=f"f{n}") for n in range(1, 6)])
    plan = build_plan("tv", 1, "auto", False, [cand], Existing(), skip_units={"S01E01", "S01E02"})
    assert [e.unit for e in plan.saves] == ["S01E03", "S01E04", "S01E05"]
    assert "S01E01" not in plan.available_units and "S01E01" not in plan.missing_units
    assert any("已看" in n for n in plan.notes)
