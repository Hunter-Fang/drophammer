"""API 层冒烟测试（不访问外网，巡检用假实现替代）。"""
import time

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app, watcher
from tests.conftest import TEST_PASSWORD

client = TestClient(app)


@pytest.fixture(autouse=True)
def _authed():
    """业务接口都要登录：每个用例先拿一个有效会话。"""
    client.cookies.clear()
    path = "/api/auth/login" if db.get_password_hash() else "/api/auth/setup"
    assert client.post(path, json={"password": TEST_PASSWORD}).status_code == 200
    yield
    client.cookies.clear()


WATCH = {
    "title": "新聊斋", "douban_id": "36678425", "year": "2026", "kind": "tv",
    "keywords": "新聊斋", "target_dir": "影视/剧集/新聊斋 (2026)/", "auto_save": False,
}


def test_health_and_status():
    assert client.get("/api/health").json()["ok"] is True
    st = client.get("/api/status").json()
    assert st["account"]["bound"] is False
    assert st["busy"] is False


def test_index_page():
    r = client.get("/")
    assert r.status_code == 200
    assert "大锤追更" in r.text


def test_settings_roundtrip():
    r = client.put("/api/settings", json={"library_root": "/我的追更", "search_pages": 3})
    s = r.json()
    assert s["library_root"] == "/我的追更"
    assert "unknown_key" not in s
    assert s["search_pages"] == 3
    # 分片不再暴露给用户：旧键被丢弃，新写入也被忽略
    assert "download_segments" not in s
    s2 = client.put("/api/settings", json={"unknown_key": 1, "download_segments": 8,
                                           "scan_candidates": 4}).json()
    assert "unknown_key" not in s2 and "download_segments" not in s2 and s2["scan_candidates"] == 4

    s3 = client.put("/api/settings", json={
        "download_same_name": "keep", "download_reserve_gb": 5, "download_rate_limit_mbps": 2.5,
        "download_retries": 0, "download_retry_interval": 30, "download_window": "0:00-7:00",
        "download_concurrency": 0,
    }).json()
    assert s3["download_same_name"] == "keep" and s3["download_reserve_gb"] == 5
    assert s3["download_rate_limit_mbps"] == 2.5 and s3["download_retries"] == 0
    assert s3["download_retry_interval"] == 30 and s3["download_window"] == "00:00-07:00"
    assert s3["download_concurrency"] == 0            # 0 = 自动
    assert client.put("/api/settings", json={"download_same_name": "bad"}).status_code == 400
    assert client.put("/api/settings", json={"download_window": "abc"}).status_code == 400
    assert client.put("/api/settings", json={"download_window": "25:00-07:00"}).status_code == 400



def test_downloads_bulk_endpoints():
    db.upsert_download(99, "S01E01", "a.mkv", "f1", 10, "/t/a.mkv")
    row2, _ = db.upsert_download(99, "S01E02", "b.mkv", "f2", 10, "/t/b.mkv")
    db.update_download(row2["id"], status="done", downloaded=10)
    r = client.post("/api/downloads/cancel-all").json()
    assert r["ok"] and "canceled" in r
    c = client.post("/api/downloads/clear").json()
    assert c["ok"] and c["removed"] >= 1
    assert db.list_downloads(status="done") == []


def test_logs_and_diagnostics():
    db.add_log("download", "error", "测试失败项", "详情 abc")
    d = client.get("/api/logs?level=error&q=测试").json()
    assert any(x["title"] == "测试失败项" for x in d["logs"])
    assert d["info"]["version"]
    assert client.post("/api/logs/clear").json()["removed"] >= 1
    r = client.get("/api/diagnostics/export")
    assert r.status_code == 200
    assert "大锤追更" in r.text and "诊断包" in r.text
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "drophammer-diagnostics-" in r.headers.get("content-disposition", "")


def test_delete_scope_record():
    w = client.post("/api/watches", json=WATCH).json()
    r = client.delete(f"/api/watches/{w['id']}?scope=record").json()
    assert r["ok"] and r["scope"] == "record"
    assert client.get(f"/api/watches/{w['id']}").status_code == 404
    # 非法 scope
    w2 = client.post("/api/watches", json=WATCH).json()
    assert client.delete(f"/api/watches/{w2['id']}?scope=bogus").status_code == 400
    client.delete(f"/api/watches/{w2['id']}?scope=record")


def test_watch_crud_and_validation():
    # 目标目录会被规范化
    w = client.post("/api/watches", json=WATCH).json()
    assert w["target_dir"] == "/影视/剧集/新聊斋 (2026)"
    assert w["keywords"] == "新聊斋"
    assert w["saved_count"] == 0

    # 没关键词时用片名兜底
    w2 = client.post("/api/watches", json={"title": "某电影", "target_dir": "/影视/电影/某电影"}).json()
    assert w2["keywords"] == "某电影"

    # 校验
    assert client.post("/api/watches", json=WATCH | {"title": ""}).status_code == 400
    assert client.put(f"/api/watches/{w['id']}", json={"interval_minutes": 1}).status_code == 400
    assert client.put(f"/api/watches/{w['id']}", json={"kind": "xxx"}).status_code == 400

    # 更新
    upd = client.put(f"/api/watches/{w['id']}", json={"auto_save": True, "max_saves_per_run": 10}).json()
    assert upd["auto_save"] == 1 and upd["max_saves_per_run"] == 10

    # 列表与详情
    lst = client.get("/api/watches").json()["watches"]
    assert len(lst) == 2
    detail = client.get(f"/api/watches/{w['id']}").json()
    assert detail["runs"] == []

    # 删除
    assert client.delete(f"/api/watches/{w['id']}").json()["ok"] is True
    assert client.get(f"/api/watches/{w['id']}").status_code == 404


def test_run_flow_with_fake_watcher(monkeypatch):
    w = client.post("/api/watches", json=WATCH).json()

    def fake_run(watch_id, dry_run=False, trigger="manual", run_id=None):
        msg = "预览：已存 3 · 资源共 28 · 缺 25 · 本次将补 25 个"
        db.set_watch_status(watch_id, "ok", msg)
        db.finish_run(run_id, "ok", msg, {
            "watch": {"title": "新聊斋"},
            "plan": {"existing_units": ["S01E01"], "missing_units": ["S01E02"], "saves": [], "candidates": []},
        })
        return db.get_run(run_id)

    monkeypatch.setattr(watcher, "run_watch", fake_run)

    r = client.post(f"/api/watches/{w['id']}/run", json={"dry_run": True})
    assert r.status_code == 200
    run_id = r.json()["run_id"]

    data = None
    for _ in range(60):
        data = client.get(f"/api/runs/{run_id}").json()
        if data["status"] != "running":
            break
        time.sleep(0.05)
    assert data and data["status"] == "ok"
    assert data["dry_run"] is True
    assert data["detail"]["plan"]["missing_units"] == ["S01E02"]

    # 记录列表
    runs = client.get("/api/runs").json()["runs"]
    assert runs[0]["id"] == run_id and runs[0]["watch_title"] == "新聊斋"

    # watch 上能看到最近结果，且 dry-run 不推进 last_run_at
    detail = client.get(f"/api/watches/{w['id']}").json()
    assert detail["last_status"] == "ok"
    assert detail["last_run_at"] == ""
    assert detail["last_run_id"] == run_id


def test_unbound_quark_endpoints():
    assert client.get("/api/quark/dirs?path=/").status_code == 400
    assert client.post("/api/quark/mkdir", json={"path": "/a/b"}).status_code == 400
    assert client.post("/api/quark/cookie", json={"cookie": "short"}).status_code == 400


def test_watch_carries_douban_aliases_and_episodes():
    """别名/集数/时长要能随追更存下来：候选相关性、体积与集数门槛都靠它们。"""
    w = client.post("/api/watches", json=WATCH | {
        "aliases": "礼物，Gift", "expected_episodes": 12, "duration_minutes": 65,
    }).json()
    assert w["aliases"] == "礼物，Gift"
    assert w["expected_episodes"] == 12
    assert w["duration_minutes"] == 65
    # 越界值被夹到合法范围
    upd = client.put(f"/api/watches/{w['id']}", json={"expected_episodes": 99999}).json()
    assert upd["expected_episodes"] == 5000
    client.delete(f"/api/watches/{w['id']}?scope=record")


def test_reset_keeps_watch_but_clears_progress():
    """误转存后重置：追更配置留着，已转存/已下载记录清空。"""
    w = client.post("/api/watches", json=WATCH).json()
    wid = w["id"]
    db.upsert_saved_item(wid, "S01E01", 1, 1, "1.mp4", "https://pan.quark.cn/s/x", "同名短剧", 0, 8_000_000)
    db.upsert_saved_item(wid, "S01E02", 1, 2, "2.mp4", "https://pan.quark.cn/s/x", "同名短剧", 0, 9_000_000)
    db.upsert_download(wid, "S01E01", "1.mp4", "f1", 8_000_000, "/tmp/1.mp4")
    assert len(db.list_saved_items(wid)) == 2
    assert len(db.list_downloads(watch_id=wid)) == 1

    r = client.post(f"/api/watches/{wid}/reset?scope=record")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["saved_items"] == 2 and body["downloads"] == 1
    # 追更还在，配置没动；记录清空
    still = client.get(f"/api/watches/{wid}").json()
    assert still["title"] == WATCH["title"] and still["target_dir"] == "/影视/剧集/新聊斋 (2026)"
    assert still["saved_items"] == []
    assert db.list_downloads(watch_id=wid) == []
    # 非法 scope
    assert client.post(f"/api/watches/{wid}/reset?scope=bogus").status_code == 400
    client.delete(f"/api/watches/{wid}?scope=record")


def test_subscription_and_watchlist_endpoints(monkeypatch):
    """片单订阅接口：绑定要过豆瓣 ID 校验，条目可加入追更/忽略，删除订阅会清掉片单。"""
    from app import subscription

    items = [{"subject_id": "1", "title": "旧片", "year": 2020, "cover": "", "marked_date": "2020-01-01",
              "douban_status": "wish"}]
    monkeypatch.setattr(subscription, "fetch_list",
                        lambda uid, statuses=("wish",), **kw: (items, {"visible": 1, "declared": 1,
                                                                     "visibility_gap": False}, "测试"))
    monkeypatch.setattr(subscription.douban, "lookup", lambda sid: {
        "title": "旧片", "year": "2020", "kind": "movie", "episodes_count": None, "duration_minutes": 120,
        "aliases": [], "pubdate": "", "cover": ""})

    assert client.get("/api/subscriptions").json()["subscriptions"] == []
    # 乱填的链接要被拒
    assert client.post("/api/subscriptions", json={"raw": "https://example.com/people/x"}).status_code == 400

    r = client.post("/api/subscriptions", json={"raw": "https://www.douban.com/people/ahbei/"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["subscription"]["user_id"] == "ahbei"
    assert body["sync"]["baseline"] == 1                     # 首次只建基线

    subs = client.get("/api/subscriptions").json()["subscriptions"]
    assert len(subs) == 1 and subs[0]["counts"]["baseline"] == 1
    wl = client.get("/api/watchlist?status=baseline").json()
    assert len(wl["items"]) == 1
    wid = wl["items"][0]["id"]

    assert client.post(f"/api/watchlist/{wid}/add").json()["ok"] is True
    assert client.get("/api/watchlist?status=added").json()["counts"]["added"] == 1
    assert len(client.get("/api/watches").json()["watches"]) == 1

    assert client.post(f"/api/watchlist/{wid}/ignore").json()["ok"] is True
    assert client.get("/api/watchlist?status=ignored").json()["counts"]["ignored"] == 1

    # 重复绑定同一个人要拒绝
    dup = client.post("/api/subscriptions", json={"raw": "ahbei"})
    assert dup.status_code == 400 and "绑定过" in dup.json()["detail"]

    sid = subs[0]["id"]
    assert client.delete(f"/api/subscriptions/{sid}").json()["ok"] is True
    assert client.get("/api/watchlist").json()["items"] == []
    assert client.post(f"/api/subscriptions/{sid}/sync").status_code == 404


def test_skip_units_are_normalised_on_save():
    w = client.post("/api/watches", json=WATCH | {"skip_units": "1-3, 7"}).json()
    assert w["skip_units"] == "S01E01,S01E02,S01E03,S01E07"
    upd = client.put(f"/api/watches/{w['id']}", json={"skip_units": "第2集 S01E09-10"}).json()
    assert upd["skip_units"] == "S01E02,S01E09,S01E10"
    clear = client.put(f"/api/watches/{w['id']}", json={"skip_units": ""}).json()
    assert clear["skip_units"] == ""
    client.delete(f"/api/watches/{w['id']}?scope=record")


def test_subscription_interval_hours():
    from app import subscription
    monkey_items = [{"subject_id": "1", "title": "旧片", "year": 2020, "cover": "",
                     "marked_date": "2020-01-01", "douban_status": "wish"}]
    import app.subscription as sub_mod
    orig = sub_mod.fetch_list
    sub_mod.fetch_list = lambda uid, statuses=("wish",), **kw: (
        monkey_items, {"visible": 1, "declared": 1, "visibility_gap": False}, "测试")
    try:
        r = client.post("/api/subscriptions", json={"raw": "ahbei", "interval_hours": 3})
        assert r.status_code == 200 and r.json()["subscription"]["interval_hours"] == 3
        sid = r.json()["subscription"]["id"]
        assert client.get("/api/subscriptions").json()["subscriptions"][0]["next_sync_at"] > 0
        assert client.put(f"/api/subscriptions/{sid}", json={"interval_hours": 999}).json()["subscription"]["interval_hours"] == 720
        assert client.put(f"/api/subscriptions/{sid}", json={"interval_hours": 0}).json()["subscription"]["interval_hours"] == 1
        client.delete(f"/api/subscriptions/{sid}")
    finally:
        sub_mod.fetch_list = orig


def test_watches_carry_reconcile_snapshot(tmp_path):
    """追更列表带四端对账快照：云端未知时不报缺失；本地缺失要报出来。"""
    db.update_settings({"download_root": str(tmp_path), "library_root": "/自动追更"})
    w = client.post("/api/watches", json=WATCH).json()
    body = client.get("/api/watches").json()
    rc = [x for x in body["watches"] if x["id"] == w["id"]][0]["reconcile"]
    assert rc["cloud_state"] == "unknown" and rc["cloud_missing"] == []
    assert rc["local_state"] == "ok" and rc["local_missing"] == []
    assert rc["has_diff"] is False

    gone = tmp_path / "新聊斋 (2026)" / "新聊斋 (2026) S01E01.mkv"
    row, _ = db.upsert_download(int(w["id"]), "S01E01", gone.name, "fid", 100, str(gone))
    db.update_download(int(row["id"]), status="done", downloaded=100)
    rc2 = [x for x in client.get("/api/watches").json()["watches"] if x["id"] == w["id"]][0]["reconcile"]
    assert rc2["local_missing"] == ["S01E01"] and rc2["has_diff"] is True


def test_reconcile_refresh_reports_summary():
    w = client.post("/api/watches", json=WATCH).json()
    rep = client.post("/api/reconcile/refresh").json()
    assert rep["summary"]["watches"] >= 1
    assert "orphans" in rep and isinstance(rep["orphans"], list)
    one = [x for x in rep["watches"] if x["id"] == w["id"]][0]
    # 没绑夸克 → 云端未知，绝不报缺失
    assert one["cloud_state"] == "unknown" and one["cloud_missing"] == []


def test_repair_requires_a_target():
    w = client.post("/api/watches", json=WATCH).json()
    assert client.post(f"/api/watches/{w['id']}/repair", json={}).status_code == 400
    assert client.post("/api/watches/99999/repair", json={"local": True}).status_code == 404


def test_repair_local_requeues_missing_files_once(tmp_path):
    """一键「重下缺失」：把文件不存在的记录重新排队；再点一次不会重复排队。"""
    db.update_settings({"download_root": str(tmp_path), "library_root": "/自动追更"})
    w = client.post("/api/watches", json=WATCH).json()
    gone = tmp_path / "新聊斋 (2026)" / "新聊斋 (2026) S01E01.mkv"
    row, _ = db.upsert_download(int(w["id"]), "S01E01", gone.name, "fid", 100, str(gone))
    db.update_download(int(row["id"]), status="done", downloaded=100)

    r1 = client.post(f"/api/watches/{w['id']}/repair", json={"local": True}).json()
    assert r1["ok"] and r1["requeued"] == 1 and r1["run_started"] is False
    assert db.get_download(int(row["id"]))["status"] == "queued"

    r2 = client.post(f"/api/watches/{w['id']}/repair", json={"local": True}).json()
    assert r2["requeued"] == 0          # 幂等：已经排队的不再重复入队


def test_marking_watched_cancels_queued_downloads_and_blocks_retry(tmp_path):
    """标记「已看」后：排队中的对应下载被取消，重试也被拦住（用户反馈「已看没作用」）。"""
    db.update_settings({"download_root": str(tmp_path), "library_root": "/自动追更"})
    w = client.post("/api/watches", json=WATCH).json()
    ids = []
    for n in (1, 2):
        row, _ = db.upsert_download(int(w["id"]), f"S01E{n:02d}", f"S01E{n:02d}.mkv", "fid", 100,
                                    str(tmp_path / f"S01E{n:02d}.mkv"))
        db.update_download(int(row["id"]), status="queued")
        ids.append(int(row["id"]))
    r = client.put(f"/api/watches/{w['id']}", json={"skip_units": "1-2"}).json()
    assert r["dropped"] == 2
    assert all(db.get_download(i)["status"] == "canceled" for i in ids)
    res = client.post(f"/api/downloads/{ids[0]}/retry")
    assert res.status_code == 400 and "已看" in res.json()["detail"]


def test_start_episode_marks_prefix_as_watched():
    """「从第 N 集开始追」：1..N-1 集标记为已看，零散已看保留；回填值正确。"""
    w = client.post("/api/watches", json=WATCH).json()
    assert w["start_episode"] == 1 and w["skip_extra"] == 0

    r = client.put(f"/api/watches/{w['id']}", json={"start_episode": 5, "skip_units": "S01E10"}).json()
    assert r["skip_units"] == "S01E01,S01E02,S01E03,S01E04,S01E10"
    assert r["start_episode"] == 5 and r["skip_extra"] == 1

    # 改小起始集：前缀被替换，不是叠加（存库时按季集排序）
    r2 = client.put(f"/api/watches/{w['id']}", json={"start_episode": 3, "season": 1}).json()
    assert r2["skip_units"] == "S01E01,S01E02,S01E10"
    assert r2["start_episode"] == 3

    # 从第 1 集开始 = 清掉前缀（零散的还在）
    r3 = client.put(f"/api/watches/{w['id']}", json={"start_episode": 1, "season": 1}).json()
    assert r3["skip_units"] == "S01E10" and r3["start_episode"] == 1

    assert client.put(f"/api/watches/{w['id']}", json={"start_episode": 0}).status_code == 400


def test_changelog_is_structured_and_matches_current_version():
    """更新日志：结构化返回，且最新一条必须等于当前版本号（发版前必须补日志）。"""
    r = client.get("/api/changelog")
    assert r.status_code == 200
    d = r.json()
    assert d["current"] == config.APP_VERSION
    assert d["versions"], "更新日志不能为空"
    latest = d["versions"][0]
    assert latest["version"] == config.APP_VERSION, "最新一条更新日志必须对应当前版本"
    for key in ("date", "title"):
        assert latest.get(key), f"最新一条缺 {key}"
    # 允许的块：没有内容的块不出现
    for key in ("added", "improved", "fixed", "feedback"):
        if key in latest:
            assert isinstance(latest[key], list) and latest[key]
    for fb in latest.get("feedback", []):
        assert fb.get("quote") and fb.get("how"), "反馈必须带原话与处理方式"


def test_summary_lists_what_needs_decision(tmp_path):
    """首页「今天」摘要：没绑夸克、没选下载目录都要提示；有差异的追更要列出来。"""
    db.update_settings({"download_root": "", "library_root": "/自动追更"})
    w = client.post("/api/watches", json=WATCH).json()
    db.upsert_saved_item(int(w["id"]), "S01E01", 1, 1, "S01E01.mkv", "u", "t", 0, 1)
    rid = db.create_run(int(w["id"]), "manual", False)
    db.finish_run(rid, "ok", "已存 0 · 资源共 1 · 缺 1 · 无需补更",
                  {"cloud_units": [], "cloud_state": "ok", "recorded_units": ["S01E01"]})
    s = client.get("/api/summary").json()
    kinds = [d["kind"] for d in s["decide"]]
    assert "bind" in kinds and "dir" in kinds and "cloud" in kinds
    assert s["all_clear"] is False
    assert s["last_check"]


def test_repair_auto_decides_and_refuses_when_consistent(tmp_path):
    """一键补齐：不传参数就按对账结果判断；没有差异时明确拒绝。"""
    db.update_settings({"download_root": str(tmp_path), "library_root": "/自动追更"})
    w = client.post("/api/watches", json=WATCH).json()
    assert client.post(f"/api/watches/{w['id']}/repair", json={}).status_code == 400
    row, _ = db.upsert_download(int(w["id"]), "S01E01", "S01E01.mkv", "fid", 100,
                                str(tmp_path / "S01E01.mkv"))
    db.update_download(int(row["id"]), status="done", downloaded=100)
    r = client.post(f"/api/watches/{w['id']}/repair", json={}).json()
    assert r["ok"] and r["local"] is True and r["cloud"] is False and r["requeued"] == 1
