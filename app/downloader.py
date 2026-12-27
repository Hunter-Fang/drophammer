"""夸克网盘 → 飞牛本地 的下载队列与本地目录工具。

思路参考 MIT 开源的 kaixin88/kuaiying（nas/drives/quark_cli.py、nas/downloads.py）：
  - 下载直链：POST drive-pc.quark.cn/1/clouddrive/file/download {"fids":[...]}
    （需官方桌面客户端 UA + Referer/Origin + 完整网页会话 Cookie）
  - 下载：GET download_url 带 Cookie，Range 分片并发 + 断点重试 + 大小校验；
    服务端不支持 Range 或文件 <8MB 时退回单连接

本地目录安全：只能操作「应用已授权目录」（fnOS 通过环境变量 TRIM_DATA_ACCESSIBLE_PATHS /
TRIM_DATA_SHARE_PATHS 提供），外加应用自己的数据目录 downloads 作为兜底默认。
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import httpx

from . import config, db, quark
from .episode import is_archive, is_video, parse_media, unit_key
from .quark import DOWNLOAD_HEADERS, QuarkApiError, QuarkClient, normalize_dir


class DownloadError(Exception):
    pass


class DownloadCanceled(Exception):
    pass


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
    test = os.path.join(path, f".zhuigeng_write_test_{os.getpid()}.tmp")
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
    vol = ""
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
    for env in ("TRIM_DATA_ACCESSIBLE_PATHS", "TRIM_DATA_SHARE_PATHS", "ZHUIGENG_LOCAL_ROOTS"):
        for p in (os.environ.get(env) or "").split(os.pathsep):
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
            "free": free, "total": total, "is_current": os.path.realpath(r) == os.path.realpath(cur) if cur else False,
        })
    return items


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
        msg = "该目录不在应用已授权目录内：请到 飞牛「应用中心 → 追更 → 应用设置 → 授权目录」添加，授权后重启应用，再回来选择"
    elif not exists:
        msg = "目录不存在（可在选择器里进入上级目录新建）"
    elif not writable:
        msg = "目录已存在但应用用户不可写：请确认已在应用设置里把该目录授权给「追更」"
    return {"path": p, "exists": exists, "writable": writable, "authorized": bool(under),
            "roots": [r for r in under], "free": free, "total": total, "message": msg}


def browse_dir(path: str | None) -> dict:
    """列出某目录下的子目录（要求在该目录位于已授权根目录内）。path 为空时返回根目录列表。"""
    roots = authorized_roots()
    if not path:
        return {"path": "", "parent": None, "dirs": [], "roots": roots_info(), "writable": False, "free": 0, "total": 0}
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
    if not name:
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


# ------------------------------------------------------------------ 下载执行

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
    import os as _os
    base, ext = _os.path.splitext(path)
    for i in range(1, 500):
        cand = f"{base} ({i}){ext}"
        if not _os.path.exists(cand):
            return cand
    return f"{base} ({int(time.time())}){ext}"


# 夸克 CDN 对单条 Range 请求的跨度很敏感（2026-12 实测，2.2~2.4GB 文件）：
#   4 分片 ≈ 540MB/段、5 分片 ≈ 450MB/段 → 每条连接只有 ~100KB/s（整文件约 400KB/s）
#   6 分片 ≈ 388MB/段 → 恢复正常（~5MB/s/文件）；8 分片可跑满 100M 宽带
# 所以用户填的分片数只当"下限"，程序自动保证每段不超过 350MB。
MAX_RANGE_BYTES = 350 * 1024 * 1024
MAX_SEGMENTS = 32
# 「自动」分片模式（设置填 0）：每个分片目标 ~300MB（留足余量，实测单段 ~390MB 仍不限速）
AUTO_SEG_TARGET_BYTES = 300 * 1024 * 1024
AUTO_MAX_SEGMENTS = 32
SINGLE_STREAM_MAX_BYTES = 32 * 1024 * 1024


def effective_segments(total: int, requested: int) -> int:
    """requested<=0 表示「自动」：按文件大小自己决定分几段；
    requested>0 则把它当下限，同时仍保证每段 <= MAX_RANGE_BYTES。"""
    req = int(requested or 0)
    if total <= 0:
        return max(1, min(MAX_SEGMENTS, req or 1))
    if req <= 0:
        if total <= SINGLE_STREAM_MAX_BYTES:
            return 1
        need = (total + AUTO_SEG_TARGET_BYTES - 1) // AUTO_SEG_TARGET_BYTES
        return max(4, min(AUTO_MAX_SEGMENTS, need))
    need = (total + MAX_RANGE_BYTES - 1) // MAX_RANGE_BYTES
    return max(1, min(MAX_SEGMENTS, max(req, need)))


def _split_ranges(total: int, segments: int) -> list[tuple[int, int]]:
    n = max(1, min(MAX_SEGMENTS, int(segments or 1)))
    size = total // n
    out = []
    start = 0
    for i in range(n):
        end = total - 1 if i == n - 1 else start + size - 1
        if end >= start:
            out.append((start, end))
        start = end + 1
    return out


def download_url_to_file(url: str, cookie: str, dest: Path, expected_size: int,
                         segments: int, cancel: threading.Event,
                         progress: Callable[[int, int], None],
                         retries: int = 3, retry_interval: float = 1.2) -> None:
    """下载一个直链到 dest（先写 .part，完成后改名）。
    - 支持 Range 且文件 >= 8MB：多分片并发，每片独立重试（断点接续）
    - 否则单连接重试
    - 完成后校验大小
    """
    headers = dict(DOWNLOAD_HEADERS)
    headers["Cookie"] = cookie
    timeout = httpx.Timeout(30.0, connect=15.0, read=25.0, write=30.0, pool=30.0)
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)

    def check_cancel() -> None:
        if cancel.is_set():
            raise DownloadCanceled()

    # 1) 探测：总大小 + 是否支持 Range
    total = int(expected_size or 0)
    ranged = False
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as c:
            with c.stream("GET", url, headers={"Range": "bytes=0-0"}) as r:
                check_cancel()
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
                    raise DownloadError(f"下载地址返回 HTTP {r.status_code}（链接可能已失效或没有下载权限）")
    except httpx.HTTPError as e:
        raise DownloadError(f"连接下载地址失败：{e}") from e

    lock = threading.Lock()
    done_box = [0]
    speed_box = [0]
    samples: deque[tuple[float, int]] = deque()

    def bump(n: int) -> None:
        """实时速度：最近约 3 秒滑动窗口，而不是全程平均。"""
        _rate_gate.consume(n)
        with lock:
            done_box[0] += n
            done = done_box[0]
            now = time.monotonic()
            samples.append((now, done))
            while len(samples) > 2 and now - samples[0][0] > 3.0:
                samples.popleft()
            t_old, d_old = samples[0]
            dt = now - t_old
            if dt >= 0.5:
                speed_box[0] = int((done - d_old) / dt)
        progress(done, speed_box[0])

    use_multi = ranged and total >= 8 * 1024 * 1024 and int(segments or 1) > 1
    if use_multi:
        ranges = _split_ranges(total, effective_segments(total, segments))
        with open(part, "wb") as f:
            f.truncate(total)
        abort = threading.Event()
        errors: list[Exception] = []

        def worker(seg: tuple[int, int]) -> None:
            start, end = seg
            pos = start
            try:
                for attempt in range(max(1, int(retries) + 1)):
                    if cancel.is_set() or abort.is_set():
                        return
                    try:
                        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as c:
                            with c.stream("GET", url, headers={"Range": f"bytes={pos}-{end}"}) as r:
                                if r.status_code != 206:
                                    # 服务端这次不认分片了
                                    raise DownloadError(f"分片请求返回 HTTP {r.status_code}")
                                with open(part, "r+b") as f:
                                    f.seek(pos)
                                    for chunk in r.iter_bytes(256 * 1024):
                                        if cancel.is_set() or abort.is_set():
                                            return
                                        if not chunk:
                                            continue
                                        f.write(chunk)
                                        pos += len(chunk)
                                        bump(len(chunk))
                                        if pos > end:
                                            return
                        if pos > end:
                            return
                        raise DownloadError("连接提前结束")
                    except DownloadCanceled:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if cancel.is_set() or abort.is_set():
                            return
                        if attempt == max(1, int(retries) + 1) - 1:
                            raise exc
                        time.sleep(max(0.2, retry_interval) * (attempt + 1))
            except DownloadCanceled:
                return
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                abort.set()

        try:
            with ThreadPoolExecutor(max_workers=len(ranges)) as ex:
                futures = [ex.submit(worker, seg) for seg in ranges]
                for fu in futures:
                    fu.result()
            if cancel.is_set():
                raise DownloadCanceled()
            if errors:
                msg = str(errors[0])
                if "HTTP 200" in msg:
                    # 个别场景服务端忽略 Range 回 200：退回单连接
                    use_multi = False
                else:
                    raise DownloadError(f"分片下载失败：{msg}")
        except Exception:
            part.unlink(missing_ok=True)
            raise

    if not use_multi:
        # 单连接（不支持 Range / 小文件 / 分片降级）
        ok = False
        last_err: Exception | None = None
        for attempt in range(max(1, int(retries) + 1)):
            check_cancel()
            try:
                with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as c:
                    with c.stream("GET", url) as r:
                        if r.status_code != 200:
                            raise DownloadError(f"下载返回 HTTP {r.status_code}")
                        if not total:
                            ln = r.headers.get("content-length")
                            if ln and ln.isdigit():
                                total = int(ln)
                        with lock:
                            done_box[0] = 0
                        with open(part, "wb") as f:
                            for chunk in r.iter_bytes(256 * 1024):
                                check_cancel()
                                if not chunk:
                                    continue
                                f.write(chunk)
                                bump(len(chunk))
                ok = True
                break
            except DownloadCanceled:
                part.unlink(missing_ok=True)
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt == max(1, int(retries) + 1) - 1:
                    break
                time.sleep(max(0.2, retry_interval) * (attempt + 1))
        if not ok:
            part.unlink(missing_ok=True)
            raise DownloadError(f"下载失败：{last_err}")

    # 完成后校验大小再改名
    actual = part.stat().st_size if part.exists() else 0
    if total and actual != total:
        part.unlink(missing_ok=True)
        raise DownloadError(f"大小校验不一致（期望 {total}，实际 {actual}）")
    os.replace(part, dest)


# ------------------------------------------------------------------ 队列

class Downloader:
    MAX_WORKERS = 4

    def __init__(self) -> None:
        self._q: queue.Queue[int] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._cancel: dict[int, threading.Event] = {}
        self._lock = threading.Lock()
        self._active: set[int] = set()
        self._cond = threading.Condition(self._lock)
        self._started = False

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
            th = threading.Thread(target=self._loop, name=f"zhuigeng-dl-{i}", daemon=True)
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

    def _concurrency(self) -> int:
        try:
            n = int(db.get_settings().get("download_concurrency") or 2)
        except Exception:  # noqa: BLE001
            n = 2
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
        for it in items:
            name = str(it.get("file_name") or "")
            size = int(it.get("size") or 0)
            if not name or not (is_video(name) or is_archive(name)):
                continue
            total += 1
            lp = os.path.join(local_dir, safe_file_name(name))
            if os.path.exists(lp):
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
            mi = parse_media(name, int(watch.get("season") or 1))
            unit = unit_key("movie" if watch.get("kind") == "movie" else "tv", mi.season, mi.episode)
            row, created = db.upsert_download(
                watch_id, unit, name, str(it.get("fid") or ""), size, lp,
                force=(same_mode == "overwrite"))
            if created and row:
                self.enqueue(row["id"])
                enqueued += 1
        return {"enqueued": enqueued, "skipped": skipped, "total": total, "local_dir": local_dir}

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
                import traceback
                traceback.print_exc()
            finally:
                with self._cond:
                    self._active.discard(dl_id)
                    self._cond.notify_all()

    def _run(self, row: dict) -> None:
        dl_id = row["id"]
        cancel = threading.Event()
        self._cancel[dl_id] = cancel
        db.update_download(dl_id, status="downloading", downloaded=0, speed=0, error="",
                           started_at=db.now_iso())
        t_started = time.monotonic()
        try:
            acct = db.get_account(include_cookie=True)
            cookie = acct.get("cookie") or ""
            if not cookie:
                raise DownloadError("尚未绑定夸克网盘")
            settings = db.get_settings()
            fid = row["quark_fid"]
            dest = Path(row["local_path"])
            segments = int(settings.get("download_segments") or 6)
            self.apply_settings(settings)
            db.add_log("download", "info", f"开始下载：{row['file_name']}",
                       f"目标 {dest} · 分片 {segments} · 同时下载 {settings.get('download_concurrency') or 2} 个文件")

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

            state = {"last_write": 0.0, "speed": 0}

            def progress(done: int, speed: int) -> None:
                now = time.monotonic()
                state["speed"] = speed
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
                size = info[fid].get("size") or int(row.get("size") or 0)
                # 硬盘预留空间检查
                reserve_gb = float(settings.get("download_reserve_gb") or 0)
                if reserve_gb > 0:
                    try:
                        free = shutil.disk_usage(dest.parent if dest.parent.exists() else dest.parent.parent).free
                        if free - size < reserve_gb * 1024 ** 3:
                            raise DownloadError(
                                f"硬盘预留空间不足：剩余 {free / 1024 ** 3:.1f} GB，需预留 {reserve_gb:.0f} GB + 文件 {size / 1024 ** 3:.2f} GB")
                    except OSError:
                        pass
                persist(client.cookie)          # 取链时可能轮换了 __puus：落库，下载也用这一份
                dl_cookie = client.cookie
                try:
                    download_url_to_file(
                        url, dl_cookie, dest, size, segments, cancel, progress,
                        retries=int(settings.get("download_retries") if settings.get("download_retries") is not None else 5),
                        retry_interval=float(settings.get("download_retry_interval") or 15),
                    )
                    break
                except DownloadError as exc:
                    msg = str(exc)
                    if attempt == 1 and ("HTTP 412" in msg or "HTTP 403" in msg):
                        print(f"[download] #{dl_id} {msg[:60]} → 续签会话后重试", flush=True)
                        base = quark.strip_cookie(client.cookie, ("__puus",))
                        renewed = quark.refresh_web_session(base)
                        persist(renewed)
                        client = QuarkClient(client.cookie or renewed or base)
                        continue
                    raise
            db.update_download(dl_id, status="done", downloaded=dest.stat().st_size, speed=0,
                               finished_at=db.now_iso(), error="")
            dur = max(0.1, time.monotonic() - t_started)
            avg = dest.stat().st_size / 1048576 / dur
            db.add_log("download", "success", f"下载完成：{row['file_name']}",
                       f"{dest.stat().st_size / 1048576:.1f} MB · 用时 {int(dur)} 秒 · 平均 {avg:.1f} MB/s · {dest}")
        except DownloadCanceled:
            db.update_download(dl_id, status="canceled", speed=0, finished_at=db.now_iso(), error="已取消")
            db.add_log("download", "warn", f"下载已取消：{row['file_name']}", str(dest))
        except Exception as exc:  # noqa: BLE001
            db.update_download(dl_id, status="failed", speed=0, finished_at=db.now_iso(),
                               error=str(exc)[:500])
            db.add_log("download", "error", f"下载失败：{row['file_name']}", str(exc))
            print(f"[download] #{dl_id} failed: {exc}", flush=True)
        finally:
            self._cancel.pop(dl_id, None)


downloader = Downloader()
