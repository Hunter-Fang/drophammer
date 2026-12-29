"""数据备份与恢复：卸载重装、升级、换盘之后，追更计划 / 下载记录 / 设置都能接着用。

策略
- 快照用 SQLite 在线备份 API 生成（WAL 安全），每个位置滚动保留最近 5 份。
- 两个位置：
    ① 应用数据目录内的 ``backup/``——升级、回滚兜底；
    ② 本地下载目录下的 ``.drophammer/backup/``——在媒体目录里，卸载应用不会动它，
      所以「卸载 → 重装」之后还能接回来。
- 启动时如果库是空的（全新安装），按时间倒序找有效快照 / 老版本留下的库，自动接回。
- 写在应用数据目录之外的备份与导出文件会抹掉夸克 Cookie（凭证不外流），恢复后重新扫码即可；
  应用数据目录内的快照保留绑定。
"""
from __future__ import annotations

import glob
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import config, db
from .downloader import authorized_roots

SNAPSHOT_PREFIX = "drophammer-"
SNAPSHOT_SUFFIX = ".db"
KEEP = 5
EXTERNAL_DIR_PARTS = (".drophammer", "backup")
# 老版本用过的应用名：它们的 appdata 里可能留着同结构的库
LEGACY_APPDATA_NAMES = ("com.drophammer.app", "drophammer", "zhuigeng")

# 启动时自动接回的结果（给 /api/status 用，界面据此提示）
AUTO_RESTORED: dict | None = None


class BackupError(Exception):
    pass


# ------------------------------------------------------------------ 位置

def internal_dir() -> Path:
    return config.DATA_DIR / "backup"


def external_dir() -> Path | None:
    """本地下载目录下的备份位置；没配置本地下载目录时为 None。"""
    root = (db.get_settings().get("download_root") or "").strip()
    if not root:
        return None
    return Path(root).joinpath(*EXTERNAL_DIR_PARTS)


def _external_dir_in(root: str) -> Path:
    return Path(root).joinpath(*EXTERNAL_DIR_PARTS)


def _stamp() -> str:
    """快照名带毫秒，连续备份不会互相覆盖。"""
    now = datetime.now()
    return now.strftime("%Y%m%d-%H%M%S") + f"-{now.microsecond // 1000:03d}"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ 快照

def _sqlite_backup(src: Path, dst: Path) -> None:
    """在线备份：源库正在写也没关系；快照落成自包含的单文件（不带 -wal）。"""
    with closing(sqlite3.connect(str(src), timeout=15)) as s, closing(sqlite3.connect(str(dst))) as d:
        s.backup(d)
        d.execute("PRAGMA journal_mode=DELETE")


def _strip_credentials(path: Path) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "UPDATE account SET cookie='', status='unbound', status_message=? WHERE id=1",
            ("从备份恢复，请重新绑定夸克网盘",),
        )
        conn.commit()


def _prune(directory: Path) -> None:
    try:
        files = sorted(
            (p for p in directory.glob(f"{SNAPSHOT_PREFIX}*{SNAPSHOT_SUFFIX}") if p.is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
    except OSError:
        return
    for old in files[KEEP:]:
        try:
            old.unlink()
        except OSError:
            pass


def snapshot(dest: Path, strip_credentials: bool) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    name = f"{SNAPSHOT_PREFIX}{_stamp()}{SNAPSHOT_SUFFIX}"
    tmp = dest / (name + ".tmp")
    _sqlite_backup(config.DB_PATH, tmp)
    if strip_credentials:
        _strip_credentials(tmp)
    final = dest / name
    os.replace(tmp, final)
    _prune(dest)
    return final


def run_backup() -> dict:
    """打一份快照：应用数据目录内必打；配置了本地下载目录就再打一份到那里。"""
    made: list[dict] = []
    p = snapshot(internal_dir(), strip_credentials=False)
    made.append({"kind": "internal", "path": str(p)})
    ext = external_dir()
    if ext is None:
        made.append({"kind": "external", "path": "", "skipped": "尚未设置本地下载目录"})
    else:
        try:
            q = snapshot(ext, strip_credentials=True)
            made.append({"kind": "external", "path": str(q)})
        except (OSError, sqlite3.Error) as e:
            made.append({"kind": "external", "path": str(ext), "error": str(e)})
    db.add_log("system", "info", "已备份数据", "；".join(
        f"{m['kind']}={m.get('path') or m.get('error') or m.get('skipped')}" for m in made))
    return {"ok": True, "made": made}


def export_snapshot() -> Path:
    """给用户下载用的备份文件（抹掉 Cookie）。"""
    tmp_dir = config.DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return snapshot(tmp_dir, strip_credentials=True)


# ------------------------------------------------------------------ 校验

def validate(path: Path) -> tuple[bool, str]:
    """是不是一份可用的大锤追更数据库。"""
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                return False, "库文件损坏"
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "watches" not in names or "settings" not in names:
                return False, "不是大锤追更的数据库"
            conn.execute("SELECT COUNT(*) FROM watches").fetchone()
    except sqlite3.Error as e:
        return False, f"打不开：{e}"
    except OSError as e:
        return False, f"读不到：{e}"
    return True, ""


def has_data(path: Path) -> bool:
    """库里有没有值得恢复的东西（追更 / 转存记录 / 下载记录 / 设置 / 绑定）。"""
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            for t in ("watches", "saved_items", "downloads", "settings"):
                if conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]:
                    return True
            row = conn.execute("SELECT cookie FROM account WHERE id=1").fetchone()
            return bool(row and row[0])
    except (sqlite3.Error, OSError):
        return False


def is_empty() -> bool:
    """当前库是不是「全新安装」状态（没有追更 / 转存记录 / 下载记录 / 设置，也没有绑定）。"""
    with db.connect() as conn:
        for t in ("watches", "saved_items", "downloads", "settings"):
            if conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]:
                return False
        row = conn.execute("SELECT cookie FROM account WHERE id=1").fetchone()
    return not (row and row[0])


# ------------------------------------------------------------------ 清单与恢复

def list_snapshots() -> list[dict]:
    items: list[dict] = []
    for kind, d in (("internal", internal_dir()), ("external", external_dir())):
        if d is None or not d.is_dir():
            continue
        try:
            files = sorted(d.glob(f"{SNAPSHOT_PREFIX}*{SNAPSHOT_SUFFIX}"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            ok, _ = validate(f)
            items.append({"kind": kind, "path": str(f), "name": f.name, "size": st.st_size,
                          "mtime": _iso(st.st_mtime), "valid": ok})
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items


def _candidate_files() -> list[Path]:
    """自动接回时按时间倒序尝试的候选：各处快照 + 老版本 appdata 里的库。"""
    dirs = [internal_dir()]
    for root in authorized_roots():
        dirs.append(_external_dir_in(root))
    for name in LEGACY_APPDATA_NAMES:
        for p in glob.glob(f"/vol*/@appdata/{name}"):
            dirs.append(Path(p) / "backup")
    files: list[Path] = []
    for d in dirs:
        try:
            files += [f for f in d.glob(f"{SNAPSHOT_PREFIX}*{SNAPSHOT_SUFFIX}") if f.is_file()]
        except OSError:
            continue
    for name in LEGACY_APPDATA_NAMES:
        files += [Path(p) for p in glob.glob(f"/vol*/@appdata/{name}/data.db")]
    out = []
    for f in files:
        try:
            if f.is_file():
                out.append((f.stat().st_mtime, f))
        except OSError:
            continue
    out.sort(key=lambda x: x[0], reverse=True)
    return [f for _, f in out]


def summary() -> dict:
    with db.connect() as conn:
        def n(t: str) -> int:
            try:
                return int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            except sqlite3.Error:
                return 0
        acct = conn.execute("SELECT cookie, nickname FROM account WHERE id=1").fetchone()
    return {
        "watches": n("watches"), "saved_items": n("saved_items"), "downloads": n("downloads"),
        "runs": n("runs"), "settings": n("settings"),
        "bound": bool(acct and acct[0]), "nickname": (acct[1] if acct else "") or "",
    }


def restore(path: str | Path) -> dict:
    """用一份快照 / 旧库替换当前数据。调用方负责先确认没有正在进行的巡检与下载。"""
    src = Path(path)
    if not src.is_file():
        raise BackupError("备份文件不存在")
    ok, why = validate(src)
    if not ok:
        raise BackupError(why)
    safety = ""
    if not is_empty():
        try:
            safety = str(snapshot(internal_dir(), strip_credentials=False))
        except (OSError, sqlite3.Error):
            safety = ""
    tmp = config.DB_PATH.with_name(config.DB_PATH.name + ".restore-tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, config.DB_PATH)
    for suffix in ("-wal", "-shm"):
        try:
            Path(str(config.DB_PATH) + suffix).unlink()
        except OSError:
            pass
    db.invalidate_caches()      # 库文件被换掉了：旧连接与设置缓存全部作废
    db.init_db()
    db.reset_stale_downloads()
    info = {"restored_from": str(src), "safety": safety, **summary()}
    db.add_log("system", "success", "已恢复数据",
               f"来源 {src} · 追更 {info['watches']} · 下载记录 {info['downloads']}"
               + ("（含回退快照）" if safety else ""))
    return info


def auto_restore_if_empty() -> dict | None:
    """全新安装（库是空的）时自动接回最近一份有效数据；接不回就正常从零开始。"""
    global AUTO_RESTORED
    if not is_empty():
        return None
    for cand in _candidate_files():
        ok, _ = validate(cand)
        if not ok or not has_data(cand):
            continue
        try:
            info = restore(cand)
        except (BackupError, OSError, sqlite3.Error):
            continue
        AUTO_RESTORED = {**info, "at": db.now_iso()}
        return AUTO_RESTORED
    return None


def status() -> dict:
    snaps = list_snapshots()
    ext = external_dir()
    return {
        "last_backup_at": snaps[0]["mtime"] if snaps else "",
        "internal_dir": str(internal_dir()),
        "external_dir": str(ext) if ext else "",
        "external_configured": ext is not None,
        "keep": KEEP,
        "snapshots": snaps[:12],
        "auto_restored": AUTO_RESTORED,
        "empty": is_empty(),
    }
