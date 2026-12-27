"""API 层冒烟测试（不访问外网，巡检用假实现替代）。"""
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app, watcher

client = TestClient(app)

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
    assert "追更" in r.text


def test_settings_roundtrip():
    r = client.put("/api/settings", json={"library_root": "/我的追更", "search_pages": 3})
    s = r.json()
    assert s["library_root"] == "/我的追更"
    assert "category_dirs" not in s and "quark_root" not in s
    assert s["search_pages"] == 3
    s2 = client.put("/api/settings", json={"unknown_key": 1, "scan_candidates": 4}).json()
    assert "unknown_key" not in s2 and s2["scan_candidates"] == 4

    s3 = client.put("/api/settings", json={
        "download_same_name": "keep", "download_reserve_gb": 5, "download_rate_limit_mbps": 2.5,
        "download_retries": 0, "download_retry_interval": 30, "download_window": "0:00-7:00",
    }).json()
    assert s3["download_same_name"] == "keep" and s3["download_reserve_gb"] == 5
    assert s3["download_rate_limit_mbps"] == 2.5 and s3["download_retries"] == 0
    assert s3["download_retry_interval"] == 30 and s3["download_window"] == "00:00-07:00"
    assert client.put("/api/settings", json={"download_same_name": "bad"}).status_code == 400
    assert client.put("/api/settings", json={"download_window": "abc"}).status_code == 400
    assert client.put("/api/settings", json={"download_window": "25:00-07:00"}).status_code == 400


def test_legacy_category_dirs_migrated():
    """旧安装（只有 category_dirs / quark_root）→ 推导出唯一 library_root。"""
    from app import config, db
    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('category_dirs', ?)",
                     (json.dumps(dict(config.LEGACY_CATEGORY_DIRS)),))
        conn.execute("DELETE FROM settings WHERE key IN ('library_root','quark_root')")
    assert db.get_settings()["library_root"] == "/自动追更"

    with db.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('category_dirs', ?)",
                     (json.dumps({"tv": "/我的/剧集", "movie": "/我的/电影", "anime": "/我的/动漫"}),))
        conn.execute("DELETE FROM settings WHERE key IN ('library_root','quark_root')")
    assert db.get_settings()["library_root"] == "/我的"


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
    assert "追更 · 诊断包" in r.text
    assert "attachment" in r.headers.get("content-disposition", "")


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
