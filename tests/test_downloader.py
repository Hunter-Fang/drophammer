"""下载模块测试：路径映射、授权目录校验、任务表去重、自动分段规划、Range 分片与断点续传。"""
import http.server
import json
import os
import threading
from pathlib import Path

import pytest

from app import config, db
from app import downloader as dl
from app.downloader import (
    DownloadCanceled,
    DownloadError,
    Segment,
    check_path,
    download_url_to_file,
    local_dir_for_watch,
    plan_segments,
    safe_file_name,
)

MB = 1024 * 1024


# ------------------------------------------------------------------ 路径映射

def test_local_dir_for_watch_mapping():
    w = {"target_dir": "/自动追更/剧集/明日乐园 (2026)"}
    s = {"download_root": "/vol2/1000/video/自动追更", "library_root": "/自动追更"}
    p = local_dir_for_watch(w, s)
    assert p.replace("\\", "/") == "/vol2/1000/video/自动追更/剧集/明日乐园 (2026)"


def test_local_dir_for_watch_outside_root():
    w = {"target_dir": "/别的目录/剧名"}
    s = {"download_root": "/local", "library_root": "/自动追更"}
    assert local_dir_for_watch(w, s).replace("\\", "/") == "/local/剧名"

    w2 = {"target_dir": "/自动追更"}
    assert local_dir_for_watch(w2, s).replace("\\", "/") == "/local"

    assert local_dir_for_watch(w, {"download_root": "", "library_root": "/自动追更"}) is None


def test_safe_file_name():
    assert safe_file_name("S01E01.4K.mkv") == "S01E01.4K.mkv"
    assert safe_file_name('a/b\\c:d.mp4') == "a_b_c_d.mp4"
    long = "x" * 300 + ".mkv"
    n = safe_file_name(long)
    assert len(n) <= 180 and n.endswith(".mkv")


# ------------------------------------------------------------------ 授权目录

def test_authorized_roots_and_check(tmp_path, monkeypatch):
    root = tmp_path / "vol2"
    sub = root / "video" / "自动追更"
    sub.mkdir(parents=True)
    monkeypatch.setenv("DROPHAMMER_LOCAL_ROOTS", str(root))
    monkeypatch.delenv("TRIM_DATA_ACCESSIBLE_PATHS", raising=False)
    monkeypatch.delenv("TRIM_DATA_SHARE_PATHS", raising=False)

    roots = dl.authorized_roots()
    assert str(root) in roots
    assert dl.default_download_dir() in roots          # 应用数据目录始终兜底可用

    ok = check_path(str(sub))
    assert ok["exists"] and ok["authorized"] and ok["writable"], ok

    outside = tmp_path / "other"
    outside.mkdir()
    bad = check_path(str(outside))
    assert bad["authorized"] is False and "授权" in bad["message"]

    # 对外接口用的安全版本：授权目录外不泄露任何探测结果
    redacted = dl.safe_check_path(str(outside))
    assert redacted["authorized"] is False and redacted["exists"] is False and redacted["free"] == 0

    # 浏览：根内目录可列子目录，根外拒绝
    b = dl.browse_dir(str(root / "video"))
    assert b["path"] == str(root / "video") and b["writable"]
    assert [d["name"] for d in b["dirs"]] == ["自动追更"]
    with pytest.raises(DownloadError):
        dl.browse_dir(str(outside))

    made = dl.make_subdir(str(sub), "新文件夹")
    assert os.path.isdir(made)
    with pytest.raises(DownloadError):
        dl.make_subdir(str(sub), "..")


# ------------------------------------------------------------------ 任务去重

def test_upsert_download_lifecycle():
    d1, created = db.upsert_download(1, "S01E01", "01.mkv", "fid1", 100, "/tmp/a/01.mkv")
    assert created and d1["status"] == "queued"
    d2, created2 = db.upsert_download(1, "S01E01", "01.mkv", "fid1", 100, "/tmp/a/01.mkv")
    assert not created2 and d2["id"] == d1["id"]

    db.update_download(d1["id"], status="failed", error="boom")
    d3, created3 = db.upsert_download(1, "S01E01", "01.mkv", "fid1", 100, "/tmp/a/01.mkv")
    assert created3 and d3["status"] == "queued" and d3["error"] == ""

    db.update_download(d1["id"], status="done", downloaded=100)
    d4, created4 = db.upsert_download(1, "S01E01", "01.mkv", "fid1", 100, "/tmp/a/01.mkv")
    assert not created4 and d4["status"] == "done"
    assert db.download_stats(1)["done"] == 1


# ------------------------------------------------------------------ 自动分段规划

def test_plan_small_and_unknown_files():
    assert plan_segments(0).ranged is False
    assert plan_segments(5 * MB).segment_count == 1
    assert plan_segments(15 * MB).segment_count == 1          # 小文件不拆
    assert plan_segments(500 * MB, ranged=False).ranged is False


def test_plan_medium_files_get_parallel_segments():
    """中大文件尽量凑够多段吃满带宽，且每段都远小于 350MB 硬上限。"""
    for total in (64 * MB, 300 * MB, 1200 * MB, 2326 * MB):
        plan = plan_segments(total)
        assert plan.ranged is True
        assert plan.segment_count >= 3
        assert max(e - s + 1 for s, e in plan.segments) <= config.SEGMENT_MAX_BYTES
        assert plan.segments[0][0] == 0 and plan.segments[-1][1] == total - 1
        for a, b in zip(plan.segments, plan.segments[1:]):
            assert b[0] == a[1] + 1                       # 连续不重叠
        assert plan.concurrency == min(plan.segment_count, config.PER_FILE_MAX_CONNS)


def test_plan_huge_files_never_exceed_range_limit():
    """100~200GB 的电影：段数不限、并发有上限，任何一段都不超过 350MB（否则会被 CDN 限速）。"""
    for gb in (20, 100, 200):
        total = gb * 1024 * MB
        plan = plan_segments(total)
        assert plan.segment_count >= gb * 3
        assert max(e - s + 1 for s, e in plan.segments) <= config.SEGMENT_MAX_BYTES
        assert plan.concurrency == config.PER_FILE_MAX_CONNS
        assert plan.segments[0][0] == 0 and plan.segments[-1][1] == total - 1
        assert sum(e - s + 1 for s, e in plan.segments) == total


def test_plan_describe_mentions_segments():
    text = plan_segments(2326 * MB).describe()
    assert "段" in text and "并发" in text
    assert plan_segments(2 * MB).describe() == "单连接"


# ------------------------------------------------------------------ 下载（本地 HTTP 服务）

class _RangeServer:
    """mode: range（正常）/ no_range（完全不支持）/ ignore_range（只有探测请求认 Range）。"""

    def __init__(self, data: bytes, mode: str = "range"):
        self.data = data
        self.mode = mode
        self.ranges: list[str] = []
        self.peak = 0                    # 同时在处理的请求数峰值
        self._active = 0
        self._lock = threading.Lock()
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                rng = self.headers.get("Range") or ""
                if rng:
                    outer.ranges.append(rng)
                total = len(outer.data)
                with outer._lock:
                    outer._active += 1
                    outer.peak = max(outer.peak, outer._active)
                try:
                    probe = rng == "bytes=0-0"
                    if outer.mode == "range" or (outer.mode == "ignore_range" and probe):
                        if rng.startswith("bytes="):
                            s, _, e = rng[6:].partition("-")
                            start = int(s) if s else 0
                            end = min(int(e) if e else total - 1, total - 1)
                            body = outer.data[start:end + 1]
                            self.send_response(206)
                            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    self.wfile.write(outer.data)
                finally:
                    with outer._lock:
                        outer._active -= 1

            def log_message(self, *a):  # noqa: D401
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/file.bin"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()


def _prepare_partial(dest: Path, data: bytes, done_segments: int, identity: str) -> list[Segment]:
    """按真实计划预置「已下载若干段」的现场（.part 预分配 + .part.json）。"""
    plan = plan_segments(len(data))
    part, meta = dl.part_paths(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    segs = [Segment(i, s, e) for i, (s, e) in enumerate(plan.segments)]
    with open(part, "wb") as f:
        f.truncate(len(data))
        for seg in segs[:done_segments]:
            f.seek(seg.start)
            f.write(data[seg.start:seg.end + 1])
            seg.done = seg.size
    dl._write_meta(meta, len(data), identity, "", segs)
    return segs


def test_range_multipart_download(tmp_path):
    data = os.urandom(64 * MB)
    dest = tmp_path / "sub" / "big file.mkv"
    progress = []
    canceled = threading.Event()
    with _RangeServer(data) as srv:
        plan = download_url_to_file(srv.url, "cookie=1", dest, len(data), canceled,
                                    lambda d, sp: progress.append((d, sp)))
    assert dest.read_bytes() == data
    assert plan.segment_count >= 3
    assert progress and progress[-1][0] == len(data)
    part, meta = dl.part_paths(dest)
    assert not part.exists() and not meta.exists()


def test_more_segments_than_connections(tmp_path, monkeypatch):
    """段数远多于并发上限（大文件场景）：排队执行、连接数不超上限、文件完整。"""
    monkeypatch.setattr(config, "SEGMENT_TARGET_BYTES", 8 * MB)   # 120MB → 15 段 > 12 连接
    data = os.urandom(120 * MB)
    dest = tmp_path / "many.mkv"
    plan = plan_segments(len(data))
    assert plan.segment_count > plan.concurrency
    with _RangeServer(data) as srv:
        used = download_url_to_file(srv.url, "cookie=1", dest, len(data), threading.Event(),
                                    lambda d, sp: None)
        peak = srv.peak
    assert dest.read_bytes() == data
    assert used.segment_count == plan.segment_count
    assert peak <= plan.concurrency, f"并发连接 {peak} 超过上限 {plan.concurrency}"


def test_single_stream_fallback_when_no_range(tmp_path):
    data = os.urandom(4 * MB)
    dest = tmp_path / "small.mkv"
    with _RangeServer(data, mode="no_range") as srv:
        plan = download_url_to_file(srv.url, "cookie=1", dest, len(data), threading.Event(),
                                    lambda d, sp: None)
    assert dest.read_bytes() == data
    assert plan.ranged is False


def test_range_ignored_midway_falls_back(tmp_path):
    """探测时支持 Range、真正分段时服务端回 200：必须降级成单连接把文件下完。"""
    data = os.urandom(64 * MB)
    dest = tmp_path / "fallback.mkv"
    with _RangeServer(data, mode="ignore_range") as srv:
        plan = download_url_to_file(srv.url, "cookie=1", dest, len(data), threading.Event(),
                                    lambda d, sp: None)
    assert dest.read_bytes() == data
    assert plan.ranged is False


def test_resume_skips_finished_segments(tmp_path):
    data = os.urandom(64 * MB)
    dest = tmp_path / "resume.mkv"
    identity = "fid-1:%d" % len(data)
    segs = _prepare_partial(dest, data, 3, identity)
    done_starts = {s.start for s in segs[:3]}
    with _RangeServer(data) as srv:
        download_url_to_file(srv.url, "cookie=1", dest, len(data), threading.Event(),
                             lambda d, sp: None, identity=identity)
        requested = set()
        for rng in srv.ranges:
            if rng == "bytes=0-0":          # 探测请求，不算分段
                continue
            requested.add(int(rng[6:].split("-", 1)[0]))
    assert dest.read_bytes() == data
    assert not (done_starts & requested), "已完成的分段不应该被重新请求"


def test_resume_discards_mismatched_meta(tmp_path):
    data = os.urandom(64 * MB)
    dest = tmp_path / "mismatch.mkv"
    _prepare_partial(dest, data, 3, "old-fid:1")
    with _RangeServer(data) as srv:
        download_url_to_file(srv.url, "cookie=1", dest, len(data), threading.Event(),
                             lambda d, sp: None, identity="new-fid:%d" % len(data))
    assert dest.read_bytes() == data


def test_cancel_keeps_partial_for_resume(tmp_path):
    data = os.urandom(64 * MB)
    dest = tmp_path / "cancel.mkv"
    cancel = threading.Event()

    def progress(done, _speed):
        if done > 4 * MB:
            cancel.set()

    with _RangeServer(data) as srv:
        with pytest.raises(DownloadCanceled):
            download_url_to_file(srv.url, "cookie=1", dest, len(data), cancel, progress)

    assert not dest.exists()
    part, meta = dl.part_paths(dest)
    assert part.exists() and meta.exists()
    assert dl.partial_bytes(dest) > 0
    # 重试：从断点继续，最终文件完整
    with _RangeServer(data) as srv2:
        download_url_to_file(srv2.url, "cookie=1", dest, len(data), threading.Event(),
                             lambda d, sp: None)
    assert dest.read_bytes() == data


def test_partial_bytes_reads_meta_not_filesize(tmp_path):
    """part 是预分配的稀疏文件，st_size 等于总大小；进度必须读元数据。"""
    data = os.urandom(32 * MB)
    dest = tmp_path / "sparse.mkv"
    _prepare_partial(dest, data, 2, "fid:1")
    part, _ = dl.part_paths(dest)
    assert part.stat().st_size == len(data)
    assert 0 < dl.partial_bytes(dest) < len(data)


def test_download_size_mismatch_raises(tmp_path):
    data = os.urandom(1024)
    dest = tmp_path / "x.mkv"
    # 服务器不支持 Range：总大小按预期的 1123 算，实际只给 1024 → 校验失败
    with _RangeServer(data, mode="no_range") as srv:
        with pytest.raises(DownloadError):
            download_url_to_file(srv.url, "cookie=1", dest, len(data) + 99, threading.Event(),
                                 lambda d, sp: None)
    part, meta = dl.part_paths(dest)
    assert not dest.exists() and not part.exists() and not meta.exists()


def test_http_error_raises(tmp_path):
    dest = tmp_path / "x.mkv"
    with pytest.raises(DownloadError):
        download_url_to_file("http://127.0.0.1:1/nope", "cookie=1", dest, 100,
                             threading.Event(), lambda d, sp: None)


def test_download_window_parse():
    from datetime import datetime
    from app.downloader import in_download_window
    assert in_download_window("") is True
    assert in_download_window("08:00-08:00") is True
    assert in_download_window("08:00-10:00", datetime(2026, 1, 1, 9, 0)) is True
    assert in_download_window("08:00-10:00", datetime(2026, 1, 1, 10, 0)) is False
    # 跨午夜
    assert in_download_window("23:00-07:00", datetime(2026, 1, 1, 2, 0)) is True
    assert in_download_window("23:00-07:00", datetime(2026, 1, 1, 12, 0)) is False


def test_local_dir_uses_library_root():
    w = {"target_dir": "/自动追更/明日乐园 (2026)"}
    s = {"download_root": "/nas/dl", "library_root": "/自动追更"}
    assert local_dir_for_watch(w, s).replace("\\", "/") == "/nas/dl/明日乐园 (2026)"


def test_stale_downloading_requeued_on_start():
    row, _ = db.upsert_download(7, "S01E01", "x.mkv", "f1", 100, "/tmp/x.mkv")
    db.update_download(row["id"], status="downloading", downloaded=50, speed=100)
    assert db.reset_stale_downloads() == 1
    fresh = db.get_download(row["id"])
    assert fresh["status"] == "queued" and fresh["downloaded"] == 0
    assert fresh["error"].startswith("服务重启")


def test_overwrite_mode_force_requeues_done_record():
    row, _ = db.upsert_download(7, "S01E02", "y.mkv", "f2", 100, "/tmp/y.mkv")
    db.update_download(row["id"], status="done", downloaded=100)
    r2, c2 = db.upsert_download(7, "S01E02", "y.mkv", "f2", 100, "/tmp/y.mkv")
    assert not c2 and r2["status"] == "done"
    r3, c3 = db.upsert_download(7, "S01E02", "y.mkv", "f2", 120, "/tmp/y.mkv", force=True)
    assert c3 and r3["status"] == "queued"


def test_auto_concurrency_single_and_large_files():
    """自动并发：只有 1 个任务→1；多个大文件→2；手动设置优先。"""
    from app.downloader import downloader
    downloader._auto_at = 0.0

    db.upsert_download(1, "S01E01", "a.mkv", "f1", 4 * 1024 * MB, "/tmp/a.mkv")
    assert downloader._concurrency() == 1

    db.upsert_download(1, "S01E02", "b.mkv", "f2", 4 * 1024 * MB, "/tmp/b.mkv")
    downloader._auto_at = 0.0
    assert downloader._concurrency() == 2

    db.update_settings({"download_concurrency": 4})
    assert downloader._concurrency() == 4
    db.update_settings({"download_concurrency": 0})


def test_auto_concurrency_small_files():
    """多个小文件（平均 <256MB）→ 3 个并行。"""
    from app.downloader import downloader
    downloader._auto_at = 0.0
    for i in range(3):
        db.upsert_download(1, f"S01E0{i}", f"{i}.mkv", f"f{i}", 100 * MB, f"/tmp/{i}.mkv")
    assert downloader._concurrency() == 3


def test_meta_is_valid_json(tmp_path):
    dest = tmp_path / "m.mkv"
    segs = [Segment(0, 0, 99, 50)]
    _, meta = dl.part_paths(dest)
    dl._write_meta(meta, 100, "fid:100", "etag-1", segs)
    payload = json.loads(meta.read_text(encoding="utf-8"))
    assert payload["total"] == 100 and payload["identity"] == "fid:100"
    assert payload["segments"] == [[0, 99, 50]]


# ------------------------------------------------------------------ 「已看」在下载里必须生效

class _FakeQuark:
    """sync_watch 只用到 resolve_dir / list_dir。"""
    files: list[str] = []

    def __init__(self, cookie=""):
        self.cookie = cookie

    def resolve_dir(self, path):
        return "fid-target"

    def list_dir(self, pdir_fid="0", max_pages=30):
        return [{"file_name": n, "fid": "fid-" + n, "dir": False, "size": 100}
                for n in _FakeQuark.files]


def _watch_with_skip(tmp_path, monkeypatch, skip="1-5", files=None):
    monkeypatch.setenv("DROPHAMMER_LOCAL_ROOTS", str(tmp_path))
    monkeypatch.setattr(dl, "QuarkClient", _FakeQuark)
    db.update_settings({"download_root": str(tmp_path), "library_root": "/自动追更"})
    db.save_account("cookie", "测试号", "u-1")
    w = db.create_watch({"title": "新聊斋", "year": "2026", "kind": "tv", "season": 1,
                         "keywords": "新聊斋", "target_dir": "/自动追更/新聊斋 (2026)",
                         "skip_units": skip})
    _FakeQuark.files = files if files is not None else [f"{n:02d}.mp4" for n in range(1, 9)]
    # 转存记录：云端这些文件当初就是我们存的，认不出集号也能靠记录认回来
    for n in range(1, 9):
        db.upsert_saved_item(int(w["id"]), f"S01E{n:02d}", 1, n, f"{n:02d}.mp4",
                             "https://pan.quark.cn/s/x", "新聊斋 4K", 2160, 100)
    return w


def test_skipped_units_are_not_downloaded_when_names_are_unparsable(tmp_path, monkeypatch):
    """用户反馈：加了「已看」没作用，点「下载」还是下载全部。

    云端文件名是 01.mp4 这种解析不出集号的写法时，以前会绕过「已看」；
    现在靠转存记录认出单元，1~5 集不下载。
    """
    w = _watch_with_skip(tmp_path, monkeypatch)
    res = dl.downloader.sync_watch(int(w["id"]))
    assert res["skipped_watched"] == 5, res
    assert res["enqueued"] == 3, res
    units = {r["unit"] for r in db.list_downloads(watch_id=int(w["id"]), limit=50)}
    assert units == {"S01E06", "S01E07", "S01E08"}


def test_skipped_units_are_not_downloaded_when_names_are_parsed(tmp_path, monkeypatch):
    """正常命名（S01E01.mkv）也照样跳过。"""
    w = _watch_with_skip(tmp_path, monkeypatch,
                         files=[f"S01E{n:02d}.mkv" for n in range(1, 9)])
    res = dl.downloader.sync_watch(int(w["id"]))
    assert res["skipped_watched"] == 5
    assert res["enqueued"] == 3


def test_drop_skipped_cancels_already_queued_downloads(tmp_path, monkeypatch):
    """标记「已看」之前就已经排队的任务要被取消，不然看起来就是「已看没作用」。"""
    w = _watch_with_skip(tmp_path, monkeypatch, skip="")
    dl.downloader.sync_watch(int(w["id"]))            # 先把 1~8 全部排队
    assert len([r for r in db.list_downloads(watch_id=int(w["id"]), limit=50)
                if r["status"] == "queued"]) == 8
    db.update_watch(int(w["id"]), {"skip_units": "1-5"})
    n = dl.downloader.drop_skipped(int(w["id"]))
    assert n == 5
    rows = db.list_downloads(watch_id=int(w["id"]), limit=50)
    assert len([r for r in rows if r["status"] == "queued"]) == 3
    assert len([r for r in rows if r["status"] == "canceled"]) == 5


def test_is_skipped_flags_downloads_of_watched_units(tmp_path, monkeypatch):
    w = _watch_with_skip(tmp_path, monkeypatch, skip="")
    dl.downloader.sync_watch(int(w["id"]))
    db.update_watch(int(w["id"]), {"skip_units": "1-3"})
    rows = {r["unit"]: int(r["id"]) for r in db.list_downloads(watch_id=int(w["id"]), limit=50)}
    assert dl.downloader.is_skipped(int(w["id"]), rows["S01E01"]) is True
    assert dl.downloader.is_skipped(int(w["id"]), rows["S01E08"]) is False


def test_requeue_missing_never_requeues_watched_units(tmp_path, monkeypatch):
    """「重下缺失」也不能把已看的集重新下回来。"""
    w = _watch_with_skip(tmp_path, monkeypatch, skip="1-5")
    for n in range(1, 9):                              # 记录全部 done，但文件都不在
        row, _ = db.upsert_download(int(w["id"]), f"S01E{n:02d}", f"{n:02d}.mp4", "fid",
                                    100, str(tmp_path / f"{n:02d}.mp4"))
        db.update_download(int(row["id"]), status="done", downloaded=100)
    n = dl.downloader.requeue_missing(int(w["id"]))
    assert n == 3
