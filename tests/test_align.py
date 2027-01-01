"""跨分享命名对齐：同一集换种写法必须落到同一个单元，否则会重复转存。"""
from app.align import align, items_from_paths, resolve
from app.planner import Candidate, ShareFile, build_plan, existing_from_paths


def _items(existing, cand):
    return (items_from_paths(existing, "tv", 1, "existing")
            + items_from_paths(cand, "tv", 1, "cand"))


def _cand(name, files):
    return Candidate("c", name, "https://pan.quark.cn/s/c", "c", "st",
                     files=[ShareFile(fid=f"f{i}", fid_token=f"t{i}", name=n, path=n,
                                      parent_fid="0", size=1 << 30) for i, n in enumerate(files)])


def test_dates_in_new_share_map_onto_existing_episode_numbers():
    """已存 1~5 集（集号命名），新分享整季用日期命名（日更，首播 12-05）→ 只补 6~8。"""
    existing_paths = [f"0{i}.mp4" for i in range(1, 6)]
    cand_files = [f"2026.12.{d:02d}.mp4" for d in range(5, 13)]
    res = align(_items(existing_paths, cand_files), default_season=1,
                pubdate="20261205", expected_episodes=12)
    assert res.step_days == 1
    existing = existing_from_paths(existing_paths, "tv", 1, align=res)
    plan = build_plan("tv", 1, "auto", False, [_cand("日期分享", cand_files)], existing, align=res)
    assert [e.unit for e in plan.saves] == ["S01E06", "S01E07", "S01E08"]


def test_episode_numbers_in_new_share_map_onto_existing_dates():
    existing_paths = ["2026.12.05.mp4", "2026.12.06.mp4"]
    cand_files = ["第1集.mp4", "第2集.mp4", "第3集.mp4"]
    res = align(_items(existing_paths, cand_files), default_season=1,
                pubdate="20261205", expected_episodes=12)
    existing = existing_from_paths(existing_paths, "tv", 1, align=res)
    plan = build_plan("tv", 1, "auto", False, [_cand("集号分享", cand_files)], existing, align=res)
    assert [e.unit for e in plan.saves] == ["S01E03"]


def test_weekly_pattern_from_dual_info_filename():
    """一个文件里同时有日期和集号 → 锚点；再按 7 天/集把其余日期换算成集号。"""
    existing_paths = ["2026.12.05-第1集.mp4"]
    cand_files = ["2026.12.12.mp4", "2026.12.19.mp4", "第4集.mp4"]
    res = align(_items(existing_paths, cand_files), default_season=1, expected_episodes=12)
    assert res.step_days == 7
    assert res.aliases["D20261212"] == "S01E02" and res.aliases["D20261219"] == "S01E03"


def test_same_directory_two_naming_schemes_pair_by_order():
    res = align(_items([], ["A/2026.12.05.mp4", "A/2026.12.06.mp4", "A/第1集.mp4", "A/第2集.mp4"]),
                default_season=1)
    assert res.aliases == {"D20261205": "S01E01", "D20261206": "S01E02"}


def test_part_suffix_collapses_when_other_side_is_whole_episode():
    res = align(_items(["第6集.mp4"], ["第6集(上).mp4", "第6集(下).mp4"]), default_season=1)
    assert resolve("S01E06-上", res) == "S01E06" and resolve("S01E06-下", res) == "S01E06"


def test_bare_number_follows_the_only_explicit_season():
    res = align(_items(["Season 2/EP05.mkv"], ["05.mkv"]), default_season=1)
    assert resolve("S01E05", res) == "S02E05"


def test_unparseable_existing_names_do_not_break_alignment():
    """目录里解析不出集号的文件不参与对齐，但也不会把候选搞乱。"""
    res = align(_items(["天赋 1080p 中字 全集.mp4"], ["第1集.mp4", "第2集.mp4"]), default_season=1)
    assert res.aliases == {} and res.unaligned == []


def test_no_guess_when_pattern_does_not_fit():
    """日期既不是等差、也没有锚点 → 不硬配，标成对不上号。"""
    res = align(_items(["01.mp4"], ["2026.12.05.mp4", "2026.12.09.mp4", "2026.12.20.mp4"]),
                default_season=1, expected_episodes=12)
    assert res.step_days == 0
    assert set(res.unaligned) == {"D20261205", "D20261209", "D20261220"}


def test_saved_records_recognise_files_whose_names_cannot_be_parsed():
    """目录里命名解析不出来时，靠转存记录认回来（巡检里把 saved_items 并进已存集合）。"""
    res = align(_items([], ["第1集.mp4"]), default_season=1)
    existing = existing_from_paths(["天赋 1080p 中字 全集.mp4"], "tv", 1, align=res)
    existing.units.add(resolve("S01E01", res))          # 转存记录说这一集已经下过
    plan = build_plan("tv", 1, "auto", False, [_cand("x", ["第1集.mp4"])], existing, align=res)
    assert plan.saves == []


def test_unaligned_units_are_not_transferred():
    """对不上号的单元先不转存：它很可能就是已经下过的某一集。"""
    existing_paths = ["01.mp4"]
    cand_files = ["2026.12.05.mp4", "2026.12.09.mp4", "2026.12.20.mp4"]
    res = align(_items(existing_paths, cand_files), default_season=1, expected_episodes=12)
    assert res.unaligned
    existing = existing_from_paths(existing_paths, "tv", 1, align=res)
    plan = build_plan("tv", 1, "auto", False, [_cand("x", cand_files)], existing, align=res)
    assert plan.saves == []
    assert any("对不上号" in n for n in plan.notes)


def test_movie_units_do_not_crash_alignment():
    """电影单元是 "MOVIE"，不是 SxxEyy：排序配对时不能拿正则去 .group()。

    用户反馈过：巡检失败: 'NoneType' object has no attribute 'group'（追更《欢迎来龙餐馆》）。
    """
    from app.align import AlignResult, _order_pair

    items = (items_from_paths(["欢迎来龙餐馆 (2026).mkv"], "movie", 1, "existing")
             + items_from_paths(["欢迎来龙餐馆 （2026）4k高清.mkv"], "movie", 1, "cand"))
    assert {i.unit for i in items} == {"MOVIE"}
    res = AlignResult()
    _order_pair(items, res, "测试")               # 以前这里会抛 NoneType.group
    out = align(items, default_season=1, pubdate="", expected_episodes=0)
    assert out.mode in ("episode", "date")


def test_order_pair_still_pairs_dates_with_episodes():
    """正常情况不受影响：日期与集号数量一致且集号连续 → 按顺序配对。"""
    from app.align import AlignResult, _order_pair

    items = (items_from_paths(["2026.12.05.mp4", "2026.12.06.mp4"], "tv", 1, "existing")
             + items_from_paths(["S01E01.mkv", "S01E02.mkv"], "tv", 1, "cand"))
    res = AlignResult()
    _order_pair(items, res, "测试")
    assert res.aliases.get("D20261205") == "S01E01"
    assert res.aliases.get("D20261206") == "S01E02"


def test_order_pair_ignores_unparsable_episode_units():
    """混进认不出的「集号类」单元时跳过它，不崩、也不影响正常配对。"""
    from app.align import AlignResult, _order_pair

    items = items_from_paths(["2026.12.05.mp4"], "tv", 1, "existing") \
        + items_from_paths(["S01E01.mkv"], "tv", 1, "cand") \
        + items_from_paths(["正片.mkv"], "movie", 1, "cand")
    res = AlignResult()
    _order_pair(items, res, "测试")
    assert res.aliases.get("D20261205") == "S01E01"
