"""本地 / Docker / FPK 启动入口：python run.py

    python run.py                     启动服务
    python run.py --selftest          只做导入自检（不监听端口），启动脚本用它提前暴露缺依赖/导入错误
    python run.py --backup            立即打一份数据快照（卸载 / 升级钩子会调用）
"""
from __future__ import annotations

import logging
import sys


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def selftest() -> int:
    try:
        import importlib

        importlib.import_module("app.main")
        from app import config
        print(f"selftest ok: app={config.APP_NAME} version={config.APP_VERSION} "
              f"python={sys.version.split()[0]}")
        return 0
    except Exception:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        return 1


def run_backup() -> int:
    from app import backup, db

    db.init_db()
    for m in backup.run_backup()["made"]:
        print(f"{m['kind']}: {m.get('path') or m.get('error') or m.get('skipped')}")
    return 0


if "--selftest" in sys.argv:
    sys.exit(selftest())

if "--backup" in sys.argv:
    sys.exit(run_backup())


_setup_logging()

import uvicorn  # noqa: E402

from app import config  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, log_level="info")
