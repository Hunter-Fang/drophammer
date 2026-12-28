"""夸克客户端里不依赖真实账号的部分：URL 解析、分享目录树遍历。"""
import pytest

from app.quark import QuarkClient, normalize_dir, parse_share_url


class _NoWait:
    def wait(self):
        return None


class _Resp:
    status_code = 200
    cookies = None

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _StubBase:
    def __init__(self):
        self.cookies = None

    def request(self, method, url, **kw):
        raise NotImplementedError


class StubHttp(_StubBase):
    """替代 QuarkClient._client（httpx.Client）：按 (pdir_fid, page) 返回分享目录详情。"""
    def __init__(self, pages):
        super().__init__()
        self.pages = pages
        self.calls = []

    def request(self, method, url, params=None, **kw):
        params = params or {}
        self.calls.append((url, params))
        key = (str(params.get("pdir_fid")), int(params.get("_page", 1)))
        return _Resp(self.pages.get(key, {"code": 0, "status": 200, "data": {"list": []}, "metadata": {"_total": 0}}))


class StubPayload(_StubBase):
    def __init__(self, payload):
        super().__init__()
        self.payload = payload

    def request(self, method, url, **kw):
        return _Resp(self.payload)


def _stub(c, client):
    c._client = client
    c._limiter = _NoWait()
    return c


def test_account_info_accepts_ok_code():
    """夸克 account/info 成功时 code 可能是字符串 "OK"（不是数字 0），不能误判成未登录。"""
    from app.quark import QuarkApiError

    c = _stub(QuarkClient("x=1"), StubPayload(
        {"status": 200, "code": "OK", "message": "ok", "data": {"nickname": "张三", "uid": "u-1"}}))
    info = c.account_info()
    assert info["nickname"] == "张三" and info["uid"] == "u-1"

    c2 = _stub(QuarkClient("x=1"), StubPayload({"status": 200, "code": "OK", "message": "未登录", "data": None}))
    with pytest.raises(QuarkApiError):
        c2.account_info()


def test_parse_share_url():
    assert parse_share_url("https://pan.quark.cn/s/c2c8044e601d") == ("c2c8044e601d", "")
    assert parse_share_url("https://pan.quark.cn/s/abcd1234?pwd=xyz9") == ("abcd1234", "xyz9")
    with pytest.raises(ValueError):
        parse_share_url("https://example.com/abc")
    with pytest.raises(ValueError):
        parse_share_url("")


def test_qr_url_matches_official_web_qr():
    """二维码内容必须与夸克 PC 扫码页 bundle 的拼法一致（client_id=386 + URL 编码的 uc_biz_str）。"""
    from app.quark import QR_CLIENT_ID, QR_URL_TMPL
    assert QR_CLIENT_ID == "386"
    assert QR_URL_TMPL.format(token="abc123") == (
        "https://su.quark.cn/4_eMHBJ?uc_param_str=&token=abc123&client_id=386"
        "&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400"
    )


def test_normalize_dir():
    assert normalize_dir("") == "/"
    assert normalize_dir("/") == "/"
    assert normalize_dir("影视/剧集/") == "/影视/剧集"
    assert normalize_dir("//影视//剧集//") == "/影视/剧集"
    assert normalize_dir("\\影视\\剧集") == "/影视/剧集"


def test_share_tree_nested_and_junk():
    pages = {
        ("0", 1): {"code": 0, "status": 200, "metadata": {"_total": 2}, "data": {"list": [
            {"fid": "dirA", "file_name": "剧名（2026）", "dir": True},
            {"fid": "rootf", "file_name": "封面.jpg", "dir": False, "share_fid_token": "t0", "size": 10},
            {"fid": "j1", "file_name": "加群看更多资源.txt", "dir": False, "share_fid_token": "tj", "size": 1},
        ]}},
        ("dirA", 1): {"code": 0, "status": 200, "metadata": {"_total": 3}, "data": {"list": [
            {"fid": "f1", "file_name": "S01E01.mkv", "dir": False, "share_fid_token": "t1", "size": 100},
            {"fid": "f2", "file_name": "S01E02.mkv", "dir": False, "share_fid_token": "t2", "size": 200},
            {"fid": "sub", "file_name": "Season 2", "dir": True},
        ]}},
        ("sub", 1): {"code": 0, "status": 200, "metadata": {"_total": 1}, "data": {"list": [
            {"fid": "f3", "file_name": "S02E01.mkv", "dir": False, "share_fid_token": "t3", "size": 300},
        ]}},
    }
    c = QuarkClient("")
    _stub(c, StubHttp(pages))
    scan = c.share_tree("pwd123", "stoken", title="t", max_depth=3)
    by_name = {f.name: f for f in scan.files}
    assert set(by_name) == {"S01E01.mkv", "S01E02.mkv", "S02E01.mkv", "封面.jpg"}
    assert by_name["S01E01.mkv"].path == "剧名（2026）/S01E01.mkv"
    assert by_name["S01E01.mkv"].parent_fid == "dirA"
    assert by_name["S02E01.mkv"].path == "剧名（2026）/Season 2/S02E01.mkv"
    assert by_name["S02E01.mkv"].parent_fid == "sub"
    assert by_name["S01E01.mkv"].fid_token == "t1"
    assert "加群看更多资源.txt" not in by_name
    assert scan.truncated is False


def test_share_tree_depth_limit():
    pages = {
        ("0", 1): {"code": 0, "status": 200, "metadata": {"_total": 1}, "data": {"list": [
            {"fid": "d1", "file_name": "外层", "dir": True}]}},
        ("d1", 1): {"code": 0, "status": 200, "metadata": {"_total": 1}, "data": {"list": [
            {"fid": "d2", "file_name": "内层", "dir": True}]}},
        ("d2", 1): {"code": 0, "status": 200, "metadata": {"_total": 1}, "data": {"list": [
            {"fid": "f", "file_name": "x.mkv", "dir": False, "share_fid_token": "t", "size": 1}]}},
    }
    c = QuarkClient("")
    _stub(c, StubHttp(pages))
    scan = c.share_tree("p", "s", max_depth=1)
    assert scan.files == []  # 深度 1 只进到 d1，看到 d2 但不继续


def test_share_tree_max_files_truncates():
    many = {"code": 0, "status": 200, "metadata": {"_total": 10}, "data": {"list": [
        {"fid": f"f{i}", "file_name": f"{i:02d}.mkv", "dir": False, "share_fid_token": f"t{i}", "size": 1}
        for i in range(1, 6)
    ]}}
    c = QuarkClient("")
    _stub(c, StubHttp({("0", 1): many}))
    scan = c.share_tree("p", "s", max_files=3)
    assert len(scan.files) == 3
    assert scan.truncated is True

def test_list_paths_recursive_keeps_directories():
    """增量比对要靠目录名判断季号，所以必须返回带目录前缀的相对路径。"""
    pages = {
        ("0", 1): {"code": 0, "status": 200, "metadata": {"_total": 2}, "data": {"list": [
            {"fid": "d1", "file_name": "Season 2", "dir": True},
            {"fid": "f0", "file_name": "说明.txt", "dir": False},
        ]}},
        ("d1", 1): {"code": 0, "status": 200, "metadata": {"_total": 1}, "data": {"list": [
            {"fid": "f1", "file_name": "EP05.mkv", "dir": False},
        ]}},
    }
    c = QuarkClient("")
    _stub(c, StubHttp(pages))
    paths, truncated = c.list_paths_recursive("0")
    assert paths == ["说明.txt", "Season 2/EP05.mkv"]
    assert truncated is False


def test_list_paths_recursive_reports_truncation():
    many = {"code": 0, "status": 200, "metadata": {"_total": 5}, "data": {"list": [
        {"fid": f"f{i}", "file_name": f"{i:02d}.mkv", "dir": False} for i in range(1, 6)
    ]}}
    c = QuarkClient("")
    _stub(c, StubHttp({("0", 1): many}))
    paths, truncated = c.list_paths_recursive("0", max_items=2)
    assert len(paths) == 2 and truncated is True


def test_cookie_helpers():
    from app.quark import _merge_cookie, strip_cookie
    assert strip_cookie("a=1; __puus=old; b=2", ("__puus",)) == "a=1; b=2"
    assert _merge_cookie("a=1; __puus=old", {"__puus": "new"}) == "a=1; __puus=new"
    assert _merge_cookie("a=1", {"__puus": "new"}) == "a=1; __puus=new"


def test_download_info_tracks_rotated_cookie():
    """取下载直链时响应里 Set-Cookie 轮换的 __puus 要并进 client.cookie，下载请求才与直链签名一致。"""
    class Stub:
        cookies = None

        def request(self, method, url, headers=None, **kw):
            class R:
                status_code = 200
                cookies = {"__puus": "new-puus"}

                def json(self):
                    return {"status": 200, "code": 0,
                            "data": [{"fid": "f1", "download_url": "https://dl.example/x", "size": 10}]}
            return R()

    c = _stub(QuarkClient("__pus=p; __puus=old"), Stub())
    info = c.download_info(["f1"])
    assert info["f1"]["url"] == "https://dl.example/x"
    assert "__puus=new-puus" in c.cookie and "__pus=p" in c.cookie

