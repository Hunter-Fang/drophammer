"""四端对账：本地缺失 / 本地多出 / 云端缺失 / 云端未知 / 片单悬空 / 读不到不算缺失。"""
from pathlib import Path

from app import db, reconcile


def _watch(**kw):
    data = {"title": "新聊斋", "douban_id": "36678425", "year": "2026", "kind": "tv",
            "keywords": "新聊斋", "target_dir": "/自动追更/新聊斋 (2026)"}
    data.update(kw)
    return db.create_watch(data)


def _settings(tmp_path: Path) -> dict:
    db.update_settings({"download_root": str(tmp_path), "library_root": "/自动追更"})
    return db.get_settings()


def _done(wid: int, unit: str, path: Path, size: int = 100) -> dict:
    row, _ = db.upsert_download(wid, unit, path.name, f"fid-{unit}", size, str(path))
    db.update_download(int(row["id"]), status="done", downloaded=size)
    return row


def _run(wid: int, cloud_units: list[str], state: str = "ok") -> int:
    rid = db.create_run(wid, "manual", dry_run=False)
    db.finish_run(rid, "ok", "测试", {"cloud_units": cloud_units, "cloud_state": state,
                                     "recorded_units": cloud_units})
    return rid


def test_local_missing_when_file_deleted(tmp_path):
    w = _watch()
    _settings(tmp_path)
    keep = tmp_path / "新聊斋 (2026)" / "新聊斋 (2026) S01E01.mkv"
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.write_bytes(b"x" * 100)
    gone = tmp_path / "新聊斋 (2026)" / "新聊斋 (2026) S01E02.mkv"
    _done(int(w["id"]), "S01E01", keep)
    _done(int(w["id"]), "S01E02", gone)          # 文件不存在
    r = reconcile.for_watch(w, db.get_settings())
    assert r["local_state"] == "ok"
    assert r["local_missing"] == ["S01E02"]
    assert r["local_units"] == ["S01E01"]
    assert r["has_diff"] is True
    assert len(r["local_missing_files"]) == 1
    assert r["local_missing_files"][0]["unit"] == "S01E02"


def test_local_extra_is_recognised(tmp_path):
    """目录里有规范名文件、但没有下载记录：认领（计入本地、不重下）。"""
    w = _watch()
    _settings(tmp_path)
    d = tmp_path / "新聊斋 (2026)"
    d.mkdir(parents=True, exist_ok=True)
    (d / "新聊斋 (2026) S01E07.mkv").write_bytes(b"x")
    (d / "说明.txt").write_text("不是视频")            # 非视频不算
    (d / "新聊斋 (2026) S01E08.mkv").mkdir()           # 目录不算
    r = reconcile.for_watch(w, db.get_settings())
    assert r["local_extra"] == ["S01E07"]
    assert r["local_units"] == ["S01E07"]
    assert r["local_missing"] == []


def test_local_unknown_without_download_root():
    """没配本地下载根目录：标未知，不报缺失。"""
    w = _watch()
    db.update_settings({"download_root": ""})
    r = reconcile.for_watch(w, db.get_settings())
    assert r["local_state"] == "unknown"
    assert r["local_missing"] == []
    assert r["local_units"] == []


def test_cloud_unknown_without_any_run():
    """还没有巡检记录：云端未知，不报缺失。"""
    w = _watch()
    db.upsert_saved_item(int(w["id"]), "S01E01", 1, 1, "S01E01.mkv", "u", "t", 0, 1)
    r = reconcile.for_watch(w, db.get_settings())
    assert r["cloud_state"] == "unknown"
    assert r["cloud_missing"] == []
    assert r["recorded_units"] == ["S01E01"]


def test_cloud_unknown_never_reports_missing():
    """巡检时读不到云端（cloud_state=unknown）：即使记录里有集也不报缺失。"""
    w = _watch()
    db.upsert_saved_item(int(w["id"]), "S01E01", 1, 1, "S01E01.mkv", "u", "t", 0, 1)
    _run(int(w["id"]), [], state="unknown")
    r = reconcile.for_watch(w, db.get_settings())
    assert r["cloud_state"] == "unknown"
    assert r["cloud_missing"] == []


def test_cloud_missing_when_snapshot_lacks_unit():
    """记录里有、云端快照里没有：报云端缺失。"""
    w = _watch()
    for n in (1, 2, 3):
        db.upsert_saved_item(int(w["id"]), f"S01E{n:02d}", 1, n, f"S01E{n:02d}.mkv", "u", "t", 0, 1)
    _run(int(w["id"]), ["S01E01"])
    r = reconcile.for_watch(w, db.get_settings())
    assert r["cloud_state"] == "ok"
    assert r["cloud_missing"] == ["S01E02", "S01E03"]
    assert r["has_diff"] is True


def test_report_summary_and_orphans(tmp_path):
    w = _watch()
    _settings(tmp_path)
    db.upsert_saved_item(int(w["id"]), "S01E01", 1, 1, "S01E01.mkv", "u", "t", 0, 1)
    _run(int(w["id"]), [])                       # 云端一个都没有
    gone = tmp_path / "新聊斋 (2026)" / "新聊斋 (2026) S01E01.mkv"
    gone.parent.mkdir(parents=True, exist_ok=True)
    _done(int(w["id"]), "S01E01", gone)          # 本地也没有
    sub = db.create_subscription({"user_id": "1", "nickname": "t"})
    db.upsert_watchlist_item(int(sub["id"]), {"subject_id": "9", "title": "孤儿片", "year": "2026"},
                             status="watch_deleted")
    rep = reconcile.report()
    assert rep["summary"]["watches"] == 1
    assert rep["summary"]["with_diff"] == 1
    assert rep["summary"]["cloud_missing"] == 1
    assert rep["summary"]["local_missing"] == 1
    assert rep["summary"]["orphans"] == 1
    assert rep["orphans"][0]["title"] == "孤儿片"


def test_recognize_cloud_units_keeps_recorded_file_only_when_present():
    """认回规则：记录文件还在云端（哪怕命名解析不出单元）→ 认回；不在了 → 不认回。"""
    saved = {"S01E01": {"file_name": "01.mp4"}, "S01E02": {"file_name": "02.mp4"}}
    units = reconcile.recognize_cloud_units(
        ["01.mp4"], title="新聊斋", year="2026", kind="tv", season=1, aliases={}, saved_units=saved)
    assert units == {"S01E01"}


def test_recognize_cloud_units_matches_canonical_name():
    """转存后统一命名过：云端只剩规范名也能认回。"""
    saved = {"S01E03": {"file_name": "03.mp4"}}
    units = reconcile.recognize_cloud_units(
        ["Season 01/新聊斋 (2026) S01E03.mp4"], title="新聊斋", year="2026", kind="tv", season=1,
        aliases={}, saved_units=saved)
    assert units == {"S01E03"}


def test_plan_repair_reports_both_sides(tmp_path):
    w = _watch()
    _settings(tmp_path)
    for n in (1, 2):
        db.upsert_saved_item(int(w["id"]), f"S01E{n:02d}", 1, n, f"S01E{n:02d}.mkv", "u", "t", 0, 1)
    _run(int(w["id"]), ["S01E01"])                    # 网盘只剩第 1 集
    gone = tmp_path / "新聊斋 (2026)" / "新聊斋 (2026) S01E02.mkv"
    gone.parent.mkdir(parents=True, exist_ok=True)
    _done(int(w["id"]), "S01E02", gone)               # 本地也没有
    plan = reconcile.plan_repair(w, db.get_settings())
    assert plan["cloud"] is True and plan["local"] is True
    assert plan["cloud_missing"] == ["S01E02"] and plan["local_missing"] == ["S01E02"]


def test_auto_repair_due_respects_switches_and_cooldown(tmp_path):
    import time
    w = _watch()
    _settings(tmp_path)
    db.upsert_saved_item(int(w["id"]), "S01E01", 1, 1, "S01E01.mkv", "u", "t", 0, 1)
    _run(int(w["id"]), [])                            # 网盘一个都没有 → 有差异
    assert reconcile.auto_repair_due() and reconcile.auto_repair_due()[0]["watch"]["id"] == w["id"]

    db.update_watch(int(w["id"]), {"auto_repair": 0})  # 这部关掉
    assert reconcile.auto_repair_due() == []
    db.update_watch(int(w["id"]), {"auto_repair": 1})

    db.update_settings({"auto_repair": False})          # 全局关掉
    assert reconcile.auto_repair_due() == []
    db.update_settings({"auto_repair": True})

    db.update_watch(int(w["id"]), {"auto_repair_at": time.time()})   # 冷却中
    assert reconcile.auto_repair_due() == []
    db.update_watch(int(w["id"]), {"auto_repair_at": 0})
    assert reconcile.auto_repair_due()
