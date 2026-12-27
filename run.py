"""本地 / Docker / FPK 启动入口：python run.py

    python run.py             启动服务
    python run.py --selftest  只做导入自检（不监听端口），启动脚本用它提前暴露缺依赖/导入错误
"""
from __future__ import annotations

import sys


def selftest() -> int:
    try:
        import app.main  # noqa: F401
        from app import config
        print(f"selftest ok: version={config.APP_VERSION} python={sys.version.split()[0]}")
        return 0
    except Exception:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        return 1


if "--selftest" in sys.argv:
    sys.exit(selftest())

import uvicorn  # noqa: E402

from app import config  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, log_level="info")
