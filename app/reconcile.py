"""四端对账：片单 / 追更 / 夸克云端 / 本地磁盘 的差异检测。

纯函数、不写库：每次按需采集快照并算差异，差异永远等于「此刻的事实」。
铁律：**读不到一律标未知，绝不当成「缺失」**——只有能确证「确实没有」才报缺失。

- 云端：以最近一次巡检记下的快照为准（`runs.detail.cloud_units` / `cloud_state`）；
  `refresh_cloud=True`（「立即对账」）才实时读夸克目录。
- 本地：`downloads` 记录逐条 stat + 扫该追更本地目录一层，认领没记录的规范名文件。
- 片单：条目指向不存在的追更即「悬空」（`subscription.relink_orphans` 负责标记）。
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from . import db
from .downloader import local_dir_for_watch
from .episode import basename, canonical_file_name, is_archive, is_video, media_unit, parse_media

LOCAL_SCAN_LIMIT = 5000
AUTO_REPAIR_COOLDOWN = 6 * 3600      # 自动补齐的冷却：同一部剧 6 小时内不重复跑


@dataclass
class LocalSnapshot:
    known: bool = False                       # 本地下载根目录没配 → 未知（不报缺失）
    units: set[str] = field(default_factory=set)
    missing: list[dict] = field(default_factory=list)   # 记录 done 但文件不在
    extra: list[str] = field(default_factory=list)      # 目录里有、但没记录
    dir: str = ""


def _resolve(unit: str, aliases: dict[str, str]) -> str:
    seen: set[str] = set()
    while unit in aliases and unit not in seen:
        seen.add(unit)
        unit = aliases[unit]
    return unit


def _unit_of(path_or_name: str, kind: str, season: int, aliases: dict[str, str]) -> str:
    u = media_unit(kind, parse_media(path_or_name, season))
    return _resolve(u, aliases) if u else ""


def recognize_cloud_units(paths: list[str], *, title: str, year: str, kind: str, season: int,
                          aliases: dict[str, str], saved_units: dict[str, dict]) -> set[str]:
    """云端路径 → 单元集合。

    与 `watcher` 的认回规则保持一致：记录里的单元只有在它的文件（原名或统一命名后的
    规范名）**确实还在云端**时才认回——目录里命名解析不出来时靠它认回来，
    云端把文件删了就不认回（否则这些集永远不会被补转存）。
    """
    names = {basename(p) for p in paths}
    units = {u for u in (_unit_of(p, kind, season, aliases) for p in paths) if u}
    for unit, row in (saved_units or {}).items():
        u = _resolve(str(unit), aliases)
        if u in units:
            continue
        orig = basename(str(row.get("file_name") or ""))
        canon = canonical_file_name(title, year, u, orig or "x.mkv")
        if orig and (orig in names or canon in names):
            units.add(u)
    return units


def cloud_snapshot(watch_id: int) -> tuple[set[str] | None, str]:
    """最近一次巡检记下的云端快照：`(单元集合, 状态)`；没有快照 → `(None, "unknown")`。"""
    run = db.latest_run(watch_id)
    if not run:
        return None, "unknown"
    detail = run.get("detail") or {}
    if str(detail.get("cloud_state") or "") != "ok":
        return None, "unknown"
    return {str(u) for u in (detail.get("cloud_units") or [])}, "ok"


def live_cloud_snapshot(watch: dict) -> tuple[set[str] | None, str]:
    """实时读夸克目录（「立即对账」用）。读不到就标未知，不猜。"""
    from .quark import QuarkClient

    acct = db.get_account(include_cookie=True)
    if not acct.get("cookie") or not acct.get("bound"):
        return None, "unknown"
    try:
        client = QuarkClient(acct["cookie"])
        fid = (watch.get("target_fid") or "").strip() or (client.resolve_dir(watch["target_dir"]) or "")
        if not fid:
            return set(), "ok"                       # 目标目录还不存在 = 云端确实是空的
        paths, _ = client.list_paths_recursive(fid)
    except Exception:  # noqa: BLE001
        return None, "unknown"
    kind = "movie" if watch.get("kind") == "movie" else "tv"
    units = recognize_cloud_units(
        list(paths), title=str(watch.get("title") or ""), year=str(watch.get("year") or ""),
        kind=kind, season=int(watch.get("season") or 1),
        aliases=db.list_aliases(int(watch["id"])), saved_units=db.saved_units(int(watch["id"])))
    return units, "ok"


def local_snapshot(watch: dict, settings: dict) -> LocalSnapshot:
    root = (settings.get("download_root") or "").strip()
    if not root:
        return LocalSnapshot(known=False)
    local_dir = local_dir_for_watch(watch, settings) or root
    aliases = db.list_aliases(int(watch["id"]))
    kind = "movie" if watch.get("kind") == "movie" else "tv"
    season = int(watch.get("season") or 1)
    rows = db.list_downloads(watch_id=int(watch["id"]), limit=2000)
    recorded_paths = {str(r["local_path"] or "") for r in rows}
    units: set[str] = set()
    missing: list[dict] = []
    for r in rows:
        if r["status"] != "done":
            continue
        path = str(r["local_path"] or "")
        if not path:
            continue
        if os.path.exists(path):
            u = _unit_of(path, kind, season, aliases)
            if u:
                units.add(u)
        else:
            missing.append({"id": int(r["id"]), "unit": str(r.get("unit") or ""),
                            "file_name": str(r["file_name"]), "local_path": path})
    extra: list[str] = []
    if os.path.isdir(local_dir):
        try:
            names = sorted(os.listdir(local_dir))[:LOCAL_SCAN_LIMIT]
        except OSError:
            names = []
        for name in names:
            full = os.path.join(local_dir, name)
            if full in recorded_paths or not os.path.isfile(full):
                continue
            if not (is_video(name) or is_archive(name)):
                continue
            u = _unit_of(name, kind, season, aliases)
            if u and u not in units:
                units.add(u)
                extra.append(u)
    return LocalSnapshot(known=True, units=units, missing=missing, extra=extra, dir=local_dir)


def diff(recorded: set[str], cloud_units: set[str] | None, cloud_state: str,
         local: LocalSnapshot) -> dict:
    cloud_missing = (sorted(recorded - cloud_units)
                     if cloud_state == "ok" and cloud_units is not None else [])
    return {
        "cloud_state": cloud_state,
        "cloud_units": sorted(cloud_units) if cloud_units is not None else [],
        "recorded_units": sorted(recorded),
        "cloud_missing": cloud_missing,
        "local_state": "ok" if local.known else "unknown",
        "local_units": sorted(local.units),
        "local_missing": sorted({str(m["unit"]) for m in local.missing if m.get("unit")}),
        "local_missing_files": local.missing,
        "local_extra": sorted(local.extra),
        "local_dir": local.dir,
    }


def for_watch(watch: dict, settings: dict, refresh_cloud: bool = False) -> dict:
    recorded = {str(u) for u in db.saved_units(int(watch["id"]))}
    if refresh_cloud:
        cloud_units, cloud_state = live_cloud_snapshot(watch)
    else:
        cloud_units, cloud_state = cloud_snapshot(int(watch["id"]))
    out = diff(recorded, cloud_units, cloud_state, local_snapshot(watch, settings))
    out["has_diff"] = bool(out["cloud_missing"] or out["local_missing"])
    # 存量识别要给用户看：网盘里有多少个文件、其中多少认不出集号
    run = db.latest_run(int(watch["id"]))
    files = int(((run or {}).get("detail") or {}).get("existing_files") or 0)
    out["cloud_files"] = files
    out["unrecognized"] = max(0, files - len(out["cloud_units"])) if cloud_state == "ok" else 0
    return out


def plan_repair(watch: dict, settings: dict) -> dict:
    """这次要补什么：云端缺（重新找源存到网盘）与本地缺（重新下载）。"""
    r = for_watch(watch, settings)
    return {
        "cloud": bool(r["cloud_missing"]),
        "local": bool(r["local_missing"]),
        "cloud_missing": r["cloud_missing"],
        "local_missing": r["local_missing"],
        "cloud_state": r["cloud_state"],
        "local_state": r["local_state"],
    }


def auto_repair_due(now: float | None = None) -> list[dict]:
    """定时调用：挑出「有差异 + 开了自动补齐 + 冷却已过」的追更。

    只挑不改：真正执行在 main._repair_bg（要起巡检与下载队列）。
    """
    now = time.time() if now is None else now
    settings = db.get_settings()
    if not settings.get("auto_repair", True):
        return []
    out: list[dict] = []
    for w in db.list_watches():
        if not int(w.get("enabled") or 0):
            continue
        if not int(w.get("auto_repair", 1) or 0):
            continue
        if now - float(w.get("auto_repair_at") or 0) < AUTO_REPAIR_COOLDOWN:
            continue
        plan = plan_repair(w, settings)
        if plan["cloud"] or plan["local"]:
            out.append({"watch": w, "plan": plan})
    return out


def report(refresh_cloud: bool = False) -> dict:
    settings = db.get_settings()
    watches = []
    for w in db.list_watches():
        watches.append({"id": int(w["id"]), "title": w["title"],
                        **for_watch(w, settings, refresh_cloud=refresh_cloud)})
    alive = {int(w["id"]) for w in db.list_watches()}
    orphans = [{"id": int(i["id"]), "title": i["title"], "subject_id": i["subject_id"],
                "status": i["status"]}
               for i in db.list_watchlist()
               if i["status"] == "watch_deleted"
               or (i["status"] == "added" and int(i.get("watch_id") or 0) not in alive)]
    return {
        "watches": watches,
        "orphans": orphans,
        "summary": {
            "watches": len(watches),
            "with_diff": sum(1 for w in watches if w["has_diff"]),
            "cloud_missing": sum(len(w["cloud_missing"]) for w in watches),
            "local_missing": sum(len(w["local_missing"]) for w in watches),
            "cloud_unknown": sum(1 for w in watches if w["cloud_state"] != "ok"),
            "orphans": len(orphans),
        },
    }
