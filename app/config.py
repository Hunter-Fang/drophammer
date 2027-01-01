"""运行时配置：所有可变状态都落在 DATA_DIR 下的 data.db。"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# ------------------------------------------------------------------ 品牌
APP_NAME = "DropHammer"          # 英文名
APP_TITLE = "大锤追更"            # 中文名
APP_SLUG = "drophammer"          # 机器标识（fnOS appname / 日志文件名 / Cookie 名）
APP_VERSION = "1.9.1"


def env(name: str, default: str = "") -> str:
    """读 DROPHAMMER_<name>；v1.0.0 及更早版本用的 ZHUIGENG_<name> 仍然兼容（空值视为未设置）。"""
    for prefix in ("DROPHAMMER_", "ZHUIGENG_"):
        val = os.environ.get(prefix + name)
        if val:
            return val
    return default


def env_int(name: str, default: int) -> int:
    try:
        return int(float(env(name, str(default))))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ 路径与服务
DATA_DIR = Path(env("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "data.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"

HOST = env("HOST", "0.0.0.0")
PORT = env_int("PORT", 8668)

# ------------------------------------------------------------------ 统一网关 / 鉴权
# 飞牛统一网关：fnOS 先校验 NAS 登录态，再把请求转发到应用监听的 Unix Socket，
# 并附带 X-Trim-Userid / X-Trim-Isadmin / X-Trim-Username。
GATEWAY_PREFIX = env("GATEWAY_PREFIX", "/app/com-drophammer-app").rstrip("/")
# socket 文件名（放在已安装应用的 target 目录，即 ${TRIM_APPDEST}/<名字>）；留空则走 TCP 端口
GATEWAY_SOCKET = env("GATEWAY_SOCKET", "")
# 鉴权模式：
#   both     网关身份优先，没有网关身份时回落到访问密码（默认，兼容直连/本地调试）
#   gateway  只认网关身份（没有 X-Trim-* 一律 401）
#   password 只认访问密码（1.2.0 的行为）
AUTH_MODE = env("AUTH", "both").strip().lower()
# 只有「请求确实是从网关 socket 进来的」才信任 X-Trim-* 头；TCP 端口上这些头可以伪造。
# 自建反代把网关头透传过来时，用它显式放行。
TRUST_GATEWAY_HEADERS = env("TRUST_GATEWAY_HEADERS", "0") == "1"

# 搜索站：so.liumingye.cn（下歌吧）。仅作低频使用，内置限速，请勿调小。
SEARCH_BASE = env("SEARCH_BASE", "https://so.liumingye.cn").rstrip("/")
SEARCH_MIN_INTERVAL = float(env("SEARCH_MIN_INTERVAL", "1.3"))

# 夸克接口限速
QUARK_MIN_INTERVAL = float(env("QUARK_MIN_INTERVAL", "0.35"))

# 后台调度轮询间隔（秒）
SCHEDULER_TICK = float(env("SCHEDULER_TICK", "20"))
SCHEDULER_ENABLED = env("SCHEDULER", "1") != "0"

# 反代场景：浏览器看到的域名与后端 Host 头不一致时，写操作的 Origin 校验会误杀。
# 把对外访问的「域名:端口」列进来（逗号分隔），这些来源的写操作直接放行。
TRUSTED_ORIGINS = {o.strip().lower() for o in env("TRUSTED_ORIGINS", "").split(",") if o.strip()}
# 跨站写保护开关：它是纵深防御，判不出来源时一律放行；实在碍事可以 DROPHAMMER_CSRF=0 关掉。
CSRF_ENABLED = env("CSRF", "1") != "0"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ------------------------------------------------------------------ 下载引擎
# 全部自动计算，用户不需要配置任何分片参数。这里只给运维留环境变量口子。
_MB = 1024 * 1024
# 夸克 CDN 对单条 Range 请求的跨度敏感（2026-12 实测 2.2~2.4GB 文件）：
#   每段 ≈540MB/450MB → 单连接被压到 ~100KB/s；每段 ≤388MB → 恢复正常；越小越稳。
# 因此每段目标 300MB、硬上限 350MB，绝不因为文件巨大而放大单段。
SEGMENT_TARGET_BYTES = max(8 * _MB, env_int("SEGMENT_BYTES", 300 * _MB))
SEGMENT_MAX_BYTES = max(SEGMENT_TARGET_BYTES, env_int("SEGMENT_MAX_BYTES", 350 * _MB))
# 尽量凑够的段数：让中小文件也能用多连接吃满带宽（每段 = 文件大小 / 该值，且不超过 SEGMENT_TARGET_BYTES）
MIN_PARALLEL_SEGMENTS = max(1, env_int("MIN_SEGMENTS", 8))
# 小于该值的文件走单连接（连接开销大于收益）
SINGLE_STREAM_MAX_BYTES = max(1024 * 1024, env_int("SINGLE_STREAM_BYTES", 16 * _MB))
# 单个文件的并发连接上限 / 全进程并发连接总预算（多文件同时下载时共享）
PER_FILE_MAX_CONNS = max(1, env_int("FILE_CONNS", 12))
GLOBAL_MAX_CONNS = max(PER_FILE_MAX_CONNS, env_int("TOTAL_CONNS", 24))
# 单条 Range 失败后的重试上限（与设置里的重试次数取较小值）
MAX_SEGMENT_RETRIES = max(0, env_int("SEGMENT_RETRIES", 8))

# ------------------------------------------------------------------ 默认设置
# 可在 UI「设置」里改，写进 settings 表。
DEFAULT_SETTINGS: dict = {
    # 追更根目录（夸克网盘内唯一目录，不再按 剧集/电影/动漫 分类）。
    # 新建追更预填：根目录/片名 (年份)；下载到本地时同规则映射到 本地根目录/片名 (年份)。
    "library_root": "/自动追更",
    # 本地下载（夸克 → 本地 NAS）
    "download_root": "",            # 本地下载根目录（必须在应用已授权目录下）；空 = 未配置
    "download_auto": False,         # 转存成功后自动下载到本地（默认关）
    "download_concurrency": 0,      # 同时下载几个文件：0=自动（按队列与文件大小决定），1~4 手动
    "download_same_name": "skip",   # 同名文件：skip 保留本地并跳过 / overwrite 覆盖 / keep 保留两者自动改名
    "download_reserve_gb": 10,      # 硬盘预留空间（GB），空间不足停止下载；0 关闭
    "download_rate_limit_mbps": 0,  # 总下载限速（MB/s），0 不限速
    "download_retries": 5,          # 网络错误重试次数（0 关闭）
    "download_retry_interval": 15,  # 重试间隔（秒）
    "download_window": "",          # 仅在该时段下载，如 "00:00-07:00"（支持跨午夜，起止相同=全天，空=全天）
    "auto_create_dir": True,        # 目标目录不存在时自动创建
    # 转存后把网盘里的文件改成规范名（剧名 (年份) S01E01.mkv），两边命名统一，增量比对不再靠猜
    "rename_after_save": True,
    "csrf_protect": True,           # 跨站写保护（只拦浏览器能不经预检就跨站发出的写操作）
    # 四端对账发现差异后自动补齐（云端缺→重新找源存网盘；本地缺→重新下载）。
    # 默认开：网盘内容随时可能被清理，等用户发现往往已经晚了。每次补齐都会留痕，可按追更或全局关闭。
    "auto_repair": True,
    # 画质偏好：全局默认 4K 优先（另一个选项 1080P 优先）。追更里显式设过 4k/1080p 的仍然尊重。
    "quality_pref": "4k",
    "default_interval_minutes": 360,
    "default_auto_save": True,      # 新追更默认自动存到网盘（默认全自动；不想要的可以逐部关掉）
    "search_pages": 2,              # 每个关键词抓取搜索站几页（每页约 10 条）
    "scan_candidates": 6,           # 单次巡检最多抓取几个分享的目录树
    "year_strict": True,            # 标题出现年份但与条目年份不符时排除
    "default_max_candidates": 4,
    "default_max_saves": 30,
    "default_exclude_words": "预告,花絮,解说,速看,片段,片花",
}

