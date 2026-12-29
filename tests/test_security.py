"""安全防护：访问鉴权、跨站写保护、路径探测收敛、响应头、数据文件权限。"""
import os
import stat

from fastapi.testclient import TestClient

from app import config, db
from app.main import app
from tests.conftest import login_client


def _client() -> TestClient:
    """已登录的客户端：业务接口都要凭证。"""
    return login_client(app)


def test_business_api_requires_login():
    """飞牛应用中心审核要求：没有有效会话，业务接口一律 401。"""
    c = TestClient(app)
    for path in ("/api/status", "/api/watches", "/api/settings", "/api/logs",
                 "/api/downloads", "/api/backup/status", "/api/runs"):
        assert c.get(path).status_code == 401, path
    for path, body in (("/api/watches", {"title": "x", "target_dir": "/x"}),
                       ("/api/settings", {"search_pages": 3}),
                       ("/api/logs/clear", None),
                       ("/api/downloads/clear", None),
                       ("/api/backup/run", None)):
        r = c.post(path, json=body) if body is not None else c.post(path)
        assert r.status_code == 401, path
    # 免鉴权的只有首页、存活探针与鉴权自身
    assert c.get("/").status_code == 200
    assert c.get("/api/health").json() == {"ok": True}
    st = c.get("/api/auth/status").json()
    assert st["configured"] is False and st["authenticated"] is False


# 跨站写保护只作用于「浏览器能不经预检就跨站发出」的请求：没有请求体、没有 JSON 头的 POST。
# 带 JSON 体的写操作浏览器必须先发 CORS 预检，本项目不返回 CORS 头，预检必然失败，
# 所以它们本来就不可能被跨站发出——也不再查 Origin（否则会误伤飞牛 APP 的外网中继）。
SIMPLE = "/api/logs/clear"          # 无请求体的 POST


def test_cross_site_simple_post_rejected():
    """无请求体的 POST（浏览器可跨站直发）来自另一个主机时要拦。"""
    c = _client()
    assert c.post(SIMPLE, headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.post(SIMPLE, headers={"Origin": "http://testserver"}).status_code == 200


def test_json_writes_are_not_blocked_by_origin():
    """带 JSON 体的写操作由 CORS 预检兜底，不再查 Origin——中继/网关场景不会被误伤。"""
    c = _client()
    r = c.put("/api/settings", json={"search_pages": 3}, headers={"Origin": "https://relay.example.com"})
    assert r.status_code == 200
    r2 = c.post("/api/watches", json={"title": "x", "target_dir": "/x"},
                headers={"Origin": "https://relay.example.com"})
    assert r2.status_code == 200


def test_custom_header_makes_request_non_simple():
    """带自定义头的请求会触发预检，同样不在保护范围内。"""
    c = _client()
    assert c.post(SIMPLE, headers={"Origin": "http://evil.example",
                                   "X-Requested-With": "fetch"}).status_code == 200


def test_gateway_and_proxy_shapes_allowed():
    """飞牛网关/中转/WebView 的常见形态不能被误判成跨站。"""
    c = _client()
    post = lambda **h: c.post(SIMPLE, headers=h).status_code  # noqa: E731
    assert post(Origin="http://testserver:5666") == 200
    assert post(Origin="https://nas.example.com", **{"X-Forwarded-Host": "nas.example.com"}) == 200
    assert post(Origin="https://nas.example.com",
                Forwarded='for=1.2.3.4;host="nas.example.com";proto=https') == 200
    assert post(Origin="null") == 200
    assert post(**{"Sec-Fetch-Site": "cross-site"}) == 200


def test_rejected_request_is_logged():
    """被拒的请求要留下可诊断的日志（Origin / Host / 路径）。"""
    c = _client()
    c.post(SIMPLE, headers={"Origin": "http://evil.example"})
    rows = db.list_logs(limit=5)
    hit = [r for r in rows if r["title"] == "拒绝跨站写请求"]
    assert hit and "evil.example" in hit[0]["detail"] and SIMPLE in hit[0]["detail"]


def test_csrf_can_be_disabled(monkeypatch):
    monkeypatch.setattr(config, "CSRF_ENABLED", False)
    c = _client()
    assert c.post(SIMPLE, headers={"Origin": "http://evil.example"}).status_code == 200


def test_csrf_can_be_disabled_from_settings():
    """设置里关掉跨站写保护后放行（被中继误伤时的逃生舱）。"""
    c = _client()
    assert c.post(SIMPLE, headers={"Origin": "http://evil.example"}).status_code == 403
    c.put("/api/settings", json={"csrf_protect": False})
    assert c.post(SIMPLE, headers={"Origin": "http://evil.example"}).status_code == 200


def test_fs_check_does_not_probe_outside_roots(tmp_path, monkeypatch):
    c = _client()
    root = tmp_path / "vol1"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("DROPHAMMER_LOCAL_ROOTS", str(root))
    monkeypatch.delenv("TRIM_DATA_ACCESSIBLE_PATHS", raising=False)
    monkeypatch.delenv("TRIM_DATA_SHARE_PATHS", raising=False)

    bad = c.post("/api/fs/check", json={"path": str(outside)}).json()
    assert bad["authorized"] is False and bad["exists"] is False and bad["free"] == 0
    ok = c.post("/api/fs/check", json={"path": str(root)}).json()
    assert ok["authorized"] is True and ok["exists"] is True


def test_security_headers():
    c = _client()
    for path in ("/", "/api/status"):
        r = c.get(path)
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("referrer-policy") == "same-origin"
        assert r.headers.get("cache-control") == "no-store"


def test_data_files_are_private():
    db.init_db()
    mode = stat.S_IMODE(os.stat(config.DB_PATH).st_mode)
    assert mode & 0o077 == 0, oct(mode)
    dmode = stat.S_IMODE(os.stat(config.DATA_DIR).st_mode)
    assert dmode & 0o077 == 0, oct(dmode)
