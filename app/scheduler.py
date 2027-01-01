"""后台调度线程：每隔 SCHEDULER_TICK 扫一遍到期的订阅，串行执行巡检。"""
from __future__ import annotations

import threading
import traceback

from . import config, db, subscription
from .watcher import BusyError, Watcher


class Scheduler:
    def __init__(self, watcher: Watcher) -> None:
        self.watcher = watcher
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_tick_at = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="drophammer-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        # 启动后稍等，避免和进程启动争抢
        self._stop.wait(5)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            self._stop.wait(config.SCHEDULER_TICK)

    def tick(self) -> None:
        # 豆瓣片单同步与追更巡检互不阻塞：片单同步自己带冷却与退避
        try:
            subscription.sync_due()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        # 自动补齐：有差异 + 开了开关 + 冷却已过的追更（网盘缺→重新找源存网盘；本地缺→重新下载）
        try:
            from . import reconcile, repair
            for item in reconcile.auto_repair_due():
                if self._stop.is_set() or self.watcher.is_busy():
                    break
                w, plan = item["watch"], item["plan"]
                try:
                    repair.start_repair(self.watcher, int(w["id"]), cloud=plan["cloud"],
                                        local=plan["local"], auto=True)
                    db.add_log("system", "info", f"自动补齐：{w['title']}",
                               f"网盘缺 {len(plan['cloud_missing'])} 集 · 本地缺 {len(plan['local_missing'])} 集")
                except RuntimeError:
                    break
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        if self.watcher.is_busy():
            return
        for w in db.due_watches():
            if self._stop.is_set() or self.watcher.is_busy():
                break
            try:
                # auto_save 关：到点只"查"不"存"，把结果留在追更卡片上等用户确认
                self.watcher.run_watch(w["id"], dry_run=not bool(w["auto_save"]), trigger="schedule")
            except BusyError:
                break
            except Exception:  # noqa: BLE001
                traceback.print_exc()
