"""豆瓣片单订阅：基线、增量、可见性守卫、自动建追更、退避。"""
import time
from datetime import date

import pytest

from app import db, subscription
from app.douban_list import DoubanListError, DoubanRateLimitError


def _resync(sid):
    """跳过 15 秒冷却，模拟时间过去后再同步一次。"""
    db.update_subscription(int(sid), {"last_attempt": 0, "backoff_until": 0})


def _item(sid, title, marked, year=2026):
    return {"subject_id": str(sid), "title": title, "year": year, "cover": "",
            "marked_date": marked, "douban_status": "wish"}


@pytest.fixture
def fake_douban(monkeypatch):
    """把豆瓣抓取与元数据查询换成假的，不打真实网络。"""
    state = {"items": [], "snapshot": {"visible": 0, "declared": 0, "visibility_gap": False},
             "nickname": "测试用户", "error": None, "calls": 0}

    def fake_fetch(user_id, statuses=("wish",), **kw):
        state["calls"] += 1
        if state["error"]:
            raise state["error"]
        snap = dict(state["snapshot"])
        snap["visible"] = len(state["items"])
        snap["declared"] = len(state["items"])
        return list(state["items"]), snap, state["nickname"]

    monkeypatch.setattr(subscription, "fetch_list", fake_fetch)
    monkeypatch.setattr(subscription.douban, "lookup", lambda sid: {
        "title": f"条目{sid}", "year": "2026", "kind": "tv", "episodes_count": 12,
        "duration_minutes": 65, "aliases": ["别名"], "pubdate": "20261205", "cover": "https://img/1.jpg",
    })
    return state


def test_first_sync_only_builds_baseline(fake_douban):
    fake_douban["items"] = [_item(1, "旧片A", "2020-01-01"), _item(2, "旧片B", "2021-05-05")]
    sub = subscription.create_subscription("ahbei")
    res = subscription.sync(int(sub["id"]))
    assert res["baseline"] == 2 and res["waiting"] == 0 and res["auto_added"] == 0
    rows = db.list_watchlist(int(sub["id"]))
    assert {r["status"] for r in rows} == {"baseline"}
    assert db.list_watches() == []                       # 历史片单不会一口气全建追更
    fresh = db.get_subscription(int(sub["id"]))
    assert fresh["initialized"] == 1 and fresh["baseline_date"]


def test_new_wish_after_baseline_is_auto_added(fake_douban):
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    # 之后用户在豆瓣点了新的「想看」
    _resync(sub["id"])
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01"), _item(2, "新片", "2099-01-01")]
    res = subscription.sync(int(sub["id"]))
    assert res["waiting"] == 1 and res["auto_added"] == 1
    item = [r for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"][0]
    assert item["status"] == "added" and item["watch_id"] > 0
    watches = db.list_watches()
    assert len(watches) == 1 and watches[0]["douban_id"] == "2"
    assert watches[0]["expected_episodes"] == 12 and watches[0]["pubdate"] == "20261205"


def test_visibility_gap_keeps_old_items_out_of_the_queue(fake_douban):
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    base_date = db.get_subscription(int(sub["id"]))["baseline_date"]
    _resync(sub["id"])
    fake_douban["snapshot"]["visibility_gap"] = True
    fake_douban["items"] = [
        _item(1, "旧片", "2020-01-01"),
        _item(2, "其实早就标记了", base_date),          # 与基线同一天 → 待确认
        _item(3, "更早的", "2019-01-01"),               # 早于基线 → 归基线
        _item(4, "真的是新的", "2099-01-01"),           # 晚于基线 → 待处理
    ]
    res = subscription.sync(int(sub["id"]))
    assert res["needs_review"] == 1 and res["baseline"] == 1 and res["waiting"] == 1
    by_sid = {r["subject_id"]: r["status"] for r in db.list_watchlist(int(sub["id"]))}
    assert by_sid["2"] == "needs_review" and by_sid["3"] == "baseline" and by_sid["4"] == "added"


def test_auto_add_can_be_switched_off(fake_douban):
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei", auto_add=False)
    subscription.sync(int(sub["id"]))
    _resync(sub["id"])
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01"), _item(2, "新片", "2099-01-01")]
    subscription.sync(int(sub["id"]))
    assert db.list_watches() == []
    assert [r["status"] for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"] == ["waiting"]
    # 手动加入
    row = [r for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"][0]
    res = subscription.promote(int(row["id"]))
    assert res["ok"] and res["watch_id"] > 0
    assert db.get_watchlist_item(int(row["id"]))["status"] == "added"


def test_promote_reuses_existing_watch_with_same_douban_id(fake_douban):
    w = db.create_watch({"title": "已存在", "douban_id": "9", "target_dir": "/x"})
    fake_douban["items"] = [_item(9, "同名", "2020-01-01")]
    sub = subscription.create_subscription("ahbei", auto_add=False)
    subscription.sync(int(sub["id"]))
    row = db.list_watchlist(int(sub["id"]))[0]
    res = subscription.promote(int(row["id"]))
    assert res["existed"] is True and res["watch_id"] == int(w["id"])
    assert len(db.list_watches()) == 1


def test_ignore_and_duplicate_binding(fake_douban):
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    with pytest.raises(DoubanListError):
        subscription.create_subscription("https://www.douban.com/people/ahbei/")   # 同一个人不许绑两次
    row = db.list_watchlist(int(sub["id"]))[0]
    subscription.ignore(int(row["id"]))
    assert db.get_watchlist_item(int(row["id"]))["status"] == "ignored"


def test_manual_cooldown_and_auto_backoff(fake_douban):
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    with pytest.raises(DoubanListError) as e:                 # 15 秒冷却
        subscription.sync(int(sub["id"]))
    assert "刚刚同步过" in str(e.value)

    db.update_subscription(int(sub["id"]), {"last_attempt": 0})
    fake_douban["error"] = DoubanRateLimitError("被限流")
    with pytest.raises(DoubanListError):
        subscription.sync(int(sub["id"]), manual=False)
    fresh = db.get_subscription(int(sub["id"]))
    assert fresh["fail_streak"] == 1 and fresh["backoff_until"] > time.time()
    assert fresh["last_attempt"] > 0                        # 自动失败不回滚，避免死循环刷豆瓣

    db.update_subscription(int(sub["id"]), {"last_attempt": 0, "backoff_until": 0})
    with pytest.raises(DoubanListError):
        subscription.sync(int(sub["id"]), manual=True)
    assert db.get_subscription(int(sub["id"]))["last_attempt"] == 0   # 手动失败回滚，可立刻重试


def test_item_marked_today_is_new_even_on_first_sync(fake_douban):
    """绑定当天标记的「想看」必须进待处理——用户刚点的就是新的，不该被锁成历史基线。"""
    today = subscription._today()
    fake_douban["items"] = [_item(1, "刚点的", today), _item(2, "老片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    res = subscription.sync(int(sub["id"]))
    assert res["baseline"] == 1 and res["waiting"] == 1 and res["auto_added"] == 1
    by_sid = {r["subject_id"]: r["status"] for r in db.list_watchlist(int(sub["id"]))}
    assert by_sid["1"] == "added" and by_sid["2"] == "baseline"


def test_resync_promotes_baseline_rows_marked_after_baseline(fake_douban):
    """旧版本把首次同步全判成基线；升级后重新同步时，标记日期不早于基线的行要升级为待处理。"""
    # 标记日期用「今天」：基线日期就是首次同步当天，写死日期的话跨天就会失效
    fake_douban["items"] = [_item(1, "被误判的", date.today().isoformat())]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    # 手工把它压回基线，模拟旧版本留下的状态
    row = db.list_watchlist(int(sub["id"]))[0]
    db.update_watchlist_item(int(row["id"]), status="baseline")
    _resync(sub["id"])
    res = subscription.sync(int(sub["id"]))
    assert res["auto_added"] == 1
    assert db.get_watchlist_item(int(row["id"]))["status"] == "added"
    assert len(db.list_watches()) == 1


def test_items_without_marked_date_stay_conservative(fake_douban):
    fake_douban["items"] = [{"subject_id": "1", "title": "没日期", "year": 2026, "cover": "",
                             "marked_date": "", "douban_status": "wish"}]
    sub = subscription.create_subscription("ahbei")
    res = subscription.sync(int(sub["id"]))
    assert res["baseline"] == 1 and res["waiting"] == 0


def test_auto_sync_respects_interval_hours(fake_douban):
    """自动同步按订阅的「同步间隔」走：没到点不抓，到点才抓。"""
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei", interval_hours=6)
    assert db.get_subscription(int(sub["id"]))["interval_hours"] == 6
    subscription.sync(int(sub["id"]))                      # 手动同步一次
    calls_before = fake_douban["calls"]
    assert subscription.sync_due() == 0                     # 刚同步过，远没到 6 小时
    assert fake_douban["calls"] == calls_before
    # 把上次尝试时间拨回 7 小时前 → 到点了
    db.update_subscription(int(sub["id"]), {"last_attempt": time.time() - 7 * 3600})
    assert subscription.sync_due() == 1
    assert fake_douban["calls"] == calls_before + 1


def test_default_interval_is_one_hour(fake_douban):
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    assert db.get_subscription(int(sub["id"]))["interval_hours"] == 1
    subscription.sync(int(sub["id"]))
    db.update_subscription(int(sub["id"]), {"last_attempt": time.time() - 3600 - 5})
    assert subscription.sync_due() == 1                      # 1 小时到点即同步


def _add_new_wish(fake_douban, sid):
    """先同步一次建立基线，再加一条「今天刚点」的想看并同步（走自动加入）。"""
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    fake_douban["items"].append(_item(2, "新片", date.today().isoformat()))
    _resync(sub["id"])
    subscription.sync(int(sub["id"]))
    return sub


def test_deleting_watch_marks_watchlist_item(fake_douban):
    """删掉追更后，片单那条不能再停在「已加入」（否则永远对不上）。"""
    sub = _add_new_wish(fake_douban, 2)
    item = [r for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"][0]
    assert item["status"] == "added" and item["watch_id"]
    db.delete_watch(int(item["watch_id"]))
    fresh = db.get_watchlist_item(int(item["id"]))
    assert fresh["status"] == subscription.STATUS_WATCH_DELETED
    assert fresh["watch_id"] == 0


def test_relink_orphan_when_watch_recreated(fake_douban):
    """同豆瓣 ID 的追更又建起来了（手动重建）：片单自动改回「已加入」。"""
    sub = _add_new_wish(fake_douban, 2)
    item = [r for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"][0]
    db.delete_watch(int(item["watch_id"]))
    w = db.create_watch({"title": "新片", "douban_id": "2", "target_dir": "/x"})
    out = subscription.relink_orphans()
    fresh = db.get_watchlist_item(int(item["id"]))
    assert fresh["status"] == "added" and fresh["watch_id"] == int(w["id"])
    assert out["relinked"] >= 1


def test_relink_marks_legacy_orphan(fake_douban):
    """历史遗留：片单写着「已加入」但追更早就不在了 → 对齐时标成「追更已删除」。"""
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    row = db.list_watchlist(int(sub["id"]))[0]
    db.update_watchlist_item(int(row["id"]), status="added", watch_id=999)   # 指向不存在的追更
    out = subscription.relink_orphans()
    assert db.get_watchlist_item(int(row["id"]))["status"] == subscription.STATUS_WATCH_DELETED
    assert out["orphans"] == 1


def test_watch_deleted_is_not_auto_rebuilt(fake_douban):
    """开了「新想看自动加入追更」也不会把删掉的追更重新建回来。"""
    sub = _add_new_wish(fake_douban, 2)
    item = [r for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"][0]
    db.delete_watch(int(item["watch_id"]))
    before = len(db.list_watches())
    _resync(sub["id"])
    res = subscription.sync(int(sub["id"]))
    assert db.get_watchlist_item(int(item["id"]))["status"] == subscription.STATUS_WATCH_DELETED
    assert len(db.list_watches()) == before
    assert res["auto_added"] == 0


def test_watch_deleted_can_be_re_added_by_hand(fake_douban):
    """「追更已删除」的条目仍然可以手动重新加入。"""
    sub = _add_new_wish(fake_douban, 2)
    item = [r for r in db.list_watchlist(int(sub["id"])) if r["subject_id"] == "2"][0]
    db.delete_watch(int(item["watch_id"]))
    out = subscription.promote(int(item["id"]))
    assert out["ok"] and db.get_watchlist_item(int(item["id"]))["status"] == "added"


def test_relink_prefers_linking_over_marking_deleted(fake_douban):
    """「已加入」但没挂上追更、而同豆瓣 ID 的追更其实在：直接挂上，不来回翻状态。"""
    fake_douban["items"] = [_item(1, "旧片", "2020-01-01")]
    sub = subscription.create_subscription("ahbei")
    subscription.sync(int(sub["id"]))
    w = db.create_watch({"title": "旧片", "douban_id": "1", "target_dir": "/x"})
    row = db.list_watchlist(int(sub["id"]))[0]
    db.update_watchlist_item(int(row["id"]), status="added", watch_id=0)   # 没挂上
    out = subscription.relink_orphans()
    fresh = db.get_watchlist_item(int(row["id"]))
    assert fresh["status"] == "added" and fresh["watch_id"] == int(w["id"])
    assert out["orphans"] == 0 and out["relinked"] == 1
