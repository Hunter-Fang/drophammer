"""补齐：网盘缺 → 重新找源存到网盘；本地缺 → 重新下载。

铁律：**「已看 / 起始集」里的集一律不补**——
云端走巡检（planner 已按已看过滤），本地走 `downloader.requeue_missing`（也已按已看过滤）。
自动补齐与手动补齐走同一条执行体，只是触发方式与日志措辞不同。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from . import db


def _log_requeued(watch_id: int, n: int, auto: bool) -> None:
    if n:
        db.add_log("download", "info", "自动补齐：重新下载" if auto else "补齐：重新下载",
                   f"追更 #{watch_id} · {n} 个")


def run_repair(watcher, watch_id: int, *, cloud: bool, local: bool, auto: bool,
               run_id: int | None = None) -> int:
    """同步执行补齐（后台线程里跑）。返回重新排队下载的数量。"""
    from .downloader import downloader

    requeued = 0
    try:
        if cloud:
            if run_id is None:
                run_id = db.create_run(watch_id, "auto" if auto else "manual", False)
            watcher.run_watch(watch_id, dry_run=False, trigger="auto" if auto else "manual",
                              run_id=run_id)
        if local:
            requeued = downloader.requeue_missing(watch_id)
            _log_requeued(watch_id, requeued, auto)
    except Exception as e:  # noqa: BLE001
        db.add_log("system", "error", "自动补齐失败" if auto else "补齐失败",
                   f"追更 #{watch_id} · {e}")
    finally:
        # 记下这次补齐的时间：自动补齐有冷却，避免同一部剧反复请求网盘
        db.update_watch(watch_id, {"auto_repair_at": time.time()})
    return requeued


def start_repair(watcher, watch_id: int, *, cloud: bool, local: bool, auto: bool) -> dict[str, Any]:
    """入口：需要起巡检（云端缺）就放后台线程；纯本地补齐立即做完。"""
    if cloud:
        if watcher.is_busy():
            raise RuntimeError("正在处理别的追更，等它跑完再点")
        run_id = db.create_run(watch_id, "auto" if auto else "manual", False)
        threading.Thread(target=run_repair, args=(watcher, watch_id),
                         kwargs={"cloud": True, "local": local, "auto": auto, "run_id": run_id},
                         daemon=True).start()
        return {"ok": True, "requeued": 0, "run_started": True, "run_id": run_id}
    requeued = run_repair(watcher, watch_id, cloud=False, local=local, auto=auto)
    return {"ok": True, "requeued": requeued, "run_started": False, "run_id": None}
