"""豆瓣片单订阅：把「在豆瓣点一下想看」变成追更计划。

流程
1. 绑定豆瓣主页（链接 / ID / App 分享文本）→ **首次只建基线**，不会把历史片单一口气全建追更。
2. 之后定时同步：新出现的条目才是「待处理」，按订阅设置自动建成追更。
3. 可见性守卫：一旦发现片单有缺口（条目被删/私密、页面声明数与解析数不符），
   就用条目的「标记日期」和基线日期比对——只有确实晚于基线的才算新片，其余标成待确认或基线。
4. 反爬退避：被限流时指数退避（30 分钟起，上限 2 小时），自动同步失败不回滚时间戳，避免死循环刷豆瓣。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

from . import db, douban
from .douban_list import DoubanListError, DoubanRateLimitError, extract_user_id, fetch_list
from .quark import normalize_dir

MANUAL_COOLDOWN = 15.0
AUTO_MIN_GAP = 600.0            # 自动同步的最小间隔（秒），实际按订阅的 interval_hours
DEFAULT_INTERVAL_HOURS = 1
BACKOFF_BASE = 1800.0
BACKOFF_MAX = 7200.0

# 片单状态里「追更被删掉了」：不自动重建（否则开了自动加入，删掉的追更下次同步又活过来）
STATUS_WATCH_DELETED = "watch_deleted"
# 用户手动决定过的状态：同步时不再重新分类
_MANUAL_STATUSES = ("added", "ignored", STATUS_WATCH_DELETED)

_sync_lock = threading.Lock()
_syncing: set[int] = set()


def _today() -> str:
    return datetime.now().date().isoformat()


def _default_target_dir(title: str, year: str) -> str:
    settings = db.get_settings()
    root = normalize_dir(settings.get("library_root") or "/自动追更").rstrip("/")
    name = (title or "").strip() + (f" ({year})" if (year or "").strip() else "")
    return f"{root}/{name}" if root else f"/{name}"


# ------------------------------------------------------------------ 订阅

def create_subscription(raw: str, statuses=("wish",), auto_add: bool = True,
                        import_history: bool = False, interval_hours: int = DEFAULT_INTERVAL_HOURS) -> dict:
    user_id = extract_user_id(raw)
    for sub in db.list_subscriptions():
        if sub["user_id"] == user_id:
            raise DoubanListError("这个豆瓣主页已经绑定过了")
    statuses = [s for s in statuses if s in ("wish", "do", "collect")] or ["wish"]
    sub = db.create_subscription({
        "user_id": user_id, "statuses": ",".join(statuses),
        "interval_hours": max(1, min(720, int(interval_hours or DEFAULT_INTERVAL_HOURS))),
        "auto_add": 1 if auto_add else 0, "import_history": 1 if import_history else 0,
        "enabled": 1, "initialized": 0, "message": "已绑定，正在建立基线…",
    })
    return sub


def delete_subscription(sid: int) -> None:
    db.delete_subscription(sid)


# ------------------------------------------------------------------ 同步

def sync(sid: int, manual: bool = True) -> dict:
    sub = db.get_subscription(sid)
    if not sub:
        raise DoubanListError("订阅不存在")
    now = time.time()
    with _sync_lock:
        if sid in _syncing:
            raise DoubanListError("豆瓣片单正在同步中，请稍候")
        if not manual and now < float(sub.get("backoff_until") or 0):
            raise DoubanListError("豆瓣反爬退避冷却中，请稍后再试")
        cooldown = MANUAL_COOLDOWN if manual else AUTO_MIN_GAP
        elapsed = now - float(sub.get("last_attempt") or 0)
        if elapsed < cooldown:
            wait = max(1, int(cooldown - elapsed))
            raise DoubanListError(f"刚刚同步过，请等 {wait} 秒后再试")
        _syncing.add(sid)
    prev_attempt = float(sub.get("last_attempt") or 0)
    db.update_subscription(sid, {"last_attempt": now})
    try:
        statuses = [s for s in (sub.get("statuses") or "wish").split(",") if s]
        items, snapshot, nickname = fetch_list(sub["user_id"], statuses)
        result = ingest(sub, items, snapshot, nickname)
        db.update_subscription(sid, {
            "initialized": 1,
            "baseline_date": sub.get("baseline_date") or _today(),
            "last_sync": time.time(), "backoff_until": 0, "fail_streak": 0,
            "nickname": nickname or sub.get("nickname") or "",
            "snapshot": __import__("json").dumps(snapshot, ensure_ascii=False),
            "message": result["message"],
        })
        return result
    except Exception as exc:  # noqa: BLE001
        message = str(exc) if isinstance(exc, DoubanListError) else "豆瓣访问失败，请检查公开片单与网络连接"
        updates: dict = {"message": message}
        if manual:
            updates["last_attempt"] = prev_attempt          # 手动失败允许立刻重试
        else:
            updates["last_attempt"] = now                   # 自动失败不回滚，防止每轮死循环刷豆瓣
            if isinstance(exc, DoubanRateLimitError):
                streak = int(sub.get("fail_streak") or 0) + 1
                updates["fail_streak"] = streak
                updates["backoff_until"] = time.time() + min(BACKOFF_MAX, BACKOFF_BASE * (2 ** min(streak - 1, 2)))
        db.update_subscription(sid, updates)
        raise DoubanListError(message) from None
    finally:
        with _sync_lock:
            _syncing.discard(sid)


def classify(marked: str, baseline_date: str, guard: bool, import_history: bool) -> str:
    """一条片单条目该算什么。

    - 用户明确要导入历史 → 全部待处理
    - 标记日期早于基线日期 → 历史基线（不会自动建追更）
    - 标记日期在基线日期之后 → 待处理（新想看）
    - 正好是基线那天、且这次片单有可见性缺口 → 待确认（保守，避免把老片当新片）
    - 没有标记日期 → 有缺口时待确认，否则按历史基线处理
    """
    if import_history:
        return "waiting"
    if not marked:
        return "needs_review" if guard else "baseline"
    if marked < baseline_date:
        return "baseline"
    if guard and marked == baseline_date:
        return "needs_review"
    return "waiting"


def ingest(sub: dict, items: list[dict], snapshot: dict, nickname: str) -> dict:
    """把一次抓到的片单落库并分类：历史基线 / 待处理 / 待确认。

    分类只看「标记日期」和基线日期的先后——绑定当天标记的也算新想看。
    已经存在的行每次同步都会重新分类（之前被误判成基线的会升级成待处理），
    但用户手动「加入追更 / 忽略」的行不动。
    """
    sid = int(sub["id"])
    baseline_date = sub.get("baseline_date") or _today()
    import_history = bool(int(sub.get("import_history") or 0))
    guard = bool(snapshot.get("visibility_gap")) and not import_history

    waiting = review = baseline_n = 0
    for item in items:
        status = classify(str(item.get("marked_date") or ""), baseline_date, guard, import_history)
        row, created = db.upsert_watchlist_item(sid, item, status)
        if created:
            if status == "baseline":
                baseline_n += 1
            elif status == "needs_review":
                review += 1
            else:
                waiting += 1

    # 重新分类已存在的行：绑定当天标记的、以前被锁成基线的，这次升级为待处理
    for row in db.list_watchlist(sid):
        if row["status"] in _MANUAL_STATUSES:
            continue
        new_status = classify(str(row.get("marked_date") or ""), baseline_date, guard, import_history)
        if new_status != row["status"]:
            db.update_watchlist_item(int(row["id"]), status=new_status)
            if new_status == "waiting":
                waiting += 1
            elif new_status == "needs_review":
                review += 1

    auto_added = 0
    if int(sub.get("auto_add") or 0):
        for row in db.list_watchlist(sid, "waiting"):
            try:
                promote(int(row["id"]))
                auto_added += 1
            except Exception:  # noqa: BLE001
                break                     # 豆瓣元数据拿不到就停，下次再试

    parts = [f"同步 {len(items)} 条"]
    if baseline_n:
        parts.append(f"历史基线 {baseline_n} 条（绑定前标记，不自动建追更）")
    if waiting:
        parts.append(f"新想看 {waiting} 条")
    if review:
        parts.append(f"待确认 {review} 条")
    if auto_added:
        parts.append(f"已自动加入追更 {auto_added} 部")
    if snapshot.get("visibility_gap"):
        parts.append("片单有可见性缺口，已按标记日期保守处理")
    return {"ok": True, "items": len(items), "baseline": baseline_n, "waiting": waiting,
            "needs_review": review, "auto_added": auto_added, "message": " · ".join(parts)}


def next_sync_at(sub: dict) -> float:
    """这条订阅下一次自动同步的时刻（Unix 秒）。"""
    hours = max(1, int(sub.get("interval_hours") or DEFAULT_INTERVAL_HOURS))
    return float(sub.get("last_attempt") or 0) + hours * 3600.0


def sync_due() -> int:
    """后台定时调用：到了「同步间隔」且不在退避中的订阅各同步一次。"""
    n = 0
    now = time.time()
    for sub in db.list_subscriptions():
        if not int(sub.get("enabled") or 0):
            continue
        if now < float(sub.get("backoff_until") or 0):
            continue
        if now < next_sync_at(sub):
            continue
        try:
            sync(int(sub["id"]), manual=False)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


# ------------------------------------------------------------------ 片单条目 → 追更

def promote(wid: int) -> dict:
    """把一条片单条目变成追更（已存在同豆瓣 ID 的追更就直接关联）。"""
    item = db.get_watchlist_item(wid)
    if not item:
        raise DoubanListError("片单条目不存在")
    subject_id = str(item["subject_id"])
    for w in db.list_watches():
        if (w.get("douban_id") or "") == subject_id:
            db.update_watchlist_item(wid, status="added", watch_id=int(w["id"]))
            return {"ok": True, "watch_id": int(w["id"]), "existed": True}

    info = douban.lookup(subject_id)
    settings = db.get_settings()
    title = info.get("title") or item.get("title") or ""
    year = str(info.get("year") or item.get("year") or "")
    watch = db.create_watch({
        "title": title, "douban_id": subject_id, "year": year,
        "kind": info.get("kind") or "tv", "season": 1, "keywords": title,
        "aliases": "，".join(info.get("aliases") or []),
        "expected_episodes": int(info.get("episodes_count") or 0),
        "duration_minutes": int(info.get("duration_minutes") or 0),
        "pubdate": str(info.get("pubdate") or ""),
        "cover_url": info.get("cover") or item.get("cover") or "",
        "target_dir": _default_target_dir(title, year),
        "auto_save": settings.get("default_auto_save", False),
        "interval_minutes": int(settings.get("default_interval_minutes") or 360),
        "max_candidates": int(settings.get("default_max_candidates") or 4),
        "max_saves_per_run": int(settings.get("default_max_saves") or 30),
        "enabled": 1,
    })
    db.update_watchlist_item(wid, status="added", watch_id=int(watch["id"]))
    db.add_log("system", "info", f"片单已加入追更：{title}", f"豆瓣 {subject_id}")
    return {"ok": True, "watch_id": int(watch["id"]), "existed": False}


def ignore(wid: int) -> dict:
    item = db.get_watchlist_item(wid)
    if not item:
        raise DoubanListError("片单条目不存在")
    db.update_watchlist_item(wid, status="ignored")
    return {"ok": True}


def relink_orphans() -> dict:
    """片单与追更对齐（幂等、只动数据库）：

    - 片单写着「已加入」但那条追更已经不在了 → 标成「追更已删除」，不再自动重建
    - 片单标着「追更已删除」但同豆瓣 ID 的追更又有了（手动重建）→ 改回「已加入」并挂上
    """
    watches = db.list_watches()
    alive = {int(w["id"]) for w in watches}
    by_subject = {str(w.get("douban_id") or "").strip(): int(w["id"]) for w in watches
                  if (w.get("douban_id") or "").strip()}
    orphans = relinked = 0
    for it in db.list_watchlist():
        wid = int(it.get("watch_id") or 0)
        status = str(it.get("status") or "")
        subject = str(it.get("subject_id") or "").strip()
        if status == "added" and wid not in alive:
            # 先看同豆瓣 ID 的追更在不在：在就直接挂上（避免「已加入 ↔ 追更已删除」来回翻）
            new_id = by_subject.get(subject)
            if new_id:
                db.update_watchlist_item(int(it["id"]), status="added", watch_id=new_id)
                relinked += 1
            else:
                db.update_watchlist_item(int(it["id"]), status=STATUS_WATCH_DELETED, watch_id=0)
                orphans += 1
        elif status == STATUS_WATCH_DELETED:
            new_id = by_subject.get(subject)
            if new_id:
                db.update_watchlist_item(int(it["id"]), status="added", watch_id=new_id)
                relinked += 1
    if orphans or relinked:
        db.add_log("douban", "info", "片单与追更已对齐",
                   f"标记追更已删除 {orphans} 条 · 重新关联 {relinked} 条")
    return {"orphans": orphans, "relinked": relinked}


def add_all(sid: int, status: str = "waiting") -> dict:
    ok = failed = 0
    for row in db.list_watchlist(sid, status):
        try:
            promote(int(row["id"]))
            ok += 1
        except Exception:  # noqa: BLE001
            failed += 1
    return {"ok": True, "added": ok, "failed": failed}
