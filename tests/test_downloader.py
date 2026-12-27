"""下载模块测试：路径映射、授权目录校验、任务表去重、Range 分片下载。"""
import http.server
import os
import threading
from pathlib import Path

import pytest

from app import config, db
from app import downloader as dl
from app.downloader import (
    DownloadError,
    check_path,
    download_url_to_file,
    local_dir_for_watch,
    safe_file_name,
)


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
    monkeypatch.setenv("ZHUIGENG_LOCAL_ROOTS", str(root))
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

    # 浏览：根内目录可列子目录，根外拒绝
    b = dl.browse_dir(str(root / "video"))
    assert b["path"] == str(root / "video") and b["writable"]
    assert [d["name"] for d in b["dirs"]] == ["自动追更"]
    with pytest.raises(DownloadError):
        dl.browse_dir(str(outside))

    made = dl.make_subdir(str(sub), "新文件夹")
    assert os.path.isdir(made)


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
    db.update_download(d1["id"], status="done")
    assert db.clear_finished_downloads() == 1
    assert db.download_stats(1)["done"] == 0


# ------------------------------------------------------------------ 下载（本地 HTTP 服务）

class _RangeServer:
    def __init__(self, data: bytes, support_range: bool = True):
        self.data = data
        self.support_range = support_range
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                rng = self.headers.get("Range")
                total = len(outer.data)
                if outer.support_range and rng and rng.startswith("bytes="):
                    s, _, e = rng[6:].partition("-")
                    start = int(s) if s else 0
                    end = min(int(e) if e else total - 1, total - 1)
                    body = outer.data[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    self.wfile.write(outer.data)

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


def test_range_multipart_download(tmp_path):
    data = os.urandom(9 * 1024 * 1024 + 123)  # >8MB 才会走多分片
    dest = tmp_path / "sub" / "big file.mkv"
    progress = []
    canceled = threading.Event()
    with _RangeServer(data) as srv:
        download_url_to_file(srv.url, "cookie=1", dest, len(data), 4, canceled,
                             lambda d, sp: progress.append((d, sp)))
    assert dest.read_bytes() == data
    assert progress and progress[-1][0] == len(data)
    assert not dest.with_name(dest.name + ".part").exists()


def test_single_stream_fallback_when_no_range(tmp_path):
    data = os.urandom(1024 * 1024)
    dest = tmp_path / "small.mkv"
    with _RangeServer(data, support_range=False) as srv:
        download_url_to_file(srv.url, "cookie=1", dest, len(data), 4, threading.Event(), lambda d, sp: None)
    assert dest.read_bytes() == data


def test_download_size_mismatch_raises(tmp_path):
    data = os.urandom(1024)
    dest = tmp_path / "x.mkv"
    # 服务器不支持 Range：总大小按预期的 1123 算，实际只给 1024 → 校验失败
    with _RangeServer(data, support_range=False) as srv:
        with pytest.raises(DownloadError):
            download_url_to_file(srv.url, "cookie=1", dest, len(data) + 99, 1, threading.Event(), lambda d, sp: None)
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_http_error_raises(tmp_path):
    dest = tmp_path / "x.mkv"
    with pytest.raises(DownloadError):
        download_url_to_file("http://127.0.0.1:1/nope", "cookie=1", dest, 100, 1, threading.Event(), lambda d, sp: None)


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


def test_effective_segments_keeps_ranges_small():
    """单段跨度超过约 400MB 会被夸克限速；分片数只当下限，自动拆到每段 <=350MB。"""
    from app.downloader import MAX_RANGE_BYTES, _split_ranges, effective_segments
    total = 2326 * 1024 * 1024
    n = effective_segments(total, 4)
    assert n == 7                      # ceil(2326 / 350)
    ranges = _split_ranges(total, n)
    assert len(ranges) == 7
    assert all((e - s + 1) <= MAX_RANGE_BYTES for s, e in ranges)
    assert ranges[0][0] == 0 and ranges[-1][1] == total - 1
    # 连续不重叠
    for a, b in zip(ranges, ranges[1:]):
        assert b[0] == a[1] + 1
    # 用户要更多分片时按用户来，但有上限
    assert effective_segments(total, 12) == 12
    assert effective_segments(total, 100) == 32
    # 小文件不强制拆分
    assert effective_segments(200 * 1024 * 1024, 4) == 4


def test_auto_segments_by_file_size():
    """分片数=0（自动）：按文件大小决定，每段约 300MB，4~32 段。"""
    from app.downloader import _split_ranges, effective_segments
    mb = 1024 * 1024
    assert effective_segments(20 * mb, 0) == 1                 # 很小小文件单连接
    n = effective_segments(2326 * mb, 0)
    assert n == 8                                              # ceil(2326/300)=8
    n42 = effective_segments(4300 * mb, 0)
    assert 14 <= n42 <= 15
    n65 = effective_segments(6656 * mb, 0)
    assert n65 == 23
    assert effective_segments(20 * 1024 * mb, 0) == 32         # 上限 32
    for total, req in ((2326 * mb, 0), (4300 * mb, 0), (6656 * mb, 0)):
        ranges = _split_ranges(total, effective_segments(total, req))
        assert max(e - s + 1 for s, e in ranges) <= 350 * mb
        assert ranges[-1][1] == total - 1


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
