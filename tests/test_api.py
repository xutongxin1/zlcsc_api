"""离线单测：不访问真实上游，全部用假响应替换。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from lcsc_client import (
    HtmlResult,
    InvalidCid,
    LcscClient,
    NotFound,
    ProductResult,
    Settings,
    UpstreamBlocked,
    _TTLCache,
)

api = TestClient(main.app)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        json_data=None,
        content: bytes = b"",
        headers: dict | None = None,
    ) -> None:
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


def _html_result(**overrides) -> HtmlResult:
    data = {
        "html": b'<!doctype html><html><script id="__NEXT_DATA__" type="application/json">{}</script></html>',
        "cid": "C2286",
        "pid": "2659",
        "cache": "MISS",
        "fetched_at": "2026-12-01T16:00:00Z",
        "source_url": "https://item.szlcsc.com/2659.html",
    }
    data.update(overrides)
    return HtmlResult(**data)


def _product_result(**overrides) -> ProductResult:
    data = {
        "product": {
            "productCode": "C2286",
            "productId": "2659",
            "productModel": "KT-0603R",
            "convesionRatio": 100,
            "productPriceList": [{"startPurchasedNumber": 1, "productPrice": 0.0466}],
        },
        "cid": "C2286",
        "pid": "2659",
        "cache": "MISS",
        "fetched_at": "2026-12-01T16:00:00Z",
        "source_url": "https://so.szlcsc.com/query/product",
    }
    data.update(overrides)
    return ProductResult(**data)


# ---------------------------------------------------------------------------
# 接口层
# ---------------------------------------------------------------------------


def test_health() -> None:
    response = api.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_item_html_ok(monkeypatch) -> None:
    monkeypatch.setattr(main.client, "get_item_html", lambda cid, refresh=False: _html_result())

    response = api.get("/item/C2286")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["x-lcsc-product-id"] == "2659"
    assert response.headers["x-lcsc-product-code"] == "C2286"
    assert response.headers["x-lcsc-cache"] == "MISS"
    assert response.headers["cache-control"] == "no-store"
    assert b"__NEXT_DATA__" in response.content


def test_item_html_refresh_passthrough(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake(cid: str, refresh: bool = False) -> HtmlResult:
        captured["cid"] = cid
        captured["refresh"] = refresh
        return _html_result(cache="BYPASS")

    monkeypatch.setattr(main.client, "get_item_html", fake)

    response = api.get("/item/c2286", params={"refresh": 1})

    assert response.status_code == 200
    assert captured == {"cid": "c2286", "refresh": True}
    assert response.headers["x-lcsc-cache"] == "BYPASS"


def test_item_html_invalid_cid() -> None:
    response = api.get("/item/KT-0603R")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_CID"


def test_item_html_not_found(monkeypatch) -> None:
    def fake(cid: str, refresh: bool = False):
        raise NotFound("未找到立创商城商品 C99999999")

    monkeypatch.setattr(main.client, "get_item_html", fake)

    response = api.get("/item/C99999999")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_item_html_upstream_blocked(monkeypatch) -> None:
    def fake(cid: str, refresh: bool = False):
        raise UpstreamBlocked("上游限流或风控拦截（HTTP 403）")

    monkeypatch.setattr(main.client, "get_item_html", fake)

    response = api.get("/item/C2286")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "UPSTREAM_BLOCKED"


def test_item_price_ok(monkeypatch) -> None:
    monkeypatch.setattr(main.client, "get_product", lambda cid, refresh=False: _product_result())

    response = api.get("/item/C2286/price")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["productCode"] == "C2286"
    assert body["productPriceList"][0]["startPurchasedNumber"] == 1
    assert response.headers["x-lcsc-cache"] == "MISS"


def test_qrdecode_redirect() -> None:
    raw = "on:SO24051710142,pc:C16780,pm:CL21A476MQYNNNE,qty:20,mc:null,cc:1,pdi:114326866,hp:0"
    response = api.get(f"/qrdecode/{raw}", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "/item/C16780"


def test_qrdecode_invalid() -> None:
    response = api.get("/qrdecode/on:SO24051710142,qty:20")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_CID"


def test_url_redirect(monkeypatch) -> None:
    monkeypatch.setattr(
        main.client,
        "item_page_url",
        lambda cid, refresh=False: "https://item.szlcsc.com/2659.html",
    )

    response = api.get("/url/C2286", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "https://item.szlcsc.com/2659.html"


# ---------------------------------------------------------------------------
# 客户端层（假上游）
# ---------------------------------------------------------------------------


def _make_client() -> LcscClient:
    return LcscClient(Settings(timeout=(1, 1), retries=0, concurrency=2))


def _patch_session(client: LcscClient, monkeypatch, handler) -> None:
    monkeypatch.setattr(client, "_session", SimpleNamespace(request=handler))


def test_client_normalize_cid() -> None:
    assert LcscClient.normalize_cid(" c2286 ") == "C2286"
    assert LcscClient.normalize_cid("C2286") == "C2286"
    with pytest.raises(InvalidCid):
        LcscClient.normalize_cid("KT-0603R")
    with pytest.raises(InvalidCid):
        LcscClient.normalize_cid("")


def test_client_qr_extract() -> None:
    assert LcscClient.extract_cid_from_qr("x,pc:C16780,y") == "C16780"
    assert LcscClient.extract_cid_from_qr("x,pc:16780,y") is None
    assert LcscClient.extract_cid_from_qr("nothing") is None


def test_client_cache_and_call_count(monkeypatch) -> None:
    client = _make_client()
    calls: list[tuple[str, str]] = []

    def handler(method: str, url: str, **_: object) -> FakeResponse:
        calls.append((method, url))
        if url.startswith("https://so.szlcsc.com"):
            return FakeResponse(
                json_data={
                    "code": 200,
                    "result": {
                        "searchResult": {
                            "productRecordList": [
                                {
                                    "productVO": {
                                        "productCode": "C2286",
                                        "productId": "2659",
                                        "productPriceList": [
                                            {"startPurchasedNumber": 1, "productPrice": 0.0466}
                                        ],
                                    }
                                }
                            ]
                        }
                    },
                }
            )
        return FakeResponse(content=b'<html><script id="__NEXT_DATA__"></script></html>')

    _patch_session(client, monkeypatch, handler)

    first = client.get_item_html("c2286")
    second = client.get_item_html("C2286")

    assert first.cache == "MISS"
    assert second.cache == "HIT"
    assert len(calls) == 2  # 一次 query/product + 一次商品页


def test_client_not_found(monkeypatch) -> None:
    client = _make_client()

    def handler(method: str, url: str, **_: object) -> FakeResponse:
        return FakeResponse(json_data={"code": 200, "result": {"searchResult": {"productRecordList": []}}})

    _patch_session(client, monkeypatch, handler)

    with pytest.raises(NotFound):
        client.get_product("C99999999")


def test_client_rejects_wrong_product(monkeypatch) -> None:
    client = _make_client()

    def handler(method: str, url: str, **_: object) -> FakeResponse:
        return FakeResponse(
            json_data={
                "code": 200,
                "result": {
                    "searchResult": {
                        "productRecordList": [
                            {"productVO": {"productCode": "C24477", "productId": "123"}}
                        ]
                    }
                },
            }
        )

    _patch_session(client, monkeypatch, handler)

    with pytest.raises(NotFound):
        client.get_product("C2286")


def test_client_waf_html_instead_of_json(monkeypatch) -> None:
    client = _make_client()

    def handler(method: str, url: str, **_: object) -> FakeResponse:
        return FakeResponse(status_code=200, content=b"<html>waf</html>")

    _patch_session(client, monkeypatch, handler)

    with pytest.raises(UpstreamBlocked):
        client.get_product("C2286")


def test_client_item_page_404_is_not_found(monkeypatch) -> None:
    client = _make_client()

    def handler(method: str, url: str, **_: object) -> FakeResponse:
        if url.startswith("https://so.szlcsc.com"):
            return FakeResponse(
                json_data={
                    "code": 200,
                    "result": {
                        "searchResult": {
                            "productRecordList": [
                                {"productVO": {"productCode": "C2286", "productId": "2659"}}
                            ]
                        }
                    },
                }
            )
        return FakeResponse(status_code=404, content=b"not found", headers={"Content-Type": "text/html"})

    _patch_session(client, monkeypatch, handler)

    with pytest.raises(NotFound):
        client.get_item_html("C2286")


def test_client_query_404_is_not_found(monkeypatch) -> None:
    client = _make_client()

    def handler(method: str, url: str, **_: object) -> FakeResponse:
        return FakeResponse(status_code=404, content=b"not found")

    _patch_session(client, monkeypatch, handler)

    with pytest.raises(NotFound):
        client.get_product("C2286")


def test_ttl_cache_expiry() -> None:
    cache = _TTLCache(ttl=0.01, maxsize=2)
    cache.set("k", "v")
    assert cache.get("k") is not None
    import time

    time.sleep(0.02)
    assert cache.get("k") is None


def test_ttl_cache_eviction() -> None:
    import time

    now = time.time()
    cache = _TTLCache(ttl=60, maxsize=2)
    cache.set("a", 1, stored_at=now - 3)
    cache.set("b", 2, stored_at=now - 2)
    cache.set("c", 3, stored_at=now - 1)
    assert cache.get("a") is None
    assert cache.get("b").value == 2
    assert cache.get("c").value == 3
