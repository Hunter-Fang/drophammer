import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在 import app.* 之前设置
os.environ.setdefault("DROPHAMMER_SCHEDULER", "0")
os.environ.setdefault("DROPHAMMER_DATA_DIR", tempfile.mkdtemp(prefix="drophammer-test-"))
os.environ.setdefault("DROPHAMMER_LOCAL_ROOTS", "")
# 测试不许打真实网络：巡检时按豆瓣 ID 补齐别名/集数/时长的那一步关掉
os.environ.setdefault("DROPHAMMER_DOUBAN_ENRICH", "0")

import pytest  # noqa: E402

from app import auth  # noqa: E402
from app import main as _main  # noqa: E402
from app import db  # noqa: E402
from app import downloader as _downloader  # noqa: E402

TEST_PASSWORD = "test-password-123"


def login_client(app):
    """返回一个已登录的 TestClient（没设过密码就先初始化）。"""
    from fastapi.testclient import TestClient

    c = TestClient(app)
    path = "/api/auth/login" if db.get_password_hash() else "/api/auth/setup"
    r = c.post(path, json={"password": TEST_PASSWORD})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture(autouse=True)
def clean_db():
    db.init_db()
    with db.connect() as conn:
        for t in ("watches", "saved_items", "runs", "url_cache", "downloads", "logs", "sessions",
                  "unit_aliases", "douban_subscriptions", "douban_watchlist"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM settings")
        conn.execute("UPDATE auth SET password_hash='', updated_at='' WHERE id=1")
        conn.execute(
            "UPDATE account SET cookie='', nickname='', uid='', bound_at='', last_check_at='', "
            "status='unbound', status_message='' WHERE id=1"
        )
    # 全局限速器是模块级状态：某个用例改了限速会污染后面的下载用例，必须复位
    _downloader._rate_gate.set_mbps(0)
    # 登录限速、404 日志节流同样是模块级状态
    auth.reset_rate_limit()
    _main._404_seen.clear()
    # 清库是绕过 db 的写接口做的，设置缓存与连接都要作废
    db.invalidate_caches()
    yield
