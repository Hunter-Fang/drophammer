"""夸克网盘 → 本地 NAS 的下载队列与本地目录工具。

下载引擎（全部自动，用户不需要配置任何分片参数）
- 直链：POST drive-pc.quark.cn/1/clouddrive/file/download {"fids":[...]}
  （需官方桌面客户端 UA + Referer/Origin + 完整网页会话 Cookie）
- 分段：按文件大小自动规划 Range，每段目标 300MB、硬上限 350MB
  （夸克 CDN 对单条 Range 的跨度敏感：跨度超过约 400MB 会把该连接压到 ~100KB/s）。
  小文件不拆；中大文件尽量凑够 8 段吃满带宽；100GB 级文件会拆成数百段，
  但同时只开有限条连接（单文件 ≤12、全进程 ≤24），用「分段队列 + 连接池」跑。
- 续传：分段进度写进 `<文件>.part.json`，取消/失败/进程重启后重试会从断点继续，
  不会重下几百 GB。
- 降级：服务端不支持 Range、忽略 Range（回 200）或返回 416 时自动退回单连接。

本地目录安全：只能操作「应用已授权目录」（fnOS 通过环境变量 TRIM_DATA_ACCESSIBLE_PATHS /
TRIM_DATA_SHARE_PATHS 提供），外加应用自己的数据目录 downloads 作为兜底默认。
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import httpx

from . import config, db, quark
from .episode import (basename, canonical_file_name, is_archive, is_video, media_unit, parse_media,
                      parse_skip_text)
from .quark import DOWNLOAD_HEADERS, QuarkApiError, QuarkClient, normalize_dir

log = logging.getLogger(config.APP_SLUG)

CHUNK_BYTES = 256 * 1024
META_VERSION = 1
META_SAVE_INTERVAL = 5.0


class DownloadError(Exception):
    pass


class DownloadCanceled(Exception):
    pass


class _RangeIgnored(Exception):
    """服务端这次不认 Range（回 200 / 416）：交给上层降级成单连接。"""


# ------------------------------------------------------------------ 本地目录

def _is_under(path: str, root: str) -> bool:
    try:
        rp = os.path.realpath(path)
        rr = os.path.realpath(root)
        return rp == rr or rp.startswith(rr.rstrip("/\\") + os.sep)
    except Exception:
        return False


def _writable(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    test = os.path.join(path, f".{config.APP_SLUG}_write_test_{os.getpid()}.tmp")
    try:
        with open(test, "wb") as f:
            f.write(b"ok")
        os.remove(test)
        return True
    except Exception:
        return False


def _disk(path: str) -> tuple[int, int]:
    try:
        u = shutil.disk_usage(path)
        return int(u.free), int(u.total)
    except Exception:
        return 0, 0


def _label(path: str) -> str:
    data_root = os.path.realpath(str(config.DATA_DIR))
    if os.path.realpath(path).startswith(data_root):
        return "应用数据目录"
    base = os.path.basename(path.rstrip("/\\")) or path
    m = re.match(r"^/vol\d+/\d+/([^/]+)$", path)
    if m:
        return f"共享文件夹 · {m.group(1)}"
    return base


def default_download_dir() -> str:
    d = os.path.join(str(config.DATA_DIR), "downloads")
    os.makedirs(d, exist_ok=True)
    return d


def authorized_roots() -> list[str]:
    """应用被授权的本地目录（fnOS 由 TRIM_DATA_ACCESSIBLE_PATHS / TRIM_DATA_SHARE_PATHS 注入）。"""
    raw: list[str] = []
    for name in ("TRIM_DATA_ACCESSIBLE_PATHS", "TRIM_DATA_SHARE_PATHS", "DROPHAMMER_LOCAL_ROOTS",
                 "ZHUIGENG_LOCAL_ROOTS"):
        for p in (os.environ.get(name) or "").split(os.pathsep):
            p = p.strip()
            if p:
                raw.append(p)
    raw.append(default_download_dir())
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        p = p.rstrip("/\\") or p
        rp = os.path.realpath(p)
        if rp in seen:
            continue
        seen.add(rp)
        if os.path.isdir(p):
            out.append(p)
    return out


def roots_info() -> list[dict]:
    cur = (db.get_settings().get("download_root") or "").rstrip("/\\")
    items = []
    for r in authorized_roots():
        free, total = _disk(r)
        items.append({
            "path": r, "label": _label(r), "writable": _writable(r),
            "free": free, "total": total,
            "is_current": os.path.realpath(r) == os.path.realpath(cur) if cur else False,
        })
    return items


def _resolve_unit(unit: str, aliases: dict[str, str]) -> str:
    seen: set[str] = set()
    while unit in aliases and unit not in seen:
        seen.add(unit)
        unit = aliases[unit]
    return unit


def skip_units_of(watch: dict) -> set[str]:
    """这条追更标记了「已看」的单元集合。"""
    return set(parse_skip_text(watch.get("skip_units") or "", int(watch.get("season") or 1)))


def unit_resolver(watch: dict):
    """把「云端 / 记录里的文件名」映射成单元，返回 resolve(name) -> 单元。

    只靠 parse_media 不够：云盘里的文件可能命名解析不出集号（01.mp4、纯日期、
    分享原名），以前这样就会绕过「已看」把整部剧全下回来。所以这里按三步认：
    ① 解析文件名 → ② 别名归一（学到的日期↔集号对应关系）→ ③ 转存记录里的原名 / 统一命名后的规范名。
    """
    watch_id = int(watch["id"])
    season = int(watch.get("season") or 1)
    kind = "movie" if watch.get("kind") == "movie" else "tv"
    aliases = db.list_aliases(watch_id)
    title = str(watch.get("title") or "")
    year = str(watch.get("year") or "")
    by_name: dict[str, str] = {}
    for row in db.list_saved_items(watch_id):
        unit = _resolve_unit(str(row.get("unit") or ""), aliases)
        if not unit:
            continue
        orig = str(row.get("file_name") or "")
        for name in {orig, canonical_file_name(title, year, unit, orig or "x.mkv")}:
            if name:
                by_name[name] = unit

    def resolve(name: str) -> str:
        unit = media_unit(kind, parse_media(name, season))
        if unit:
            return _resolve_unit(unit, aliases)
        return by_name.get(name) or by_name.get(basename(name)) or ""

    return resolve


def check_path(path: str) -> dict:
    """校验一个本地路径：是否在已授权目录内、是否存在、是否可写、剩余空间。"""
    p = (path or "").strip().rstrip("/\\") or (path or "").strip()
    roots = authorized_roots()
    under = [r for r in roots if _is_under(p, r)]
    exists = os.path.isdir(p)
    writable = _writable(p) if exists else False
    free, total = _disk(p if exists else (os.path.dirname(p) or p))
    msg = ""
    if not p:
        msg = "请先选择或填写本地下载根目录"
    elif not under:
        msg = "该目录不在应用已授权目录内：请到 飞牛「应用中心 → 大锤追更 → 应用设置 → 授权目录」添加，授权后重启应用，再回来选择"
    elif not exists:
        msg = "目录不存在（可在选择器里进入上级目录新建）"
    elif not writable:
        msg = "目录已存在但应用用户不可写：请确认已在应用设置里把该目录授权给「大锤追更」"
    return {"path": p, "exists": exists, "writable": writable, "authorized": bool(under),
            "roots": [r for r in under], "free": free, "total": total, "message": msg}


def safe_check_path(path: str) -> dict:
    """对外接口用：授权目录之外的路径不返回任何探测结果（避免被用来探测主机文件系统）。"""
    p = (path or "").strip().rstrip("/\\") or (path or "").strip()
    if not p or not any(_is_under(p, r) for r in authorized_roots()):
        return {"path": p, "exists": False, "writable": False, "authorized": False,
                "roots": [], "free": 0, "total": 0,
                "message": "该目录不在应用已授权目录内：请到 飞牛「应用中心 → 大锤追更 → 应用设置 → 授权目录」添加，授权后重启应用"}
    return check_path(p)


def browse_dir(path: str | None) -> dict:
    """列出某目录下的子目录（要求该目录位于已授权根目录内）。path 为空时返回根目录列表。"""
    roots = authorized_roots()
    if not path:
        return {"path": "", "parent": None, "dirs": [], "roots": roots_info(),
                "writable": False, "free": 0, "total": 0}
    p = path.rstrip("/\\") or path
    if not any(_is_under(p, r) for r in roots):
        raise DownloadError("该目录不在应用已授权目录内")
    if not os.path.isdir(p):
        raise DownloadError("目录不存在")
    dirs = []
    try:
        for e in sorted(os.scandir(p), key=lambda x: x.name.lower()):
            if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                dirs.append({"name": e.name, "path": os.path.join(p, e.name)})
    except PermissionError as exc:
        raise DownloadError("没有权限读取该目录") from exc
    parent = os.path.dirname(p.rstrip("/\\"))
    if not any(_is_under(parent, r) for r in roots):
        parent = None
    free, total = _disk(p)
    return {"path": p, "parent": parent, "dirs": dirs, "roots": roots_info(),
            "writable": _writable(p), "free": free, "total": total}


def make_subdir(parent: str, name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n]', " ", name or "").strip()
    if not name or name in (".", ".."):
        raise DownloadError("目录名不能为空")
    if not any(_is_under(parent, r) for r in authorized_roots()):
        raise DownloadError("该目录不在应用已授权目录内")
    target = os.path.join(parent.rstrip("/\\"), name)
    os.makedirs(target, exist_ok=True)
    return target


def safe_file_name(name: str) -> str:
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "")
    n = n.strip().strip(".")
    if len(n) > 180:
        stem, dot, ext = n.rpartition(".")
        if dot and len(ext) <= 10:
            n = stem[:180 - len(ext) - 1] + "." + ext
        else:
            n = n[:180]
    return n or "未命名"


def local_dir_for_watch(watch: dict, settings: dict) -> str | None:
    """夸克目标目录 → 本地目录：去掉夸克追更根目录前缀，挂到本地下载根目录下。
    /自动追更/剧集/明日乐园 (2026) → <download_root>/剧集/明日乐园 (2026)"""
    root = (settings.get("download_root") or "").strip()
    if not root:
        return None
    qroot = normalize_dir(settings.get("library_root") or "/自动追更").rstrip("/")
    tdir = normalize_dir(watch.get("target_dir") or "/").rstrip("/")
    if tdir == qroot:
        rel = ""
    elif tdir.startswith(qroot + "/"):
        rel = tdir[len(qroot) + 1:]
    else:
        rel = tdir.rsplit("/", 1)[-1] if tdir else ""
    parts = [safe_file_name(p) for p in rel.split("/") if p]
    return os.path.join(root.rstrip("/\\"), *parts) if parts else root


# ------------------------------------------------------------------ 限速 / 时段

class _RateGate:
    """总下载限速：多线程共享的匀速放行（按字节消费时间额度）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bps = 0.0
        self._next = 0.0

    def set_mbps(self, mbps: float) -> None:
        with self._lock:
            self._bps = max(0.0, float(mbps or 0)) * 1024 * 1024
            self._next = 0.0

    def consume(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        with self._lock:
            bps = self._bps
            if bps <= 0:
                return
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + nbytes / bps
            delay = start - now
        if delay > 0:
            time.sleep(delay)


_rate_gate = _RateGate()

# 全进程并发连接预算：多个文件同时下载时共享，避免把夸克 CDN 打成 429
_conn_sem = threading.BoundedSemaphore(config.GLOBAL_MAX_CONNS)


def _parse_hhmm(value: str) -> int | None:
    try:
        h, m = value.strip().split(":")
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
    except Exception:  # noqa: BLE001
        pass
    return None


def in_download_window(window: str, now: datetime | None = None) -> bool:
    """'08:00-23:00' / 跨午夜 '23:00-07:00' / 起止相同或空 = 全天。"""
    if not window or "-" not in window:
        return True
    a, b = window.split("-", 1)
    st, ed = _parse_hhmm(a), _parse_hhmm(b)
    if st is None or ed is None or st == ed:
        return True
    cur = now or datetime.now()
    curm = cur.hour * 60 + cur.minute
    if st < ed:
        return st <= curm < ed
    return curm >= st or curm < ed


def _non_conflict_path(path: str) -> str:
    """同名但保留两者：在扩展名前加 (1)/(2)…"""
    base, ext = os.path.splitext(path)
    for i in range(1, 500):
        cand = f"{base} ({i}){ext}"
        if not os.path.exists(cand):
            return cand
    return f"{base} ({int(time.time())}){ext}"


# ------------------------------------------------------------------ 分段规划（纯函数）

@dataclass
class Segment:
    """一个 Range 分段。done 是已落盘字节数，断点续传时从 meta 恢复。"""

    index: int
    start: int
    end: int            # 含
    done: int = 0

    @property
    def size(self) -> int:
        return self.end - self.start + 1

    @property
    def pos(self) -> int:
        return self.start + self.done

    @property
    def remaining(self) -> int:
        return self.size - self.done

    @property
    def complete(self) -> bool:
        return self.done >= self.size


@dataclass(frozen=True)
class DownloadPlan:
    total: int
    ranged: bool
    segments: tuple[tuple[int, int], ...] = ()
    concurrency: int = 1

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def segment_size(self) -> int:
        return (self.segments[0][1] - self.segments[0][0] + 1) if self.segments else 0

    def describe(self) -> str:
        if not self.ranged or self.segment_count <= 1:
            return "单连接"
        return f"{self.segment_count} 段 × 约 {self.segment_size / 1048576:.0f} MB，{self.concurrency} 条并发连接"


def _split_ranges(total: int, count: int) -> list[tuple[int, int]]:
    n = max(1, min(count, total)) if total > 0 else 1
    size = total // n
    out: list[tuple[int, int]] = []
    start = 0
    for i in range(n):
        end = total - 1 if i == n - 1 else start + size - 1
        if end >= start:
            out.append((start, end))
        start = end + 1
    return out


def plan_segments(total: int, ranged: bool = True) -> DownloadPlan:
    """按文件大小自动规划分段与并发连接数——用户不需要、也无法干预。

    - 不支持 Range / 大小未知 → 单连接
    - ≤16MB → 单连接（连接开销大于收益）
    - 其余：每段目标 = min(300MB, max(文件大小/8, 8MB))，段数向上取整；
      每段必然 ≤350MB 硬上限（夸克 CDN 对大跨度 Range 会限速到 ~100KB/s）
    - 并发连接数 = min(段数, 单文件连接上限)；段数没有上限，100GB 文件就是几百段排队
    """
    total = int(total or 0)
    if not ranged or total <= 0:
        return DownloadPlan(total=total, ranged=False, segments=((0, max(0, total - 1)),) if total > 0 else (),
                            concurrency=1)
    if total <= config.SINGLE_STREAM_MAX_BYTES:
        return DownloadPlan(total=total, ranged=True, segments=((0, total - 1),), concurrency=1)

    floor = 8 * 1024 * 1024
    target = min(config.SEGMENT_TARGET_BYTES,
                 max(total // max(1, config.MIN_PARALLEL_SEGMENTS), floor))
    target = min(target, config.SEGMENT_MAX_BYTES)
    count = max(1, -(-total // target))
    ranges = _split_ranges(total, count)
    # 保险：任何一段都不得超过硬上限
    if ranges and max(e - s + 1 for s, e in ranges) > config.SEGMENT_MAX_BYTES:
        count = -(-total // config.SEGMENT_MAX_BYTES)
        ranges = _split_ranges(total, count)
    concurrency = max(1, min(len(ranges), config.PER_FILE_MAX_CONNS))
    return DownloadPlan(total=total, ranged=True, segments=tuple(ranges), concurrency=concurrency)


# ------------------------------------------------------------------ 断点续传元数据

def part_paths(dest: Path) -> tuple[Path, Path]:
    return dest.with_name(dest.name + ".part"), dest.with_name(dest.name + ".part.json")


_meta_lock = threading.Lock()


def partial_bytes(dest: Path) -> int:
    """已下载但未完成的字节数（用于硬盘空间核算与日志）。

    注意：.part 是按总大小预分配的稀疏文件，不能用 st_size 判断进度，要读续传元数据。
    """
    part, meta_path = part_paths(dest)
    if not part.exists() or not meta_path.exists():
        return 0
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return sum(max(0, int(seg[2])) for seg in (meta.get("segments") or []))
    except (OSError, ValueError, TypeError, IndexError, AttributeError):
        return 0


def _write_meta(meta_path: Path, total: int, identity: str, validator: str, segs: list[Segment]) -> None:
    payload = {
        "v": META_VERSION,
        "total": total,
        "identity": identity or "",
        "validator": validator or "",
        "segments": [[s.start, s.end, s.done] for s in segs],
    }
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    with _meta_lock:                       # 多个工作线程会同时落盘，必须串行写临时文件
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, meta_path)
        except OSError as exc:  # 写不动就算了：最坏结果是下次从头下
            log.debug("写续传元数据失败：%s", exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _load_segments(part: Path, meta_path: Path, plan: DownloadPlan,
                   identity: str, validator: str) -> tuple[list[Segment], int]:
    """返回 (分段列表, 已续传字节数)。元数据不可信/不匹配时按全新下载处理。"""
    segs = [Segment(i, s, e) for i, (s, e) in enumerate(plan.segments)]
    resumed = 0
    reusable = False
    if plan.ranged and plan.total > 0 and part.exists() and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            reusable = (
                isinstance(meta, dict)
                and int(meta.get("v", 0)) == META_VERSION
                and int(meta.get("total", -1)) == plan.total
                and (meta.get("identity") or "") == (identity or "")
                and not (meta.get("validator") and validator and meta["validator"] != validator)
                and part.stat().st_size == plan.total
                and isinstance(meta.get("segments"), list)
                and len(meta["segments"]) == len(segs)
            )
            if reusable:
                for seg, m in zip(segs, meta["segments"]):
                    s, e, d = int(m[0]), int(m[1]), int(m[2])
                    if s != seg.start or e != seg.end:
                        reusable = False
                        break
                    seg.done = max(0, min(seg.size, d))
        except (OSError, ValueError, TypeError, IndexError, KeyError):
            reusable = False
    if not reusable:
        for seg in segs:
            seg.done = 0
        if plan.total > 0:
            with open(part, "wb") as f:
                f.truncate(plan.total)
    resumed = sum(s.done for s in segs)
    if plan.ranged and plan.total > 0:
        _write_meta(meta_path, plan.total, identity, validator, segs)
    return segs, resumed


# ------------------------------------------------------------------ 单个文件下载

def _probe(url: str, headers: dict, timeout: httpx.Timeout, expected: int,
           cancel: threading.Event) -> tuple[int, bool, str]:
    """探测总大小 + 是否支持 Range。返回 (total, ranged, validator)。"""
    total = int(expected or 0)
    ranged = False
    validator = ""
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as c:
            with c.stream("GET", url, headers={"Range": "bytes=0-0"}) as r:
                if cancel.is_set():
                    raise DownloadCanceled()
                if r.status_code == 206:
                    m = re.search(r"/(\d+)\s*$", r.headers.get("content-range") or "")
                    if m:
                        total = int(m.group(1))
                    ranged = total > 0
                elif r.status_code == 200:
                    ranged = False
                    ln = r.headers.get("content-length")
                    if ln and ln.isdigit():
                        total = total or int(ln)
                else:
                    raise DownloadError(
                        f"下载地址返回 HTTP {r.status_code}（链接可能已失效或没有下载权限）")
                validator = str(r.headers.get("etag") or r.headers.get("last-modified") or "")
    except httpx.HTTPError as e:
        raise DownloadError(f"连接下载地址失败：{e}") from e
    return total, ranged, validator


class _Progress:
    """线程安全的进度累计 + 3 秒滑动窗口速度。"""

    def __init__(self, start_done: int, callback: Callable[[int, int], None]) -> None:
        self._lock = threading.Lock()
        self._done = int(start_done)
        self._speed = 0
        self._samples: deque[tuple[float, int]] = deque()
        self._callback = callback

    @property
    def done(self) -> int:
        return self._done

    def add(self, n: int) -> None:
        if n <= 0:
            return
        _rate_gate.consume(n)
        with self._lock:
            self._done += n
            done = self._done
            now = time.monotonic()
            self._samples.append((now, done))
            while len(self._samples) > 2 and now - self._samples[0][0] > 3.0:
                self._samples.popleft()
            t0, d0 = self._samples[0]
            dt = now - t0
            if dt >= 0.5:
                self._speed = int((done - d0) / dt)
            speed = self._speed
        self._callback(done, speed)


class _ConnPool:
    """每个工作线程复用一个 httpx.Client：几百个分段也只握手一次。"""

    def __init__(self, headers: dict, timeout: httpx.Timeout) -> None:
        self._headers = headers
        self._timeout = timeout
        self._client: httpx.Client | None = None

    def get(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout, follow_redirects=True,
                                        headers=self._headers)
        return self._client

    def reset(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self.reset()


def _acquire_conn(cancel: threading.Event, abort: threading.Event) -> None:
    while True:
        if cancel.is_set() or abort.is_set():
            raise DownloadCanceled()
        if _conn_sem.acquire(timeout=0.5):
            return


def _fetch_segment(pool: _ConnPool, url: str, part: Path, seg: Segment,
                   cancel: threading.Event, abort: threading.Event, progress: _Progress,
                   max_attempts: int, retry_interval: float) -> None:
    """下载一个分段（可断点接续，失败自动重试）。"""
    attempt = 0
    while True:
        if cancel.is_set() or abort.is_set():
            raise DownloadCanceled()
        if seg.complete:
            return
        _acquire_conn(cancel, abort)
        try:
            with pool.get().stream("GET", url, headers={"Range": f"bytes={seg.pos}-{seg.end}"}) as r:
                if r.status_code in (200, 416):
                    raise _RangeIgnored()
                if r.status_code != 206:
                    raise DownloadError(f"分片请求返回 HTTP {r.status_code}")
                with open(part, "r+b") as f:
                    f.seek(seg.pos)
                    for chunk in r.iter_bytes(CHUNK_BYTES):
                        if cancel.is_set() or abort.is_set():
                            raise DownloadCanceled()
                        if not chunk:
                            continue
                        room = seg.end + 1 - seg.pos
                        if room <= 0:
                            break
                        if len(chunk) > room:
                            chunk = chunk[:room]
                        f.write(chunk)
                        seg.done += len(chunk)
                        progress.add(len(chunk))
                        if seg.complete:
                            break
            if seg.complete:
                return
            raise DownloadError("连接提前结束")
        except (DownloadCanceled, _RangeIgnored):
            raise
        except Exception as exc:  # noqa: BLE001
            pool.reset()                      # 连接可能已经坏掉，重建后再试
            if cancel.is_set() or abort.is_set():
                raise DownloadCanceled() from exc
            attempt += 1
            if attempt >= max_attempts:
                raise DownloadError(f"分片 {seg.index + 1} 下载失败：{exc}") from exc
            delay = min(max(0.2, retry_interval) * attempt, 60.0)
            log.warning("分片 %d 第 %d 次失败（%s），%.0f 秒后重试", seg.index + 1, attempt, exc, delay)
            waited = 0.0
            while waited < delay:
                if cancel.is_set() or abort.is_set():
                    raise DownloadCanceled() from exc
                time.sleep(min(0.5, delay - waited))
                waited += 0.5
        finally:
            try:
                _conn_sem.release()
            except ValueError:
                pass


def _download_ranged(url: str, headers: dict, timeout: httpx.Timeout, part: Path, meta_path: Path,
                     segs: list[Segment], plan: DownloadPlan, cancel: threading.Event,
                     progress: _Progress, identity: str, validator: str,
                     max_attempts: int, retry_interval: float) -> None:
    """分段队列 + 连接池：段数不限，同时最多 plan.concurrency 条连接。"""
    lock = threading.Lock()
    pending = deque(s for s in segs if not s.complete)
    abort = threading.Event()
    errors: list[Exception] = []
    range_ignored = threading.Event()
    last_meta = [time.monotonic()]

    def save_meta(force: bool = False) -> None:
        with lock:
            now = time.monotonic()
            if not force and now - last_meta[0] < META_SAVE_INTERVAL:
                return
            last_meta[0] = now
            snapshot = [Segment(s.index, s.start, s.end, s.done) for s in segs]
        _write_meta(meta_path, plan.total, identity, validator, snapshot)

    def worker() -> None:
        pool = _ConnPool(headers, timeout)
        try:
            while not abort.is_set() and not cancel.is_set():
                with lock:
                    if not pending:
                        return
                    seg = pending.popleft()
                try:
                    _fetch_segment(pool, url, part, seg, cancel, abort, progress,
                                   max_attempts, retry_interval)
                    save_meta()
                except _RangeIgnored:
                    range_ignored.set()
                    abort.set()
                    return
                except DownloadCanceled:
                    return
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                    abort.set()
                    return
        finally:
            pool.close()

    workers = max(1, min(plan.concurrency, len(pending)))
    threads = [threading.Thread(target=worker, name=f"{config.APP_SLUG}-seg-{i}", daemon=True)
               for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    save_meta(force=True)

    if cancel.is_set():
        raise DownloadCanceled()
    if range_ignored.is_set():
        raise _RangeIgnored()
    if errors:
        raise DownloadError(str(errors[0]))
    if any(not s.complete for s in segs):
        raise DownloadError("部分分段未完成（连接中断），重试会从断点继续")


def _download_single(url: str, headers: dict, timeout: httpx.Timeout, part: Path,
                     cancel: threading.Event, progress: _Progress, total: int,
                     max_attempts: int, retry_interval: float) -> None:
    """单连接（不支持 Range / 小文件 / 降级）。"""
    last_err: Exception | None = None
    for attempt in range(max(1, max_attempts)):
        if cancel.is_set():
            raise DownloadCanceled()
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as c:
                with c.stream("GET", url) as r:
                    if r.status_code != 200:
                        raise DownloadError(f"下载返回 HTTP {r.status_code}")
                    if not total:
                        ln = r.headers.get("content-length")
                        if ln and ln.isdigit():
                            total = int(ln)
                    with open(part, "wb") as f:
                        for chunk in r.iter_bytes(CHUNK_BYTES):
                            if cancel.is_set():
                                raise DownloadCanceled()
                            if not chunk:
                                continue
                            f.write(chunk)
                            progress.add(len(chunk))
            return
        except DownloadCanceled:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt >= max(1, max_attempts) - 1:
                break
            delay = min(max(0.2, retry_interval) * (attempt + 1), 60.0)
            waited = 0.0
            while waited < delay:
                if cancel.is_set():
                    raise DownloadCanceled() from exc
                time.sleep(min(0.5, delay - waited))
                waited += 0.5
    raise DownloadError(f"下载失败：{last_err}")


def download_url_to_file(url: str, cookie: str, dest: Path, expected_size: int,
                         cancel: threading.Event, progress: Callable[[int, int], None],
                         retries: int = 3, retry_interval: float = 1.2,
                         identity: str = "") -> DownloadPlan:
    """把一个直链下载到 dest（先写 .part，完成后原子改名）。

    分段、并发、续传全部自动；返回实际执行的下载计划（便于日志与界面展示）。
    """
    headers = dict(DOWNLOAD_HEADERS)
    headers["Cookie"] = cookie
    timeout = httpx.Timeout(30.0, connect=15.0, read=25.0, write=30.0, pool=30.0)
    part, meta_path = part_paths(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    max_attempts = min(max(0, int(retries or 0)), config.MAX_SEGMENT_RETRIES) + 1

    total, ranged, validator = _probe(url, headers, timeout, expected_size, cancel)
    plan = plan_segments(total, ranged)
    prog = _Progress(0, progress)

    ranged_ok = False
    if plan.ranged and plan.total > 0:
        segs, resumed = _load_segments(part, meta_path, plan, identity, validator)
        prog = _Progress(resumed, progress)
        try:
            if any(not s.complete for s in segs):
                _download_ranged(url, headers, timeout, part, meta_path, segs, plan, cancel, prog,
                                 identity, validator, max_attempts, retry_interval)
            ranged_ok = True
        except _RangeIgnored:
            log.info("服务端忽略了 Range，降级为单连接重新下载")
            plan = plan_segments(total, False)
            prog = _Progress(0, progress)     # 单连接从头下，进度也要归零
        except DownloadCanceled:
            raise
        except DownloadError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DownloadError(f"分片下载失败：{exc}") from exc

    if not ranged_ok:
        try:
            _download_single(url, headers, timeout, part, cancel, prog, total, max_attempts, retry_interval)
        except DownloadCanceled:
            raise
        except Exception:
            part.unlink(missing_ok=True)   # 单连接无法续传，残留没有意义
            meta_path.unlink(missing_ok=True)
            raise

    # 完成后校验大小再改名
    actual = part.stat().st_size if part.exists() else 0
    if total and actual != total:
        # 内容不可信：删掉半成品，避免下次拿错数据续传
        part.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise DownloadError(f"大小校验不一致（期望 {total}，实际 {actual}）")
    os.replace(part, dest)
    meta_path.unlink(missing_ok=True)
    return plan


# ------------------------------------------------------------------ 队列

class Downloader:
    MAX_WORKERS = 4
    AUTO_CONCURRENCY = 2

    def __init__(self) -> None:
        self._q: queue.Queue[int] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._cancel: dict[int, threading.Event] = {}
        self._lock = threading.Lock()
        self._active: set[int] = set()
        self._cond = threading.Condition(self._lock)
        self._started = False
        self._auto_lock = threading.Lock()      # 自动并发数的缓存锁（不能复用 _lock：_loop 持有它）
        self._auto_at = 0.0
        self._auto_n = self.AUTO_CONCURRENCY

    @property
    def active_id(self) -> int | None:
        with self._lock:
            return next(iter(self._active), None)

    @property
    def active_ids(self) -> list[int]:
        with self._lock:
            return sorted(self._active)

    # -------- 生命周期
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        db.reset_stale_downloads()
        self.apply_settings(db.get_settings())
        for t in db.list_downloads(status="queued", limit=500):
            self._q.put(t["id"])
        for i in range(self.MAX_WORKERS):
            th = threading.Thread(target=self._loop, name=f"{config.APP_SLUG}-dl-{i}", daemon=True)
            th.start()
            self._threads.append(th)

    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._active)

    def apply_settings(self, settings: dict) -> None:
        try:
            _rate_gate.set_mbps(float(settings.get("download_rate_limit_mbps") or 0))
        except Exception:  # noqa: BLE001
            pass

    def cancel_all(self) -> int:
        """一键取消所有排队中/下载中的任务。"""
        n = 0
        for row in db.list_downloads(limit=2000):
            if row["status"] in ("queued", "downloading") and self.cancel(row["id"]):
                n += 1
        if n:
            db.add_log("download", "warn", "已一键取消全部下载任务", f"共取消 {n} 个任务")
        return n

    def clear_all(self) -> dict:
        """清空所有已结束记录（进行中的保留）。不删除本地文件。"""
        removed = db.delete_downloads_by_status(("done", "failed", "canceled"))
        kept = len([r for r in db.list_downloads(limit=2000) if r["status"] in ("queued", "downloading")])
        db.add_log("download", "info", "下载记录已清空", f"删除 {removed} 条记录，保留进行中 {kept} 个")
        return {"removed": removed, "kept": kept}

    def _auto_concurrency(self) -> int:
        """自动：按队列长度与文件大小决定同时下几个文件。

        - 只有 1 个任务在排队/下载 → 1（把连接预算全给它）
        - 多个任务且平均体积偏小（<256MB）→ 3（小文件并行更划算）
        - 其它 → 2（实测 2~3 个文件 × 自动分片即可跑满百兆宽带）
        结果缓存 5 秒，避免工作线程空转时频繁查库。
        """
        now = time.monotonic()
        with self._auto_lock:
            if now - self._auto_at < 5.0:
                return self._auto_n
        try:
            rows = db.list_downloads(limit=60)
            pending = [r for r in rows if r["status"] in ("queued", "downloading")]
            if len(pending) <= 1:
                n = 1
            else:
                sizes = [int(r.get("size") or 0) for r in pending if int(r.get("size") or 0) > 0]
                avg = sum(sizes) / len(sizes) if sizes else 0
                n = 3 if 0 < avg < 256 * 1024 * 1024 else self.AUTO_CONCURRENCY
        except Exception:  # noqa: BLE001
            n = self.AUTO_CONCURRENCY
        with self._auto_lock:
            self._auto_at, self._auto_n = now, n
        return n

    def _concurrency(self) -> int:
        try:
            n = int(db.get_settings().get("download_concurrency") or 0)
        except Exception:  # noqa: BLE001
            n = 0
        if n <= 0:                       # 0 = 自动
            n = self._auto_concurrency()
        return max(1, min(self.MAX_WORKERS, n))

    # -------- 对外操作
    def enqueue(self, dl_id: int) -> None:
        self._q.put(dl_id)
        with self._cond:
            self._cond.notify_all()

    def cancel(self, dl_id: int) -> bool:
        row = db.get_download(dl_id)
        if not row:
            return False
        if row["status"] == "downloading":
            ev = self._cancel.get(dl_id)
            if ev:
                ev.set()
            return True
        if row["status"] == "queued":
            db.update_download(dl_id, status="canceled", finished_at=db.now_iso(), error="已取消")
            return True
        return False

    def retry(self, dl_id: int) -> dict | None:
        row = db.get_download(dl_id)
        if not row or row["status"] not in ("failed", "canceled"):
            return None
        db.update_download(dl_id, status="queued", downloaded=0, speed=0, error="",
                           started_at="", finished_at="")
        self.enqueue(dl_id)
        return db.get_download(dl_id)

    def sync_watch(self, watch_id: int) -> dict:
        """把某追更目标目录里「本地还没有」的视频文件加入下载队列。"""
        watch = db.get_watch(watch_id)
        if not watch:
            raise DownloadError("追更不存在")
        settings = db.get_settings()
        root = (settings.get("download_root") or "").strip()
        if not root:
            raise DownloadError("尚未设置本地下载根目录（设置 → 本地下载）")
        chk = check_path(root)
        if not chk["exists"] or not chk["authorized"]:
            raise DownloadError(chk["message"] or "本地下载根目录不可用")
        acct = db.get_account(include_cookie=True)
        if not acct.get("cookie") or not acct.get("bound"):
            raise DownloadError("尚未绑定夸克网盘")
        client = QuarkClient(acct["cookie"])
        fid = (watch.get("target_fid") or "").strip()
        if not fid:
            fid = client.resolve_dir(watch["target_dir"]) or ""
        if not fid:
            return {"enqueued": 0, "skipped": 0, "total": 0, "local_dir": "",
                    "message": "夸克目标目录还不存在（先跑一次追更转存）"}
        items = [it for it in client.list_dir(fid) if not it.get("dir")]
        local_dir = local_dir_for_watch(watch, settings) or root
        os.makedirs(local_dir, exist_ok=True)

        enqueued = 0
        skipped = 0
        total = 0
        same_mode = str(settings.get("download_same_name") or "skip")
        title = str(watch.get("title") or "").strip()
        year = str(watch.get("year") or "").strip()
        season = int(watch.get("season") or 1)
        unit_kind = "movie" if watch.get("kind") == "movie" else "tv"
        # 已有任务按「夸克原文件名」记住它的本地路径：升级后不因为改了命名规则就重下一遍
        known = {r["file_name"]: r for r in db.list_downloads(watch_id=watch_id, limit=2000)}
        used_paths: set[str] = set()
        skip_units = skip_units_of(watch)
        resolve_unit = unit_resolver(watch)
        skipped_watched = 0
        dropped = self.drop_skipped(watch_id) if skip_units else 0
        for it in items:
            name = str(it.get("file_name") or "")
            size = int(it.get("size") or 0)
            if not name or not (is_video(name) or is_archive(name)):
                continue
            total += 1
            unit = resolve_unit(name) or ""
            if unit and unit in skip_units:
                skipped_watched += 1
                continue                      # 用户标记「已看」的集：不再下载
            prev = known.get(name)
            if prev and prev.get("local_path"):
                lp = str(prev["local_path"])
            else:
                # 新文件按规范命名：剧名 (年份) S01E01.mkv，不再沿用夸克里的 1.mp4 / 30.mp4
                lp = os.path.join(local_dir, safe_file_name(canonical_file_name(title, year, unit, name)))
                if lp in used_paths:                     # 同一批里撞名（重复文件）：加 (1)(2)
                    base, ext = os.path.splitext(lp)
                    for i in range(1, 500):
                        cand = f"{base} ({i}){ext}"
                        if cand not in used_paths and not os.path.exists(cand):
                            lp = cand
                            break
            used_paths.add(lp)
            file_gone = not os.path.exists(lp)
            if not file_gone:
                same_size = False
                try:
                    same_size = size > 0 and os.path.getsize(lp) == size
                except OSError:
                    pass
                if same_size or same_mode == "skip":
                    skipped += 1
                    continue
                if same_mode == "keep":
                    lp = _non_conflict_path(lp)
                # overwrite：沿用原路径，完成后 os.replace 覆盖
            # 记录说「已完成」但本地文件已经不在了：允许覆盖这条记录重新排队，
            # 否则 upsert_download 命中 done 行会返回「未新建」，永远不会再下回来。
            stale_done = bool(prev and prev.get("status") == "done" and file_gone)
            row, created = db.upsert_download(
                watch_id, unit, name, str(it.get("fid") or ""), size, lp,
                force=(same_mode == "overwrite" or stale_done),
            )
            if created and row:
                self.enqueue(row["id"])
                enqueued += 1
        return {"enqueued": enqueued, "skipped": skipped, "total": total, "local_dir": local_dir,
                "skipped_watched": skipped_watched, "dropped": dropped}

    def drop_skipped(self, watch_id: int) -> int:
        """标记「已看」后，把已经排队 / 正在下载的对应集取消掉。

        以前标记完再点「下载」，队列里已有的任务照跑不误，看起来就是「已看没作用」。
        """
        watch = db.get_watch(watch_id)
        if not watch:
            return 0
        skip = skip_units_of(watch)
        if not skip:
            return 0
        aliases = db.list_aliases(watch_id)
        resolve = unit_resolver(watch)
        n = 0
        for r in db.list_downloads(watch_id=watch_id, limit=2000):
            if r["status"] not in ("queued", "downloading"):
                continue
            unit = _resolve_unit(str(r.get("unit") or ""), aliases) or resolve(str(r.get("file_name") or ""))
            if unit and unit in skip and self.cancel(int(r["id"])):
                db.update_download(int(r["id"]), error="已标记为已看，已自动取消")
                n += 1
        if n:
            db.add_log("download", "info", "已按「已看」取消下载", f"追更 #{watch_id} · {n} 个")
        return n

    def is_skipped(self, watch_id: int, dl_id: int) -> bool:
        """这条下载任务对应的集是不是已经标记为「已看」。"""
        watch = db.get_watch(watch_id)
        row = db.get_download(dl_id)
        if not watch or not row:
            return False
        skip = skip_units_of(watch)
        if not skip:
            return False
        unit = _resolve_unit(str(row.get("unit") or ""), db.list_aliases(watch_id)) \
            or unit_resolver(watch)(str(row.get("file_name") or ""))
        return bool(unit and unit in skip)

    def requeue_missing(self, watch_id: int) -> int:
        """把「记录已完成、但本地文件已经不在」的下载重新排队（对账的一键修复）。"""
        watch = db.get_watch(watch_id) or {}
        skip = skip_units_of(watch)
        aliases = db.list_aliases(watch_id)
        resolve = unit_resolver(watch) if skip else None
        n = 0
        for r in db.list_downloads(watch_id=watch_id, limit=2000):
            path = str(r["local_path"] or "")
            if r["status"] not in ("done", "canceled", "failed") or not path or os.path.exists(path):
                continue
            if skip:
                unit = _resolve_unit(str(r.get("unit") or ""), aliases) or resolve(str(r.get("file_name") or ""))
                if unit and unit in skip:
                    continue                      # 已看的集不重下
            db.update_download(int(r["id"]), status="queued", downloaded=0, speed=0, error="",
                               started_at="", finished_at="")
            self.enqueue(int(r["id"]))
            n += 1
        return n

    # -------- 工作线程（多个，按「同时下载文件数」限流）
    def _loop(self) -> None:
        while True:
            with self._cond:
                while len(self._active) >= self._concurrency():
                    self._cond.wait(1.0)
            try:
                if not in_download_window(str(db.get_settings().get("download_window") or "")):
                    time.sleep(5)
                    continue
            except Exception:  # noqa: BLE001
                pass
            try:
                dl_id = self._q.get(timeout=1.0)
            except queue.Empty:
                continue
            row = db.get_download(dl_id)
            if not row or row["status"] != "queued":
                continue
            with self._cond:
                if len(self._active) >= self._concurrency() or dl_id in self._active:
                    self._q.put(dl_id)          # 名额刚被别人占了，放回队列
                    self._cond.wait(0.5)
                    continue
                self._active.add(dl_id)
            try:
                self._run(row)
            except Exception:  # noqa: BLE001
                log.exception("下载任务异常")
            finally:
                with self._cond:
                    self._active.discard(dl_id)
                    self._cond.notify_all()

    def _run(self, row: dict) -> None:
        dl_id = row["id"]
        cancel = threading.Event()
        self._cancel[dl_id] = cancel
        dest = Path(row["local_path"])
        # 重启/重试时把已续传的字节数先写回进度，界面不会闪回 0%
        db.update_download(dl_id, status="downloading", downloaded=partial_bytes(dest), speed=0,
                           error="", started_at=db.now_iso())
        t_started = time.monotonic()
        try:
            acct = db.get_account(include_cookie=True)
            cookie = acct.get("cookie") or ""
            if not cookie:
                raise DownloadError("尚未绑定夸克网盘")
            settings = db.get_settings()
            fid = row["quark_fid"]
            size_hint = int(row.get("size") or 0)
            resumed = partial_bytes(dest)
            preview = plan_segments(size_hint, True)
            db.add_log(
                "download", "info", f"开始下载：{row['file_name']}",
                f"目标 {dest} · {preview.describe()}"
                + (f" · 已续传 {resumed / 1048576:.0f} MB" if resumed else ""),
            )

            def persist(new_cookie: str) -> None:
                if new_cookie and new_cookie != acct.get("cookie"):
                    db.save_account(new_cookie, acct.get("nickname", ""), acct.get("uid", ""))
                    acct["cookie"] = new_cookie

            # 1) 确保带 __puus：下载直链与 CDN 都认完整网页会话（老绑定可能只有 __pus）
            if "__puus" not in cookie:
                renewed = quark.refresh_web_session(cookie)
                if renewed != cookie:
                    cookie = renewed
                    persist(renewed)
            client = QuarkClient(cookie)
            last_err: Exception | None = None

            state = {"last_write": 0.0}

            def progress(done: int, speed: int) -> None:
                now = time.monotonic()
                if now - state["last_write"] >= 0.5:
                    state["last_write"] = now
                    db.update_download(dl_id, downloaded=int(done), speed=int(speed))

            # 2) 取直链 → 下载；遇 412/403（会话与直链签名不匹配）剥掉旧 __puus 续签后重试一次
            for attempt in (1, 2):
                info: dict[str, dict] = {}
                try:
                    info = client.download_info([fid])
                except QuarkApiError as exc:
                    last_err = exc
                if fid not in info:
                    if attempt == 1:
                        renewed = quark.refresh_web_session(client.cookie)
                        persist(renewed)
                        client = QuarkClient(client.cookie)
                        continue
                    raise DownloadError(
                        f"拿不到下载地址：{last_err or '夸克未返回 download_url（请重新扫码 / Cookie 登录）'}")
                url = info[fid]["url"]
                size = info[fid].get("size") or size_hint
                # 硬盘预留空间检查（扣掉已经续传的部分）
                reserve_gb = float(settings.get("download_reserve_gb") or 0)
                if reserve_gb > 0:
                    try:
                        probe_dir = dest.parent if dest.parent.exists() else dest.parent.parent
                        free = shutil.disk_usage(probe_dir).free
                        need = max(0, int(size) - partial_bytes(dest))
                        if free - need < reserve_gb * 1024 ** 3:
                            raise DownloadError(
                                f"硬盘预留空间不足：剩余 {free / 1024 ** 3:.1f} GB，"
                                f"需预留 {reserve_gb:.0f} GB + 文件 {need / 1024 ** 3:.2f} GB")
                    except OSError:
                        pass
                persist(client.cookie)          # 取链时可能轮换了 __puus：落库，下载也用这一份
                dl_cookie = client.cookie
                try:
                    plan = download_url_to_file(
                        url, dl_cookie, dest, size, cancel, progress,
                        retries=int(settings.get("download_retries")
                                    if settings.get("download_retries") is not None else 5),
                        retry_interval=float(settings.get("download_retry_interval") or 15),
                        identity=f"{fid}:{size}",
                    )
                    log.info("下载 #%s 完成：%s（%s）", dl_id, row["file_name"], plan.describe())
                    break
                except DownloadCanceled:
                    raise
                except DownloadError as exc:
                    msg = str(exc)
                    if attempt == 1 and ("HTTP 412" in msg or "HTTP 403" in msg):
                        log.info("下载 #%s %s → 续签会话后重试", dl_id, msg[:60])
                        base = quark.strip_cookie(client.cookie, ("__puus",))
                        renewed = quark.refresh_web_session(base)
                        persist(renewed)
                        client = QuarkClient(client.cookie or renewed or base)
                        continue
                    raise
            final_size = dest.stat().st_size
            expected = int(row.get("size") or 0)
            if expected > 0 and abs(final_size - expected) > max(1024, int(expected * 0.005)):
                # 大小对不上说明下到了残缺文件：宁可标失败，也不要让用户以为「下好了」
                raise DownloadError(f"大小不符：期望 {expected} 字节，实际 {final_size} 字节")
            db.update_download(dl_id, status="done", downloaded=final_size, speed=0,
                               finished_at=db.now_iso(), error="")
            dur = max(0.1, time.monotonic() - t_started)
            avg = final_size / 1048576 / dur
            db.add_log("download", "success", f"下载完成：{row['file_name']}",
                       f"{final_size / 1048576:.1f} MB · 用时 {int(dur)} 秒 · 平均 {avg:.1f} MB/s · {dest}")
        except DownloadCanceled:
            db.update_download(dl_id, status="canceled", speed=0, finished_at=db.now_iso(), error="已取消")
            db.add_log("download", "warn", f"下载已取消：{row['file_name']}",
                       f"{dest}（已下载部分保留，重试会从断点继续）")
        except Exception as exc:  # noqa: BLE001
            db.update_download(dl_id, status="failed", speed=0, finished_at=db.now_iso(),
                               error=str(exc)[:500])
            db.add_log("download", "error", f"下载失败：{row['file_name']}", str(exc))
            log.warning("下载 #%s 失败：%s", dl_id, exc)
        finally:
            self._cancel.pop(dl_id, None)


downloader = Downloader()
