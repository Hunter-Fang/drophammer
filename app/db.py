"""SQLite 存储层：连接、建表、CRUD。每个调用独立短连接，WAL 模式，线程安全。"""
from __future__ import annotations

import json
import time
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cookie TEXT NOT NULL DEFAULT '',
    nickname TEXT NOT NULL DEFAULT '',
    uid TEXT NOT NULL DEFAULT '',
    bound_at TEXT NOT NULL DEFAULT '',
    last_check_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'unbound',
    status_message TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    password_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    ua TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    douban_id TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'tv',
    season INTEGER NOT NULL DEFAULT 1,
    keywords TEXT NOT NULL DEFAULT '',
    skip_units TEXT NOT NULL DEFAULT '',
    aliases TEXT NOT NULL DEFAULT '',
    unit_mode TEXT NOT NULL DEFAULT '',
    pubdate TEXT NOT NULL DEFAULT '',
    expected_episodes INTEGER NOT NULL DEFAULT 0,
    duration_minutes INTEGER NOT NULL DEFAULT 0,
    cover_url TEXT NOT NULL DEFAULT '',
    target_dir TEXT NOT NULL DEFAULT '',
    target_fid TEXT NOT NULL DEFAULT '',
    include_words TEXT NOT NULL DEFAULT '',
    exclude_words TEXT NOT NULL DEFAULT '',
    quality_pref TEXT NOT NULL DEFAULT 'auto',
    max_candidates INTEGER NOT NULL DEFAULT 4,
    max_saves_per_run INTEGER NOT NULL DEFAULT 30,
    allow_archive INTEGER NOT NULL DEFAULT 0,
    auto_save INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    interval_minutes INTEGER NOT NULL DEFAULT 360,
    auto_repair INTEGER NOT NULL DEFAULT 1,
    auto_repair_at REAL NOT NULL DEFAULT 0,
    last_run_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT '',
    last_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS unit_aliases (
    watch_id INTEGER NOT NULL,
    alias_unit TEXT NOT NULL,
    canonical_unit TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (watch_id, alias_unit)
);
CREATE TABLE IF NOT EXISTS douban_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    nickname TEXT NOT NULL DEFAULT '',
    statuses TEXT NOT NULL DEFAULT 'wish',
    interval_hours INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    auto_add INTEGER NOT NULL DEFAULT 1,
    import_history INTEGER NOT NULL DEFAULT 0,
    initialized INTEGER NOT NULL DEFAULT 0,
    baseline_date TEXT NOT NULL DEFAULT '',
    last_attempt REAL NOT NULL DEFAULT 0,
    last_sync REAL NOT NULL DEFAULT 0,
    backoff_until REAL NOT NULL DEFAULT 0,
    fail_streak INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    snapshot TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS douban_watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id INTEGER NOT NULL,
    subject_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    douban_status TEXT NOT NULL DEFAULT 'wish',
    marked_date TEXT NOT NULL DEFAULT '',
    cover TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'baseline',
    watch_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_douban_wl ON douban_watchlist(subscription_id, subject_id);
CREATE INDEX IF NOT EXISTS idx_douban_wl_status ON douban_watchlist(status);
CREATE TABLE IF NOT EXISTS saved_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL,
    unit TEXT NOT NULL,
    season INTEGER,
    episode INTEGER,
    file_name TEXT NOT NULL DEFAULT '',
    share_url TEXT NOT NULL DEFAULT '',
    candidate_title TEXT NOT NULL DEFAULT '',
    quality INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    saved_at TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_saved_watch_unit ON saved_items(watch_id, unit);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    dry_run INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    message TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_runs_watch ON runs(watch_id, id);
CREATE TABLE IF NOT EXISTS url_cache (
    candidate_id TEXT PRIMARY KEY,
    share_url TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id INTEGER NOT NULL DEFAULT 0,
    unit TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    quark_fid TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    local_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    downloaded INTEGER NOT NULL DEFAULT 0,
    speed INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS share_health (
    share_key TEXT PRIMARY KEY,
    ok INTEGER NOT NULL DEFAULT 0,
    fail INTEGER NOT NULL DEFAULT 0,
    last_ok REAL NOT NULL DEFAULT 0,
    last_fail REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'system',
    level TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_logs_id ON logs(id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dl_unique ON downloads(watch_id, file_name, local_path);
CREATE INDEX IF NOT EXISTS idx_dl_watch ON downloads(watch_id, status);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_generation = 0          # 库文件被替换（恢复备份）时 +1，让所有线程的旧连接失效
_generation_lock = threading.Lock()


def connect() -> sqlite3.Connection:
    """每个线程复用一条连接。

    原来每次调用都新建连接并重设 journal_mode，单次开销 ~200µs；而 get_settings / get_account
    之类被每个请求、每个下载线程循环高频调用。WAL 下长连接不会阻塞写入，
    `with connect() as conn` 仍然照常提交/回滚。
    """
    conn = getattr(_local, "conn", None)
    gen = getattr(_local, "gen", -1)
    if conn is not None and gen == _generation:
        return conn
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    conn = sqlite3.connect(config.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # WAL 下 NORMAL：提交不 fsync（checkpoint 时才落盘），掉电最多丢最后几笔事务、不会损坏库。
    # 日志与下载进度每秒都在写，FULL 的每次 fsync 是最大的写瓶颈。
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=8000")
    _local.conn = conn
    _local.gen = _generation
    return conn


def invalidate_caches() -> None:
    """设置缓存与连接都要作废：改了库（写设置、恢复备份、测试清库）之后调用。"""
    global _generation, _settings_cache
    with _generation_lock:
        _generation += 1
    with _settings_lock:
        _settings_cache = None


def init_db() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO account (id) VALUES (1)")
        conn.execute("INSERT OR IGNORE INTO auth (id) VALUES (1)")
        # 早期版本的库可能缺这几列，补齐
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(watches)")}
        for col, ddl in {
            "target_fid": "TEXT NOT NULL DEFAULT ''",
            "allow_archive": "INTEGER NOT NULL DEFAULT 0",
            "season": "INTEGER NOT NULL DEFAULT 1",
            "cover_url": "TEXT NOT NULL DEFAULT ''",
            "aliases": "TEXT NOT NULL DEFAULT ''",
            "expected_episodes": "INTEGER NOT NULL DEFAULT 0",
            "duration_minutes": "INTEGER NOT NULL DEFAULT 0",
            "unit_mode": "TEXT NOT NULL DEFAULT ''",
            "pubdate": "TEXT NOT NULL DEFAULT ''",
            "skip_units": "TEXT NOT NULL DEFAULT ''",
            "auto_repair": "INTEGER NOT NULL DEFAULT 1",
            "auto_repair_at": "REAL NOT NULL DEFAULT 0",
        }.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE watches ADD COLUMN {col} {ddl}")
        # 1.7.1 起片单订阅多了「同步间隔」
        sub_cols = {r["name"] for r in conn.execute("PRAGMA table_info(douban_subscriptions)")}
        if sub_cols and "interval_hours" not in sub_cols:
            conn.execute("ALTER TABLE douban_subscriptions ADD COLUMN interval_hours INTEGER NOT NULL DEFAULT 1")
    _harden_permissions()


def _harden_permissions() -> None:
    """数据目录 700、数据库 600：夸克 Cookie 只应被应用用户读到。"""
    try:
        os.chmod(config.DATA_DIR, 0o700)
    except OSError:
        pass
    for p in (config.DB_PATH, Path(str(config.DB_PATH) + "-wal"), Path(str(config.DB_PATH) + "-shm")):
        try:
            if p.exists():
                os.chmod(p, 0o600)
        except OSError:
            pass


# ---------------------------------------------------------------- settings

_settings_cache: dict | None = None
_settings_lock = threading.Lock()


def get_settings() -> dict:
    """读多写少：合并结果缓存在内存里，写设置 / 恢复备份时由 invalidate_caches() 作废。"""
    global _settings_cache
    with _settings_lock:
        cached = _settings_cache
    if cached is not None:
        return dict(cached)
    merged = _load_settings()
    with _settings_lock:
        _settings_cache = merged
    return dict(merged)


def _load_settings() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    stored: dict[str, Any] = {}
    for r in rows:
        try:
            stored[r["key"]] = json.loads(r["value"])
        except ValueError:
            continue
    merged = json.loads(json.dumps(config.DEFAULT_SETTINGS))
    for k, v in stored.items():
        if isinstance(merged.get(k), dict) and isinstance(v, dict):
            merged[k].update(v)
        else:
            merged[k] = v
    # 只认当前版本认识的键：库里多出来的键一律忽略
    return {k: v for k, v in merged.items() if k in config.DEFAULT_SETTINGS}


def update_settings(patch: dict) -> dict:
    cur = get_settings()
    with connect() as conn:
        for k, v in patch.items():
            if k not in config.DEFAULT_SETTINGS:
                continue
            cur[k] = v
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, json.dumps(v, ensure_ascii=False)),
            )
    invalidate_caches()
    return get_settings()


# ---------------------------------------------------------------- account

def get_account(include_cookie: bool = False) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    if not row:
        return {"bound": False, "status": "unbound", "nickname": "", "uid": ""}
    d = dict(row)
    d["bound"] = bool(d.get("cookie")) and d.get("status") == "ok"
    if not include_cookie:
        d.pop("cookie", None)
    else:
        d["cookie"] = d.get("cookie", "")
    return d


def save_account(cookie: str, nickname: str, uid: str, status: str = "ok", message: str = "") -> None:
    ts = now_iso()
    with connect() as conn:
        conn.execute(
            "UPDATE account SET cookie = ?, nickname = ?, uid = ?, bound_at = ?, last_check_at = ?, "
            "status = ?, status_message = ? WHERE id = 1",
            (cookie, nickname, uid, ts, ts, status, message),
        )


def set_account_status(status: str, message: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE account SET status = ?, status_message = ?, last_check_at = ? WHERE id = 1",
            (status, message, now_iso()),
        )


def clear_account() -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE account SET cookie = '', nickname = '', uid = '', bound_at = '', "
            "status = 'unbound', status_message = '' WHERE id = 1"
        )


# ---------------------------------------------------------------- 访问鉴权

def get_password_hash() -> str:
    with connect() as conn:
        row = conn.execute("SELECT password_hash FROM auth WHERE id = 1").fetchone()
    return (row["password_hash"] if row else "") or ""


def set_password_hash(password_hash: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE auth SET password_hash = ?, updated_at = ? WHERE id = 1",
                     (password_hash or "", now_iso()))


def create_session(token_hash: str, ip: str = "", ua: str = "", ttl_seconds: int = 0) -> None:
    ts = now_iso()
    expires = (datetime.now(timezone.utc) + timedelta(seconds=max(60, int(ttl_seconds or 0)))).isoformat(
        timespec="seconds")
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sessions (token_hash, created_at, last_seen_at, expires_at, ip, ua) "
            "VALUES (?,?,?,?,?,?)",
            (token_hash, ts, ts, expires, (ip or "")[:64], (ua or "")[:200]),
        )


def get_session(token_hash: str) -> dict | None:
    if not token_hash:
        return None
    with connect() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
    return dict(row) if row else None


def touch_session(token_hash: str, ttl_seconds: int = 0) -> None:
    """滑动过期：距上次活跃超过 60 秒才写库，避免每个请求都写。"""
    row = get_session(token_hash)
    if not row:
        return
    try:
        last = datetime.fromisoformat(row["last_seen_at"])
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        last = datetime.now(timezone.utc) - timedelta(days=1)
    now = datetime.now(timezone.utc)
    if (now - last).total_seconds() < 60:
        return
    expires = (now + timedelta(seconds=max(60, int(ttl_seconds or 0)))).isoformat(timespec="seconds")
    with connect() as conn:
        conn.execute("UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE token_hash = ?",
                     (now.isoformat(timespec="seconds"), expires, token_hash))


def delete_session(token_hash: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def delete_sessions_except(keep_token_hash: str = "") -> int:
    """改密码后把其它会话全部踢掉。"""
    with connect() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE token_hash != ?", (keep_token_hash or "",))
        return cur.rowcount


def prune_sessions() -> int:
    """清掉过期会话。"""
    with connect() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE expires_at != '' AND expires_at < ?", (now_iso(),))
        return cur.rowcount


def count_sessions() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()
    return int(row["n"])


# ---------------------------------------------------------------- watches

WATCH_FIELDS = [
    "title", "douban_id", "year", "kind", "season", "keywords", "aliases", "expected_episodes",
    "duration_minutes", "unit_mode", "pubdate", "skip_units", "cover_url", "target_dir", "target_fid",
    "include_words", "exclude_words", "quality_pref", "max_candidates", "max_saves_per_run",
    "allow_archive", "auto_save", "enabled", "interval_minutes", "auto_repair", "auto_repair_at",
]
WATCH_DEFAULTS: dict[str, Any] = {
    "title": "", "douban_id": "", "year": "", "kind": "tv", "season": 1, "keywords": "", "aliases": "",
    "expected_episodes": 0, "duration_minutes": 0, "unit_mode": "", "pubdate": "", "skip_units": "",
    "cover_url": "",
    "target_dir": "", "target_fid": "", "include_words": "", "exclude_words": "",
    "quality_pref": "auto", "max_candidates": 4, "max_saves_per_run": 30,
    "allow_archive": 0, "auto_save": 0, "enabled": 1, "interval_minutes": 360,
    "auto_repair": 1, "auto_repair_at": 0,
}


def _clean_watch(data: dict) -> dict:
    out = {}
    for f in WATCH_FIELDS:
        if f in data:
            v = data[f]
            if f in ("season", "max_candidates", "max_saves_per_run", "interval_minutes"):
                v = int(v or 0) if str(v).strip() != "" else WATCH_DEFAULTS[f]
            elif f in ("expected_episodes", "duration_minutes"):
                try:
                    v = max(0, int(float(v or 0)))
                except (TypeError, ValueError):
                    v = 0
            elif f in ("allow_archive", "auto_save", "enabled", "auto_repair"):
                v = 1 if v in (True, 1, "1", "true", "True", "on") else 0
            elif f in ("title", "douban_id", "year", "kind", "keywords", "aliases", "unit_mode",
                       "pubdate", "skip_units", "cover_url",
                       "target_dir", "target_fid", "include_words", "exclude_words", "quality_pref"):
                v = str(v if v is not None else "").strip()
            elif f == "auto_repair_at":
                try:
                    v = float(v or 0)
                except (TypeError, ValueError):
                    v = 0
                v = str(v if v is not None else "").strip()
            out[f] = v
    return out


def list_watches() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM watches ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def get_watch(watch_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM watches WHERE id = ?", (watch_id,)).fetchone()
    return dict(row) if row else None


def create_watch(data: dict) -> dict:
    d = _clean_watch(data)
    if not d.get("title"):
        raise ValueError("标题不能为空")
    d.setdefault("season", 1)
    ts = now_iso()
    cols = list(d.keys())
    with connect() as conn:
        cur = conn.execute(
            f"INSERT INTO watches ({','.join(cols)}, created_at, updated_at) "
            f"VALUES ({','.join('?' for _ in cols)}, ?, ?)",
            [*[d[c] for c in cols], ts, ts],
        )
        wid = cur.lastrowid
    return get_watch(wid)  # type: ignore[return-value]


def update_watch(watch_id: int, data: dict) -> dict | None:
    d = _clean_watch(data)
    if not d:
        return get_watch(watch_id)
    ts = now_iso()
    sets = ", ".join(f"{k} = ?" for k in d)
    with connect() as conn:
        conn.execute(
            f"UPDATE watches SET {sets}, updated_at = ? WHERE id = ?",
            [*d.values(), ts, watch_id],
        )
    return get_watch(watch_id)


def delete_watch(watch_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
        conn.execute("DELETE FROM saved_items WHERE watch_id = ?", (watch_id,))
        conn.execute("DELETE FROM runs WHERE watch_id = ?", (watch_id,))
        # 片单对齐：追更没了，关联条目不能再停在「已加入」（那会永远对不上）
        conn.execute(
            "UPDATE douban_watchlist SET status = 'watch_deleted', watch_id = 0, updated_at = ? "
            "WHERE watch_id = ? AND status = 'added'",
            (now_iso(), watch_id),
        )


def reset_watch_progress(watch_id: int, clear_target_fid: bool = False) -> dict:
    """清空某个追更的「已转存记录 + 下载记录」，保留追更配置本身。

    用于误转存后的重置：记录清掉后下一次巡检会把它当成全新追更重新比对。
    clear_target_fid：连云盘目录也删了的时候要清掉缓存的目录 fid（下次重新解析）。
    """
    with connect() as conn:
        saved = conn.execute("SELECT COUNT(*) AS n FROM saved_items WHERE watch_id = ?",
                             (watch_id,)).fetchone()["n"]
        dls = conn.execute("SELECT COUNT(*) AS n FROM downloads WHERE watch_id = ?",
                           (watch_id,)).fetchone()["n"]
        conn.execute("DELETE FROM saved_items WHERE watch_id = ?", (watch_id,))
        conn.execute("DELETE FROM downloads WHERE watch_id = ?", (watch_id,))
        if clear_target_fid:
            conn.execute("UPDATE watches SET target_fid = '', updated_at = ? WHERE id = ?",
                         (now_iso(), watch_id))
    return {"saved_items": int(saved), "downloads": int(dls)}


def touch_watch_result(watch_id: int, status: str, message: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE watches SET last_run_at = ?, last_status = ?, last_message = ?, updated_at = ? WHERE id = ?",
            (now_iso(), status, message[:500], now_iso(), watch_id),
        )


def set_watch_status(watch_id: int, status: str, message: str) -> None:
    """只更新状态/消息，不动 last_run_at（dry-run 预览用，不影响定时节奏）。"""
    with connect() as conn:
        conn.execute(
            "UPDATE watches SET last_status = ?, last_message = ? WHERE id = ?",
            (status, message[:500], watch_id),
        )


def due_watches() -> list[dict]:
    """启用中、且到了巡检时间的订阅。"""
    now = datetime.now(timezone.utc)
    out = []
    for w in list_watches():
        if not w["enabled"]:
            continue
        last = w["last_run_at"]
        if not last:
            out.append(w)
            continue
        try:
            dt = datetime.fromisoformat(last)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            out.append(w)
            continue
        if now - dt >= timedelta(minutes=max(1, int(w["interval_minutes"] or 360))):
            out.append(w)
    return out


# ---------------------------------------------------------------- saved items

def upsert_saved_item(watch_id: int, unit: str, season: int | None, episode: int | None,
                      file_name: str, share_url: str, candidate_title: str,
                      quality: int, size: int) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO saved_items (watch_id, unit, season, episode, file_name, share_url, "
            "candidate_title, quality, size, saved_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(watch_id, unit) DO UPDATE SET season=excluded.season, episode=excluded.episode, "
            "file_name=excluded.file_name, share_url=excluded.share_url, candidate_title=excluded.candidate_title, "
            "quality=excluded.quality, size=excluded.size, saved_at=excluded.saved_at",
            (watch_id, unit, season, episode, file_name, share_url, candidate_title, quality, size, now_iso()),
        )


def list_aliases(watch_id: int) -> dict[str, str]:
    """这条追更学到的「别名单元 -> canonical 单元」。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT alias_unit, canonical_unit FROM unit_aliases WHERE watch_id = ?", (watch_id,)
        ).fetchall()
    return {str(r["alias_unit"]): str(r["canonical_unit"]) for r in rows}


def save_aliases(watch_id: int, pairs: list[tuple[str, str, str]]) -> int:
    """记下新学到的对齐关系（已存在的不覆盖）。返回新增条数。"""
    if not pairs:
        return 0
    ts = now_iso()
    added = 0
    with connect() as conn:
        for alias, canonical, source in pairs:
            cur = conn.execute(
                "INSERT OR IGNORE INTO unit_aliases (watch_id, alias_unit, canonical_unit, source, created_at) "
                "VALUES (?,?,?,?,?)", (watch_id, alias, canonical, (source or "")[:120], ts))
            added += cur.rowcount
    return added


# ---------------------------------------------------------------- 豆瓣片单订阅

SUB_FIELDS = ("user_id", "nickname", "statuses", "interval_hours", "enabled", "auto_add", "import_history",
              "initialized", "baseline_date", "last_attempt", "last_sync", "backoff_until",
              "fail_streak", "message", "snapshot")


def _clean_sub(data: dict) -> dict:
    out = {}
    for f in SUB_FIELDS:
        if f not in data:
            continue
        v = data[f]
        if f in ("enabled", "auto_add", "import_history", "initialized"):
            v = 1 if v in (True, 1, "1", "true", "True", "on") else 0
        elif f in ("last_attempt", "last_sync", "backoff_until"):
            v = float(v or 0)
        elif f == "fail_streak":
            v = int(v or 0)
        elif f == "interval_hours":
            v = max(1, min(720, int(v or 1)))
        else:
            v = str(v if v is not None else "").strip()
        out[f] = v
    return out


def _row_sub(row) -> dict:
    d = dict(row)
    try:
        d["snapshot"] = json.loads(d.get("snapshot") or "{}")
    except ValueError:
        d["snapshot"] = {}
    return d


def create_subscription(data: dict) -> dict:
    d = _clean_sub(data)
    if not d.get("user_id"):
        raise ValueError("豆瓣用户 ID 不能为空")
    ts = now_iso()
    cols = list(d.keys())
    with connect() as conn:
        cur = conn.execute(
            f"INSERT INTO douban_subscriptions ({','.join(cols)}, created_at, updated_at) "
            f"VALUES ({','.join('?' for _ in cols)}, ?, ?)",
            [*[d[c] for c in cols], ts, ts],
        )
        sid = cur.lastrowid
    return get_subscription(sid)  # type: ignore[return-value]


def update_subscription(sid: int, data: dict) -> dict | None:
    d = _clean_sub(data)
    if not d:
        return get_subscription(sid)
    sets = ", ".join(f"{k} = ?" for k in d)
    with connect() as conn:
        conn.execute(f"UPDATE douban_subscriptions SET {sets}, updated_at = ? WHERE id = ?",
                     [*d.values(), now_iso(), sid])
    return get_subscription(sid)


def get_subscription(sid: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM douban_subscriptions WHERE id = ?", (sid,)).fetchone()
    return _row_sub(row) if row else None


def list_subscriptions() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM douban_subscriptions ORDER BY id DESC").fetchall()
    return [_row_sub(r) for r in rows]


def delete_subscription(sid: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM douban_subscriptions WHERE id = ?", (sid,))
        conn.execute("DELETE FROM douban_watchlist WHERE subscription_id = ?", (sid,))


def upsert_watchlist_item(sid: int, item: dict, status: str) -> tuple[dict, bool]:
    """写入片单条目。已存在则只补空字段与封面，不动状态。返回 (行, 是否新增)。"""
    ts = now_iso()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM douban_watchlist WHERE subscription_id = ? AND subject_id = ?",
            (sid, str(item["subject_id"])),
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE douban_watchlist SET title = CASE WHEN TRIM(title)='' THEN ? ELSE title END, "
                "year = CASE WHEN TRIM(year)='' THEN ? ELSE year END, "
                "marked_date = CASE WHEN TRIM(marked_date)='' THEN ? ELSE marked_date END, "
                "cover = CASE WHEN ? != '' THEN ? ELSE cover END, updated_at = ? WHERE id = ?",
                (str(item.get("title") or ""), str(item.get("year") or ""),
                 str(item.get("marked_date") or ""), str(item.get("cover") or ""),
                 str(item.get("cover") or ""), ts, row["id"]),
            )
            fresh = conn.execute("SELECT * FROM douban_watchlist WHERE id = ?", (row["id"],)).fetchone()
            return dict(fresh), False
        cur = conn.execute(
            "INSERT INTO douban_watchlist (subscription_id, subject_id, title, year, douban_status, "
            "marked_date, cover, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, str(item["subject_id"]), str(item.get("title") or ""), str(item.get("year") or ""),
             str(item.get("douban_status") or "wish"), str(item.get("marked_date") or ""),
             str(item.get("cover") or ""), status, ts, ts),
        )
        fresh = conn.execute("SELECT * FROM douban_watchlist WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(fresh), True


def list_watchlist(sid: int | None = None, status: str = "", limit: int = 500) -> list[dict]:
    sql = "SELECT * FROM douban_watchlist WHERE 1=1"
    args: list = []
    if sid:
        sql += " AND subscription_id = ?"
        args.append(sid)
    if status:
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def get_watchlist_item(wid: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM douban_watchlist WHERE id = ?", (wid,)).fetchone()
    return dict(row) if row else None


def update_watchlist_item(wid: int, **fields) -> dict | None:
    allowed = {"status", "watch_id", "title", "year", "cover", "marked_date"}
    clean = {k: v for k, v in fields.items() if k in allowed}
    if not clean:
        return get_watchlist_item(wid)
    sets = ", ".join(f"{k} = ?" for k in clean)
    with connect() as conn:
        conn.execute(f"UPDATE douban_watchlist SET {sets}, updated_at = ? WHERE id = ?",
                     [*clean.values(), now_iso(), wid])
    return get_watchlist_item(wid)


def watchlist_counts(sid: int | None = None) -> dict[str, int]:
    sql = "SELECT status, COUNT(*) AS n FROM douban_watchlist"
    args: list = []
    if sid:
        sql += " WHERE subscription_id = ?"
        args.append(sid)
    sql += " GROUP BY status"
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return {str(r["status"]): int(r["n"]) for r in rows}


def list_saved_items(watch_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM saved_items WHERE watch_id = ? ORDER BY season, episode", (watch_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def saved_units(watch_id: int) -> dict[str, dict]:
    return {r["unit"]: r for r in list_saved_items(watch_id)}


# ---------------------------------------------------------------- runs

def create_run(watch_id: int, trigger: str, dry_run: bool) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO runs (watch_id, trigger, dry_run, started_at) VALUES (?,?,?,?)",
            (watch_id, trigger, 1 if dry_run else 0, now_iso()),
        )
        return cur.lastrowid


def finish_run(run_id: int, status: str, message: str, detail: dict) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, message = ?, detail = ? WHERE id = ?",
            (now_iso(), status, message[:1000], json.dumps(detail, ensure_ascii=False), run_id),
        )


def get_run(run_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["detail"] = json.loads(d.get("detail") or "{}")
    except ValueError:
        d["detail"] = {}
    return d


def list_runs(watch_id: int | None = None, limit: int = 20) -> list[dict]:
    with connect() as conn:
        if watch_id:
            rows = conn.execute(
                "SELECT * FROM runs WHERE watch_id = ? ORDER BY id DESC LIMIT ?", (watch_id, limit)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d.get("detail") or "{}")
        except ValueError:
            d["detail"] = {}
        out.append(d)
    return out


def run_status_counts(limit: int = 200) -> dict[str, int]:
    """最近 limit 次巡检的状态分布（只读 status 列，不解析 detail）。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM "
            "(SELECT status FROM runs ORDER BY id DESC LIMIT ?) GROUP BY status",
            (limit,),
        ).fetchall()
    return {str(r["status"]): int(r["n"]) for r in rows}


def saved_counts() -> dict[int, int]:
    """每个追更已转存的单元数。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT watch_id, COUNT(*) AS n FROM saved_items GROUP BY watch_id").fetchall()
    return {int(r["watch_id"]): int(r["n"]) for r in rows}


def latest_run(watch_id: int) -> dict | None:
    runs = list_runs(watch_id, limit=1)
    return runs[0] if runs else None


# ---------------------------------------------------------------- url cache

def cache_get_url(candidate_id: str, max_age_hours: float = 12) -> str | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT share_url, fetched_at FROM url_cache WHERE candidate_id = ?", (candidate_id,)
        ).fetchone()
    if not row:
        return None
    try:
        fetched = datetime.fromisoformat(row["fetched_at"])
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - fetched > timedelta(hours=max_age_hours):
            return None
    except ValueError:
        return None
    return row["share_url"] or None


def cache_put_url(candidate_id: str, share_url: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO url_cache (candidate_id, share_url, fetched_at) VALUES (?,?,?) "
            "ON CONFLICT(candidate_id) DO UPDATE SET share_url=excluded.share_url, fetched_at=excluded.fetched_at",
            (candidate_id, share_url, now_iso()),
        )


# ---------------------------------------------------------------- downloads

DL_FIELDS = ("status", "downloaded", "speed", "error", "started_at", "finished_at",
             "quark_fid", "size", "unit", "local_path")


def upsert_download(watch_id: int, unit: str, file_name: str, quark_fid: str,
                    size: int, local_path: str, force: bool = False) -> tuple[dict, bool]:
    """创建下载任务；若已存在同 (watch,文件名,本地路径) 的记录：已完成/进行中则复用（force 时覆盖已完成的），
    失败/取消则重置为排队。返回 (row, 是否新入队)。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM downloads WHERE watch_id = ? AND file_name = ? AND local_path = ?",
            (watch_id, file_name, local_path),
        ).fetchone()
        if row:
            d = dict(row)
            if d["status"] in ("done", "queued", "downloading") and not (force and d["status"] == "done"):
                return d, False
            ts = now_iso()
            conn.execute(
                "UPDATE downloads SET status='queued', downloaded=0, speed=0, error='', "
                "quark_fid=?, size=?, unit=?, created_at=?, started_at='', finished_at='' WHERE id=?",
                (quark_fid, size, unit, ts, d["id"]),
            )
            # 注意：必须在同一个连接里重新读（外层 with 还没 commit，另开连接读不到新状态）
            fresh = conn.execute("SELECT * FROM downloads WHERE id=?", (d["id"],)).fetchone()
            return dict(fresh), True  # type: ignore[arg-type]
        ts = now_iso()
        cur = conn.execute(
            "INSERT INTO downloads (watch_id, unit, file_name, quark_fid, size, local_path, status, created_at) "
            "VALUES (?,?,?,?,?,?,'queued',?)",
            (watch_id, unit, file_name, quark_fid, size, local_path, ts),
        )
        did = cur.lastrowid
    return get_download(did), True  # type: ignore[return-value]


def get_download(dl_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM downloads WHERE id = ?", (dl_id,)).fetchone()
    return dict(row) if row else None


def list_downloads(watch_id: int | None = None, status: str | None = None, limit: int = 300) -> list[dict]:
    sql = "SELECT * FROM downloads WHERE 1=1"
    args: list = []
    if watch_id:
        sql += " AND watch_id = ?"
        args.append(watch_id)
    if status:
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def update_download(dl_id: int, **fields) -> None:
    clean = {k: v for k, v in fields.items() if k in DL_FIELDS}
    if not clean:
        return
    sets = ", ".join(f"{k} = ?" for k in clean)
    with connect() as conn:
        conn.execute(f"UPDATE downloads SET {sets} WHERE id = ?", [*clean.values(), dl_id])


def reset_stale_downloads() -> int:
    """进程启动时调用：上次停在 downloading 的任务重新排队（应用升级/重启后自动续下），
    queued 的本来就会被重新入队。"""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE downloads SET status='queued', downloaded=0, speed=0, started_at='', "
            "error='服务重启，已自动重新排队' WHERE status='downloading'"
        )
        return cur.rowcount



def download_stats(watch_id: int | None = None) -> dict:
    sql = "SELECT status, COUNT(*) AS n FROM downloads"
    args: list = []
    if watch_id:
        sql += " WHERE watch_id = ?"
        args.append(watch_id)
    sql += " GROUP BY status"
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = {"done": 0, "queued": 0, "downloading": 0, "failed": 0, "canceled": 0}
    for r in rows:
        out[r["status"]] = r["n"]
    return out


def delete_downloads_by_status(statuses: tuple[str, ...]) -> int:
    marks = ",".join("?" for _ in statuses)
    with connect() as conn:
        cur = conn.execute(f"DELETE FROM downloads WHERE status IN ({marks})", statuses)
        return cur.rowcount



# ---------------------------------------------------------------- logs（应用内日志，供「日志与诊断」）

LOG_CATEGORIES = ("download", "account", "settings", "system", "feedback")
LOG_LEVELS = ("success", "info", "warn", "error")


_log_counter = [0]


def add_log(category: str, level: str, title: str, detail: str = "") -> None:
    if category not in LOG_CATEGORIES:
        category = "system"
    if level not in LOG_LEVELS:
        level = "info"
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO logs (ts, category, level, title, detail) VALUES (?,?,?,?,?)",
                (now_iso(), category, level, (title or "")[:200], (detail or "")[:2000]),
            )
            # 只保留最近 2000 条：每 100 条裁一次，不必每次都扫全表
            _log_counter[0] += 1
            if _log_counter[0] % 100 == 0:
                conn.execute(
                    "DELETE FROM logs WHERE id IN (SELECT id FROM logs ORDER BY id DESC LIMIT -1 OFFSET 2000)"
                )
    except Exception:  # noqa: BLE001
        pass


def list_logs(category: str = "", level: str = "", q: str = "", limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM logs WHERE 1=1"
    args: list = []
    if category:
        sql += " AND category = ?"
        args.append(category)
    if level:
        sql += " AND level = ?"
        args.append(level)
    if q:
        sql += " AND (title LIKE ? OR detail LIKE ?)"
        like = f"%{q}%"
        args.extend([like, like])
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(1000, int(limit or 200))))
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def count_logs() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM logs").fetchone()
    return int(row["n"]) if row else 0


def clear_logs() -> int:
    with connect() as conn:
        cur = conn.execute("DELETE FROM logs")
        return cur.rowcount



# ------------------------------------------------------------------ 来源健康度（1.9.0）

def record_share_result(share_key: str, ok: bool) -> None:
    """记一次来源的成败：失效过的来源以后自动降权，选源更准。"""
    key = (share_key or "").strip()
    if not key:
        return
    now = time.time()
    with connect() as conn:
        conn.execute(
            "INSERT INTO share_health (share_key, ok, fail, last_ok, last_fail) VALUES (?,?,?,?,?) "
            "ON CONFLICT(share_key) DO UPDATE SET ok = ok + ?, fail = fail + ?, "
            "last_ok = ?, last_fail = ?",
            (key, 1 if ok else 0, 0 if ok else 1, now if ok else 0, 0 if ok else now,
             1 if ok else 0, 0 if ok else 1, now if ok else 0, 0 if ok else now),
        )


def share_health_score(share_key: str) -> float:
    """-1（总失败）~ +1（总成功）；没记录返回 0。"""
    key = (share_key or "").strip()
    if not key:
        return 0.0
    with connect() as conn:
        row = conn.execute("SELECT ok, fail FROM share_health WHERE share_key = ?", (key,)).fetchone()
    if not row:
        return 0.0
    total = int(row["ok"]) + int(row["fail"])
    return 0.0 if total <= 0 else (int(row["ok"]) - int(row["fail"])) / (total + 1)
