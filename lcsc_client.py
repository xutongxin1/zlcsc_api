"""立创商城取数层（v2）。

设计原则：
- 服务端只做「CID -> PID -> 取页」的搬运，**不解析任何字段**；
- 返回给客户端的是上游原始 HTML / 原始 productVO JSON；
- 缓存、单飞、并发限制、重试、错误映射都在这一层完成。
"""

from __future__ import annotations

import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger("zlcsc_api.upstream")

CID_PATTERN = re.compile(r"^[Cc](\d{1,9})$")
QR_CID_PATTERN = re.compile(r"pc:([^,}]+)")

QUERY_PRODUCT_URL = "https://so.szlcsc.com/query/product"
ITEM_PAGE_URL = "https://item.szlcsc.com/{pid}.html"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

RETRYABLE_STATUS = {403, 408, 425, 429, 500, 502, 503, 504}


# ---------------------------------------------------------------------------
# 错误类型：统一映射成 HTTP 状态码 + 错误码
# ---------------------------------------------------------------------------


class UpstreamError(Exception):
    """上游/入参错误基类。"""

    status_code = 502
    code = "UPSTREAM_ERROR"

    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class InvalidCid(UpstreamError):
    status_code = 400
    code = "INVALID_CID"


class NotFound(UpstreamError):
    status_code = 404
    code = "NOT_FOUND"


class UpstreamTimeout(UpstreamError):
    status_code = 504
    code = "UPSTREAM_TIMEOUT"


class UpstreamBlocked(UpstreamError):
    code = "UPSTREAM_BLOCKED"


# ---------------------------------------------------------------------------
# 基础设施：TTL 缓存 / 单飞锁
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CacheEntry:
    value: Any
    stored_at: float


class _TTLCache:
    """带容量上限的极简 TTL 缓存（线程安全）。"""

    def __init__(self, ttl: float, maxsize: int) -> None:
        self._ttl = ttl
        self._maxsize = maxsize
        self._data: dict[str, _CacheEntry] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> _CacheEntry | None:
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            if now - entry.stored_at > self._ttl:
                self._data.pop(key, None)
                return None
            return entry

    def set(self, key: str, value: Any, stored_at: float | None = None) -> None:
        entry = _CacheEntry(value=value, stored_at=stored_at or time.time())
        with self._lock:
            if key not in self._data and len(self._data) >= self._maxsize:
                oldest_key = min(self._data, key=lambda k: self._data[k].stored_at)
                self._data.pop(oldest_key, None)
            self._data[key] = entry

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class _KeyLocks:
    """按 key 的互斥锁，用于同一资源的单飞（single-flight）。"""

    def __init__(self, maxsize: int = 4096) -> None:
        self._maxsize = maxsize
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                if len(self._locks) >= self._maxsize:
                    self._locks.clear()
                lock = self._locks[key] = threading.Lock()
            return lock


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    timeout: tuple[float, float] = (5.0, 20.0)
    retries: int = 2
    concurrency: int = 4
    price_ttl: float = 600.0
    html_ttl: float = 600.0
    pid_ttl: float = 604800.0
    user_agent: str = DEFAULT_USER_AGENT

    @classmethod
    def from_env(cls) -> "Settings":
        def _float(name: str, default: float) -> float:
            raw = os.getenv(name)
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                logger.warning("环境变量 %s=%r 不是数字，使用默认值 %s", name, raw, default)
                return default

        def _int(name: str, default: int) -> int:
            raw = os.getenv(name)
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                logger.warning("环境变量 %s=%r 不是整数，使用默认值 %s", name, raw, default)
                return default

        raw_timeout = os.getenv("LCSC_TIMEOUT", "5,20")
        try:
            connect_s, read_s = (float(part) for part in raw_timeout.split(",", 1))
            timeout = (connect_s, read_s)
        except ValueError:
            logger.warning("LCSC_TIMEOUT=%r 格式应为 'connect,read'，使用默认 5,20", raw_timeout)
            timeout = (5.0, 20.0)

        return cls(
            timeout=timeout,
            retries=max(0, _int("LCSC_RETRIES", 2)),
            concurrency=max(1, _int("LCSC_CONCURRENCY", 4)),
            price_ttl=_float("LCSC_PRICE_TTL", 600.0),
            html_ttl=_float("LCSC_HTML_TTL", 600.0),
            pid_ttl=_float("LCSC_PID_TTL", 604800.0),
            user_agent=os.getenv("LCSC_USER_AGENT", DEFAULT_USER_AGENT),
        )


# ---------------------------------------------------------------------------
# 返回结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HtmlResult:
    html: bytes
    cid: str
    pid: str
    cache: str
    fetched_at: str
    source_url: str


@dataclass(frozen=True)
class ProductResult:
    product: dict[str, Any]
    cid: str
    pid: str
    cache: str
    fetched_at: str
    source_url: str


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class LcscClient:
    """立创商城上游访问层。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings.from_env()

        self._session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=self.settings.concurrency,
            pool_maxsize=self.settings.concurrency * 4,
            max_retries=0,
        )
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)
        self._session.headers.update(
            {
                "User-Agent": self.settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )

        self._semaphore = threading.BoundedSemaphore(self.settings.concurrency)
        self._key_locks = _KeyLocks()

        self._pid_cache = _TTLCache(self.settings.pid_ttl, maxsize=4096)
        self._product_cache = _TTLCache(self.settings.price_ttl, maxsize=2048)
        self._html_cache = _TTLCache(self.settings.html_ttl, maxsize=128)

    # -- 参数处理 ---------------------------------------------------------

    @staticmethod
    def normalize_cid(cid: str) -> str:
        """校验并归一化 C 号（大小写不敏感，统一大写）。"""
        value = (cid or "").strip()
        match = CID_PATTERN.match(value)
        if not match:
            raise InvalidCid(
                "请输入以 C 开头、后接数字的立创商城商品编号",
                detail=f"收到: {value[:64]!r}",
            )
        return "C" + match.group(1)

    @staticmethod
    def extract_cid_from_qr(raw: str) -> str | None:
        """从编带二维码文本中提取 C 号；失败返回 None。"""
        match = QR_CID_PATTERN.search(raw or "")
        if not match:
            return None
        try:
            return LcscClient.normalize_cid(match.group(1))
        except InvalidCid:
            return None

    # -- 对外能力 ---------------------------------------------------------

    def get_item_html(self, cid: str, refresh: bool = False) -> HtmlResult:
        """返回商品页原始 HTML。"""
        normalized = self.normalize_cid(cid)
        pid, pid_stored_at = self._resolve_pid(normalized, refresh=refresh)
        source_url = ITEM_PAGE_URL.format(pid=pid)

        if not refresh:
            hit = self._html_cache.get(pid)
            if hit is not None:
                return HtmlResult(
                    html=hit.value,
                    cid=normalized,
                    pid=pid,
                    cache="HIT",
                    fetched_at=_utc_iso(hit.stored_at),
                    source_url=source_url,
                )

        lock = self._key_locks.get(f"html:{pid}")
        with lock:
            if not refresh:
                hit = self._html_cache.get(pid)
                if hit is not None:
                    return HtmlResult(
                        html=hit.value,
                        cid=normalized,
                        pid=pid,
                        cache="HIT",
                        fetched_at=_utc_iso(hit.stored_at),
                        source_url=source_url,
                    )

            html = self._fetch_item_html(pid)
            stored_at = time.time()
            self._html_cache.set(pid, html, stored_at=stored_at)
            return HtmlResult(
                html=html,
                cid=normalized,
                pid=pid,
                cache="BYPASS" if refresh else "MISS",
                fetched_at=_utc_iso(stored_at),
                source_url=source_url,
            )

    def get_product(self, cid: str, refresh: bool = False) -> ProductResult:
        """返回上游 query/product 的 productVO 原始对象。"""
        normalized = self.normalize_cid(cid)

        if not refresh:
            hit = self._product_cache.get(normalized)
            if hit is not None:
                return ProductResult(
                    product=hit.value,
                    cid=normalized,
                    pid=str(hit.value.get("productId", "")),
                    cache="HIT",
                    fetched_at=_utc_iso(hit.stored_at),
                    source_url=QUERY_PRODUCT_URL,
                )

        lock = self._key_locks.get(f"product:{normalized}")
        with lock:
            if not refresh:
                hit = self._product_cache.get(normalized)
                if hit is not None:
                    return ProductResult(
                        product=hit.value,
                        cid=normalized,
                        pid=str(hit.value.get("productId", "")),
                        cache="HIT",
                        fetched_at=_utc_iso(hit.stored_at),
                        source_url=QUERY_PRODUCT_URL,
                    )

            product = self._query_product(normalized)
            stored_at = time.time()
            self._product_cache.set(normalized, product, stored_at=stored_at)
            pid = str(product.get("productId", ""))
            if pid:
                self._pid_cache.set(normalized, pid, stored_at=stored_at)
            return ProductResult(
                product=product,
                cid=normalized,
                pid=pid,
                cache="BYPASS" if refresh else "MISS",
                fetched_at=_utc_iso(stored_at),
                source_url=QUERY_PRODUCT_URL,
            )

    def item_page_url(self, cid: str, refresh: bool = False) -> str:
        """只解析 PID，不抓商品页；用于 302 跳转。"""
        normalized = self.normalize_cid(cid)
        pid, _ = self._resolve_pid(normalized, refresh=refresh)
        return ITEM_PAGE_URL.format(pid=pid)

    def clear_cache(self) -> None:
        self._pid_cache.clear()
        self._product_cache.clear()
        self._html_cache.clear()

    # -- 内部实现 ---------------------------------------------------------

    def _resolve_pid(self, cid: str, refresh: bool = False) -> tuple[str, float]:
        if not refresh:
            hit = self._pid_cache.get(cid)
            if hit is not None:
                return str(hit.value), hit.stored_at

        lock = self._key_locks.get(f"pid:{cid}")
        with lock:
            if not refresh:
                hit = self._pid_cache.get(cid)
                if hit is not None:
                    return str(hit.value), hit.stored_at

            product, stored_at = self._query_product_cached(cid, refresh=refresh)
            pid = str(product.get("productId", ""))
            if not pid:
                raise UpstreamError(f"上游未返回 {cid} 的 productId")
            self._pid_cache.set(cid, pid, stored_at=stored_at)
            return pid, stored_at

    def _query_product_cached(self, cid: str, refresh: bool = False) -> tuple[dict[str, Any], float]:
        if not refresh:
            hit = self._product_cache.get(cid)
            if hit is not None:
                return hit.value, hit.stored_at
        product = self._query_product(cid)
        stored_at = time.time()
        self._product_cache.set(cid, product, stored_at=stored_at)
        return product, stored_at

    def _query_product(self, cid: str) -> dict[str, Any]:
        payload = {
            "currentPage": 1,
            "pageSize": 10,
            "keyword": cid,
            "sortNumber": 0,
            "spotFilter": 1,
            "discountFilter": 1,
            "hasDataFile": False,
        }
        response = self._request(
            "POST",
            QUERY_PRODUCT_URL,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "Referer": f"https://so.szlcsc.com/global.html?k={cid}",
                "Origin": "https://so.szlcsc.com",
            },
        )

        if response.status_code == 404:
            raise NotFound(f"未找到立创商城商品 {cid}")
        if response.status_code >= 400:
            raise UpstreamError(
                f"上游 query/product 返回 HTTP {response.status_code}",
                detail=QUERY_PRODUCT_URL,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamBlocked(
                "上游返回的不是 JSON（可能触发了风控/人机验证）",
                detail=f"HTTP {response.status_code}, content-type={response.headers.get('Content-Type')}",
            ) from exc

        if data.get("code") not in (200, "200"):
            raise UpstreamError(
                f"上游 query/product 返回异常: code={data.get('code')!r}",
                detail=str(data.get("msg"))[:200],
            )

        records = (
            ((data.get("result") or {}).get("searchResult") or {}).get("productRecordList") or []
        )
        for record in records:
            product = (record or {}).get("productVO") or {}
            if str(product.get("productCode", "")).upper() == cid:
                return product

        raise NotFound(f"未找到立创商城商品 {cid}")

    def _fetch_item_html(self, pid: str) -> bytes:
        url = ITEM_PAGE_URL.format(pid=pid)
        response = self._request(
            "GET",
            url,
            headers={"Referer": "https://item.szlcsc.com/", "Accept": "text/html,*/*"},
        )

        if response.status_code == 404:
            raise NotFound(f"立创商品页不存在（PID {pid}）")
        if response.status_code >= 400:
            raise UpstreamError(
                f"上游商品页返回 HTTP {response.status_code}",
                detail=url,
            )

        html = response.content
        if b"__NEXT_DATA__" not in html:
            raise UpstreamBlocked(
                "上游商品页内容异常（未找到 __NEXT_DATA__，可能被风控拦截）",
                detail=f"HTTP {response.status_code}, bytes={len(html)}",
            )
        return html

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        attempts = self.settings.retries + 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            started = time.time()
            try:
                with self._semaphore:
                    response = self._session.request(
                        method, url, timeout=self.settings.timeout, **kwargs
                    )
            except requests.Timeout as exc:
                last_error = exc
                logger.warning("上游超时 %s %s (attempt %s/%s)", method, url, attempt + 1, attempts)
                if attempt + 1 < attempts:
                    self._backoff(attempt)
                    continue
                raise UpstreamTimeout("上游请求超时，请稍后重试", detail=url) from exc
            except requests.RequestException as exc:
                last_error = exc
                logger.warning("上游连接失败 %s %s: %s", method, url, exc)
                if attempt + 1 < attempts:
                    self._backoff(attempt)
                    continue
                raise UpstreamError("无法连接上游立创商城", detail=f"{type(exc).__name__}: {exc}") from exc

            elapsed_ms = (time.time() - started) * 1000
            logger.info(
                "上游 %s %s -> %s (%.0f ms, attempt %s/%s)",
                method,
                url,
                response.status_code,
                elapsed_ms,
                attempt + 1,
                attempts,
            )

            if response.status_code in RETRYABLE_STATUS and attempt + 1 < attempts:
                self._backoff(attempt)
                continue

            if response.status_code in (403, 429):
                raise UpstreamBlocked(
                    "上游限流或风控拦截（HTTP %s）" % response.status_code,
                    detail=url,
                )
            if response.status_code >= 500:
                raise UpstreamError(
                    f"上游返回 HTTP {response.status_code}",
                    detail=url,
                )
            return response

        raise UpstreamError("上游请求失败", detail=str(last_error))

    @staticmethod
    def _backoff(attempt: int) -> None:
        delay = min(2.0, 0.4 * (2**attempt)) + random.uniform(0, 0.2)
        time.sleep(delay)
