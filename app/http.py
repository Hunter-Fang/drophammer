"""限速 + 重试的 HTTP 客户端，所有外部请求集中走这里。"""
from __future__ import annotations

import threading
import time
from typing import Any

import httpx

from . import config


class UpstreamError(Exception):
    """外部服务返回错误（网络、HTTP 状态、非预期结构）。"""

    def __init__(self, message: str, status: int | None = None, url: str = ""):
        super().__init__(message)
        self.status = status
        self.url = url


RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
MAX_BACKOFF = 30.0


def retry_delay(resp: httpx.Response | None, fallback: float) -> float:
    """尊重服务端的 Retry-After（秒），没有就用自己的退避值；上限 30 秒。"""
    if resp is not None:
        raw = resp.headers.get("retry-after")
        if raw:
            try:
                return max(0.0, min(MAX_BACKOFF, float(raw.strip())))
            except ValueError:
                pass
    return max(0.0, min(MAX_BACKOFF, fallback))


class RateLimiter:
    """串行放行 + 最小间隔，避免对第三方站点造成压力。"""

    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, min_interval)
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> float:
        """等到轮到自己，返回真正放行的时刻（monotonic）。

        下一次放行锚在「真正放行的这一刻」：原来锚在计划时刻，睡眠一旦超时
        （很常见），下一次调用就会提前放行，相邻两次间隔会短于 min_interval，
        等于偷偷放大了频率。
        """
        if self.min_interval <= 0:
            return time.monotonic()
        while True:
            with self._lock:
                now = time.monotonic()
                delay = self._next_at - now
                if delay <= 0:
                    self._next_at = now + self.min_interval
                    return now
            time.sleep(min(delay, 0.25))


class HttpClient:
    def __init__(self, min_interval: float = 0.5, timeout: float = 20.0, retries: int = 2,
                 headers: dict[str, str] | None = None):
        self.limiter = RateLimiter(min_interval)
        self.retries = retries
        self.timeout = timeout
        self.headers = {"User-Agent": config.USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"}
        if headers:
            self.headers.update(headers)
        self._client = httpx.Client(timeout=timeout, follow_redirects=True, headers=self.headers)

    @property
    def raw(self) -> httpx.Client:
        """底层 httpx.Client（需要会话型请求时用，仅扫码登录用得到）。"""
        return self._client

    def request(self, method: str, url: str, *, retries: int | None = None, **kwargs: Any) -> httpx.Response:
        attempts = (self.retries if retries is None else retries) + 1
        last_err: Exception | None = None
        for i in range(attempts):
            self.limiter.wait()
            try:
                resp = self._client.request(method, url, **kwargs)
            except httpx.HTTPError as e:
                last_err = e
                if i < attempts - 1:
                    time.sleep(min(MAX_BACKOFF, 1.5 * (i + 1)))
                    continue
                raise UpstreamError(f"网络请求失败: {e}", url=url) from e
            if resp.status_code in RETRY_STATUSES and i < attempts - 1:
                time.sleep(retry_delay(resp, 2.0 * (i + 1)))
                continue
            if resp.status_code >= 400:
                raise UpstreamError(f"HTTP {resp.status_code}", status=resp.status_code, url=url)
            return resp
        raise UpstreamError(f"网络请求失败: {last_err}", url=url)

    def get_json(self, url: str, **kwargs: Any) -> dict:
        resp = self.request("GET", url, **kwargs)
        try:
            data = resp.json()
        except ValueError as e:
            raise UpstreamError("返回不是 JSON", status=resp.status_code, url=url) from e
        if not isinstance(data, dict):
            raise UpstreamError("返回结构异常", status=resp.status_code, url=url)
        return data

    def post_json(self, url: str, **kwargs: Any) -> dict:
        resp = self.request("POST", url, **kwargs)
        try:
            data = resp.json()
        except ValueError as e:
            raise UpstreamError("返回不是 JSON", status=resp.status_code, url=url) from e
        if not isinstance(data, dict):
            raise UpstreamError("返回结构异常", status=resp.status_code, url=url)
        return data



_clients: dict[str, HttpClient] = {}
_clients_lock = threading.Lock()


def shared_client(key: str, factory) -> HttpClient:
    """按 key 复用 HttpClient（连同限速器），保证全进程共享同一限速节奏。"""
    with _clients_lock:
        if key not in _clients:
            _clients[key] = factory()
        return _clients[key]


def search_http() -> HttpClient:
    return shared_client(
        "search",
        lambda: HttpClient(min_interval=config.SEARCH_MIN_INTERVAL, timeout=25.0,
                           headers={"Referer": f"{config.SEARCH_BASE}/", "Accept": "application/json"}),
    )


def quark_http() -> HttpClient:
    return shared_client(
        "quark",
        lambda: HttpClient(min_interval=config.QUARK_MIN_INTERVAL, timeout=20.0),
    )


def douban_http() -> HttpClient:
    return shared_client(
        "douban",
        lambda: HttpClient(min_interval=1.2, timeout=15.0,
                           headers={"Referer": "https://movie.douban.com/"}),
    )
