import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在 import app.* 之前设置
os.environ.setdefault("ZHUIGENG_SCHEDULER", "0")
os.environ.setdefault("ZHUIGENG_DATA_DIR", tempfile.mkdtemp(prefix="zhuigeng-test-"))

import pytest  # noqa: E402

from app import db  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    db.init_db()
    with db.connect() as conn:
        for t in ("watches", "saved_items", "runs", "url_cache"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("DELETE FROM settings")
        conn.execute(
            "UPDATE account SET cookie='', nickname='', uid='', bound_at='', last_check_at='', "
            "status='unbound', status_message='' WHERE id=1"
        )
    yield
