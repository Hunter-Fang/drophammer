"""不依赖登录的安全防护：跨站写保护、路径探测收敛、响应头、数据文件权限。

本项目没有登录鉴权（访问控制交给飞牛 fnOS 自身的域名/账号体系），
所以这里测的都是「不需要登录也成立」的防护。
"""
import os
import stat

from fastapi.testclient import TestClient

from app import config, db
from app.main import app


def _client() -> TestClient:
    return TestClient(app)


def test_api_needs_no_login():
    """设计上就是开箱即用：接口不要求任何凭证。"""
    c = _client()
    assert c.get("/api/status").status_code == 200
    assert c.get("/api/watches").status_code == 200
    assert c.get("/api/settings").status_code == 200
    # 登录鉴权由飞牛 fnOS 负责，本项目不提供任何登录接口
    assert c.get("/api/auth/status").status_code == 404
    assert c.post("/api/auth/login", json={"password": "x"}).status_code == 404


def test_cross_site_write_rejected():
    """只有能明确看出「来源是另一个主机」才拒绝。"""
    c = _client()
    assert c.put("/api/settings", json={"search_pages": 3},
                 headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.put("/api/settings", json={"search_pages": 3},
                 headers={"Origin": "http://testserver"}).status_code == 200


def test_gateway_and_proxy_shapes_allowed():
    """飞牛网关/中转/WebView 的常见形态不能被误判成跨站。"""
    c = _client()
    put = lambda **h: c.put("/api/settings", json={"search_pages": 3}, headers=h).status_code  # noqa: E731
    # 网关端口与后端端口不同：同主机，不算跨站
    assert put(Origin="http://testserver:5666") == 200
    # 反代改写了 Host：X-Forwarded-Host / Forwarded 才是真实主机
    assert put(Origin="https://nas.example.com",
               **{"X-Forwarded-Host": "nas.example.com"}) == 200
    assert put(Origin="https://nas.example.com",
               Forwarded='for=1.2.3.4;host="nas.example.com";proto=https') == 200
    # WebView / 沙箱 iframe 发 Origin: null：无法判定，不拦
    assert put(Origin="null") == 200
    # 没有 Origin、只有 Sec-Fetch-Site：判不出来源主机，不拦
    assert put(**{"Sec-Fetch-Site": "cross-site"}) == 200


def test_rejected_request_is_logged():
    """被拒的请求要留下可诊断的日志（Origin / Host / 路径）。"""
    c = _client()
    c.put("/api/settings", json={"search_pages": 3}, headers={"Origin": "http://evil.example"})
    rows = db.list_logs(limit=5)
    hit = [r for r in rows if r["title"] == "拒绝跨站写请求"]
    assert hit and "evil.example" in hit[0]["detail"] and "/api/settings" in hit[0]["detail"]


def test_csrf_can_be_disabled(monkeypatch):
    monkeypatch.setattr(config, "CSRF_ENABLED", False)
    c = _client()
    assert c.put("/api/settings", json={"search_pages": 3},
                 headers={"Origin": "http://evil.example"}).status_code == 200


def test_trusted_origin_allowed(monkeypatch):
    """反代场景：显式信任的来源（域名:端口）放行写操作。"""
    monkeypatch.setattr(config, "TRUSTED_ORIGINS", {"nas.example.com"})
    c = _client()
    assert c.put("/api/settings", json={"search_pages": 3},
                 headers={"Origin": "https://nas.example.com"}).status_code == 200
    assert c.put("/api/settings", json={"search_pages": 3},
                 headers={"Origin": "https://evil.example"}).status_code == 403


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
