"""集数/清晰度/标题解析——样本全部来自 so.liumingye.cn 真实搜索结果。"""
import pytest

from app.episode import (
    canonical_file_name,
    clean_title,
    parse_media,
    parse_title_progress,
    quality_label,
    quality_score,
    title_core,
    title_matches_subject,
    unit_key,
)
from app.planner import existing_from_paths


@pytest.mark.parametrize("name,season,ep", [
    ("S01E27.mkv", 1, 27),
    ("S01E03.2026.2160p.60fps.WEB-DL.DV.H.265.10bit.DDP5.1.mkv", 1, 3),
    ("S01E27 4KHDR60FPS.mp4", 1, 27),
    ("EP28.mp4", 1, 28),
    ("E-26.mkv", 1, 26),
    ("第05集.mp4", 1, 5),
    ("第二十八集.mkv", 1, 28),
    ("28.mkv", 1, 28),
    ("01.mp4", 1, 1),
    ("09.4K.HDR.60fps.mp4", 1, 9),
    ("10 4K.mkv", 1, 10),
    ("11素秋（五）.mp4", 1, 11),
    ("15-4K(1).mkv", 1, 15),
    ("01-4K.高码率.zip", 1, 1),
    ("[06].mkv", 1, 6),
    ("新聊斋.2026.第12集.4K.mp4", 1, 12),
])
def test_episode_patterns(name, season, ep):
    mi = parse_media(name)
    assert (mi.season, mi.episode) == (season, ep), name


@pytest.mark.parametrize("name", [
    "720p.mkv", "1080p.mkv", "60fps.mp4", "4K.mkv", "2026.mkv",
    "花絮.mp4", "预告.mkv", "主题曲.mp4",
])
def test_non_episode_names(name):
    """清晰度/年份/花絮类文件名不能被误当成集号。"""
    assert parse_media(name).episode is None, name


def test_season_from_path():
    p = "剧名/Season 1（DV.60fps）/S01E03.2026.2160p.mkv"
    mi = parse_media(p)
    assert (mi.season, mi.episode) == (1, 3)
    p2 = "剧名/第二季/05.mp4"
    mi2 = parse_media(p2)
    assert (mi2.season, mi2.episode) == (2, 5)


def test_episode_from_parent_dir():
    mi = parse_media("剧名/EP07/正片.mkv")
    assert mi.episode == 7


def test_default_season_and_movieish():
    mi = parse_media("剧名/新聊斋.2026.4K.mkv", default_season=3)
    assert mi.episode is None
    assert mi.is_video is True


def test_quality_labels():
    assert "4K" in quality_label("S01E27 4KHDR60FPS.mp4")
    assert "HDR" in quality_label("S01E27 4KHDR60FPS.mp4")
    assert "60fps" in quality_label("S01E27 4KHDR60FPS.mp4")
    assert "1080P" in quality_label("新聊斋 1080P 国语中字.mp4")
    assert "DV" in quality_label("Season 1（DV.60fps）/a.mkv")
    assert "原盘" in quality_label("蓝光原盘 REMUX.mkv")
    assert quality_score("2160p.HDR.60fps") > quality_score("1080p") > quality_score("720p")


@pytest.mark.parametrize("title,progress", [
    ("新聊斋 (2026) 4K 60FPS 高码率 [DV&HDR] [内封中字] [更新28集]", 28),
    ("新聊斋（2026）S01E01 - E26 4K 60FPS", 26),
    ("新聊斋 (2026) 更新28集", 28),
    ("新聊斋 (2026) 4K 更新至28集", 28),
    ("新聊斋 (2026)【更新EP26】", 26),
    ("【影视】新聊斋(2026) 更新至06集", 6),
    ("某剧 全40集", 40),
    ("某剧 12集全", 12),
    ("某剧 [23-28]", 28),
    ("新聊斋 (2026) 最新一集", None),
    ("《新聊斋》", None),
])
def test_title_progress(title, progress):
    assert parse_title_progress(title) == progress, title


def test_clean_title_and_dir():
    assert clean_title("新聊斋‎ (2026)") == "新聊斋"
    assert clean_title("新聊斋（2026）") == "新聊斋"
    assert clean_title("流浪地球2") == "流浪地球2"


def test_unit_key_and_existing():
    assert unit_key("tv", 1, 5) == "S01E05"
    assert unit_key("movie", None, None) == "MOVIE"
    ex = existing_from_paths(
        ["新聊斋.2026.S01E01.1080p.mp4", "新聊斋.2026.S01E02.1080p.mp4", "S01E03.mkv", "说明.jpg", "花絮.mp4"],
        "tv", 1,
    )
    assert ex.units == {"S01E01", "S01E02", "S01E03"}
    assert ex.has_video is True
    ex_movie = existing_from_paths(["电影.2026.4K.mkv"], "movie", 1)
    assert "MOVIE" in ex_movie.units


# ------------------------------------------------------------------ 候选相关性（bug：关键词只做子串包含，
# 「天赋」把「词条神祇天赋无上限 (305集)」这类同名短剧当成正片，30 集短剧被转存+下载）

GIFT_NAMES = ["天赋", "礼物", "Gift", "기프트"]


@pytest.mark.parametrize("title", [
    "天赋（2026）S01E01 - E08 1080p",
    "天赋 礼物（2026） 更至8集 4K 超清 中字资源",
    "天赋 [2026][NF][1080p][更新至07集]",
    "天赋 更07集 4K",
    "天赋 更08 [2026][韩剧][中字]",
    "天赋(2026)【更06集】【NF.1080p】",
    "天赋 기프트 (2026) [1080P] [内封多国字幕] [更至8集]",
    "天赋 连载中",
    "Gift.2026.S01.1080p.NF.WEB-DL",
    "礼物 (2026) 1080p 全8集",
])
def test_real_shares_of_the_same_show_match(title):
    assert title_matches_subject(title, GIFT_NAMES), title


@pytest.mark.parametrize("title", [
    "词条神祇天赋无上限 (305集)",
    "词条神祇天赋无上限第二季 (135集)",
    "窥见众人天赋我桃李满天下 (102集)",
    "用天赋打造可持续的商业模式",
    "末日不对劲!特殊天赋死感这么浓",
    "天赋的代价",
    "天赋异禀 第二季",
    "全民求生我靠爱神天赋封神 (138集) | 短剧",
])
def test_same_word_but_different_show_is_rejected(title):
    assert not title_matches_subject(title, GIFT_NAMES), title


def test_title_core_strips_noise_only():
    assert title_core("天赋 礼物（2026） 更至8集 4K 超清 中字资源") == "天赋礼物"
    assert title_core("词条神祇天赋无上限 (305集)") == "词条神祇天赋无上限"
    assert title_core("新聊斋 (2026) 4K 60FPS 高亮 [更新28集]") == "新聊斋"
    # 片名本身含「全」等噪声字时不能被误剥
    assert title_core("全职高手 2026 4K") == "全职高手"


def test_canonical_file_name():
    assert canonical_file_name("天赋", "2026", "S01E01", "1.mp4") == "天赋 (2026) S01E01.mp4"
    assert canonical_file_name("天赋", "2026", "S01E12-上", "12.mp4") == "天赋 (2026) S01E12-上.mp4"
    assert canonical_file_name("天赋", "2026", "D20261226-下", "20261226(下).mp4") == "天赋 (2026) 2026.12.26-下.mp4"
    assert canonical_file_name("某电影", "2026", "MOVIE", "a.mkv") == "某电影 (2026).mkv"
    # 解析不出单元时退回原名，不猜
    assert canonical_file_name("天赋", "2026", "", "随便.mp4") == "随便.mp4"
    # 没有年份就不带年份
    assert canonical_file_name("天赋", "", "S01E02", "2.mp4") == "天赋 S01E02.mp4"


# ------------------------------------------------------------------ 已看集数

@pytest.mark.parametrize("text,expect", [
    ("1-3", ["S01E01", "S01E02", "S01E03"]),
    ("1,2,3", ["S01E01", "S01E02", "S01E03"]),
    ("1 2 3", ["S01E01", "S01E02", "S01E03"]),
    ("1~2", ["S01E01", "S01E02"]),
    ("1至2", ["S01E01", "S01E02"]),
    ("第1-2集", ["S01E01", "S01E02"]),
    ("EP03", ["S01E03"]),
    ("E04-E05", ["S01E04", "S01E05"]),
    ("S02E01-02", ["S02E01", "S02E02"]),
    ("S01E01-S01E02", ["S01E01", "S01E02"]),
    ("3-1", ["S01E01", "S01E02", "S01E03"]),          # 写反了也照样展开
    ("乱写的 abc 2", ["S01E02"]),                        # 认不出来的片段直接忽略
    ("", []),
])
def test_parse_skip_text(text, expect):
    from app.episode import parse_skip_text
    assert parse_skip_text(text, 1) == expect


def test_skip_units_follow_the_watch_season():
    from app.episode import parse_skip_text
    assert parse_skip_text("1-2", 3) == ["S03E01", "S03E02"]


# ------------------------------------------------------------------ 「从第几集开始追」

def test_skip_prefix_len_counts_contiguous_prefix():
    from app.episode import skip_prefix_len
    assert skip_prefix_len("S01E01,S01E02,S01E03", 1) == 3
    assert skip_prefix_len("S01E02,S01E03", 1) == 0            # 不是从第 1 集开始
    assert skip_prefix_len("S01E01,S01E02,S01E05", 1) == 2      # 中间断了只算到断点
    assert skip_prefix_len("S02E01,S02E02", 1) == 0             # 别的季不算
    assert skip_prefix_len("S02E01,S02E02", 2) == 2
    assert skip_prefix_len("", 1) == 0


def test_apply_start_episode_replaces_prefix_and_keeps_scattered():
    from app.episode import apply_start_episode
    # 从第 5 集开始：1~4 标记为已看，零散的「已看第 10 集」保留
    out = apply_start_episode("S01E10", 1, 5)
    assert out == "S01E10,S01E01,S01E02,S01E03,S01E04"
    # 改起始集会替换掉原来的前缀（不是叠加）
    out2 = apply_start_episode(out, 1, 3)
    assert out2 == "S01E10,S01E01,S01E02"
    # 从第 1 集开始 = 清掉前缀
    assert apply_start_episode("S01E01,S01E02,S01E10", 1, 1) == "S01E10"
    # 别的季不受影响
    assert apply_start_episode("S02E01", 1, 3) == "S02E01,S01E01,S01E02"
