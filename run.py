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

    配了就只监听 socket（不占 TCP 端口，外部扫不到）；没配才退回 TCP 端口。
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
    if config.GATEWAY_SOCKET and not uds:
        # 声明了网关 socket 却定位不到目录：退回 TCP 会让网关直接 404，必须显式失败
        print("[启动失败] 已声明网关 socket（%s），但拿不到 TRIM_APPDEST，无法定位 socket 路径。"
              % config.GATEWAY_SOCKET, flush=True)
        sys.exit(1)
    if uds:
        parent = os.path.dirname(uds) or "."
        try:
            os.makedirs(parent, exist_ok=True)
            if os.path.exists(uds):
                os.remove(uds)          # 上次异常退出留下的死 socket
        except OSError as e:
            print(f"[启动失败] 无法准备 socket 目录 {parent}：{e}", flush=True)
            sys.exit(1)
        if not os.access(parent, os.W_OK):
            print(f"[启动失败] 应用用户对 {parent} 没有写权限，创建不了 socket（网关会 404）。", flush=True)
            sys.exit(1)
        # 网关可能以别的用户身份连接：socket 权限放开到 0777
        os.umask(0)
        print(f"[启动] 监听网关 socket：{uds}", flush=True)
        try:
            uvicorn.run("app.main:app", uds=uds, log_level="info")
        except OSError as e:
            print(f"[启动失败] 监听 {uds} 失败：{e}", flush=True)
            sys.exit(1)
    else:
        print(f"[启动] 未声明网关 socket，退回 TCP {config.HOST}:{config.PORT}", flush=True)
        uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, log_level="info")
