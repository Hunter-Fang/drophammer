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

import os  # noqa: E402

import uvicorn  # noqa: E402

from app import config  # noqa: E402


def gateway_socket_path() -> str:
    """飞牛统一网关的 Unix Socket 路径：${TRIM_APPDEST}/<gatewaySocket>。

    配了就只监听 socket（不占 TCP 端口，外部扫不到）；没配就退回 TCP 端口。
    """
    name = (config.GATEWAY_SOCKET or "").strip()
    if not name:
        return ""
    if os.path.isabs(name):
        return name
    dest = os.environ.get("TRIM_APPDEST") or ""
    return os.path.join(dest, name) if dest else ""


if __name__ == "__main__":
    uds = gateway_socket_path()
    if uds:
        os.makedirs(os.path.dirname(uds) or ".", exist_ok=True)
        if os.path.exists(uds):
            os.remove(uds)          # 上次异常退出留下的死 socket
        uvicorn.run("app.main:app", uds=uds, log_level="info")
    else:
        uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, log_level="info")
