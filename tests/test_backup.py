"""数据备份与恢复：快照、滚动保留、校验、恢复、全新安装自动接回、凭证策略。"""
import sqlite3
import time
from pathlib import Path

import pytest

from app import backup, db
from app.main import app

TABLES = ("watches", "saved_items", "runs", "url_cache", "downloads", "logs")


def _make_watch(title="新聊斋"):
    return db.create_watch({"title": title, "kind": "tv", "target_dir": "/自动追更/" + title})


def _wipe():
    """把库清成「全新安装」的样子。"""
    with db.connect() as conn:
        for t in TABLES:
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM settings")
        conn.execute("UPDATE account SET cookie='', nickname='', uid='', status='unbound' WHERE id=1")


def test_snapshot_and_restore_roundtrip():
    _make_watch()
    db.upsert_download(1, "S01E01", "a.mkv", "f1", 100, "/tmp/a.mkv")
    db.update_settings({"library_root": "/我的追更"})
    info = backup.run_backup()
    assert any(m["kind"] == "internal" and Path(m["path"]).is_file() for m in info["made"])

    _wipe()
    assert backup.is_empty()

    snaps = backup.list_snapshots()
    assert snaps and snaps[0]["valid"]
    r = backup.restore(snaps[0]["path"])
    assert r["watches"] == 1 and r["downloads"] == 1
    assert db.get_settings()["library_root"] == "/我的追更"
    assert not backup.is_empty()


def test_auto_restore_on_fresh_install():
    _make_watch("自动接回")
    backup.run_backup()
    _wipe()
    assert backup.is_empty()
    info = backup.auto_restore_if_empty()
    assert info is not None and info["watches"] >= 1
    assert any(w["title"] == "自动接回" for w in db.list_watches())


def test_auto_restore_skips_when_not_empty():
    _make_watch("已有数据")
    assert backup.auto_restore_if_empty() is None


def test_external_backup_strips_credentials(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    monkeypatch.setenv("DROPHAMMER_LOCAL_ROOTS", str(root))
    monkeypatch.delenv("TRIM_DATA_ACCESSIBLE_PATHS", raising=False)
    monkeypatch.delenv("TRIM_DATA_SHARE_PATHS", raising=False)
    db.save_account("cookie-secret", "测试号", "u1")
    db.update_settings({"download_root": str(root)})

    info = backup.run_backup()
    ext = Path([m for m in info["made"] if m["kind"] == "external"][0]["path"])
    internal = Path([m for m in info["made"] if m["kind"] == "internal"][0]["path"])
    assert ext.is_file() and str(root) in str(ext)
    with sqlite3.connect(str(ext)) as c:
        assert c.execute("SELECT cookie FROM account WHERE id=1").fetchone()[0] == ""
    with sqlite3.connect(str(internal)) as c:
        assert c.execute("SELECT cookie FROM account WHERE id=1").fetchone()[0] == "cookie-secret"


def test_restore_rejects_foreign_and_missing(tmp_path):
    other = tmp_path / "other.db"
    with sqlite3.connect(str(other)) as c:
        c.execute("CREATE TABLE foo (x)")
    with pytest.raises(backup.BackupError):
        backup.restore(other)
    with pytest.raises(backup.BackupError):
        backup.restore(tmp_path / "nope.db")


def test_snapshots_are_rolling():
    for _ in range(backup.KEEP + 2):
        backup.snapshot(backup.internal_dir(), strip_credentials=False)
        time.sleep(0.002)
    files = list(backup.internal_dir().glob(f"{backup.SNAPSHOT_PREFIX}*{backup.SNAPSHOT_SUFFIX}"))
    assert len(files) == backup.KEEP


def test_restore_keeps_rollback_snapshot():
    _make_watch("回退测试")
    backup.run_backup()
    first = backup.list_snapshots()[0]["path"]
    _make_watch("第二条")
    r = backup.restore(first)
    assert r["safety"] and Path(r["safety"]).is_file()      # 当前数据有回退快照
    assert [w["title"] for w in db.list_watches()] == ["回退测试"]


def test_backup_api():
    from tests.conftest import login_client
    c = login_client(app)
    _make_watch()
    assert c.post("/api/backup/run").json()["ok"] is True
    st = c.get("/api/backup/status").json()
    assert st["keep"] == backup.KEEP and st["snapshots"]
    path = st["snapshots"][0]["path"]

    assert c.post("/api/backup/restore", json={}).status_code == 400
    assert c.post("/api/backup/restore", json={"path": "/nope.db"}).status_code == 400
    r = c.post("/api/backup/restore", json={"path": path})
    assert r.status_code == 200 and r.json()["watches"] >= 1

    exp = c.get("/api/backup/export")
    assert exp.status_code == 200
    assert exp.headers["content-type"].startswith("application/octet-stream")
