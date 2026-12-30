"""属性测试：把本项目修过的每一个 bug 变成一条可执行的性质。

每条性质都在 docstring 里写明它防的是哪个 bug——以后谁改坏了，测试会直接指出是哪条性质被破坏。
约定：@given 用 Hypothesis 生成输入；纯函数与存储层的不变量用属性覆盖，
前端的两类问题（内联样式切换、媒体查询顺序）用静态性质守住。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tarfile
import threading
import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app import backup, config, db
from app import downloader as dl
from app.downloader import Segment, plan_segments, safe_file_name
from app.episode import parse_media, unit_key
from app.http import RateLimiter
from app.main import _same_origin, app
from tests.test_downloader import _RangeServer

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "app" / "static" / "index.html"
PKG = ROOT / "packaging" / "fnos" / "com.drophammer.app"
MB = 1024 * 1024
FAST = settings(deadline=None, max_examples=60,
               suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])


# ================================================================ 分段（bug：自动分片被 or 6 覆盖 / 大文件单段超限）

@given(total=st.integers(min_value=1, max_value=4 * 1024 * MB))
@FAST
def test_segments_tile_exactly_and_respect_range_limit(total):
    """任意大小：分段首尾相接、恰好覆盖 [0,total)、每段都不超过硬上限。

    防的 bug：① 自动分片被 `or 6` 覆盖；② 段数被 32 封顶导致 20GB 文件单段 640MB。
    """
    plan = plan_segments(total, ranged=True)
    assert plan.segments[0][0] == 0
    assert plan.segments[-1][1] == total - 1
    assert sum(e - s + 1 for s, e in plan.segments) == total
    for (s1, e1), (s2, _) in zip(plan.segments, plan.segments[1:]):
        assert s2 == e1 + 1
    assert max(e - s + 1 for s, e in plan.segments) <= config.SEGMENT_MAX_BYTES
    assert 1 <= plan.concurrency <= config.PER_FILE_MAX_CONNS


@given(total=st.integers(min_value=1, max_value=64 * MB))
@FAST
def test_engine_uses_the_auto_plan(tmp_path_factory, total):
    """引擎实际执行的分段数必须等于自动规划的结果——设置里没有分片项，也不能被写死成 6。

    防的 bug：`int(settings.get("download_segments") or 6)` 把「自动」变成了固定 6 段。
    """
    if total < 1024:
        return
    data = os.urandom(total)
    dest = tmp_path_factory.mktemp("p") / "f.bin"
    with _RangeServer(data) as srv:
        plan = dl.download_url_to_file(srv.url, "c=1", dest, len(data),
                                       threading.Event(), lambda d, sp: None)
    assert plan.segment_count == plan_segments(len(data), True).segment_count
    assert dest.read_bytes() == data


# ================================================================ 季号（bug：增量比对只读文件名）

@given(season=st.integers(min_value=1, max_value=50), episode=st.integers(min_value=1, max_value=999))
@FAST
def test_season_survives_directory_name(season, episode):
    """目录名里的季号必须被识别，不能因为只看文件名而退化成默认季。

    防的 bug：Season 2/EP05.mkv 被当成 S01E05，导致多季剧漏转存或重复转存。
    """
    from app.episode import _BAD_BEFORE_LEAD
    shapes = [
        f"Season {season}/EP{episode:02d}.mkv",
        f"第{season}季/第{episode}集.mkv",
        f"S{season:02d}/EP{episode:02d}.mkv",
    ]
    # 裸数字文件名里，264 / 265 / 720 这类会被当成编码标记（x264/x265）跳过——这是有意的防误判
    if str(episode) not in _BAD_BEFORE_LEAD:
        shapes.append(f"Season {season}/{episode:02d}.mkv")
    for path in shapes:
        mi = parse_media(path, default_season=1)
        assert (mi.season, mi.episode) == (season, episode), path


@given(season=st.integers(min_value=1, max_value=50), episode=st.integers(min_value=1, max_value=999))
@FAST
def test_unit_key_roundtrip(season, episode):
    """unit_key 生成的单元一定能被 parse_media 还原。"""
    unit = unit_key("tv", season, episode)
    assert re.fullmatch(r"S\d{2}E\d{2,4}", unit)
    mi = parse_media(f"{unit}.mkv", default_season=1)
    assert (mi.season, mi.episode) == (season, episode)


# ================================================================ 断点续传（bug：稀疏文件 st_size / 并发写坏 JSON）

@given(total=st.integers(min_value=1, max_value=1 << 40),
       done=st.lists(st.integers(min_value=0, max_value=1 << 30), min_size=1, max_size=8))
@FAST
def test_partial_bytes_equals_meta_sum(tmp_path, total, done):
    """进度必须读续传元数据，而不是稀疏 .part 的 st_size（它一上来就等于总大小）。

    防的 bug：partial_bytes 用 st_size 判断进度，导致空间核算与进度显示全错。
    """
    dest = tmp_path / "x.mkv"
    part, meta = dl.part_paths(dest)
    part.write_bytes(b"")
    with open(part, "r+b") as f:
        f.truncate(total)
    k = len(done)
    segs = []
    for i, d in enumerate(done):
        start = total * i // k
        end = (total * (i + 1) // k) - 1 if i < k - 1 else total - 1
        if end < start:
            continue
        segs.append(Segment(i, start, end, min(d, end - start + 1)))
    if not segs:
        return
    dl._write_meta(meta, total, "fid:1", "", segs)
    assert dl.partial_bytes(dest) == sum(s.done for s in segs)
    assert dl.partial_bytes(dest) <= total


def test_meta_stays_valid_json_under_concurrent_writes(tmp_path):
    """多个下载线程同时落盘续传元数据，文件必须始终是合法 JSON。

    防的 bug：并发写同一个 .tmp 再 rename，可能互相截断出半个 JSON。
    """
    dest = tmp_path / "c.mkv"
    _, meta = dl.part_paths(dest)
    segs = [Segment(0, 0, 999, 0)]
    errors: list[Exception] = []

    def writer(n: int) -> None:
        try:
            for i in range(60):
                segs[0].done = (n * 1000 + i) % 1000
                dl._write_meta(meta, 1000, "fid:1", "", segs)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    json.loads(meta.read_text(encoding="utf-8"))


@given(total=st.integers(min_value=8 * MB, max_value=24 * MB))
@settings(deadline=None, max_examples=3, suppress_health_check=[HealthCheck.too_slow])
def test_progress_never_exceeds_total_on_range_fallback(tmp_path_factory, total):
    """服务端忽略 Range 降级成单连接时，进度必须从 0 重新计，不能叠加续传字节。

    防的 bug：降级后沿用带续传初值的进度对象，进度会超过文件总大小。
    """
    data = os.urandom(total)
    dest = tmp_path_factory.mktemp("f") / "f.bin"
    seen: list[int] = []
    with _RangeServer(data, mode="ignore_range") as srv:
        dl.download_url_to_file(srv.url, "c=1", dest, len(data), threading.Event(),
                                lambda d, sp: seen.append(d))
    assert max(seen) <= len(data)
    assert dest.read_bytes() == data


# ================================================================ 限速器（bug：模块级状态在用例间泄漏）

@given(interval=st.floats(min_value=0.002, max_value=0.02))
@FAST
def test_rate_limiter_enforces_interval(interval):
    """相邻两次「放行时刻」间隔不小于设定值（用 wait() 返回的真实放行时刻测）。

    防的 bug：下一次放行锚在计划时刻，睡眠超时后间隔被压缩（实测能短 12%）。
    """
    limiter = RateLimiter(interval)
    stamps = [limiter.wait() for _ in range(6)]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= interval * 0.999


def test_rate_limiter_holds_under_concurrency():
    """多线程同时抢：任意两次放行都不小于间隔（限速是全局的，不是每线程的）。"""
    limiter = RateLimiter(0.005)
    stamps: list[float] = []
    lock = threading.Lock()

    def worker() -> None:
        for _ in range(4):
            t = limiter.wait()
            with lock:
                stamps.append(t)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stamps.sort()
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 0.005 * 0.999


# ================================================================ 跨站写保护（bug：飞牛 APP 里写操作全被拒）

class _Req:
    def __init__(self, **headers):
        self.headers = {k.lower(): v for k, v in headers.items()}


@given(host=st.sampled_from(["nas.local", "192.168.1.10", "fn.example.com"]),
       port=st.integers(min_value=1, max_value=65535),
       scheme=st.sampled_from(["http", "https"]))
@FAST
def test_same_host_any_port_is_same_origin(host, port, scheme):
    """同主机不同端口（飞牛网关 5666 → 应用 8668）不算跨站。"""
    assert _same_origin(f"{scheme}://{host}:{port}", _Req(host=f"{host}:8668")) is True


@given(host=st.sampled_from(["nas.local", "fn.example.com"]),
       other=st.sampled_from(["evil.example", "attacker.test", "127.0.0.1"]))
@FAST
def test_different_host_is_rejected(host, other):
    """真正来自另一个主机的写请求仍然要拦。"""
    assert _same_origin(f"http://{other}", _Req(host=f"{host}:8668")) is False


@given(host=st.sampled_from(["nas.local", "fn.example.com"]), scheme=st.sampled_from(["http", "https"]))
@FAST
def test_forwarded_headers_are_honored(host, scheme):
    """反代改写 Host 时，X-Forwarded-Host / Forwarded 才是真实主机。"""
    origin = f"{scheme}://{host}"
    assert _same_origin(origin, _Req(host="127.0.0.1:8668", **{"x-forwarded-host": host})) is True
    assert _same_origin(origin, _Req(host="127.0.0.1:8668",
                                     forwarded=f'for=1.2.3.4;host="{host}";proto=https')) is True


@given(origin=st.sampled_from(["null", "file://", "", "not a url"]))
@FAST
def test_unknown_origin_is_allowed(origin):
    """判不出来源（WebView / 沙箱 iframe 的 Origin: null）时放行——本项目没有登录鉴权。"""
    assert _same_origin(origin, _Req(host="nas.local:8668")) is True


# ================================================================ 前端（bug：二维码不显示 / 媒体查询覆盖顺序）

def test_frontend_never_toggles_inline_display():
    """显隐一律用 hidden 类切换。

    防的 bug：二维码 <img> 用 style.display 切换，而 .hidden 是 display:none !important，
    内联样式压不过它，二维码永远显示不出来。
    """
    src = HTML.read_text(encoding="utf-8")
    assert "style.display" not in src, "出现内联 display 切换；请改用 classList 与 .hidden"


def test_media_overrides_come_after_base_rules():
    """媒体查询不提升优先级：同一选择器的覆盖规则必须写在基础规则之后。

    防的 bug：.hero .side 的手机端网格写在基础 flex 规则之前，被基础规则盖掉。
    """
    src = HTML.read_text(encoding="utf-8")
    css = re.search(r"<style>(.*?)</style>", src, re.S).group(1)
    base_at: dict[str, int] = {}
    media_at: dict[str, int] = {}
    depth = 0
    for i, line in enumerate(css.splitlines()):
        if "@media" in line:
            depth = 1
            continue
        if depth:
            depth += line.count("{") - line.count("}")
        m = re.match(r"\s*([.#][\w-]+)\s*\{", line)
        if not m:
            continue
        (media_at if depth else base_at)[m.group(1)] = i
    bad = [sel for sel, i in media_at.items() if sel in base_at and i < base_at[sel]]
    assert not bad, f"这些选择器的媒体查询覆盖写在基础规则之前：{bad}"


@given(downloading=st.integers(min_value=0, max_value=5), queued=st.integers(min_value=0, max_value=5),
       done=st.integers(min_value=0, max_value=5), speed=st.integers(min_value=0, max_value=10**9))
@FAST
def test_hero_focus_never_shows_bare_zero(downloading, queued, done, speed):
    """下载页焦点在「没有任何任务」时不能显示 0（曾经显示「暂无任务 / 0」）。

    防的 bug：空态焦点把 done=0 也当成数值渲染成「0」。
    """
    src = HTML.read_text(encoding="utf-8")
    block = re.search(r"/\* @pure:heroFocus \*/(.*?)/\* @end \*/", src, re.S).group(1)
    script = ("function fmtSpeed(b){ return b > 0 ? (b/1048576).toFixed(1) + ' MB/s' : '—'; }\n"
              + block + "\nconsole.log(JSON.stringify(heroFocus(%s, %d)));" % (
                  json.dumps({"downloading": downloading, "queued": queued, "done": done}), speed))
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    focus = json.loads(out)
    if not (downloading or queued or done):
        assert focus["val"] == "—" and focus["lab"] == "暂无任务"
    else:
        assert focus["val"] not in ("", "0", "—") or downloading


# ================================================================ 备份（bug：外部快照带凭证 / 外来库 / 空快照）

@given(cookie=st.text(alphabet="abcdef0123456789", min_size=20, max_size=60))
@FAST
def test_external_snapshot_never_carries_credentials(tmp_path_factory, monkeypatch, cookie):
    """写在应用数据目录之外的快照必须抹掉夸克 Cookie。"""
    root = tmp_path_factory.mktemp("media")
    monkeypatch.setenv("DROPHAMMER_LOCAL_ROOTS", str(root))
    monkeypatch.delenv("TRIM_DATA_ACCESSIBLE_PATHS", raising=False)
    monkeypatch.delenv("TRIM_DATA_SHARE_PATHS", raising=False)
    db.save_account(cookie, "号", "u1")
    db.update_settings({"download_root": str(root)})
    made = backup.run_backup()["made"]
    ext = Path([m for m in made if m["kind"] == "external"][0]["path"])
    with sqlite3.connect(str(ext)) as c:
        assert c.execute("SELECT cookie FROM account WHERE id=1").fetchone()[0] == ""


@given(tables=st.lists(st.sampled_from(["foo", "bar", "baz", "watches_x"]), min_size=1, max_size=3, unique=True))
@FAST
def test_restore_rejects_foreign_databases(tmp_path_factory, tables):
    """不是本项目的库（缺 watches / settings 表）必须拒绝恢复。"""
    p = tmp_path_factory.mktemp("db") / "other.db"
    with sqlite3.connect(str(p)) as c:
        for t in tables:
            c.execute(f"CREATE TABLE {t} (x)")
    with pytest.raises(backup.BackupError):
        backup.restore(p)


def test_auto_restore_skips_empty_snapshots():
    """自动接回不能拿一份「空库快照」把真正的数据挡掉。"""
    db.create_watch({"title": "有数据", "kind": "tv", "target_dir": "/x"})
    backup.run_backup()                      # 有数据的快照
    with db.connect() as conn:               # 清库后打一份空快照（时间更新）
        for t in ("watches", "saved_items", "runs", "url_cache", "downloads", "logs"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM settings")
        conn.execute("UPDATE account SET cookie='' WHERE id=1")
    db.invalidate_caches()
    backup.run_backup()
    assert backup.is_empty()
    info = backup.auto_restore_if_empty()
    assert info is not None and info["watches"] == 1


# ================================================================ 打包（bug：签名包外层 cmd/* 权限 / 包名与注册包名不一致）

def test_built_packages_have_executable_cmd_scripts():
    """产物里的生命周期脚本必须可执行（签名包不能事后修包，只能打包前设对）。"""
    found = False
    for fpk in (ROOT / "dist" / "fnos").glob("*.fpk"):
        found = True
        with tarfile.open(fpk, "r:gz") as t:
            for m in t.getmembers():
                if m.name.startswith("cmd/") and m.isfile():
                    assert m.mode & 0o111, f"{fpk.name}: {m.name} 不可执行（{oct(m.mode)}）"
    if not found:
        pytest.skip("dist/fnos 下没有产物")


def test_manifest_identity_is_consistent():
    """包名、桌面入口 ID、入口配置、专用用户名必须自洽。

    防的 bug：① 包内 appname 与应用中心注册包名不一致导致上传被拒；
    ② 带点号的包名会让 fnOS 生成非法的系统用户名/组名。
    """
    man = (PKG / "manifest").read_text(encoding="utf-8")
    appname = re.search(r"^appname\s*=\s*(\S+)", man, re.M).group(1)
    entry = re.search(r"^desktop_applaunchname\s*=\s*(\S+)", man, re.M).group(1)
    assert appname == PKG.name, "appname 必须与打包目录名一致"
    assert entry.startswith(appname + "."), "桌面入口 ID 必须以包名为前缀"
    ui = json.loads((PKG / "app" / "ui" / "config").read_text(encoding="utf-8"))
    assert entry in ui[".url"], "app/ui/config 里必须有与 desktop_applaunchname 同名的入口"
    priv = json.loads((PKG / "config" / "privilege").read_text(encoding="utf-8"))
    for key in ("username", "groupname"):
        assert key in priv and "." not in priv[key], f"privilege.{key} 必须显式指定且不含点号"


# ================================================================ 存储层（bug：设置缓存的失效点）

@given(patch=st.dictionaries(
    st.sampled_from(sorted(config.DEFAULT_SETTINGS)), st.integers(min_value=0, max_value=99), max_size=4))
@FAST
def test_settings_reflect_writes(patch):
    """写设置后必须立刻读到新值（缓存不能变成脏读）。"""
    clean = {k: v for k, v in patch.items() if k in ("search_pages", "scan_candidates",
                                                     "default_interval_minutes", "download_retries")}
    if not clean:
        return
    db.update_settings(clean)
    got = db.get_settings()
    for k, v in clean.items():
        assert got[k] == v


def test_settings_ignore_unknown_keys():
    """库里多出来的键（老版本遗留）不能漏进设置。"""
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('download_segments', '8')")
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('whatever', '1')")
    db.invalidate_caches()
    got = db.get_settings()
    assert set(got) == set(config.DEFAULT_SETTINGS)


# ================================================================ 通用不变量

@given(name=st.text(max_size=300))
@FAST
def test_safe_file_name_never_escapes(name):
    """落盘文件名不能含路径分隔符、不能是 . / .. 、长度有上限。"""
    out = safe_file_name(name)
    assert "/" not in out and "\\" not in out
    assert out not in ("", ".", "..")
    assert len(out) <= 180


@given(target=st.text(max_size=80), root=st.sampled_from(["/vol1/dl", "/mnt/x"]))
@FAST
def test_local_dir_stays_under_download_root(target, root):
    """夸克目标目录映射到本地时，永远落在下载根目录之内（防目录穿越）。"""
    watch = {"target_dir": target, "kind": "tv"}
    settings = {"download_root": root, "library_root": "/自动追更"}
    out = dl.local_dir_for_watch(watch, settings)
    if out is None:
        return
    assert os.path.realpath(out) == os.path.realpath(root) or \
        os.path.realpath(out).startswith(os.path.realpath(root) + os.sep)


@given(start=st.integers(min_value=0, max_value=1439), end=st.integers(min_value=0, max_value=1439),
       now=st.integers(min_value=0, max_value=1439))
@FAST
def test_download_window_is_exact(start, end, now):
    """下载时段判定必须与「区间是否包含当前分钟」完全一致（含跨午夜）。"""
    from datetime import datetime
    from app.downloader import in_download_window
    win = f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"
    expect = True if start == end else (start <= now < end if start < end else (now >= start or now < end))
    assert in_download_window(win, datetime(2026, 1, 1, now // 60, now % 60)) is expect


def test_cookie_never_leaks_into_logs_or_diagnostics():
    """Cookie 不能出现在日志、运行记录或诊断包里。"""
    from tests.conftest import login_client
    secret = "COOKIE-SECRET-abcdef123456"
    db.save_account(secret, "号", "u1")
    db.add_log("account", "info", "绑定", "账号：号")
    backup.run_backup()
    c = login_client(app)
    diag = c.get("/api/diagnostics/export").text
    logs = json.dumps(db.list_logs(limit=200), ensure_ascii=False)
    assert secret not in diag and secret not in logs


# ================================================================ 并发上限（bug：同时下载数 / 连接预算被突破）

def test_downloader_never_exceeds_concurrency(monkeypatch):
    """任何时刻活跃的下载任务数都不超过「同时下载文件数」。"""
    db.update_settings({"download_concurrency": 2})
    rows = [db.upsert_download(1, f"S01E{i:02d}", f"{i}.mkv", f"f{i}", 100, f"/tmp/x{i}.mkv")[0]
            for i in range(6)]

    d = dl.Downloader()
    peak = [0]
    left = [len(rows)]
    lock = threading.Lock()
    finished = threading.Event()

    def fake_run(row):
        with lock:
            peak[0] = max(peak[0], len(d._active))
        time.sleep(0.02)
        with lock:
            left[0] -= 1
            if left[0] == 0:
                finished.set()

    monkeypatch.setattr(d, "_run", fake_run)
    for _ in range(d.MAX_WORKERS):
        threading.Thread(target=d._loop, daemon=True).start()
    for r in rows:
        d.enqueue(r["id"])
    assert finished.wait(15)
    assert peak[0] <= 2
    # 线程留着空转（每秒只读一次已缓存的设置），不再投喂任务即可，不会碰真实下载


def test_global_connection_budget_blocks_beyond_limit():
    """全进程并发连接预算：拿到上限后，再申请必须等。"""
    n = config.GLOBAL_MAX_CONNS
    got = [dl._conn_sem.acquire(timeout=2) for _ in range(n)]
    assert all(got)
    try:
        assert dl._conn_sem.acquire(timeout=0.2) is False
    finally:
        for _ in range(n):
            dl._conn_sem.release()


@given(value=st.text(alphabet="abcXYZ", min_size=1, max_size=6))
@FAST
def test_new_env_prefix_wins(monkeypatch, value):
    """同名时 DROPHAMMER_* 优先于 v1.0.0 遗留的 ZHUIGENG_*。"""
    monkeypatch.setenv("DROPHAMMER_PROBE", value)
    monkeypatch.setenv("ZHUIGENG_PROBE", "old")
    assert config.env("PROBE") == value
    monkeypatch.delenv("DROPHAMMER_PROBE")
    assert config.env("PROBE") == "old"


# ================================================================ 豆瓣链接解析（bug：移动端 App 分享链接不识别）

@given(sid=st.integers(min_value=10000, max_value=999999999999),
       kind=st.sampled_from(["movie", "tv", "book"]),
       host=st.sampled_from(["www.douban.com", "m.douban.com", "movie.douban.com"]))
@FAST
def test_douban_id_survives_every_link_shape(sid, kind, host):
    """纯数字、PC 条目页、移动端 App 分享链接、移动端网页、rexxar 接口都要解析出同一个 ID。"""
    from app.douban import normalize_douban_id
    shapes = [
        str(sid),
        f"https://{host}/subject/{sid}/",
        f"https://www.douban.com/doubanapp/dispatch/{kind}/{sid}",
        f"https://m.douban.com/movie/subject/{sid}/",
        f"https://m.douban.com/rexxar/api/v2/{kind}/{sid}",
        f"https://www.douban.com/doubanapp/dispatch/{kind}/{sid}?from=group",
    ]
    for shape in shapes:
        assert normalize_douban_id(shape) == str(sid), shape


# ================================================================ 日期单元（bug：综艺/日更按日期命名的文件被整个跳过；上/下被合并成一份）

@given(y=st.integers(min_value=2000, max_value=2099), mo=st.integers(min_value=1, max_value=12),
       d=st.integers(min_value=1, max_value=28), part=st.sampled_from(["", "上", "下", "中"]))
@FAST
def test_date_units_roundtrip(y, mo, d, part):
    """综艺/日更按日期命名：三种日期写法都要解析出同一个日期单元，分集标记要带上。"""
    from app.episode import media_unit, parse_media, pretty_unit
    date = f"{y:04d}{mo:02d}{d:02d}"
    suffix = f"({part})" if part else ""
    for name in (f"{date}{suffix}.mp4", f"{y}.{mo:02d}.{d:02d}{suffix}.mp4", f"{y}-{mo:02d}-{d:02d}{suffix}.mp4"):
        mi = parse_media(name, 1)
        assert mi.episode is None and mi.date == date, name
        unit = media_unit("tv", mi)
        assert unit == "D" + date + (f"-{part}" if part else ""), (name, unit)
        assert pretty_unit(unit)


def test_same_content_across_shares_collapses_to_one_unit():
    """同一内容在不同分享里命名不同（20261226(上) / 2026.12.26-第1期上）必须落到同一个单元。

    防的 bug：只认集号时它们被算成「第1集（上）」和「12月26日（上）」两套，重复转存。
    """
    from app.episode import media_unit, parse_media
    names = ("20261226(上).mp4", "2026.12.26-第1期上.mp4", "2026.12.26_第1期上_4K.mp4")
    assert {media_unit("tv", parse_media(n, 1)) for n in names} == {"D20261226-上"}
    # 上/下 仍是两个单元，不会只存一半
    assert media_unit("tv", parse_media("20261226(下).mp4", 1)) == "D20261226-下"


def test_strong_episode_keeps_priority_over_date():
    """剧集的正式编号（SxxEyy / 第N集）不受日期影响——文件名带发布日期也不会被日期劫持。"""
    from app.episode import media_unit, parse_media
    for name in ("剧名.S01E05.2026.12.26.mkv", "第5集.2026.12.26.mkv", "EP05.2026.12.26.mkv"):
        assert media_unit("tv", parse_media(name, 1)) == "S01E05", name


def test_bracket_suffix_is_not_an_episode():
    """结尾的括号数字是重复文件后缀（集结篇(1)），有日期时按日期归并，不另算一集。"""
    from app.episode import media_unit, parse_media
    assert media_unit("tv", parse_media("2026.12.24-集结篇(1).mp4", 1)) == "D20261224"
    assert media_unit("tv", parse_media("2026.12.24-集结篇.mp4", 1)) == "D20261224"


def test_planner_keeps_date_units_and_skips_existing():
    """候选里的日期文件各自成单元；网盘里已有的日期文件不会被重复转存。"""
    from app.planner import Candidate, build_plan, existing_from_paths
    from app.planner import ShareFile
    files = [ShareFile(fid=f"f{i}", fid_token=f"t{i}", name=n, path=n, parent_fid="0", size=100)
             for i, n in enumerate(("20261224.mp4", "20261226(上).mp4", "20261226(下).mp4"))]
    cand = Candidate("c", "某综艺", "https://pan.quark.cn/s/c", "c", "st", files=files)
    plan = build_plan("tv", 1, "auto", False, [cand], existing_from_paths(["20261224.mp4"], "tv", 1))
    assert sorted(e.unit for e in plan.saves) == ["D20261226-上", "D20261226-下"]


# ================================================================ 候选相关性（bug：关键词只做子串包含，
# 「天赋」把「词条神祇天赋无上限 (305集)」当成正片，转存并下载了 30 集同名短剧）

_CJK = st.characters(min_codepoint=0x4E00, max_codepoint=0x9FFF)
_NOISE = st.sampled_from([
    " 4K", " 1080p", " 2160p", " HDR", " DV", " 60fps", " 中字", " 国语", " 内封", " 蓝光原盘",
    " (2026)", "（2026）", " [2026]", " 更新至08集", " 更08集", " 全12集", " 12集全", " 连载中",
    " S01E01-E08", " 韩剧", " 美剧", " 资源", " 网盘", " 夸克", " 高清", " 超清",
])


@given(prefix=_CJK, suffix=_CJK)
@FAST
def test_glued_chinese_neighbours_never_match(prefix, suffix):
    """片名两侧被别的汉字粘住（词条神祇+天赋+无上限）时，绝不能当成同一部剧。"""
    from app.episode import title_core, title_matches_subject
    title = f"{prefix}天赋{suffix}"
    if title_core(title) == "天赋":
        return                                  # 两侧恰好被噪声规则剥掉了，不算反例
    assert not title_matches_subject(title, ["天赋"])


@given(noises=st.lists(_NOISE, min_size=0, max_size=6))
@FAST
def test_noise_around_the_name_always_matches(noises):
    """片名 + 任意画质/年份/进度/平台噪声，必须仍然认得出是这部剧。"""
    from app.episode import title_matches_subject
    title = "天赋" + "".join(noises)
    assert title_matches_subject(title, ["天赋"])


@given(episodes=st.integers(min_value=1, max_value=60), extra=st.integers(min_value=1, max_value=400))
@FAST
def test_candidate_with_far_too_many_episodes_is_dropped(episodes, extra):
    """豆瓣标 N 集的剧，分享里冒出远超 N 的集数 → 那是同名短剧，整个候选必须被跳过。"""
    from app.planner import Candidate, Existing, ShareFile, build_plan
    total = episodes * 2 + 21 + extra            # 一定超过 expected*2+20 的门槛
    files = [ShareFile(fid=f"f{n}", fid_token=f"t{n}", name=f"{n}.mp4", path=f"{n}.mp4",
                       parent_fid="0", size=2 * 1024 * MB) for n in range(1, total + 1)]
    cand = Candidate("junk", "同名短剧", "https://pan.quark.cn/s/j", "j", "st", files=files)
    plan = build_plan("tv", 1, "auto", False, [cand], Existing(),
                      expected_episodes=episodes)
    assert plan.saves == []
    assert any("集数远超豆瓣标注" in c.skip_reason for c in plan.candidate_summaries)


@given(size=st.integers(min_value=1, max_value=19 * MB))
@FAST
def test_files_under_the_size_floor_are_never_planned(size):
    """单集 5~17MB 的「剧集」是短剧/引流片段：低于体积门槛的文件不进规划。"""
    from app.planner import Candidate, Existing, ShareFile, build_plan
    files = [ShareFile(fid="f1", fid_token="t1", name="01.mp4", path="01.mp4",
                       parent_fid="0", size=size)]
    cand = Candidate("tiny", "某剧", "https://pan.quark.cn/s/t", "t", "st", files=files)
    plan = build_plan("tv", 1, "auto", False, [cand], Existing(), min_file_bytes=20 * MB)
    assert plan.saves == []


@given(unit=st.sampled_from(["S01E01", "S02E13", "S01E07-上", "D20261226", "D20261226-下", "MOVIE"]),
       ext=st.sampled_from([".mkv", ".mp4", ".ts", ".avi"]))
@FAST
def test_canonical_local_name_is_safe_and_keeps_extension(unit, ext):
    """本地落盘名：规范命名 + 保留扩展名 + 不含路径分隔符（不会再出现裸的 1.mp4）。"""
    from app.episode import canonical_file_name
    name = canonical_file_name("天赋", "2026", unit, f"原名{ext}")
    assert name.endswith(ext)
    assert name.startswith("天赋 (2026)")
    assert not any(ch in name for ch in "/\\:*?\"<>|")
    assert name != f"原名{ext}"


# ================================================================ 第三方前端库（bug：想用 CDN 结果断网/内网打不开）

def test_vendor_libs_are_local_and_referenced():
    """ECharts / anime.js / Motion 必须本地自带并被首页引用，不许打 CDN。"""
    vendor = ROOT / "app" / "static" / "vendor"
    names = ("echarts.min.js", "anime.umd.min.js", "motion.js")
    for n in names:
        assert (vendor / n).is_file(), n
    html = HTML.read_text(encoding="utf-8")
    for n in names:
        assert n in html, n
    for bad in ("cdn.jsdelivr", "unpkg.com", "cdnjs"):
        assert bad not in html, bad


def test_vendor_route_only_serves_whitelisted_files():
    """vendor 路由不许被用来读别的文件（路径穿越、后缀白名单）。"""
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    assert c.get("/vendor/echarts.min.js").status_code == 200
    assert c.get("/vendor/echarts.min.js").headers["content-type"].startswith("application/javascript")
    # 穿越路径会被客户端规范化掉（落到鉴权 401）或被路由拒绝（404），绝不能返回文件内容
    for bad in ("/vendor/../config.py", "/vendor/..%2Fconfig.py", "/vendor/data.db", "/vendor/nope.js"):
        r = c.get(bad)
        assert r.status_code in (401, 404), (bad, r.status_code)
        assert "APP_NAME" not in r.text and "sqlite" not in r.text
