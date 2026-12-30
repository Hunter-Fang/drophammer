"""飞牛统一网关接入：网关身份、路径前缀、管理员权限、端口不信任伪造头。"""
import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app

ADMIN = {"X-Trim-Userid": "1000", "X-Trim-Isadmin": "true", "X-Trim-Username": "admin"}
USER = {"X-Trim-Userid": "1001", "X-Trim-Isadmin": "false", "X-Trim-Username": "kid"}


@pytest.fixture
def gateway(monkeypatch):
    """模拟「请求从网关 socket 进来」：允许信任 X-Trim-* 头。"""
    monkeypatch.setattr(config, "TRUST_GATEWAY_HEADERS", True)


def test_gateway_identity_replaces_password(gateway):
    c = TestClient(app)
    st = c.get("/api/auth/status", headers=ADMIN).json()
    assert st["authenticated"] is True and st["is_admin"] is True
    assert st["source"] == "gateway" and st["username"] == "admin"
    # 不用设任何访问密码，业务接口直接可用
    assert c.get("/api/settings", headers=ADMIN).status_code == 200
    assert c.get("/api/watches", headers=USER).status_code == 200


def test_no_gateway_identity_is_401(gateway):
    c = TestClient(app)
    assert c.get("/api/settings").status_code == 401
    assert c.get("/api/settings", headers={"X-Trim-Userid": ""}).status_code == 401


def test_headers_are_not_trusted_on_tcp_port():
    """默认不信任：TCP 端口上任何人都能伪造 X-Trim-*，必须当没带一样处理。"""
    c = TestClient(app)
    assert c.get("/api/settings", headers=ADMIN).status_code == 401
    assert c.get("/api/auth/status", headers=ADMIN).json()["authenticated"] is False


def test_gateway_only_mode_ignores_password(monkeypatch, gateway):
    monkeypatch.setattr(config, "AUTH_MODE", "gateway")
    c = TestClient(app)
    assert c.post("/api/auth/setup", json={"password": "test-password-123"}).status_code == 200
    # 密码会话在 gateway 模式下不认
    assert c.get("/api/settings").status_code == 401
    assert c.get("/api/settings", headers=ADMIN).status_code == 200


def test_high_risk_actions_require_admin(gateway):
    c = TestClient(app)
    w = c.post("/api/watches", json={"title": "某剧", "target_dir": "/x"}, headers=ADMIN).json()
    # 普通用户：查看可以，删除/重置不行
    assert c.get(f"/api/watches/{w['id']}", headers=USER).status_code == 200
    assert c.delete(f"/api/watches/{w['id']}?scope=record", headers=USER).status_code == 403
    assert c.post(f"/api/watches/{w['id']}/reset?scope=record", headers=USER).status_code == 403
    assert c.post("/api/backup/restore", json={"path": "/x"}, headers=USER).status_code == 403
    # 管理员可以
    assert c.post(f"/api/watches/{w['id']}/reset?scope=record", headers=ADMIN).status_code == 200
    assert c.delete(f"/api/watches/{w['id']}?scope=record", headers=ADMIN).status_code == 200


def test_gateway_prefix_is_stripped(gateway):
    """网关转发时带公开前缀：剥掉前缀后与直连完全一致。"""
    c = TestClient(app)
    prefix = config.GATEWAY_PREFIX
    assert c.get(f"{prefix}/api/health").json() == {"ok": True}
    assert c.get(f"{prefix}/").status_code == 200
    assert c.get(f"{prefix}/api/settings", headers=ADMIN).status_code == 200


def test_admin_rules_cover_the_dangerous_endpoints():
    from app.main import _needs_admin
    for method, path in (("DELETE", "/api/watches/3"), ("POST", "/api/watches/3/reset"),
                         ("POST", "/api/backup/restore"), ("POST", "/api/quark/unbind"),
                         ("POST", "/api/logs/clear"), ("POST", "/api/auth/password")):
        assert _needs_admin(method, path), (method, path)
    # 日常操作不需要管理员
    for method, path in (("GET", "/api/watches"), ("POST", "/api/watches"),
                         ("POST", "/api/watches/3/run"), ("POST", "/api/downloads/clear")):
        assert not _needs_admin(method, path), (method, path)


def test_any_app_prefix_is_stripped(gateway):
    """网关实际转发的前缀可能和声明的不一样：只要以 /app/ 开头就逐段剥到能路由为止。"""
    c = TestClient(app)
    for p in ("/app/drophammer/api/health",
              "/app/com.drophammer.app/api/health",
              "/app/com.drophammer.app/v2/api/health"):
        assert c.get(p).json() == {"ok": True}, p
    assert c.get("/app/com.drophammer.app/").status_code == 200
    assert c.get("/app/com.drophammer.app/index.html").status_code == 200
    assert c.get("/app/com.drophammer.app/api/settings", headers=ADMIN).status_code == 200
    # 页面路径一律回落到单页应用入口，不会整页 Not Found
    assert c.get("/app/com.drophammer.app/some/deep/link").status_code == 200
    # 未知接口仍然是 404
    assert c.get("/app/com.drophammer.app/api/nope", headers=ADMIN).status_code == 404


def test_unknown_paths_are_logged_for_diagnosis(gateway):
    """404 会写进应用日志：网关/前缀没配对时能直接看出应用收到了什么路径。"""
    from app import db
    c = TestClient(app)
    assert c.get("/app/com.drophammer.app/api/nope", headers=ADMIN).status_code == 404
    rows = [r for r in db.list_logs(limit=20) if r["title"] == "收到无法路由的请求"]
    assert rows and "/api/nope" in rows[0]["detail"]


def test_vendor_assets_survive_the_gateway_prefix(gateway):
    """网关下的第三方库必须原样路由：回落到首页会让 ECharts/anime/Motion 全部加载失败。"""
    c = TestClient(app)
    prefix = config.GATEWAY_PREFIX
    for p in (f"{prefix}/vendor/echarts.min.js",
              "/app/com.drophammer.app/vendor/echarts.min.js",
              "/app/com.drophammer.app/v2/vendor/anime.umd.min.js"):
        r = c.get(p)
        assert r.status_code == 200, p
        assert "javascript" in r.headers["content-type"], p
        assert not r.text.lstrip().startswith("<!DOCTYPE"), p
    # 首页与 index.html 仍然是单页应用入口
    assert c.get(f"{prefix}/index.html").status_code == 200
    assert c.get(f"{prefix}/some/deep/link").status_code == 200
