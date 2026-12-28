"""集数/清晰度/标题解析——样本全部来自 so.liumingye.cn 真实搜索结果。"""
import pytest

from app.episode import (
    clean_title,
    parse_media,
    parse_title_progress,
    quality_label,
    quality_score,
    sanitize_dir_name,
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
    assert sanitize_dir_name('新聊斋: 第1季?') == "新聊斋 第1季"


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
