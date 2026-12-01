"""zlcsc_api v2：立创商城元器件信息抓取服务。

服务端只负责把上游页面/主数据原样搬运给客户端，**不解析、不归一化**。
客户端拿到 HTML 后自行从 `#__NEXT_DATA__` / JSON-LD 提取字段。

接口：
- GET /item/{cid}         -> 商品页原始 HTML
- GET /item/{cid}/price   -> query/product 的 productVO 原始 JSON（阶梯价在 productPriceList）
- GET /qrdecode/{raw}     -> 从编带二维码文本解析 C 号并 302
- GET /url/{cid}          -> 302 到立创商品页
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response

from lcsc_client import (
    HtmlResult,
    InvalidCid,
    LcscClient,
    ProductResult,
    UpstreamError,
)

SERVICE_NAME = "zlcsc_api"
SERVICE_VERSION = "2.0.0"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("zlcsc_api")

app = FastAPI(
    title="zlcsc_api",
    version=SERVICE_VERSION,
    description=(
        "立创商城元器件信息抓取服务（v2）。返回上游原始 HTML / JSON，"
        "解析与单位换算由客户端完成。"
    ),
)

client = LcscClient()

EXPOSED_HEADERS = [
    "X-Lcsc-Product-Code",
    "X-Lcsc-Product-Id",
    "X-Lcsc-Source-Url",
    "X-Lcsc-Fetched-At",
    "X-Lcsc-Cache",
]

app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=EXPOSED_HEADERS,
)


# ---------------------------------------------------------------------------
# 异常处理
# ---------------------------------------------------------------------------


@app.exception_handler(UpstreamError)
async def handle_upstream_error(_: Request, exc: UpstreamError) -> JSONResponse:
    logger.warning("请求失败 [%s] %s (%s)", exc.code, exc.message, exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "detail": exc.detail,
            }
        },
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("未处理的异常: %s", exc)
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "服务内部错误",
                "detail": type(exc).__name__,
            }
        },
    )


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _cache_headers(result: HtmlResult | ProductResult) -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "X-Lcsc-Product-Code": result.cid,
        "X-Lcsc-Product-Id": result.pid,
        "X-Lcsc-Source-Url": result.source_url,
        "X-Lcsc-Fetched-At": result.fetched_at,
        "X-Lcsc-Cache": result.cache,
    }


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@app.get("/", summary="健康检查")
@app.get("/health", summary="健康检查", include_in_schema=False)
def health() -> dict[str, str]:
    return {
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "status": "ok",
        "upstream": "https://item.szlcsc.com",
    }


@app.get(
    "/item/{cid}",
    summary="获取器件详情页原始 HTML",
    response_class=Response,
    responses={
        200: {"content": {"text/html": {}}, "description": "立创商品页原始 HTML"},
        400: {"description": "C 号格式错误"},
        404: {"description": "商品不存在"},
        502: {"description": "上游被风控或返回异常"},
        504: {"description": "上游超时"},
    },
)
def get_item_html(
    cid: str,
    refresh: int = Query(0, ge=0, le=1, description="1 = 跳过服务端缓存，强制回源"),
) -> Response:
    result = client.get_item_html(cid, refresh=bool(refresh))
    return Response(
        content=result.html,
        media_type="text/html; charset=utf-8",
        headers=_cache_headers(result),
    )


@app.get(
    "/item/{cid}/price",
    summary="获取产品主数据原始 JSON（含阶梯价）",
    responses={
        200: {"description": "上游 query/product 的 productVO 原始对象"},
        400: {"description": "C 号格式错误"},
        404: {"description": "商品不存在"},
        502: {"description": "上游被风控或返回异常"},
        504: {"description": "上游超时"},
    },
)
def get_item_price(
    cid: str,
    refresh: int = Query(0, ge=0, le=1, description="1 = 跳过服务端缓存，强制回源"),
) -> JSONResponse:
    result = client.get_product(cid, refresh=bool(refresh))
    return JSONResponse(content=result.product, headers=_cache_headers(result))


@app.get(
    "/qrdecode/{raw:path}",
    summary="解析编带二维码文本并跳转到 /item/{cid}",
    status_code=302,
    response_class=RedirectResponse,
)
def qrdecode(raw: str) -> RedirectResponse:
    cid = client.extract_cid_from_qr(raw)
    if cid is None:
        raise InvalidCid(
            "二维码文本中未找到 pc:Cxxxxx 形式的立创商品编号",
            detail=(raw or "")[:200],
        )
    return RedirectResponse(url=f"/item/{cid}", status_code=302)


@app.get(
    "/url/{cid}",
    summary="跳转到立创商品页",
    status_code=302,
    response_class=RedirectResponse,
)
def redirect_to_item(cid: str) -> RedirectResponse:
    return RedirectResponse(url=client.item_page_url(cid), status_code=302)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
