"""运行时配置：所有可变状态都落在 DATA_DIR 下的 data.db。"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("ZHUIGENG_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "data.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# 服务监听
HOST = os.environ.get("ZHUIGENG_HOST", "0.0.0.0")
PORT = int(os.environ.get("ZHUIGENG_PORT", "8668"))

# 搜索站：so.liumingye.cn（下歌吧）。仅作个人低频使用，内置限速，请勿调小。
SEARCH_BASE = os.environ.get("ZHUIGENG_SEARCH_BASE", "https://so.liumingye.cn").rstrip("/")
SEARCH_MIN_INTERVAL = float(os.environ.get("ZHUIGENG_SEARCH_MIN_INTERVAL", "1.3"))

# 夸克接口限速
QUARK_MIN_INTERVAL = float(os.environ.get("ZHUIGENG_QUARK_MIN_INTERVAL", "0.35"))

# 后台调度轮询间隔（秒）
SCHEDULER_TICK = float(os.environ.get("ZHUIGENG_SCHEDULER_TICK", "20"))
SCHEDULER_ENABLED = os.environ.get("ZHUIGENG_SCHEDULER", "1") != "0"
APP_VERSION = "1.0.0"

# 旧版本的默认分类目录；用于把旧安装（只有 category_dirs 没有 library_root）的根目录推导出来
LEGACY_CATEGORY_DIRS = {"tv": "/影视/剧集", "movie": "/影视/电影", "anime": "/影视/动漫"}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 默认设置（可在 UI「设置」里改，写进 settings 表）
DEFAULT_SETTINGS: dict = {
    # 追更根目录（夸克网盘内唯一目录，不再按 剧集/电影/动漫 分类）。
    # 新建追更预填：根目录/片名 (年份)；下载到本地时同规则映射到 本地根目录/片名 (年份)。
    "library_root": "/自动追更",
    # 本地下载（夸克 → 飞牛本地）
    "download_root": "",            # 本地下载根目录（必须在应用已授权目录下）；空 = 未配置
    "download_auto": False,         # 转存成功后自动下载到本地（默认关）
    "download_segments": 0,         # 0=自动（按文件大小拆，每段约 300MB，4~24 段）；>0 手动分片数（仍会自动保证每段 ≤350MB）
    "download_concurrency": 2,      # 同时下载几个文件 1~4（每个文件各自分片并发）
    "download_same_name": "skip",   # 同名文件：skip 保留本地并跳过 / overwrite 覆盖 / keep 保留两者自动改名
    "download_reserve_gb": 10,      # 硬盘预留空间（GB），空间不足停止下载；0 关闭
    "download_rate_limit_mbps": 0,  # 总下载限速（MB/s），0 不限速
    "download_retries": 5,          # 网络错误重试次数（0 关闭）
    "download_retry_interval": 15,  # 重试间隔（秒）
    "download_window": "",          # 仅在该时段下载，如 "00:00-07:00"（支持跨午夜，起止相同=全天，空=全天）
    "auto_create_dir": True,        # 目标目录不存在时自动创建
    "default_interval_minutes": 360,
    "default_auto_save": False,     # 新建追更默认只预览不转存
    "search_pages": 2,              # 每个关键词抓取搜索站几页（每页约 10 条）
    "scan_candidates": 6,           # 单次巡检最多抓取几个分享的目录树
    "year_strict": True,            # 标题出现年份但与条目年份不符时排除
    "default_max_candidates": 4,
    "default_max_saves": 30,
    "default_exclude_words": "预告,花絮,解说,速看,片段,片花",
}
