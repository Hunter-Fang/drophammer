"""访问鉴权：密码、会话、限速。

飞牛应用中心审核要求「所有业务 API 都要有身份验证」——本应用用自己的端口对外服务，
不经过统一网关，所以必须自带鉴权。
"""
from fastapi.testclient import TestClient

from app import auth, db
from app.main import app
from tests.conftest import TEST_PASSWORD

PW = TEST_PASSWORD


def _c() -> TestClient:
    return TestClient(app)


def test_setup_then_business_api_opens():
    c = _c()
    st = c.get("/api/auth/status").json()
    assert st["configured"] is False and st["authenticated"] is False
    assert c.get("/api/settings").status_code == 401          # 没设密码时业务接口也不放行

    r = c.post("/api/auth/setup", json={"password": PW})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert c.get("/api/settings").status_code == 200          # 带上会话就能访问
    st = c.get("/api/auth/status").json()
    assert st["configured"] is True and st["authenticated"] is True


def test_setup_only_once():
    c = _c()
    assert c.post("/api/auth/setup", json={"password": PW}).status_code == 200
    # 已经设过密码就不能再「初始化」——否则任何人都能改掉别人的密码
    c2 = _c()
    assert c2.post("/api/auth/setup", json={"password": "another-password"}).status_code == 403
    assert c2.get("/api/settings").status_code == 401


def test_setup_rejects_weak_password():
    c = _c()
    assert c.post("/api/auth/setup", json={"password": "123"}).status_code == 400
    assert c.get("/api/auth/status").json()["configured"] is False


def test_wrong_password_and_rate_limit():
    c = _c()
    c.post("/api/auth/setup", json={"password": PW})
    c2 = _c()
    for _ in range(4):
        assert c2.post("/api/auth/login", json={"password": "wrong-password"}).status_code == 401
    # 第 5 次开始锁定
    assert c2.post("/api/auth/login", json={"password": "wrong-password"}).status_code == 429
    # 锁定期间连正确密码也不放行
    assert c2.post("/api/auth/login", json={"password": PW}).status_code == 429
    auth.reset_rate_limit()
    assert c2.post("/api/auth/login", json={"password": PW}).status_code == 200


def test_login_before_setup_is_rejected():
    c = _c()
    assert c.post("/api/auth/login", json={"password": PW}).status_code == 400


def test_token_header_works_and_logout_invalidates():
    c = _c()
    c.post("/api/auth/setup", json={"password": PW})
    token = c.post("/api/auth/login", json={"password": PW}).headers["X-Auth-Token"]

    api = _c()                                   # 另一个客户端：只带令牌头
    assert api.get("/api/settings", headers={"X-Auth-Token": token}).status_code == 200
    assert api.get("/api/settings").status_code == 401

    assert c.post("/api/auth/logout").status_code == 200
    assert c.get("/api/settings").status_code == 401
    assert api.get("/api/settings", headers={"X-Auth-Token": token}).status_code == 401


def test_cookie_is_httponly():
    c = _c()
    r = c.post("/api/auth/setup", json={"password": PW})
    set_cookie = r.headers.get("set-cookie") or ""
    assert "httponly" in set_cookie.lower() and "samesite=lax" in set_cookie.lower()


def test_change_password_needs_current_and_kicks_other_sessions():
    c = _c()
    c.post("/api/auth/setup", json={"password": PW})
    other = _c()
    other.post("/api/auth/login", json={"password": PW})

    assert c.post("/api/auth/password", json={"current": "wrong", "new": "new-password-1"}).status_code == 401
    assert c.post("/api/auth/password", json={"current": PW, "new": "123"}).status_code == 400
    r = c.post("/api/auth/password", json={"current": PW, "new": "new-password-1"})
    assert r.status_code == 200 and r.json()["kicked"] >= 1
    assert other.get("/api/settings").status_code == 401        # 别的会话被踢
    assert c.get("/api/settings").status_code == 200           # 自己还在
    assert _c().post("/api/auth/login", json={"password": PW}).status_code == 401
    assert _c().post("/api/auth/login", json={"password": "new-password-1"}).status_code == 200


def test_expired_session_is_rejected():
    c = _c()
    c.post("/api/auth/setup", json={"password": PW})
    c.post("/api/auth/login", json={"password": PW})
    with db.connect() as conn:
        conn.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert c.get("/api/settings").status_code == 401


def test_secrets_are_never_stored_in_plain_text():
    c = _c()
    c.post("/api/auth/setup", json={"password": PW})
    token = c.post("/api/auth/login", json={"password": PW}).headers["X-Auth-Token"]
    stored = db.get_password_hash()
    assert PW not in stored and stored.startswith("pbkdf2_sha256$")
    assert auth.verify_password(PW, stored) is True
    assert auth.verify_password("wrong", stored) is False
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM sessions").fetchall()]
    assert rows and all(token not in r["token_hash"] for r in rows)
