"""FastAPI 入口：REST API + 单页前端静态托管 + 后台调度。"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import platform
import re
import shutil
import threading
import traceback
import time as _time
from datetime import date as _date
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import qrcode
import qrcode.image.svg
from fastapi import BackgroundTasks, Body, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import auth, backup, config, db, douban, quark, reconcile, repair, subscription
from .align import align, items_from_paths, resolve
from .episode import (apply_start_episode, canonical_file_name, format_skip_units, parse_skip_text,
                      skip_prefix_len)
from .douban import DoubanError
from .douban_list import DoubanListError
from .downloader import (
    DownloadError,
    browse_dir,
    check_path,
    downloader,
    in_download_window,
    local_dir_for_watch,
    make_subdir,
    roots_info,
    safe_check_path,
)
from .http import UpstreamError, douban_http
from .quark import QuarkApiError, QuarkClient, normalize_dir
from .scheduler import Scheduler
from .watcher import BusyError, Watcher

log = logging.getLogger(config.APP_SLUG)

watcher = Watcher()
scheduler = Scheduler(watcher)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    # 全新安装（库是空的）时，自动接回最近一份有效备份 / 老版本留下的库
    backup.auto_restore_if_empty()
    db.prune_sessions()
    downloader.start()
    if config.SCHEDULER_ENABLED:
        scheduler.start()
    yield
    scheduler.stop()


app = FastAPI(title=f"{config.APP_TITLE} · {config.APP_NAME}", version=config.APP_VERSION,
              lifespan=lifespan)


# ------------------------------------------------------------------ 安全中间件

def _host_only(netloc: str) -> str:
    """取主机名、丢掉端口（IPv6 保留方括号）。"""
    n = (netloc or "").strip().lower()
    if not n:
        return ""
    if n.startswith("["):
        end = n.find("]")
        return n[: end + 1] if end > 0 else n
    return n.split(":", 1)[0]


def _request_hosts(request: Request) -> set[str]:
    """后端能看到的本机主机名：Host、X-Forwarded-Host、Forwarded: host=。"""
    hosts = {_host_only(request.headers.get("host") or "")}
    for h in (request.headers.get("x-forwarded-host") or "").split(","):
        hosts.add(_host_only(h))
    for part in (request.headers.get("forwarded") or "").split(";"):
        p = part.strip()
        if p.lower().startswith("host="):
            hosts.add(_host_only(p.split("=", 1)[1].strip().strip('"')))
    hosts.discard("")
    return hosts


def _same_origin(origin: str, request: Request) -> bool:
    """Origin 能不能算同源；判不出来时按放行处理。

    只在「能明确看出是另一个主机」时才拒绝：
    - 比主机名、忽略端口：飞牛网关/中转常把请求转到应用端口，端口不同不算跨站；
    - 认 X-Forwarded-Host / Forwarded：反代改写 Host 时以它们为准；
    - Origin 为 null、无法解析、或后端看不到 Host：无法判定，不拦。
    """
    try:
        parsed = urlparse(origin)
    except Exception:  # noqa: BLE001
        return True
    netloc = (parsed.netloc or "").strip().lower()
    if not netloc:                       # Origin: null / file:// 等
        return True
    o_host = _host_only(netloc)
    if netloc in config.TRUSTED_ORIGINS or o_host in {_host_only(t) for t in config.TRUSTED_ORIGINS}:
        return True                       # 显式信任的来源
    hosts = _request_hosts(request)
    if not hosts:
        return True
    return o_host in hosts


# 浏览器「不经预检就能跨站发出」的请求形态：GET/HEAD/POST + 简单 Content-Type + 没有自定义头。
# 反过来，带 JSON 体或自定义头的写操作浏览器必须先发 CORS 预检，而本项目从不返回 CORS 头，
# 预检必然失败——这类请求本来就不可能被跨站发出，所以不需要（也不应该）再查 Origin：
# 飞牛 APP 走外网中继时，Origin 是中继域名、Host 被改写成内网地址，查了只会误伤。
_SIMPLE_CONTENT_TYPES = ("", "text/plain", "application/x-www-form-urlencoded", "multipart/form-data")
_BROWSER_HEADERS = {
    "accept", "accept-encoding", "accept-language", "cache-control", "connection", "content-language",
    "content-length", "content-type", "cookie", "dnt", "host", "origin", "pragma", "priority", "range",
    "referer", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-fetch-dest",
    "sec-fetch-mode", "sec-fetch-site", "te", "transfer-encoding", "upgrade-insecure-requests",
    "user-agent",
}


def _csrf_reachable(request: Request) -> bool:
    """这个请求能不能被别的网站用浏览器「直接」发出来（不经预检）。"""
    if request.method not in ("GET", "HEAD", "POST"):
        return False
    ct = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ct not in _SIMPLE_CONTENT_TYPES:
        return False
    return all(name.lower() in _BROWSER_HEADERS for name in request.headers.keys())


@app.middleware("http")
async def security_guard(request: Request, call_next):
    _strip_gateway_prefix(request)
    if (config.CSRF_ENABLED and request.method not in ("GET", "HEAD")
            and db.get_settings().get("csrf_protect", True) and _csrf_reachable(request)):
        # 跨站写保护：只有能明确判定「来源是另一个主机」才拒绝（详见 _same_origin）。
        origin = request.headers.get("origin") or ""
        if origin and not _same_origin(origin, request):
            detail = (f"Origin={origin} Host={request.headers.get('host', '')} "
                      f"X-Forwarded-Host={request.headers.get('x-forwarded-host', '')} "
                      f"Sec-Fetch-Site={request.headers.get('sec-fetch-site', '')} "
                      f"path={request.url.path}")
            log.warning("拒绝跨站写请求：%s", detail)
            db.add_log("system", "warn", "拒绝跨站写请求", detail)
            return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    # 身份验证：除登录/初始化与首页外，所有接口都要有效身份（飞牛网关身份或访问密码会话）
    path = request.url.path
    if not _is_public_path(path):
        identity = _identity(request)
        if not identity:
            return JSONResponse({"detail": "需要登录", "need_auth": True}, status_code=401)
        if _needs_admin(request.method, path) and not identity.get("is_admin"):
            db.add_log("system", "warn", "拒绝非管理员操作",
                       f"{request.method} {path} · 用户 {identity.get('username') or identity.get('uid')}")
            return JSONResponse({"detail": "该操作需要飞牛管理员身份"}, status_code=403)
    response = await call_next(request)
    if response.status_code == 404 and not _expected_404(path) and _log_404(path):
        db.add_log("system", "warn", "收到无法路由的请求",
                   f"{request.method} {request.url.path} · root_path={request.scope.get('root_path', '')} "
                   f"· host={request.headers.get('host', '')} · ua={(request.headers.get('user-agent') or '')[:60]}")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    # 页面与接口都不许缓存：升级/改版后刷新一定拿到最新文件，不会出现「半新半旧」的界面
    # （/vendor 是带版本号的第三方库，保留它自己的长缓存）
    if not path.startswith("/vendor/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ------------------------------------------------------------------ 访问鉴权

SESSION_COOKIE = f"{config.APP_SLUG}_session"
# 免鉴权路径：首页（登录界面）、健康检查、鉴权自身
PUBLIC_PATHS = {"/", "/index.html", "/api/health", "/api/auth/status",
                "/api/auth/login", "/api/auth/setup"}
_VENDOR_TYPES = {".js": "application/javascript; charset=utf-8",
                 ".txt": "text/plain; charset=utf-8",
                 ".md": "text/markdown; charset=utf-8"}

# 高危操作：只有飞牛管理员（X-Trim-Isadmin: true）能做
_ADMIN_RULES = (
    ("DELETE", re.compile(r"^/api/watches/\d+$")),
    ("POST", re.compile(r"^/api/watches/\d+/reset$")),
    ("POST", re.compile(r"^/api/backup/restore$")),
    ("POST", re.compile(r"^/api/quark/unbind$")),
    ("POST", re.compile(r"^/api/logs/clear$")),
    ("POST", re.compile(r"^/api/auth/password$")),
)


def _needs_admin(method: str, path: str) -> bool:
    return any(m == method and rx.match(path) for m, rx in _ADMIN_RULES)


# 剥掉网关前缀后必须原样保留的静态入口：除首页外，本地自带的第三方库（/vendor）要照常路由。
# 少了这一条，网关下的 /app/xxx/vendor/echarts.min.js 会被当成页面路径回落成 index.html，
# 脚本拿到的其实是 HTML → ECharts / anime.js / Motion 全部加载失败（图表空白、动效失效）。
_STATIC_ROOTS = ("vendor",)


def _routable(segs: list[str]) -> bool:
    """剥掉前缀后的路径段能不能直接交给路由（而不是回落到单页应用入口）。"""
    if not segs:
        return True
    if segs[0] == "api" or segs[0] in _STATIC_ROOTS:
        return True
    return segs == ["index.html"]


def _strip_gateway_prefix(request: Request) -> None:
    """网关转发时带着公开前缀（/app/xxx）；剥掉它，路由与前端都按无前缀工作。

    - 剩下的是 /api/…、/vendor/…、/index.html → 原样保留（未知接口仍然 404，日志里能看到网关转了什么）
    - 剩下的是页面路径 → 当成单页应用入口（"/"），前端自己路由
    平台规范化或改写了前缀也不会整页 Not Found。
    """
    scope = request.scope
    path = scope.get("path") or ""
    segs = [s for s in path.split("/") if s]
    prefix = config.GATEWAY_PREFIX
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        rest_segs = [x for x in (path[len(prefix):] or "/").split("/") if x]
        if "api" in rest_segs:                      # 平台在前缀后面又塞了路径段
            rest_segs = rest_segs[rest_segs.index("api"):]
        scope["path"] = ("/" + "/".join(rest_segs)) if _routable(rest_segs) else "/"
        scope["root_path"] = (scope.get("root_path") or "") + prefix
        return
    if segs and segs[0] == "app":
        for k in range(1, len(segs)):
            # 前缀里出现 api 或本地静态目录：从那一段开始原样交给路由
            if segs[k] == "api" or segs[k] in _STATIC_ROOTS:
                scope["path"] = "/" + "/".join(segs[k:])
                scope["root_path"] = (scope.get("root_path") or "") + "/" + "/".join(segs[:k])
                return
        scope["path"] = "/"
        scope["root_path"] = (scope.get("root_path") or "") + "/" + "/".join(segs)


_404_seen: dict[str, int] = {}


def _log_404(path: str) -> bool:
    """同一个路径每分钟最多记一条，避免被扫描刷爆日志。"""
    now = int(_time.time() // 60)
    if _404_seen.get(path) == now:
        return False
    if len(_404_seen) > 200:
        _404_seen.clear()
    _404_seen[path] = now
    return True


# 这些接口本来就用 404 表示「没有这条资源」（封面取不到、目录不存在……），
# 不该记成「收到无法路由的请求」——那条日志是留给网关/前缀配错时排查用的。
_EXPECTED_404 = (
    re.compile(r"^/api/watches/\d+/cover$"),
    re.compile(r"^/api/cover$"),
    re.compile(r"^/api/fs/(roots|dirs)$"),
    re.compile(r"^/api/quark/dirs$"),
)


def _expected_404(path: str) -> bool:
    return any(rx.match(path) for rx in _EXPECTED_404)


def _is_public_path(path: str) -> bool:
    # /vendor 是本地自带的第三方库（ECharts / anime.js / Motion），登录前也要能加载
    return path in PUBLIC_PATHS or path.startswith("/vendor/")


def _from_gateway(request: Request) -> bool:
    """这条请求是不是从网关的 Unix Socket 进来的。

    只有走 socket 的请求才允许信任 X-Trim-* 头——TCP 端口上任何人都能伪造这三个头。
    """
    if config.TRUST_GATEWAY_HEADERS:
        return True
    server = request.scope.get("server") or ()
    sock = server[0] if isinstance(server, (list, tuple)) and server else ""
    return isinstance(sock, str) and sock.startswith("/")


def _gateway_user(request: Request) -> dict | None:
    """飞牛统一网关转发过来的可信身份。"""
    if not _from_gateway(request):
        return None
    uid = (request.headers.get("x-trim-userid") or "").strip()
    if not uid:
        return None
    return {
        "uid": uid,
        "username": (request.headers.get("x-trim-username") or "").strip(),
        "is_admin": (request.headers.get("x-trim-isadmin") or "").strip().lower() == "true",
        "source": "gateway",
    }


def _session_token(request: Request) -> str:
    """浏览器用 HttpOnly Cookie；脚本/客户端可以用 X-Auth-Token 头。"""
    return (request.cookies.get(SESSION_COOKIE) or request.headers.get("x-auth-token") or "").strip()


def _session_user(request: Request) -> dict | None:
    token = _session_token(request)
    if not token:
        return None
    digest = auth.token_digest(token)
    row = db.get_session(digest)
    if not row:
        return None
    if row.get("expires_at") and row["expires_at"] < db.now_iso():
        db.delete_session(digest)
        return None
    db.touch_session(digest, auth.SESSION_TTL_SECONDS)
    # 访问密码是单人模式：拿到会话就是管理员
    return {"uid": "local", "username": "访问密码", "is_admin": True, "source": "password"}


def _identity(request: Request) -> dict | None:
    """当前请求的身份：网关身份优先，其次访问密码会话；按 AUTH_MODE 决定认哪个。"""
    mode = config.AUTH_MODE
    if mode in ("both", "gateway"):
        user = _gateway_user(request)
        if user:
            return user
        if mode == "gateway":
            return None
    if mode in ("both", "password"):
        return _session_user(request)
    return None


def _authenticated(request: Request) -> bool:
    return _identity(request) is not None


def _client_ip(request: Request) -> str:
    """限速按真实对端 IP 算：X-Forwarded-For 可以伪造，不能拿来当限速键。"""
    return (request.client.host if request.client else "") or "unknown"


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"


def _issue_session(request: Request, response: Response) -> None:
    token = auth.new_token()
    db.create_session(auth.token_digest(token), ip=_client_ip(request),
                      ua=request.headers.get("user-agent") or "",
                      ttl_seconds=auth.SESSION_TTL_SECONDS)
    response.set_cookie(
        SESSION_COOKIE, token, max_age=auth.SESSION_TTL_SECONDS, path="/",
        httponly=True, samesite="lax", secure=_is_https(request),
    )
    response.headers["X-Auth-Token"] = token      # 给脚本/客户端用
    db.prune_sessions()


def _clear_session(request: Request, response: Response) -> None:
    token = _session_token(request)
    if token:
        db.delete_session(auth.token_digest(token))
    response.delete_cookie(SESSION_COOKIE, path="/")


class LoginIn(BaseModel):
    password: str = ""


class PasswordIn(BaseModel):
    current: str = ""
    new: str = ""


@app.get("/api/auth/status")
def auth_status(request: Request):
    """登录界面用：只回鉴权模式与当前身份，不带任何业务数据。"""
    ident = _identity(request) or {}
    return {
        "mode": config.AUTH_MODE,
        "configured": bool(db.get_password_hash()),
        "authenticated": bool(ident),
        "is_admin": bool(ident.get("is_admin")),
        "username": ident.get("username", ""),
        "source": ident.get("source", ""),
    }


@app.post("/api/auth/setup")
def auth_setup(body: LoginIn, request: Request, response: Response):
    """首次使用设置访问密码。已设置过就拒绝——不能被用来改别人的密码。"""
    if db.get_password_hash():
        raise HTTPException(403, "访问密码已设置，请直接登录")
    problem = auth.password_problem(body.password)
    if problem:
        raise HTTPException(400, problem)
    db.set_password_hash(auth.hash_password(body.password))
    _issue_session(request, response)
    db.add_log("account", "success", "已设置访问密码", "首次初始化")
    return {"ok": True}


@app.post("/api/auth/login")
def auth_login(body: LoginIn, request: Request, response: Response):
    ip = _client_ip(request)
    blocked = auth.login_blocked_for(ip)
    if blocked:
        raise HTTPException(429, f"登录失败次数过多，请 {blocked} 秒后再试（重启应用可立即解除）")
    stored = db.get_password_hash()
    if not stored:
        raise HTTPException(400, "尚未设置访问密码，请先设置")
    if not auth.verify_password(body.password, stored):
        locked = auth.record_failure(ip)
        db.add_log("account", "warn", "登录失败", f"来源 {ip}" + (f"，已锁定 {locked} 秒" if locked else ""))
        if locked:
            raise HTTPException(429, f"登录失败次数过多，请 {locked} 秒后再试（重启应用可立即解除）")
        raise HTTPException(401, "访问密码不正确")
    auth.clear_failures(ip)
    _issue_session(request, response)
    db.add_log("account", "info", "登录成功", f"来源 {ip}")
    return {"ok": True}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    _clear_session(request, response)
    return {"ok": True}


@app.post("/api/auth/password")
def auth_password(body: PasswordIn, request: Request, response: Response):
    """改密码：要验旧密码；改完把其它会话全部踢掉。"""
    stored = db.get_password_hash()
    if not stored or not auth.verify_password(body.current, stored):
        raise HTTPException(401, "当前密码不正确")
    problem = auth.password_problem(body.new)
    if problem:
        raise HTTPException(400, problem)
    db.set_password_hash(auth.hash_password(body.new))
    keep = auth.token_digest(_session_token(request))
    kicked = db.delete_sessions_except(keep)
    _issue_session(request, response)
    db.add_log("account", "warn", "访问密码已修改", f"已踢掉 {kicked} 个其它会话")
    return {"ok": True, "kicked": kicked}


# ------------------------------------------------------------------ 异常

@app.exception_handler(QuarkApiError)
async def _quark_err(_request, exc: QuarkApiError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(DoubanListError)
async def _douban_list_err(_request, exc: DoubanListError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(DoubanError)
async def _douban_err(_request, exc: DoubanError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(UpstreamError)
async def _upstream_err(_request, exc: UpstreamError):
    return JSONResponse(status_code=502, content={"detail": f"外部服务异常: {exc}"})


@app.exception_handler(BusyError)
async def _busy_err(_request, exc: BusyError):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(DownloadError)
async def _download_err(_request, exc: DownloadError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(backup.BackupError)
async def _backup_err(_request, exc: backup.BackupError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# ------------------------------------------------------------------ 模型

class CookieIn(BaseModel):
    cookie: str = ""


class WatchIn(BaseModel):
    title: str = ""
    start_episode: int | None = None      # 「从第几集开始追」：1..N-1 集标记为已看
    auto_repair: bool | None = None       # 这部追更要不要自动补齐（默认开）
    douban_id: str = ""
    cover_url: str = ""
    year: str = ""
    kind: str = "tv"
    season: int = 1
    keywords: str = ""
    skip_units: str = ""
    aliases: str = ""
    expected_episodes: int = 0
    duration_minutes: int = 0
    target_dir: str = ""
    include_words: str = ""
    exclude_words: str = ""
    quality_pref: str = "auto"
    max_candidates: int = 4
    max_saves_per_run: int = 30
    allow_archive: bool = False
    auto_save: bool = False
    enabled: bool = True
    interval_minutes: int = 360


class WatchPatch(BaseModel):
    title: str | None = None
    start_episode: int | None = None
    auto_repair: bool | None = None
    douban_id: str | None = None
    cover_url: str | None = None
    year: str | None = None
    kind: str | None = None
    season: int | None = None
    keywords: str | None = None
    skip_units: str | None = None
    aliases: str | None = None
    expected_episodes: int | None = None
    duration_minutes: int | None = None
    target_dir: str | None = None
    include_words: str | None = None
    exclude_words: str | None = None
    quality_pref: str | None = None
    max_candidates: int | None = None
    max_saves_per_run: int | None = None
    allow_archive: bool | None = None
    auto_save: bool | None = None
    enabled: bool | None = None
    interval_minutes: int | None = None


class SubscriptionIn(BaseModel):
    raw: str = ""                     # 豆瓣主页链接 / App 分享文本 / ID
    user_id: str = ""
    statuses: list[str] = ["wish"]
    interval_hours: int = 1
    auto_add: bool = True
    import_history: bool = False
    enabled: bool = True


class SubscriptionPatch(BaseModel):
    statuses: list[str] | None = None
    interval_hours: int | None = None
    auto_add: bool | None = None
    import_history: bool | None = None
    enabled: bool | None = None


class RunIn(BaseModel):
    dry_run: bool = True


class RepairIn(BaseModel):
    """一键补齐：不传就按对账结果自动判断（云端缺→重新找源存网盘；本地缺→重新下载）。"""
    cloud: bool | None = None
    local: bool | None = None


class FeedbackIn(BaseModel):
    text: str
    diagnostics: bool = True


class DirIn(BaseModel):
    path: str


class RestoreIn(BaseModel):
    path: str = ""


class FsPathIn(BaseModel):
    path: str = ""


# ------------------------------------------------------------------ 工具

def _public_account() -> dict:
    a = db.get_account()
    return {
        "bound": a["bound"], "nickname": a.get("nickname", ""), "uid": a.get("uid", ""),
        "bound_at": a.get("bound_at", ""), "status": a.get("status", "unbound"),
        "status_message": a.get("status_message", ""), "last_check_at": a.get("last_check_at", ""),
    }


def _qr_data_uri(text: str) -> str:
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def _bound_client() -> QuarkClient:
    a = db.get_account(include_cookie=True)
    if not a.get("cookie") or a.get("status") != "ok" or not a.get("bound"):
        raise QuarkApiError("尚未绑定夸克网盘")
    return QuarkClient(a["cookie"])


def _validate_watch_payload(data: dict) -> dict:
    if "kind" in data and data["kind"] not in ("tv", "movie", "anime"):
        raise HTTPException(400, "kind 只能是 tv / movie / anime")
    if "quality_pref" in data and data["quality_pref"] not in ("auto", "4k", "1080p"):
        raise HTTPException(400, "quality_pref 只能是 auto / 4k / 1080p")
    if "target_dir" in data and data["target_dir"] is not None:
        data["target_dir"] = normalize_dir(data["target_dir"]) if data["target_dir"].strip() else ""
    if "season" in data and data["season"] is not None:
        if data["season"] < 1 or data["season"] > 50:
            raise HTTPException(400, "季号需在 1~50 之间")
    if "interval_minutes" in data and data["interval_minutes"] is not None:
        if data["interval_minutes"] < 10:
            raise HTTPException(400, "巡检间隔不能少于 10 分钟（也请体谅搜索站）")
    if "max_candidates" in data and data["max_candidates"] is not None:
        data["max_candidates"] = max(1, min(10, int(data["max_candidates"])))
    if "max_saves_per_run" in data and data["max_saves_per_run"] is not None:
        data["max_saves_per_run"] = max(0, min(200, int(data["max_saves_per_run"])))
    for f in ("expected_episodes", "duration_minutes"):
        if data.get(f) is not None:
            data[f] = max(0, min(5000, int(data[f] or 0)))
    if data.get("start_episode") is not None:
        start = int(data["start_episode"])          # 0 也要拦住，不能被 `or 1` 悄悄改成 1
        if start < 1 or start > 2000:
            raise HTTPException(400, "起始集需在 1~2000 之间")
        season = int(data.get("season") or 1)
        merged = apply_start_episode(str(data.get("skip_units") or ""), season, start)
        data["skip_units"] = format_skip_units(parse_skip_text(merged, season))
    elif data.get("skip_units") is not None:
        # 「1-10, 15」这类输入统一规范成 S01E01,S01E02… 存库
        season = int(data.get("season") or 1)
        data["skip_units"] = format_skip_units(parse_skip_text(str(data["skip_units"] or ""), season))
    if data.get("auto_repair") is not None:
        data["auto_repair"] = 1 if data["auto_repair"] in (True, 1, "1", "true", "True", "on") else 0
    data.pop("start_episode", None)
    return data


# ------------------------------------------------------------------ 基础

@app.get("/")
@app.get("/index.html")
def index():
    return FileResponse(config.STATIC_DIR / "index.html")


@app.get("/vendor/{name}")
def vendor_file(name: str):
    """本地自带的第三方前端库（不打 CDN，断网也能用）。只允许 vendor 目录下的白名单后缀。"""
    if "/" in name or "\\" in name or name.startswith(".") or Path(name).suffix not in _VENDOR_TYPES:
        raise HTTPException(404, "没有这个文件")
    root = (config.STATIC_DIR / "vendor").resolve()
    target = (root / name).resolve()
    if root != target.parent or not target.is_file():
        raise HTTPException(404, "没有这个文件")
    return FileResponse(target, media_type=_VENDOR_TYPES[target.suffix],
                        headers={"Cache-Control": "public, max-age=604800"})


def _diagnostics_summary() -> dict:
    """反馈/诊断用的环境摘要：不含任何 Cookie、令牌或个人信息。"""
    settings = db.get_settings()
    runs = db.list_runs(None, limit=5)
    watches = db.list_watches()
    out = {
        "version": config.APP_VERSION,
        "watches": len(watches),
        "quark_bound": bool(db.get_account().get("bound")),
        "download_root_set": bool((settings.get("download_root") or "").strip()),
        "auto_repair": bool(settings.get("auto_repair", True)),
        "recent_runs": [{"title": (r.get("detail") or {}).get("watch", {}).get("title", ""),
                         "status": r.get("status"), "message": r.get("message"),
                         "at": r.get("started_at")} for r in runs],
        "diffs": [],
    }
    for w in watches[:10]:
        r = reconcile.for_watch(w, settings)
        if r["cloud_missing"] or r["local_missing"]:
            out["diffs"].append({"title": w["title"], "cloud_missing": r["cloud_missing"],
                                 "local_missing": r["local_missing"]})
    return out


@app.post("/api/feedback")
def feedback(body: FeedbackIn):
    """应用内反馈：写进应用日志（诊断包里能看到），并回一份可复制/可下载的文本。"""
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "反馈内容不能为空")
    diag = _diagnostics_summary() if body.diagnostics else {}
    db.add_log("feedback", "info", "用户反馈", text[:2000])
    return {"ok": True, "report": {"text": text, "diagnostics": diag}}


@app.get("/api/data/export")
def data_export():
    """「我的数据」导出：追更、进度、命名知识、片单、设置，全部可读可带走（不含夸克 Cookie）。"""
    payload = {
        "exported_at": _date.today().isoformat(),
        "app": "大锤追更 DropHammer",
        "version": config.APP_VERSION,
        "settings": db.get_settings(),
        "watches": db.list_watches(),
        "saved_items": {str(w["id"]): db.list_saved_items(int(w["id"])) for w in db.list_watches()},
        "aliases": {str(w["id"]): db.list_aliases(int(w["id"])) for w in db.list_watches()},
        "subscriptions": db.list_subscriptions(),
        "watchlist": db.list_watchlist(limit=2000),
    }
    return Response(json.dumps(payload, ensure_ascii=False, indent=2),
                    media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="drophammer-data.json"'})


@app.get("/api/changelog")
def changelog():
    """更新日志：每个版本加了什么、优化了什么、采纳了哪些用户反馈。

    内容来自 app/changelog.json（结构化），前端渲染成「更新日志」弹窗；
    应用中心用的 manifest.changelog 仍是纯文本，两边同版本号（测试里有不变量校验）。
    """
    path = config.STATIC_DIR.parent / "changelog.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"current": config.APP_VERSION, "versions": []}
    versions = [v for v in (data.get("versions") or []) if isinstance(v, dict) and v.get("version")]
    return {"current": config.APP_VERSION, "versions": versions}


@app.get("/api/metrics")
def metrics():
    """给图表用的聚合数据：每部剧已存集数、巡检结果分布、下载任务分布、磁盘占用。"""
    saved = db.saved_counts()
    watches = [
        {"id": w["id"], "title": w["title"], "saved": saved.get(int(w["id"]), 0),
         "expected": int(w.get("expected_episodes") or 0)}
        for w in db.list_watches()
    ]
    return {
        "watches": watches,
        "runs": db.run_status_counts(200),
        "downloads": db.download_stats(),
        "disk": _env_info()["disk"],
        "version": config.APP_VERSION,
    }


@app.get("/api/health")
def health():
    """免鉴权的存活探针：只回 ok，不泄露版本号等任何信息。"""
    return {"ok": True}


# ------------------------------------------------------------------ 状态

@app.get("/api/status")
def status():
    watches = db.list_watches()
    return {
        "version": config.APP_VERSION,
        "app": config.APP_NAME,
        "title": config.APP_TITLE,
        "account": _public_account(),
        "busy": watcher.is_busy(),
        "active_run_id": watcher.active_run_id,
        "active_watch_id": watcher.active_watch_id,
        "watch_count": len(watches),
        "enabled_count": sum(1 for w in watches if w["enabled"]),
        "scheduler_enabled": config.SCHEDULER_ENABLED,
        "runtime": _env_info(),
        "restored": backup.AUTO_RESTORED,
        "window_open": in_download_window(str(db.get_settings().get("download_window") or "")),
    }


# ------------------------------------------------------------------ 夸克：绑定

@app.post("/api/quark/qr/start")
def quark_qr_start():
    info = quark.qr_start()
    info["qr_svg"] = _qr_data_uri(info["qr_url"])
    return info


@app.get("/api/quark/qr/poll")
def quark_qr_poll(token: str = Query(...), request_id: str = Query(...)):
    res = quark.qr_poll(token, request_id)
    if res.get("state") != "ok":
        return res
    # ticket 是一次性的：后面任何一步失败都要把原因明确返回给前端，而不是让 UI 误显示"过期"
    try:
        ex = quark.qr_exchange(res["ticket"])
    except Exception as e:  # noqa: BLE001
        log.warning("扫码换登录态失败：%s", e)
        return {"state": "failed", "message": f"扫码已确认，但换取登录态失败：{e}"}
    # 认证 Cookie（__pus）已经到手：账号信息只用于显示昵称，校验失败不阻断绑定
    nickname, uid = ex.get("nickname", ""), ex.get("uid", "")
    try:
        info = QuarkClient(ex["cookie"]).account_info()
        nickname = info.get("nickname") or nickname
        uid = info.get("uid") or uid
    except Exception as e:  # noqa: BLE001
        log.warning("绑定后校验账号信息失败（不阻断绑定）：%s", e)
    db.save_account(ex["cookie"], nickname, uid)
    db.add_log("account", "success", "已扫码绑定夸克网盘", f"账号：{nickname or '未知'}")
    return {"state": "ok", "message": "绑定成功", "account": _public_account()}


@app.post("/api/quark/cookie")
def quark_bind_cookie(body: CookieIn):
    cookie = body.cookie.strip()
    if len(cookie) < 20 or "=" not in cookie:
        raise QuarkApiError("Cookie 看起来不完整，请复制完整的请求头 Cookie")
    info = QuarkClient(cookie).account_info()
    db.save_account(cookie, info.get("nickname", ""), info.get("uid", ""))
    db.add_log("account", "success", "已通过 Cookie 绑定夸克网盘", f"账号：{info.get('nickname') or '未知'}")
    return {"ok": True, "account": _public_account()}


@app.post("/api/quark/unbind")
def quark_unbind():
    db.clear_account()
    db.add_log("account", "warn", "已解除夸克网盘绑定")
    return {"ok": True}


# ------------------------------------------------------------------ 夸克：目录

@app.get("/api/quark/dirs")
def quark_dirs(path: str = "/"):
    client = _bound_client()
    p = normalize_dir(path)
    fid = "0" if p == "/" else (client.resolve_dir(p) or "")
    if not fid:
        raise HTTPException(404, f"目录不存在: {p}")
    items = client.list_dir(fid)
    dirs = []
    for it in items:
        if it.get("dir"):
            name = str(it.get("file_name") or "")
            dirs.append({"name": name, "path": f"{p.rstrip('/')}/{name}"})
    dirs.sort(key=lambda d: d["name"])
    parent = normalize_dir(p.rsplit("/", 1)[0]) if p != "/" else None
    files = [str(it.get("file_name") or "") for it in items if not it.get("dir")]
    return {"path": p, "parent": parent, "dirs": dirs, "file_count": len(files), "files_sample": files[:8]}


@app.post("/api/quark/mkdir")
def quark_mkdir(body: DirIn):
    client = _bound_client()
    p = normalize_dir(body.path)
    if p == "/":
        raise HTTPException(400, "路径无效")
    fid = client.mkdir(p)
    return {"ok": True, "path": p, "fid": fid}


# ------------------------------------------------------------------ 豆瓣

@app.get("/api/douban/lookup")
def douban_lookup(id: str = Query(...)):
    return douban.lookup(id)


# ------------------------------------------------------------------ 追更 CRUD

def _decorate_watch(w: dict) -> dict:
    w = dict(w)
    w["reconcile"] = reconcile.for_watch(w, db.get_settings())
    # 「从第几集开始追」= 已看标记的连续前缀 + 1；prefix 之外的零散已看单独计数
    prefix = skip_prefix_len(str(w.get("skip_units") or ""), int(w.get("season") or 1))
    w["start_episode"] = prefix + 1
    w["watched_until"] = prefix          # 已看到第几集（= 起始集 - 1）
    w["skip_extra"] = max(0, len([u for u in str(w.get("skip_units") or "").split(",") if u.strip()]) - prefix)
    # 「上次检查发现还缺第几集」——主操作旁边的那句承诺，让用户敢点「追更」
    latest = db.latest_run(int(w["id"]))
    plan = ((latest or {}).get("detail") or {}).get("plan") or {}
    w["last_checked_at"] = str((latest or {}).get("started_at") or "")
    w["last_missing"] = [str(u) for u in (plan.get("missing_units") or [])]
    w["last_missing_pretty"] = [str(u) for u in (plan.get("missing_pretty") or [])]
    saved = db.list_saved_items(w["id"])
    w["saved_count"] = len(saved)
    w["saved_units"] = [s["unit"] for s in saved]
    latest = db.latest_run(w["id"])
    w["last_run_id"] = latest["id"] if latest else None
    w["last_run_status"] = latest["status"] if latest else ""
    w["last_run_dry"] = bool(latest["dry_run"]) if latest else False
    w["last_run_time"] = latest["started_at"] if latest else ""
    w["download_stats"] = db.download_stats(w["id"])
    try:
        w["local_dir"] = local_dir_for_watch(w, db.get_settings()) or ""
    except Exception:  # noqa: BLE001
        w["local_dir"] = ""
    return w


@app.get("/api/watches")
def watches_list():
    return {"watches": [_decorate_watch(w) for w in db.list_watches()]}


@app.get("/api/watches/{watch_id}")
def watch_detail(watch_id: int):
    w = db.get_watch(watch_id)
    if not w:
        raise HTTPException(404, "追更不存在")
    out = _decorate_watch(w)
    out["saved_items"] = db.list_saved_items(watch_id)
    out["runs"] = db.list_runs(watch_id, limit=8)
    for r in out["runs"]:
        r.pop("detail", None)
    return out


@app.post("/api/watches")
def watch_create(body: WatchIn):
    data = _validate_watch_payload(body.model_dump())
    if not data["title"].strip():
        raise HTTPException(400, "标题不能为空")
    if not data["keywords"].strip():
        data["keywords"] = data["title"].strip()
    w = db.create_watch(data)
    subscription.relink_orphans()          # 手动建的追更若与片单同豆瓣 ID，自动重新关联
    return _decorate_watch(w)


@app.put("/api/watches/{watch_id}")
def watch_update(watch_id: int, body: WatchPatch):
    if not db.get_watch(watch_id):
        raise HTTPException(404, "追更不存在")
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    if patch.get("start_episode") is not None:
        # 「从第几集开始追」要基于现有的已看标记来改，不能当成空串把零散标记冲掉
        cur = db.get_watch(watch_id) or {}
        patch.setdefault("season", int(cur.get("season") or 1))
        if patch.get("skip_units") is None:
            patch["skip_units"] = str(cur.get("skip_units") or "")
    data = _validate_watch_payload(patch)
    w = db.update_watch(watch_id, data)
    subscription.relink_orphans()          # 改了豆瓣 ID 也要重新对齐片单
    out = _decorate_watch(w)  # type: ignore[arg-type]
    if "skip_units" in data:
        # 标记「已看」后，队列里已有的对应任务要取消，不然用户看到「已看没作用」
        out["dropped"] = downloader.drop_skipped(watch_id)
    return out


def _delete_quark_dir(w: dict, notes: list[str]) -> bool:
    """删除夸克云盘里这个追更的整个目录。返回目录是否真的被删掉。"""
    acct = db.get_account(include_cookie=True)
    if not acct.get("cookie") or not acct.get("bound"):
        notes.append("未绑定夸克网盘，跳过删除云盘")
        return False
    target = (w.get("target_dir") or "").strip()
    if not target:
        notes.append("该追更没有设置云盘目录，跳过")
        return False
    try:
        client = QuarkClient(acct["cookie"])
        fid = client.resolve_dir(target) or ""
        if not fid:
            notes.append(f"云盘目录不存在（已跳过）：{target}")
            return False
        task_id = client.delete_files([fid])
        if task_id:
            client.query_task(task_id)
        notes.append(f"已删除云盘目录：{target}")
        db.add_log("download", "info", f"已删除云盘目录：{w['title']}", target)
        return True
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"删除云盘目录失败：{e}") from e


def _delete_local_dir(w: dict, settings: dict, notes: list[str]) -> bool:
    """删除 NAS 本地这个追更的剧集目录（只允许删下载根目录下的子目录）。"""
    root = (settings.get("download_root") or "").strip()
    ldir = local_dir_for_watch(w, settings) or ""
    if not root or not ldir:
        notes.append("未设置本地下载目录，跳过删除 NAS 本地")
        return False
    try:
        rr, ld = os.path.realpath(root), os.path.realpath(ldir)
        if ld == rr or not ld.startswith(rr.rstrip("/\\") + os.sep):
            notes.append("本地目录不是下载根目录下的剧集子目录，已跳过（保护性限制）")
            return False
        if not os.path.isdir(ldir):
            notes.append(f"NAS 本地目录不存在（已跳过）：{ldir}")
            return False
        shutil.rmtree(ldir)
        notes.append(f"已删除 NAS 本地目录：{ldir}")
        db.add_log("download", "info", f"已删除本地目录：{w['title']}", ldir)
        return True
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"删除 NAS 本地目录失败：{e}") from e


@app.delete("/api/watches/{watch_id}")
def watch_delete(watch_id: int, scope: str = "record"):
    """scope: record 只删记录 | quark 仅删夸克云盘目录 | local 仅删 NAS 本地目录 | all 删云盘+本地"""
    w = db.get_watch(watch_id)
    if not w:
        raise HTTPException(404, "追更不存在")
    if scope not in ("record", "quark", "local", "all"):
        raise HTTPException(400, "scope 只能是 record / quark / local / all")
    notes: list[str] = []
    settings = db.get_settings()

    if scope in ("quark", "all"):
        _delete_quark_dir(w, notes)
    if scope in ("local", "all"):
        _delete_local_dir(w, settings, notes)

    db.delete_watch(watch_id)
    subscription.relink_orphans()
    with db.connect() as conn:
        conn.execute("DELETE FROM downloads WHERE watch_id = ?", (watch_id,))
    db.add_log("system", "info", f"追更已删除：{w['title']}",
               f"范围={scope}" + ("；" + "；".join(notes) if notes else ""))
    return {"ok": True, "scope": scope, "notes": notes}


@app.post("/api/watches/{watch_id}/reset")
def watch_reset(watch_id: int, scope: str = "record"):
    """重置追更：清空「已转存记录 + 下载记录」，可选连云盘/本地文件一起删，**保留追更配置**。

    误转存（比如抓到同名短剧）之后用它把这条追更恢复成全新状态重新比对。
    scope: record 只清记录 | quark 记录+云盘 | local 记录+本地 | all 记录+云盘+本地
    """
    w = db.get_watch(watch_id)
    if not w:
        raise HTTPException(404, "追更不存在")
    if scope not in ("record", "quark", "local", "all"):
        raise HTTPException(400, "scope 只能是 record / quark / local / all")
    if watcher.is_busy():
        raise HTTPException(409, "有巡检正在运行，等它跑完再重置")
    notes: list[str] = []
    settings = db.get_settings()

    # 先停掉这个追更还在排队/下载中的任务，否则它们会继续往本地写文件
    canceled = 0
    for row in db.list_downloads(watch_id=watch_id, limit=2000):
        if row["status"] in ("queued", "downloading") and downloader.cancel(row["id"]):
            canceled += 1
    if canceled:
        notes.append(f"已取消 {canceled} 个未完成的下载任务")

    quark_deleted = False
    if scope in ("quark", "all"):
        quark_deleted = _delete_quark_dir(w, notes)
    if scope in ("local", "all"):
        _delete_local_dir(w, settings, notes)

    cleared = db.reset_watch_progress(watch_id, clear_target_fid=quark_deleted)
    notes.append(f"已清空转存记录 {cleared['saved_items']} 条、下载记录 {cleared['downloads']} 条")
    db.add_log("system", "warn", f"追更已重置：{w['title']}",
               f"范围={scope}" + ("；" + "；".join(notes) if notes else ""))
    return {"ok": True, "scope": scope, "notes": notes, **cleared}


# ------------------------------------------------------------------ 封面

_COVER_HOST = re.compile(r"^https://img\d*\.doubanio\.com/")


@app.get("/api/cover")
def cover_proxy(u: str = Query(...)):
    """豆瓣封面代理：豆瓣图片要求带 Referer，直接引用会被 418，所以由后端代取。"""
    if not _COVER_HOST.match(u):
        raise HTTPException(400, "只允许豆瓣图片地址")
    try:
        resp = douban_http().raw.get(u, headers={"Referer": "https://movie.douban.com/"}, timeout=15)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"封面获取失败：{e}") from e
    if resp.status_code != 200:
        raise HTTPException(404, "封面不存在")
    return Response(content=resp.content,
                    media_type=resp.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/watches/{watch_id}/cover")
def watch_cover(watch_id: int):
    """给已有追更补封面（按豆瓣 ID 现取）。"""
    w = db.get_watch(watch_id)
    if not w:
        raise HTTPException(404, "追更不存在")
    if not (w.get("douban_id") or "").strip():
        raise HTTPException(400, "这个追更没有豆瓣 ID，无法取封面")
    cover = douban.fetch_cover(w["douban_id"])
    if not cover:
        raise HTTPException(404, "豆瓣没有返回封面（可能条目没有海报或接口被限流）")
    db.update_watch(watch_id, {"cover_url": cover})
    return {"ok": True, "cover_url": cover}


# ------------------------------------------------------------------ 巡检

def _bg_run(watch_id: int, run_id: int, dry_run: bool, trigger: str = "manual") -> None:
    try:
        watcher.run_watch(watch_id, dry_run=dry_run, trigger=trigger, run_id=run_id)
    except BusyError as e:
        db.finish_run(run_id, "error", str(e), {})
    except Exception as e:  # noqa: BLE001
        # watcher 自己已经写过结果（含堆栈）时别用空详情覆盖掉
        if not (db.get_run(run_id) or {}).get("status"):
            db.finish_run(run_id, "error", f"巡检失败: {e}",
                          {"errors": [str(e)], "traceback": traceback.format_exc()[-3000:]})
        db.add_log("system", "error", "巡检异常", f"追更 #{watch_id} · {e}")


# ------------------------------------------------------------------ 豆瓣片单订阅

@app.get("/api/subscriptions")
def subscriptions_list():
    subscription.relink_orphans()          # 片单与追更对齐（幂等）
    subs = db.list_subscriptions()
    for sub in subs:
        sub["counts"] = db.watchlist_counts(int(sub["id"]))
        sub["next_sync_at"] = subscription.next_sync_at(sub)
    return {"subscriptions": subs}


@app.post("/api/subscriptions")
def subscriptions_create(body: SubscriptionIn):
    raw = (body.raw or body.user_id or "").strip()
    if not raw:
        raise HTTPException(400, "请粘贴豆瓣个人主页链接或豆瓣 ID")
    sub = subscription.create_subscription(raw, body.statuses, body.auto_add, body.import_history,
                                           body.interval_hours)
    try:
        result = subscription.sync(int(sub["id"]), manual=True)     # 绑定后立刻建基线
    except DoubanListError as e:
        return {"ok": True, "subscription": sub, "sync_error": str(e)}
    return {"ok": True, "subscription": db.get_subscription(int(sub["id"])), "sync": result}


@app.put("/api/subscriptions/{sid}")
def subscriptions_update(sid: int, body: SubscriptionPatch):
    if not db.get_subscription(sid):
        raise HTTPException(404, "订阅不存在")
    patch: dict = {}
    if body.statuses is not None:
        patch["statuses"] = ",".join(s for s in body.statuses if s in ("wish", "do", "collect")) or "wish"
    for f in ("auto_add", "import_history", "enabled"):
        v = getattr(body, f)
        if v is not None:
            patch[f] = 1 if v else 0
    if body.interval_hours is not None:
        patch["interval_hours"] = max(1, min(720, int(body.interval_hours or 1)))
    return {"ok": True, "subscription": db.update_subscription(sid, patch)}


@app.delete("/api/subscriptions/{sid}")
def subscriptions_delete(sid: int):
    if not db.get_subscription(sid):
        raise HTTPException(404, "订阅不存在")
    db.delete_subscription(sid)
    return {"ok": True}


@app.post("/api/subscriptions/{sid}/sync")
def subscriptions_sync(sid: int):
    if not db.get_subscription(sid):
        raise HTTPException(404, "订阅不存在")
    return subscription.sync(sid, manual=True)


@app.get("/api/watchlist")
def watchlist_list(subscription_id: int = 0, status: str = ""):
    subscription.relink_orphans()          # 片单与追更对齐（幂等）
    rows = db.list_watchlist(subscription_id or None, status)
    titles = {int(w["id"]): w["title"] for w in db.list_watches()}
    for r in rows:
        r["watch_title"] = titles.get(int(r.get("watch_id") or 0), "")
    return {"items": rows, "counts": db.watchlist_counts(subscription_id or None)}


@app.post("/api/watchlist/{wid}/add")
def watchlist_add(wid: int):
    return subscription.promote(wid)


@app.post("/api/watchlist/{wid}/ignore")
def watchlist_ignore(wid: int):
    return subscription.ignore(wid)


@app.post("/api/watchlist/add-all")
def watchlist_add_all(subscription_id: int = 0, status: str = "waiting"):
    return subscription.add_all(subscription_id or 0, status)


@app.post("/api/watches/{watch_id}/run")
def watch_run(watch_id: int, body: RunIn = Body(default_factory=RunIn)):
    if not db.get_watch(watch_id):
        raise HTTPException(404, "追更不存在")
    if watcher.is_busy():
        raise HTTPException(409, "已有巡检任务在运行，等它跑完再点")
    run_id = db.create_run(watch_id, "manual", body.dry_run)
    t = threading.Thread(target=_bg_run, args=(watch_id, run_id, body.dry_run), daemon=True)
    t.start()
    return {"run_id": run_id, "status": "running"}


@app.post("/api/reconcile/refresh")
def reconcile_refresh():
    """立即对账：实时读云端目录，返回全量差异报告与汇总。"""
    return reconcile.report(refresh_cloud=True)


@app.post("/api/watches/{watch_id}/repair")
def watch_repair(watch_id: int, body: RepairIn = Body(default_factory=RepairIn)):
    """一键补齐：网盘缺就重新找源存到网盘，本地缺就重新下载；已看的集一律不补。

    不传 cloud / local 就按对账结果自动判断；补齐失败会转成「需要你决定」。
    """
    w = db.get_watch(watch_id)
    if not w:
        raise HTTPException(404, "追更不存在")
    plan = reconcile.plan_repair(w, db.get_settings())
    cloud = plan["cloud"] if body.cloud is None else body.cloud
    local = plan["local"] if body.local is None else body.local
    if not (cloud or local):
        raise HTTPException(400, "没有需要补齐的：网盘和本地都对得上")
    try:
        out = repair.start_repair(watcher, watch_id, cloud=cloud, local=local, auto=False)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    out.update({"cloud": cloud, "local": local,
                "cloud_missing": plan["cloud_missing"], "local_missing": plan["local_missing"]})
    return out


@app.get("/api/summary")
def summary():
    """首页「今天」摘要：需要你决定 / 今天有更新 / 已自动处理。

    这是不做推送通知之后用户「无感看到结果」的唯一载体，所以宁可少而准。
    """
    settings = db.get_settings()
    today = _date.today().isoformat()
    decide: list[dict] = []
    updated: list[dict] = []
    handled: list[dict] = []
    acct = db.get_account()
    if not acct.get("bound"):
        decide.append({"kind": "bind", "text": "还没有绑定夸克网盘", "action": "bind"})
    elif str(acct.get("status") or "") == "invalid":
        decide.append({"kind": "bind", "text": "夸克登录已失效，重新绑定后才能继续", "action": "bind"})
    if not (settings.get("download_root") or "").strip():
        decide.append({"kind": "dir", "text": "还没有选本地下载目录", "action": "settings"})
    last_check = ""
    for w in db.list_watches():
        wid = int(w["id"])
        r = reconcile.for_watch(w, settings)
        if r["cloud_missing"]:
            decide.append({"kind": "cloud", "watch_id": wid, "title": w["title"],
                           "text": f"网盘少了 {len(r['cloud_missing'])} 集", "action": "repair"})
        if r["local_missing"]:
            decide.append({"kind": "local", "watch_id": wid, "title": w["title"],
                           "text": f"本地少了 {len(r['local_missing'])} 集", "action": "repair"})
        run = db.latest_run(wid)
        if not run:
            continue
        started = str(run.get("started_at") or "")
        last_check = max(last_check, started)
        if not started.startswith(today):
            continue
        d = run.get("detail") or {}
        saved = (d.get("execution") or {}).get("saved") or []
        enqueued = (d.get("download") or {}).get("enqueued") or 0
        if run.get("status") == "ok" and (saved or enqueued):
            # 摘要面向用户：说结果，不把「已存 N · 资源共 M · 缺 K」这种内部文案甩出去
            parts = []
            if saved:
                parts.append(f"存了 {len(saved)} 集到网盘")
            if enqueued:
                parts.append(f"下载 {enqueued} 集到本地")
            updated.append({"watch_id": wid, "title": w["title"], "text": "，".join(parts) or "有更新"})
        elif run.get("trigger") == "auto":
            handled.append({"watch_id": wid, "title": w["title"],
                            "text": run.get("message") or "已自动补齐"})
    return {"decide": decide[:6], "updated": updated[:6], "handled": handled[:6],
            "last_check": last_check,
            "all_clear": not (decide or updated or handled)}


@app.get("/api/runs")
def runs_list(limit: int = 30):
    out = []
    for r in db.list_runs(None, limit=min(100, max(1, limit))):
        detail = r.get("detail") or {}
        # 详情里记了当时的剧名；缺失（老记录 / 详情被裁）时回落到当前追更名，
        # 列表里就不会出现「追更#3」这种看不懂的占位
        title = (detail.get("watch") or {}).get("title") or (db.get_watch(r["watch_id"]) or {}).get("title", "")
        out.append({
            "id": r["id"], "watch_id": r["watch_id"], "trigger": r["trigger"],
            "dry_run": bool(r["dry_run"]), "started_at": r["started_at"],
            "finished_at": r["finished_at"], "status": r["status"], "message": r["message"],
            "watch_title": title,
        })
    return {"runs": out}


@app.get("/api/runs/{run_id}")
def run_detail(run_id: int):
    r = db.get_run(run_id)
    if not r:
        raise HTTPException(404, "运行记录不存在")
    r["dry_run"] = bool(r["dry_run"])
    w = db.get_watch(r["watch_id"])
    r["watch_title"] = w["title"] if w else ""
    return r


# ------------------------------------------------------------------ 设置

@app.get("/api/settings")
def settings_get():
    return db.get_settings()


@app.put("/api/settings")
def settings_put(patch: dict[str, Any] = Body(...)):
    allowed = set(config.DEFAULT_SETTINGS.keys())
    clean: dict[str, Any] = {}
    for k, v in patch.items():
        if k not in allowed:
            continue
        if k in ("auto_create_dir", "default_auto_save", "year_strict", "download_auto", "csrf_protect",
                 "rename_after_save"):
            clean[k] = bool(v)
        elif k in ("search_pages", "scan_candidates", "default_interval_minutes",
                   "default_max_candidates", "default_max_saves", "download_retries"):
            clean[k] = int(v)
        elif k == "download_concurrency":
            clean[k] = max(0, min(4, int(v or 0)))      # 0 = 自动
        elif k == "download_reserve_gb":
            clean[k] = max(0, min(100000, int(float(v or 0))))
        elif k == "download_retry_interval":
            clean[k] = max(1, min(600, int(float(v or 15))))
        elif k == "download_rate_limit_mbps":
            clean[k] = max(0.0, min(10000.0, float(v or 0)))
        elif k == "download_same_name":
            if str(v) not in ("skip", "overwrite", "keep"):
                raise HTTPException(400, "download_same_name 只能是 skip / overwrite / keep")
            clean[k] = str(v)
        elif k == "download_window":
            wv = str(v or "").strip()
            if wv:
                import re as _re
                m = _re.fullmatch(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", wv)
                if not m:
                    raise HTTPException(400, "下载时段格式应为 HH:MM-HH:MM，例如 00:00-07:00，留空表示全天")
                a, b = m.group(1).split(":"), m.group(2).split(":")
                if not (0 <= int(a[0]) < 24 and 0 <= int(a[1]) < 60 and 0 <= int(b[0]) < 24 and 0 <= int(b[1]) < 60):
                    raise HTTPException(400, "下载时段的小时/分钟超出范围")
                wv = f"{int(a[0]):02d}:{a[1]}-{int(b[0]):02d}:{b[1]}"
            clean[k] = wv
        elif k == "library_root":
            p = str(v or "").strip()
            clean[k] = normalize_dir(p) if p else "/自动追更"
        elif k == "download_root":
            p = str(v or "").strip().rstrip("/\\")
            if p:
                info = check_path(p)
                if not info["exists"] or not info["authorized"] or not info["writable"]:
                    raise HTTPException(400, info["message"] or "本地下载目录不可用")
            clean[k] = p
        else:
            clean[k] = str(v)
    new = db.update_settings(clean)
    downloader.apply_settings(new)
    if clean:
        db.add_log("settings", "info", "设置已更新", "、".join(sorted(clean.keys())))
    return new


# ------------------------------------------------------------------ 本地目录（应用已授权目录内）

@app.get("/api/fs/roots")
def fs_roots():
    return {"roots": roots_info()}


@app.get("/api/fs/dirs")
def fs_dirs(path: str = ""):
    return browse_dir(path or None)


@app.post("/api/fs/check")
def fs_check(body: FsPathIn):
    return safe_check_path(body.path)


@app.post("/api/fs/mkdir")
def fs_mkdir(body: DirIn):
    target_path = os.path.normpath((body.path or "").strip())
    parent, name = os.path.dirname(target_path), os.path.basename(target_path)
    target = make_subdir(parent, name)
    return {"ok": True, "path": target}


# ------------------------------------------------------------------ 下载任务

def _decorate_download(t: dict, watch_titles: dict[int, str]) -> dict:
    t = dict(t)
    t["watch_title"] = watch_titles.get(int(t.get("watch_id") or 0), "")
    size = int(t.get("size") or 0)
    done = int(t.get("downloaded") or 0)
    t["percent"] = (round(min(100.0, done * 100.0 / size), 1) if size > 0 and t["status"] != "done"
                    else (100.0 if t["status"] == "done" else 0.0))
    return t


@app.get("/api/downloads")
def downloads_list(limit: int = 200):
    rows = db.list_downloads(limit=min(500, max(1, limit)))
    titles = {w["id"]: w["title"] for w in db.list_watches()}
    tasks = [_decorate_download(t, titles) for t in rows]
    stats = db.download_stats()
    total_speed = sum(int(t.get("speed") or 0) for t in tasks if t["status"] == "downloading")
    return {
        "tasks": tasks,
        "stats": stats,
        "total_speed": total_speed,
        "active_id": downloader.active_id,
        "active_ids": downloader.active_ids,
        "window": str(db.get_settings().get("download_window") or ""),
        "window_open": in_download_window(str(db.get_settings().get("download_window") or "")),
    }


@app.post("/api/downloads/cancel-all")
def downloads_cancel_all():
    n = downloader.cancel_all()
    return {"ok": True, "canceled": n}


@app.post("/api/downloads/clear")
def downloads_clear():
    res = downloader.clear_all()
    return {"ok": True, **res}


@app.post("/api/downloads/{dl_id}/retry")
def downloads_retry(dl_id: int):
    cur = db.get_download(dl_id)
    if cur and downloader.is_skipped(int(cur["watch_id"]), dl_id):
        raise HTTPException(400, "这一集已标记为「已看」，取消标记后才能重试")
    row = downloader.retry(dl_id)
    if not row:
        raise HTTPException(400, "只有失败或已取消的任务可以重试")
    return {"ok": True, "task": row}


@app.post("/api/downloads/{dl_id}/cancel")
def downloads_cancel(dl_id: int):
    if not downloader.cancel(dl_id):
        raise HTTPException(400, "任务不在排队/下载中，无法取消")
    return {"ok": True}


@app.post("/api/watches/{watch_id}/normalize-names")
def watch_normalize_names(watch_id: int):
    """把目标目录里已有的文件改成规范名（剧名 (年份) S01E01.mkv）。

    用于把历史命名一次对齐：以后不管分享怎么改名，网盘与本地都是同一套名字。
    """
    w = db.get_watch(watch_id)
    if not w:
        raise HTTPException(404, "追更不存在")
    client = _bound_client()
    fid = (w.get("target_fid") or "").strip() or (client.resolve_dir(w["target_dir"]) or "")
    if not fid:
        raise HTTPException(400, "夸克目标目录还不存在")
    kind = "movie" if w.get("kind") == "movie" else "tv"
    season = int(w.get("season") or 1)
    items = items_from_paths(client.list_paths_recursive(fid)[0], kind, season, "existing")
    res = align(items, default_season=season, pubdate=str(w.get("pubdate") or ""),
                expected_episodes=int(w.get("expected_episodes") or 0),
                stored_aliases=db.list_aliases(watch_id),
                stored_mode=str(w.get("unit_mode") or ""))
    by_path = {it.path: it for it in items}
    entries = []
    for it in client.list_dir(fid):
        if it.get("dir"):
            continue
        name = str(it.get("file_name") or "")
        item = by_path.get(name)
        if not item:
            continue
        canonical = canonical_file_name(str(w.get("title") or ""), str(w.get("year") or ""),
                                       resolve(item.unit, res), name)
        if canonical != name:
            entries.append((str(it.get("fid") or ""), name, canonical))
    existing_names = {str(it.get("file_name") or "") for it in client.list_dir(fid)}
    renamed, skipped, failed = 0, 0, 0
    for file_fid, old, new in entries:
        if new in existing_names:
            skipped += 1
            continue
        if client.rename_file(file_fid, new):
            renamed += 1
            existing_names.discard(old)
            existing_names.add(new)
        else:
            failed += 1
    db.add_log("system", "info" if not failed else "warn", f"统一命名：{w['title']}",
               f"改名 {renamed} 个，跳过 {skipped} 个，失败 {failed} 个")
    return {"ok": True, "renamed": renamed, "skipped": skipped, "failed": failed,
            "notes": res.notes[:5]}


@app.post("/api/watches/{watch_id}/download")
def watch_download(watch_id: int):
    """手动把某追更的夸克目录里「本地还没有」的文件加入下载队列。"""
    if not db.get_watch(watch_id):
        raise HTTPException(404, "追更不存在")
    return downloader.sync_watch(watch_id)


# ------------------------------------------------------------------ 数据备份与恢复

@app.get("/api/backup/status")
def backup_status():
    return backup.status()


@app.post("/api/backup/run")
def backup_run():
    return backup.run_backup()


@app.post("/api/backup/restore")
def backup_restore(body: RestoreIn):
    path = (body.path or "").strip()
    if not path:
        raise HTTPException(400, "请填写备份文件路径（快照文件或旧的 data.db）")
    if watcher.is_busy():
        raise HTTPException(409, "有巡检正在运行，等它跑完再恢复")
    if downloader.active_ids:
        raise HTTPException(409, "有下载正在进行，先取消或等它完成再恢复")
    info = backup.restore(path)
    return {"ok": True, **info}


@app.get("/api/backup/export")
def backup_export(background: BackgroundTasks):
    path = backup.export_snapshot()
    background.add_task(_unlink_quietly, path)
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


def _unlink_quietly(path) -> None:
    try:
        Path(str(path)).unlink(missing_ok=True)
    except OSError:
        pass


# ------------------------------------------------------------------ 日志与诊断

LOG_CAT_LABELS = [("download", "下载与同步"), ("account", "账号与安全"),
                  ("settings", "设置与存储"), ("system", "系统与更新")]
LOG_LEVEL_LABELS = [("success", "成功"), ("info", "信息"), ("warn", "警告"), ("error", "失败")]


_disk_cache: dict = {"at": 0.0, "path": "", "free": 0, "total": 0}


def _disk_usage(path: str) -> tuple[int, int]:
    """磁盘占用缓存 10 秒：状态接口每 3.5 秒轮询一次，没必要每次都去 stat。"""
    now = _time.monotonic()
    if _disk_cache["path"] == path and now - _disk_cache["at"] < 10:
        return _disk_cache["free"], _disk_cache["total"]
    try:
        u = shutil.disk_usage(path)
        free, total = int(u.free), int(u.total)
    except Exception:  # noqa: BLE001
        free, total = 0, 0
    _disk_cache.update({"at": now, "path": path, "free": free, "total": total})
    return free, total


def _env_info() -> dict:
    acct = db.get_account()
    settings = db.get_settings()
    d = settings.get("download_root") or str(config.DATA_DIR)
    free, total = 0, 0
    probe = d
    for cand in (d, str(config.DATA_DIR), "/"):
        if cand and os.path.isdir(cand):
            free, total = _disk_usage(cand)
            probe = cand
            break
    is_fnos = bool(os.environ.get("TRIM_APPNAME") or os.environ.get("TRIM_APPDEST"))
    env_name = ("fnOS" if is_fnos else platform.system()) + " · " + (platform.machine() or "")
    return {
        "env": env_name,
        "version": config.APP_VERSION,
        "python": platform.python_version(),
        "disk": {"path": probe, "free": free, "total": total, "used": max(0, total - free)},
        "cookie": {"bound": bool(acct.get("bound")), "status": acct.get("status", "unbound"),
                   "nickname": acct.get("nickname", ""), "message": acct.get("status_message", "")},
        "windows": str(settings.get("download_window") or ""),
    }


@app.get("/api/logs")
def logs_list(category: str = "", level: str = "", q: str = "", limit: int = 200):
    rows = db.list_logs(category=category, level=level, q=q, limit=limit)
    return {
        "logs": rows,
        "total": db.count_logs(),
        "categories": [{"id": i, "label": l} for i, l in LOG_CAT_LABELS],
        "levels": [{"id": i, "label": l} for i, l in LOG_LEVEL_LABELS],
        "info": _env_info(),
    }


@app.post("/api/logs/clear")
def logs_clear():
    n = db.clear_logs()
    db.add_log("system", "info", "日志已清空", f"清除 {n} 条")
    return {"ok": True, "removed": n}


@app.get("/api/diagnostics/export")
def diagnostics_export():
    info = _env_info()
    settings = db.get_settings()
    logs = db.list_logs(limit=300)
    dls = db.list_downloads(limit=100)
    watches = db.list_watches()
    lines = [
        f"{config.APP_TITLE} · {config.APP_NAME} 诊断包",
        f"导出时间：{db.now_iso()}",
        "",
        "== 环境 ==",
        json.dumps(info, ensure_ascii=False, indent=2),
        "",
        "== 设置 ==",
        json.dumps(settings, ensure_ascii=False, indent=2),
        "",
        f"== 追更（{len(watches)}）==",
    ]
    for w in watches:
        lines.append(
            f"- #{w['id']} {w['title']} | 目录 {w['target_dir']} | 已存 {len(db.list_saved_items(w['id']))}"
            f" | 状态 {w['last_status']} | {w['last_message']}")
    lines += ["", f"== 下载记录（最近 {len(dls)}）=="]
    for d in dls:
        lines.append(f"- #{d['id']} [{d['status']}] {d['file_name']} | {d['downloaded']}/{d['size']}"
                     f" | {d['local_path']} | {d['error']}")
    lines += ["", f"== 日志（最近 {len(logs)} 条）=="]
    for lg in logs:
        detail = (" | " + lg["detail"]) if lg.get("detail") else ""
        lines.append(f"{lg['ts']} [{lg['category']}/{lg['level']}] {lg['title']}{detail}")
    fname = f"{config.APP_SLUG}-diagnostics-" + _time.strftime("%Y%m%d-%H%M%S") + ".txt"
    return Response(content="\n".join(lines), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})
