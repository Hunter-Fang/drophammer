"""访问鉴权：访问密码 + 会话令牌。

为什么需要：飞牛应用中心审核要求「所有业务 API 都要有身份验证」。本应用用自己的端口
（service_port）对外提供服务，不经过统一网关，所以必须自带鉴权——否则同一局域网或公网
上的任何人都能读配置、改追更任务、触发下载。

设计
- 密码：PBKDF2-HMAC-SHA256（210 000 轮）+ 16 字节随机盐，库里只存哈希，不存明文。
- 会话：32 字节随机令牌，库里只存它的 SHA-256；浏览器用 HttpOnly Cookie，
  脚本/客户端可以用 `X-Auth-Token` 头。滑动过期（默认 14 天）。
- 登录限速：按来源 IP 记失败次数，连续失败进入锁定（60 秒起，翻倍，上限 15 分钟）。
- 未设置密码时**只有** `/api/auth/status` 与 `/api/auth/setup` 可访问，业务接口一律 401。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time

PBKDF2_ROUNDS = 210_000
SALT_BYTES = 16
TOKEN_BYTES = 32
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
SESSION_TTL_SECONDS = 14 * 24 * 3600

# 登录限速：ip -> (连续失败次数, 锁定到什么时候)
_fail_lock = threading.Lock()
_failures: dict[str, tuple[int, float]] = {}
_BASE_LOCK_SECONDS = 60
_MAX_LOCK_SECONDS = 15 * 60


# ------------------------------------------------------------------ 密码

def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """返回 `pbkdf2_sha256$rounds$salt_b64$dk_b64`。"""
    salt = salt or secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ROUNDS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    """常量时间比对；stored 为空或格式不对一律 False。"""
    try:
        scheme, rounds, salt_b64, dk_b64 = (stored or "").split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk, expected)


def password_problem(password: str) -> str | None:
    """密码不合规时返回给用户看的原因，合规返回 None。"""
    pw = password or ""
    if len(pw) < MIN_PASSWORD_LEN:
        return f"访问密码至少 {MIN_PASSWORD_LEN} 位"
    if len(pw) > MAX_PASSWORD_LEN:
        return f"访问密码不能超过 {MAX_PASSWORD_LEN} 位"
    return None


# ------------------------------------------------------------------ 会话令牌

def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_digest(token: str) -> str:
    """库里只存令牌的 SHA-256：数据库被读到也换不出可用的会话。"""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ 登录限速

def _lock_seconds(fails: int) -> int:
    return min(_BASE_LOCK_SECONDS * (2 ** max(0, fails - 5)), _MAX_LOCK_SECONDS)


def login_blocked_for(ip: str) -> int:
    """这个 IP 还要被锁多少秒（0 = 没锁）。"""
    with _fail_lock:
        fails, until = _failures.get(ip or "", (0, 0.0))
        if fails < 5 or until <= time.time():
            return 0
        return int(until - time.time()) + 1


def record_failure(ip: str) -> int:
    """记一次失败，返回锁定秒数（0 = 还没锁）。"""
    with _fail_lock:
        fails, _ = _failures.get(ip or "", (0, 0.0))
        fails += 1
        until = time.time() + _lock_seconds(fails) if fails >= 5 else 0.0
        _failures[(ip or "")] = (fails, until)
        return int(until - time.time()) + 1 if until else 0


def clear_failures(ip: str) -> None:
    with _fail_lock:
        _failures.pop(ip or "", None)


def reset_rate_limit() -> None:
    """测试用：清空限速状态。"""
    with _fail_lock:
        _failures.clear()
