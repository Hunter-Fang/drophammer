"""夸克网盘客户端：扫码登录 / Cookie 校验、目录、分享目录树、转存。

接口来自对夸克网页版（pan.quark.cn）的实测，并对照开源实现 quark-auto-save：
  - 扫码：uop.quark.cn/cas/ajax/getTokenForQrcodeLogin → getServiceTicketByQrcodeToken
          → pan.quark.cn/account/info?st=<ticket>&lw=scan（下发 Cookie）
  - 网盘：drive-pc.quark.cn/1/clouddrive/{file/sort, file, file/info/path_list, share/sharepage/*, task}
说明：这是网页端非公开接口，夸克可能随时调整；所有失败都会带 code/message 抛 QuarkApiError，方便定位。
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field

import httpx

from . import config
from .episode import is_junk
from .http import RETRY_STATUSES, UpstreamError, quark_http, retry_delay
from .planner import ShareFile

log = logging.getLogger(config.APP_SLUG)

DRIVE = "https://drive-pc.quark.cn"
PAN = "https://pan.quark.cn"
UOP = "https://uop.quark.cn"
QR_CLIENT_ID = "386"   # 夸克 PC 网页扫码页用的 client_id（2026-12 从官方 bundle 实测；不是 App 的 532）
# 与官方扫码页 qrCodeUrl 的拼法一致：uc_param_str 留空 → token → client_id=386 → URL 编码后的 uc_biz_str
QR_URL_TMPL = (
    "https://su.quark.cn/4_eMHBJ?uc_param_str=&token={token}&client_id=" + QR_CLIENT_ID +
    "&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400"
)


class QuarkApiError(Exception):
    def __init__(self, message: str, code: int | str | None = None, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status

    def __str__(self) -> str:
        if self.code is not None:
            return f"{self.message} (code={self.code})"
        return self.message


# ------------------------------------------------------------------ 工具

def parse_share_url(url: str) -> tuple[str, str]:
    """从分享链接里取 (pwd_id, passcode)。支持 ?pwd=xxxx 与 /s/xxx?pwd=。"""
    u = (url or "").strip()
    m = re.search(r"/s/([A-Za-z0-9]+)", u)
    if not m:
        raise ValueError("不是有效的夸克分享链接")
    pwd_id = m.group(1)
    pm = re.search(r"[?&]pwd=([A-Za-z0-9]+)", u)
    return pwd_id, (pm.group(1) if pm else "")


def normalize_dir(path: str) -> str:
    p = "/" + "/".join(x for x in (path or "").replace("\\", "/").split("/") if x.strip())
    return p if p != "/" else "/"


def cookie_from_client(client: httpx.Client) -> str:
    seen: dict[str, str] = {}
    for c in client.cookies.jar:
        dom = c.domain or ""
        if "quark.cn" in dom:
            seen[c.name] = c.value
    return "; ".join(f"{k}={v}" for k, v in seen.items())


# ------------------------------------------------------------------ 扫码登录

def _uop_headers() -> dict:
    return {"Accept": "application/json", "Referer": "https://pan.quark.cn/",
            "Origin": "https://pan.quark.cn"}


def qr_start() -> dict:
    """申请一个登录二维码：返回 {token, request_id, qr_url}。

    与官方 PC 扫码页（b.quark.cn/apps/DuJrlezmS/routes/TF6X2GEXa 的 bundle）一致：
    POST 表单到 /cas/ajax/getTokenForQrcodeLogin，client_id=386，request_id 为毫秒时间戳。
    """
    rid = str(int(time.time() * 1000))
    client = quark_http().raw
    try:
        client.cookies.clear()      # 上一次登录残留的会话 Cookie 不能带进新的扫码流程
    except Exception:  # noqa: BLE001
        pass
    try:
        resp = client.post(
            f"{UOP}/cas/ajax/getTokenForQrcodeLogin",
            data={"client_id": QR_CLIENT_ID, "v": "1.2", "request_id": rid},
            headers=_uop_headers(),
        )
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        raise QuarkApiError(f"获取登录二维码失败: {e}") from e
    if data.get("status") != 2000000:
        raise QuarkApiError(f"获取登录二维码失败: {data.get('message')}", code=data.get("status"))
    token = (data.get("data") or {}).get("members", {}).get("token", "")
    if not token:
        raise QuarkApiError("二维码接口没有返回 token")
    return {"token": token, "request_id": rid, "qr_url": QR_URL_TMPL.format(token=token)}


def qr_poll(token: str, request_id: str = "") -> dict:
    """查询扫码状态（POST 表单，每次带新的毫秒时间戳 request_id，同官方前端）。

    返回 {state: waiting|ok|expired|canceled|failed, ticket?, message}。
    """
    try:
        resp = quark_http().raw.post(
            f"{UOP}/cas/ajax/getServiceTicketByQrcodeToken",
            data={"client_id": QR_CLIENT_ID, "v": "1.2",
                  "request_id": str(int(time.time() * 1000)), "token": token},
            headers=_uop_headers(),
        )
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        raise QuarkApiError(f"查询扫码状态失败: {e}") from e
    status = data.get("status")
    msg = str(data.get("message") or "")
    log.debug("扫码轮询 status=%s message=%s", status, msg)
    if status == 2000000:
        d = data.get("data") or {}
        ticket = str(d.get("service_ticket") or (d.get("members") or {}).get("service_ticket") or "")
        if ticket:
            return {"state": "ok", "ticket": ticket, "message": msg}
        return {"state": "waiting", "message": msg or "等待确认"}
    mapping = {
        50004001: "waiting",     # 还没扫码
        50004002: "expired",
        50004003: "failed",
        50004004: "canceled",
    }
    state = mapping.get(status, "waiting")
    if state == "waiting":
        # 等待态不把接口原始文案（如 "Query result is empty"）带给界面，避免看着像报错
        return {"state": "waiting", "message": ""}
    return {"state": state, "message": f"{msg} (status={status})" if status else msg}


def qr_exchange(ticket: str) -> dict:
    """用 service_ticket 换 Cookie。

    关键：必须复用申请二维码/轮询时的同一个 httpx.Client —— uop 在申请 token 时会下发
    `_UP_*` 会话 Cookie（Domain=.quark.cn），ticket 与这个会话绑定；新建空客户端去换会失败
    （而且 ticket 是一次性的，失败后只能重新扫码）。
    """
    client = quark_http().raw
    try:
        resp = client.get(f"{PAN}/account/info", params={"st": ticket, "lw": "scan"})
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        raise QuarkApiError(f"用 ticket 换登录态失败: {e}") from e
    cookie = cookie_from_client(client)
    info = data.get("data") if isinstance(data, dict) else None
    names = sorted({p.split("=", 1)[0].strip() for p in cookie.split(";") if "=" in p})
    # 必须拿到主认证 Cookie __pus；未登录的请求只会有 ctoken/_UP_* 之类的匿名 Cookie
    if "__pus" not in names:
        msg = data.get("message") if isinstance(data, dict) else ""
        raise QuarkApiError(
            f"换登录态失败：未拿到认证 Cookie __pus（HTTP {resp.status_code}，message={msg or '无'}，"
            f"收到 Cookie：{','.join(names) or '无'}）"
        )
    # 登录成功后像真实网页一样再请求两个接口，让夸克补发 __puus / 灰度标识等完整网页会话 Cookie
    # （下载直链只认完整网页会话；参考 kaixin88/kuaiying 的做法）
    upgrade_web_session(client)
    cookie = cookie_from_client(client)
    nickname = str((info or {}).get("nickname") or (info or {}).get("nick_name") or "")
    uid = str((info or {}).get("uid") or (info or {}).get("id") or "")
    return {"cookie": cookie, "nickname": nickname, "uid": uid}


# ------------------------------------------------------------------ 下载（file/download）

DOWNLOAD_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/120.0.0.0 Safari/537.36")
DOWNLOAD_HEADERS = {
    "User-Agent": DOWNLOAD_UA,
    "Referer": "https://pan.quark.cn/",
    "Origin": "https://pan.quark.cn",
}


def upgrade_web_session(client: httpx.Client) -> None:
    """补全网页会话 Cookie（__puus 等）。失败不抛错：只是可能拿不到下载权限。"""
    try:
        client.get(f"{DRIVE}/1/clouddrive/member",
                   params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "sys": "pc",
                           "ve": "2", "fetch_subscribe": "true"})
    except Exception:  # noqa: BLE001
        pass
    try:
        client.get(f"{DRIVE}/1/clouddrive/config",
                   params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""})
    except Exception:  # noqa: BLE001
        pass
    try:
        client.get(f"{PAN}/api/client_version", params={"fr": "pc", "platform": "pc"})
    except Exception:  # noqa: BLE001
        pass


def _merge_cookie(old: str, updates: dict[str, str]) -> str:
    pairs: dict[str, str] = {}
    order: list[str] = []
    for part in (old or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        if k not in pairs:
            order.append(k)
        pairs[k] = v
    for k, v in updates.items():
        if k not in pairs:
            order.append(k)
        pairs[k] = v
    return "; ".join(f"{k}={pairs[k]}" for k in order)


def strip_cookie(cookie: str, keys: tuple[str, ...]) -> str:
    drop = {k.lower() for k in keys}
    out = []
    for part in (cookie or "").split(";"):
        if "=" not in part:
            continue
        k = part.split("=", 1)[0].strip()
        if k and k.lower() not in drop:
            out.append(part.strip())
    return "; ".join(out)


def refresh_web_session(cookie: str) -> str:
    """续签网页会话：先剥掉可能已失效的 __puus（保留 __pus 身份凭证），再请求 member/config/config_version，
    让夸克下发新的 __puus 等滚动 Cookie。返回合并后的新 Cookie 字符串（没变化时原样返回）。"""
    if not cookie:
        return cookie
    base = strip_cookie(cookie, ("__puus",))
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True,
                          headers={"User-Agent": config.USER_AGENT, "cookie": base}) as c:
            upgrade_web_session(c)
            updates: dict[str, str] = {}
            for ck in c.cookies.jar:
                if ck.name and ck.value is not None and "quark.cn" in (ck.domain or ""):
                    updates[ck.name] = ck.value
        if not updates:
            return cookie
        return _merge_cookie(base, updates)
    except Exception:  # noqa: BLE001
        return cookie


# ------------------------------------------------------------------ 分享（匿名可读）

@dataclass
class ShareScan:
    pwd_id: str
    stoken: str
    title: str = ""
    expired_at: int = 0
    files: list[ShareFile] = field(default_factory=list)
    truncated: bool = False
    dirs_scanned: int = 0


class QuarkClient:
    def __init__(self, cookie: str = ""):
        self.cookie = (cookie or "").strip()
        self._http = quark_http()          # 只借用共享限速器
        self._limiter = self._http.limiter
        # 独立 httpx 客户端：不用共享 jar（避免旧会话 Cookie 与传入的 Cookie 冲突）；
        # 响应里 Set-Cookie 的轮换值由 _send 合并进 self.cookie。
        self._client = httpx.Client(
            timeout=20.0, follow_redirects=True,
            headers={"User-Agent": config.USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"},
        )

    # ---------- 基础请求
    def _headers(self) -> dict:
        h = {}
        if self.cookie:
            h["cookie"] = self.cookie
        return h

    def _send(self, method: str, url: str, *, params=None, json=None, headers=None) -> dict:
        """带限速/重试的请求；把响应 Set-Cookie（__puus 等轮换值）合并进 self.cookie。"""
        kw: dict = {}
        if params is not None:
            kw["params"] = params
        if json is not None:
            kw["json"] = json
        last: Exception | None = None
        for attempt in range(3):
            hdrs = dict(self._headers())
            if headers:
                hdrs.update(headers)
            self._limiter.wait()
            try:
                resp = self._client.request(method, url, headers=hdrs, **kw)
            except httpx.HTTPError as e:
                last = e
                if attempt < 2:
                    time.sleep(1.2 * (attempt + 1))
                    continue
                raise UpstreamError(f"网络请求失败: {e}", url=url) from e
            if resp.cookies:
                self.cookie = _merge_cookie(self.cookie, {k: v for k, v in resp.cookies.items()})
            try:
                self._client.cookies.clear()
            except Exception:  # noqa: BLE001
                pass
            if resp.status_code in RETRY_STATUSES and attempt < 2:
                time.sleep(retry_delay(resp, 2.0 * (attempt + 1)))
                continue
            if resp.status_code >= 400:
                raise UpstreamError(f"HTTP {resp.status_code}", status=resp.status_code, url=url)
            try:
                data = resp.json()
            except ValueError as e:
                raise UpstreamError("返回不是 JSON", status=resp.status_code, url=url) from e
            if not isinstance(data, dict):
                raise UpstreamError("返回结构异常", status=resp.status_code, url=url)
            return data
        raise UpstreamError(f"网络请求失败: {last}", url=url)

    def _get_json(self, url: str, **kw) -> dict:
        return self._send("GET", url, **kw)

    def _post_json(self, url: str, **kw) -> dict:
        return self._send("POST", url, **kw)

    def _check(self, data: dict, action: str) -> dict:
        code = data.get("code")
        status = data.get("status")
        if code not in (0, None) or (status is not None and status not in (200, 0)):
            msg = data.get("message") or data.get("msg") or f"{action}失败"
            raise QuarkApiError(f"{action}失败: {msg}", code=code if code is not None else status, status=status)
        return data

    # ---------- 账号
    def account_info(self) -> dict:
        if not self.cookie:
            raise QuarkApiError("尚未绑定夸克账号")
        try:
            data = self._get_json(
                f"{PAN}/account/info", params={"fr": "pc", "platform": "pc"}, headers=self._headers()
            )
        except UpstreamError as e:
            raise QuarkApiError(f"账号信息查询失败: {e}") from e
        code = data.get("code")
        # 注意：夸克这个接口成功时 code 可能是数字 0，也可能是字符串 "OK"
        ok_code = code in (0, "OK", "ok", None)
        info = data.get("data")
        if ok_code and isinstance(info, dict) and info:
            return {
                "nickname": str(info.get("nickname") or info.get("nick_name") or ""),
                "uid": str(info.get("uid") or info.get("id") or ""),
                "member_type": str(info.get("member_type") or ""),
            }
        log.warning("account_info 校验失败：code=%r message=%r data=%r", code, data.get("message"),
                    list(info.keys()) if isinstance(info, dict) else info)
        raise QuarkApiError(
            f"登录态无效: {data.get('message') or '未登录'} (code={code})",
            code=code if not ok_code else None,
        )

    # ---------- 目录
    def list_dir(self, pdir_fid: str = "0", max_pages: int = 30) -> list[dict]:
        """列出目录下全部条目（分页聚合）。"""
        out: list[dict] = []
        page = 1
        while page <= max_pages:
            params = {
                "pr": "ucpro", "fr": "pc", "uc_param_str": "", "pdir_fid": str(pdir_fid),
                "_page": str(page), "_size": "100", "_fetch_total": "1", "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc", "_fetch_full_path": "0",
                "fetch_all_file": "1", "fetch_risk_file_name": "1",
            }
            data = self._get_json(f"{DRIVE}/1/clouddrive/file/sort", params=params, headers=self._headers())
            self._check(data, "读取网盘目录")
            items = data.get("data", {}).get("list") or []
            out.extend(items)
            total = int(data.get("metadata", {}).get("_total") or 0)
            if not items or len(out) >= total:
                break
            page += 1
        return out

    def get_fids(self, paths: list[str]) -> dict[str, str]:
        """按绝对路径批量查 fid，返回 {path: fid}（不存在的路径不出现）。"""
        res: dict[str, str] = {}
        for i in range(0, len(paths), 50):
            chunk = paths[i:i + 50]
            data = self._post_json(
                f"{DRIVE}/1/clouddrive/file/info/path_list",
                params={"pr": "ucpro", "fr": "pc"},
                json={"file_path": chunk, "namespace": "0"},
                headers=self._headers(),
            )
            self._check(data, "查询网盘路径")
            for it in data.get("data") or []:
                fp = it.get("file_path")
                if fp and it.get("fid"):
                    res[normalize_dir(fp)] = str(it["fid"])
        return res

    def resolve_dir(self, path: str) -> str | None:
        p = normalize_dir(path)
        if p == "/":
            return "0"
        return self.get_fids([p]).get(p)

    def mkdir(self, path: str) -> str:
        """确保目录存在（自动递归创建），返回目录 fid。"""
        p = normalize_dir(path)
        if p == "/":
            return "0"
        found = self.get_fids([p]).get(p)
        if found:
            return found
        data = self._post_json(
            f"{DRIVE}/1/clouddrive/file",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json={"pdir_fid": "0", "file_name": "", "dir_path": p, "dir_init_lock": False},
            headers=self._headers(),
        )
        self._check(data, "创建目录")
        fid = str((data.get("data") or {}).get("fid") or "")
        if not fid:
            fid = self.get_fids([p]).get(p, "")
        if not fid:
            raise QuarkApiError(f"创建目录后仍未找到: {p}")
        return fid

    def list_paths_recursive(self, pdir_fid: str, max_depth: int = 4,
                             max_items: int = 5000) -> tuple[list[str], bool]:
        """递归收集目录下的文件「相对路径」（如 "Season 2/EP05.mkv"），返回 (paths, truncated)。

        增量比对必须靠目录名判断季号（Season 2 / 第二季），所以这里给完整相对路径，
        而不是只有文件名——否则多季剧会把 S02E05 误判成 S01E05。
        """
        paths: list[str] = []
        queue: list[tuple[str, str, int]] = [(str(pdir_fid), "", 0)]
        while queue:
            fid, prefix, depth = queue.pop(0)
            for it in self.list_dir(fid):
                nm = str(it.get("file_name") or "")
                if not nm:
                    continue
                if it.get("dir"):
                    if depth < max_depth and not is_junk(nm):
                        queue.append((str(it.get("fid")), f"{prefix}{nm}/", depth + 1))
                    continue
                if len(paths) >= max_items:
                    return paths, True
                paths.append(f"{prefix}{nm}")
        return paths, False

    # ---------- 分享目录树
    def share_token(self, pwd_id: str, passcode: str = "") -> dict:
        data = self._post_json(
            f"{DRIVE}/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": passcode},
            headers=self._headers(),
        )
        return self._check(data, "读取分享信息")

    def share_detail_page(self, pwd_id: str, stoken: str, pdir_fid: str, page: int = 1,
                          size: int = 50) -> tuple[list[dict], int]:
        params = {
            "pr": "ucpro", "fr": "pc", "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": str(pdir_fid), "force": "0", "_page": str(page), "_size": str(size),
            "_fetch_banner": "0", "_fetch_share": "0", "_fetch_total": "1",
            "_sort": "file_type:asc,updated_at:desc", "ver": "2",
        }
        data = self._get_json(f"{DRIVE}/1/clouddrive/share/sharepage/detail",
                                   params=params, headers=self._headers())
        self._check(data, "读取分享目录")
        items = data.get("data", {}).get("list") or []
        total = int((data.get("metadata") or {}).get("_total") or 0)
        return items, total

    def share_tree(self, pwd_id: str, stoken: str, title: str = "", max_depth: int = 4,
                   max_files: int = 400, max_pages_per_dir: int = 8) -> ShareScan:
        scan = ShareScan(pwd_id=pwd_id, stoken=stoken, title=title)
        queue: list[tuple[str, str, int]] = [("0", "", 0)]
        stop = False
        while queue and not stop:
            fid, prefix, depth = queue.pop(0)
            scan.dirs_scanned += 1
            page = 1
            while page <= max_pages_per_dir:
                try:
                    items, total = self.share_detail_page(pwd_id, stoken, fid, page=page)
                except (QuarkApiError, UpstreamError):
                    if fid == "0" and page == 1:
                        raise
                    scan.truncated = True
                    stop = True
                    break
                for it in items:
                    nm = str(it.get("file_name") or "")
                    if not nm or is_junk(nm):
                        continue
                    child_fid = str(it.get("fid") or "")
                    path = f"{prefix}{nm}"
                    if it.get("dir"):
                        if depth < max_depth:
                            queue.append((child_fid, f"{path}/", depth + 1))
                    else:
                        if len(scan.files) >= max_files:
                            scan.truncated = True
                            stop = True
                            break
                        scan.files.append(ShareFile(
                            fid=child_fid,
                            fid_token=str(it.get("share_fid_token") or ""),
                            name=nm,
                            path=path,
                            parent_fid=str(fid),
                            size=int(it.get("size") or 0),
                        ))
                if stop:
                    break
                if not items or page * 50 >= total:
                    break
                page += 1
        return scan

    # ---------- 转存
    def save_share(self, pwd_id: str, stoken: str, fid_list: list[str], fid_token_list: list[str],
                   to_pdir_fid: str, pdir_fid: str = "0") -> str:
        """发起转存，返回 task_id。pdir_fid 是这些文件在分享里的父目录 fid。"""
        params = {
            "pr": "ucpro", "fr": "pc", "uc_param_str": "", "app": "clouddrive",
            "__dt": str(int(random.uniform(1, 5) * 60 * 1000)), "__t": str(int(time.time())),
        }
        payload = {
            "fid_list": fid_list,
            "fid_token_list": fid_token_list,
            "to_pdir_fid": str(to_pdir_fid),
            "pwd_id": pwd_id,
            "stoken": stoken,
            "pdir_fid": str(pdir_fid),
            "scene": "link",
        }
        data = self._post_json(f"{DRIVE}/1/clouddrive/share/sharepage/save",
                                    params=params, json=payload, headers=self._headers())
        self._check(data, "转存")
        task_id = str((data.get("data") or {}).get("task_id") or "")
        if not task_id:
            raise QuarkApiError("转存接口未返回 task_id")
        return task_id

    def query_task(self, task_id: str, timeout: float = 90.0) -> dict:
        """等待转存任务完成，返回 data（含 save_as.save_as_top_fids）。"""
        start = time.monotonic()
        retry = 0
        last: dict = {}
        while time.monotonic() - start < timeout:
            params = {
                "pr": "ucpro", "fr": "pc", "uc_param_str": "", "task_id": task_id,
                "retry_index": str(retry),
                "__dt": str(int(random.uniform(1, 5) * 60 * 1000)), "__t": str(int(time.time())),
            }
            data = self._get_json(f"{DRIVE}/1/clouddrive/task", params=params, headers=self._headers())
            if data.get("status") != 200:
                raise QuarkApiError(f"查询转存任务失败: {data.get('message') or data.get('status')}",
                                    code=data.get("status"))
            last = data.get("data") or {}
            st = last.get("status")
            if st == 2:
                return last
            if st == 3:
                raise QuarkApiError(f"转存任务失败: {last.get('task_title') or last.get('message') or ''}")
            retry += 1
            time.sleep(1.0)
        raise QuarkApiError("转存任务超时（夸克侧仍在处理，可稍后在网盘里确认）")


    # ---------- 删除（移入回收站）
    def delete_files(self, fids: list[str]) -> str:
        data = self._post_json(
            f"{DRIVE}/1/clouddrive/file/delete",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json={"action_type": 2, "filelist": list(fids), "exclude_fids": []},
        )
        self._check(data, "删除网盘文件")
        return str((data.get("data") or {}).get("task_id") or "")

    def rename_file(self, fid: str, new_name: str) -> bool:
        """改网盘里的文件名。接口是网页端非公开的，失败时返回 False（调用方记日志即可，不影响转存）。"""
        try:
            data = self._post_json(
                f"{DRIVE}/1/clouddrive/file/rename",
                params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                json={"fid": str(fid), "file_name": new_name},
            )
            self._check(data, "重命名网盘文件")
        except (QuarkApiError, UpstreamError):
            return False
        return True

    # ---------- 下载
    def download_info(self, fids: list[str]) -> dict[str, dict]:
        """拿文件的下载直链：POST /1/clouddrive/file/download → data[{fid, download_url, size}]。
        需要官方桌面客户端 UA + Referer/Origin，以及完整网页会话 Cookie（__pus + __puus）。"""
        headers = dict(DOWNLOAD_HEADERS)
        data = self._post_json(
            f"{DRIVE}/1/clouddrive/file/download",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "sys": "pc", "ve": "2"},
            json={"fids": list(fids)},
            headers=headers,
        )
        self._check(data, "获取下载地址")
        out: dict[str, dict] = {}
        for it in data.get("data") or []:
            if not isinstance(it, dict):
                continue
            fid = str(it.get("fid") or "")
            url = str(it.get("download_url") or "")
            if fid and url:
                out[fid] = {"url": url, "size": int(it.get("size") or 0)}
        return out

