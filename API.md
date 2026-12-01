# zlcsc_api 接口手册（v2）

- 服务版本：**2.0.0**
- 更新日期：2026-12-01
- 适用对象：客户端开发（Web / 桌面端 / Node / 移动端均可）
- 数据来源：立创商城公开商品页（`item.szlcsc.com`）与站内搜索接口（`so.szlcsc.com`）

> **一句话**：本服务把立创商品页的 **原始 HTML** 和上游产品主数据的 **原始 JSON** 原样返回，
> 服务端不做任何字段解析与单位换算；客户端自己从 HTML 里的 `__NEXT_DATA__` / JSON-LD 中提取数据。

---

## 目录

1. [这次改了什么](#1-这次改了什么)
2. [设计约定](#2-设计约定)
3. [启动服务](#3-启动服务)
4. [通用约定](#4-通用约定)
5. [接口 1：GET /item/{cid}（HTML）](#5-接口-1get-itemcidhtml)
6. [接口 2：GET /item/{cid}/price（JSON）](#6-接口-2get-itemcidpricejson)
7. [辅助接口](#7-辅助接口)
8. [客户端解析指南（HTML）](#8-客户端解析指南html)
9. [价格与单位换算](#9-价格与单位换算)
10. [缓存、刷新与限流](#10-缓存刷新与限流)
11. [错误处理](#11-错误处理)
12. [从 v1 迁移](#12-从-v1-迁移)
13. [稳定性建议](#13-稳定性建议)
14. [附录](#14-附录)

---

## 1. 这次改了什么

| | v1（已失效） | v2（本版本） |
|---|---|---|
| `/item/{CID}` 返回 | 服务端解析好的 JSON（中文键） | **上游商品页原始 HTML** |
| 价格 | 服务端从商品页 `entireProductPriceList` 取 | 独立 JSON 端点 `/item/{cid}/price`，原样返回 `productVO` |
| 找 PID | 抓搜索页 HTML（`meta[itemprop=url]`） | 调 `POST https://so.szlcsc.com/query/product` |
| 失败原因 | 搜索页被 WAF 拦截（HTTP 203）；商品页价格字段已迁移 | 不再依赖上述两处 |
| 解析位置 | 服务端（lxml） | **客户端** |

v1 失效的实测证据（2026-12-01）：

```text
GET https://so.szlcsc.com/global.html?k=C2286
→ 203，4021 字节 JS challenge，页面中 itemprop 出现 0 次
→ v1 search_page_spider() 抛 IndexError

商品页全文检索 entireProductPriceList / productPriceList
→ 0 次命中；价格改由带签名的接口下发
→ v1 component_page_spider() 抛 KeyError: '商品编号'
```

v2 的上游实测（同日）：

```text
POST https://so.szlcsc.com/query/product  {"keyword":"C2286", ...}
→ 200 JSON，productRecordList[0].productVO 含 productId=2659、productPriceList

GET https://item.szlcsc.com/2659.html
→ 200，~148 KB HTML，__NEXT_DATA__ 含 paramList(14 项)、pdfFileDetailVO、
  gd/jsWarehouseStockNumber、商品图；不含阶梯价
```

---

## 2. 设计约定

1. **服务端不解析**：不做字段映射、不做单位换算、不拼价格字符串。
   服务端只做四件事：校验 C 号、C 号→PID、回源取数、缓存/限流/错误映射。
2. **响应体 = 上游原样**：
   - `/item/{cid}` 的 HTML 与 `https://item.szlcsc.com/{PID}.html` **逐字节一致**；
   - `/item/{cid}/price` 的 JSON 与 `query/product` 返回的 `productVO` 对象一致。
3. **单位口径保持上游原值**：`productPriceList` 的数量是**包装单位**（1 = 1 包/1 盘/1 袋），
   换算成"个"的公式见 [§9](#9-价格与单位换算)。
4. **时间统一 UTC ISO-8601**（如 `2026-12-01T16:01:50.137531Z`），响应头里的时间就是服务端**抓取上游的时刻**。
5. **字符集 UTF-8**；HTML 响应默认经过 gzip 压缩（`Content-Encoding: gzip`）。

---

## 3. 启动服务

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

默认地址：`http://127.0.0.1:8000`。交互式文档：`/docs`（Swagger UI）、`/openapi.json`。

可选环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `LCSC_TIMEOUT` | `5,20` | 连接/读取超时（秒），逗号分隔 |
| `LCSC_RETRIES` | `2` | 失败重试次数（总尝试次数 = 1 + 该值） |
| `LCSC_CONCURRENCY` | `4` | 同时访问上游的上限 |
| `LCSC_PRICE_TTL` | `600` | `productVO` 缓存秒数 |
| `LCSC_HTML_TTL` | `600` | 商品页 HTML 缓存秒数 |
| `LCSC_PID_TTL` | `604800` | C 号→PID 映射缓存秒数（7 天） |
| `LCSC_USER_AGENT` | 桌面 Chrome UA | 访问上游使用的 UA |

---

## 4. 通用约定

### 4.1 请求

- 方法：全部为 `GET`（`/price` 也是 GET）。
- 无需鉴权、无需 Cookie。
- 支持 CORS：`Access-Control-Allow-Origin: *`，可在浏览器里直接 `fetch`。
- 暴露给浏览器的响应头：

```text
X-Lcsc-Product-Code, X-Lcsc-Product-Id, X-Lcsc-Source-Url,
X-Lcsc-Fetched-At, X-Lcsc-Cache
```

### 4.2 公共响应头

| 头 | 出现位置 | 含义 |
|---|---|---|
| `X-Lcsc-Product-Code` | 成功响应 | 归一化后的 C 号（大写），如 `C2286` |
| `X-Lcsc-Product-Id` | 成功响应 | 立创商品 PID，如 `2659` |
| `X-Lcsc-Source-Url` | 成功响应 | 本次数据的上游地址 |
| `X-Lcsc-Fetched-At` | 成功响应 | 上游抓取时刻（UTC ISO-8601）；缓存命中时是**首次抓取**的时间 |
| `X-Lcsc-Cache` | 成功响应 | `HIT`（命中缓存）/ `MISS`（回源后写入）/ `BYPASS`（`refresh=1` 强制回源） |
| `Cache-Control` | 所有响应 | 固定 `no-store`，浏览器/CDN 不缓存，缓存策略在服务端 |

### 4.3 `refresh` 参数

两个数据接口都支持 `?refresh=1`：

- 跳过服务端缓存，强制回源，并把新结果写回缓存；
- 不传或传 `0` 走正常缓存逻辑；
- 传其他值会得到 `422`（FastAPI 参数校验，响应体为 `{"detail":[...]}`，不是本服务的错误结构）。

### 4.4 错误响应

除 `422` 外，所有错误统一为：

```json
{
  "error": {
    "code": "NOT_FOUND",
    "message": "未找到立创商城商品 C99999999",
    "detail": null
  }
}
```

- `Content-Type: application/json`
- `message` 可直接展示给用户；`detail` 供排查，可能是 `null`。
- 完整错误码见 [§11](#11-错误处理)。

---

## 5. 接口 1：`GET /item/{cid}`（HTML）

按 C 号返回立创商品详情页的原始 HTML。

### 5.1 请求

```http
GET /item/C2286 HTTP/1.1
Host: 127.0.0.1:8000
```

| 参数 | 位置 | 必填 | 说明 |
|---|---|---|---|
| `cid` | 路径 | 是 | `C` + 数字，大小写不敏感，长度 1~9 位数字，如 `C2286`、`c2286` |
| `refresh` | 查询 | 否 | `1` = 跳过服务端缓存 |

### 5.2 响应

```http
HTTP/1.1 200 OK
Content-Type: text/html; charset=utf-8
Content-Length: 157124
Cache-Control: no-store
X-Lcsc-Product-Code: C2286
X-Lcsc-Product-Id: 2659
X-Lcsc-Source-Url: https://item.szlcsc.com/2659.html
X-Lcsc-Fetched-At: 2026-12-01T16:01:50.137531Z
X-Lcsc-Cache: HIT
Vary: Accept-Encoding
```

响应体是**完整的 HTML 文档**，与上游逐字节一致（实测 sha256 相同）：

- `<html lang="zh-CN">`，含页面 `__NEXT_DATA__`、JSON-LD、外链 JS/CSS；
- 体积约 120~200 KB（未压缩），gzip 后约 25~40 KB；
- HTML 内的静态资源使用绝对地址（`https://static.szlcsc.com/...`），如需在 WebView 里直接渲染，可原样加载；但**推荐只解析数据、不渲染整页**（页面含第三方统计脚本）。

### 5.3 状态码

| HTTP | 场景 |
|---|---|
| 200 | 成功 |
| 400 | `cid` 不是 `C+数字` |
| 404 | 立创没有这个 C 号（或商品已下架） |
| 422 | `refresh` 取值非法 |
| 502 | 上游被风控拦截 / 返回异常 / 连接失败 |
| 504 | 上游超时 |

### 5.4 curl 示例

```bash
curl -s http://127.0.0.1:8000/item/C2286 -o C2286.html
curl -sI http://127.0.0.1:8000/item/C2286          # 只看响应头
curl -s 'http://127.0.0.1:8000/item/c2286?refresh=1' -o C2286.html
```

---

## 6. 接口 2：`GET /item/{cid}/price`（JSON）

返回上游 `query/product` 中命中的 `productVO` 对象（**原样，未做单位换算**）。
阶梯价在 `productVO.productPriceList` 里。

### 6.1 请求

```http
GET /item/C25804/price HTTP/1.1
Host: 127.0.0.1:8000
```

| 参数 | 位置 | 必填 | 说明 |
|---|---|---|---|
| `cid` | 路径 | 是 | 同接口 1 |
| `refresh` | 查询 | 否 | `1` = 跳过服务端缓存 |

### 6.2 响应

```http
HTTP/1.1 200 OK
Content-Type: application/json
Cache-Control: no-store
X-Lcsc-Product-Code: C25804
X-Lcsc-Product-Id: 26547
X-Lcsc-Source-Url: https://so.szlcsc.com/query/product
X-Lcsc-Fetched-At: 2026-12-01T16:05:12.482113Z
X-Lcsc-Cache: MISS
```

响应体是 `productVO` 对象本身（不是 `{code, result}` 外壳）。字段有 70+ 个，下面只列客户端常用字段：

| 字段 | 类型 | 示例（C2286） | 说明 |
|---|---|---|---|
| `productId` | string | `"2659"` | 立创 PID，拼商品页用 |
| `productCode` | string | `"C2286"` | C 号（与请求一致） |
| `productModel` | string | `"KT-0603R"` | 型号 / MPN |
| `productName` | string | `"0603 红灯 高亮"` | 商品名 |
| `productType` | string | `"发光二极管/LED"` | 分类 |
| `productGradePlateName` | string | `"KENTO"` | 品牌 |
| `encapsulationModel` | string | `"0603"` | 封装 |
| `productUnit` | string | `"个"` | 销售单位 |
| `remark` | string | `"特性：外观尺寸…"` | 商品描述 |
| `convesionRatio` | int | `100` | **包装倍数：1 包装单位 = N 个** |
| `theRatio` | int | `100` | 与 `convesionRatio` 通常相同，换算请用 `convesionRatio` |
| `minBuyNumber` | int | `1` | 最小起订（**包装单位**） |
| `maxBuyNumber` | int | `-1` | 最大购买量，`-1` = 不限 |
| `productMinEncapsulationNumber` | int | `4000` | 最小整包数量（个） |
| `productMinEncapsulationUnit` | string | `"圆盘"` | 整包单位（圆盘/袋/管…） |
| `productPriceList` | array | 见 §6.3 | **阶梯价（包装单位口径）** |
| `stockNumber` | int | `5445269` | 总库存（原样） |
| `validStockNumber` | int | `54452` | 有效库存（原样） |
| `hasStockNow` | string | `"yes"` / `"no"` | 是否有现货 |
| `gdWarehouseStockNumber` | int/null | `null` | 广东仓库存，**本接口可能为 `null`** |
| `jsWarehouseStockNumber` | int/null | `null` | 江苏仓库存，**本接口可能为 `null`** |
| `breviaryImageUrl` | string | `…/breviary/….jpg` | 主图（缩略图） |
| `bigImageUrl` | string | `…/middle/….jpg` | 中图 |
| `luceneBreviaryImageUrls` | string | `a.jpg<$>b.jpg` | 多图，`<$>` 分隔 |
| `fileTypeVOList` | array | 见 §6.5 | 手册/认证文件分组 |
| `pdfDESProductId` | string | `"08DB…"` | 立创 EDA 器件 ID（可忽略） |
| `recentlySalesCount` | int | `36366` | 近期销量 |
| `isEnvironment` | bool | `true` | 是否环保物料 |

> 完整字段清单见 `/item/{cid}/price` 实际响应；服务端不裁剪字段。

### 6.3 `productPriceList`：阶梯价

每一项：

```json
{
  "startPurchasedNumber": 1,
  "endPurchasedNumber": 9,
  "productPrice": 0.0466,
  "spNumber": 1,
  "epNumber": 9,
  "thePrice": 0.0466,
  "minEncapsulationUnitPrice": 186.4
}
```

| 字段 | 含义 |
|---|---|
| `startPurchasedNumber` | 该档起始数量（**包装单位**） |
| `endPurchasedNumber` | 该档结束数量（包装单位），`-1` = 无上限 |
| `productPrice` | 该档单价（元 / 个） |
| `minEncapsulationUnitPrice` | 该档整包价（元 / 包装），≈ `productPrice × productMinEncapsulationNumber` |
| `spNumber` / `epNumber` / `thePrice` | 上游同义字段，可忽略 |

C2286 实测（`convesionRatio = 100`）：

```json
[
  {"startPurchasedNumber": 1,    "endPurchasedNumber": 9,    "productPrice": 0.0466},
  {"startPurchasedNumber": 10,   "endPurchasedNumber": 39,   "productPrice": 0.0356},
  {"startPurchasedNumber": 40,   "endPurchasedNumber": 79,   "productPrice": 0.0278},
  {"startPurchasedNumber": 80,   "endPurchasedNumber": 479,  "productPrice": 0.0241},
  {"startPurchasedNumber": 480,  "endPurchasedNumber": 999,  "productPrice": 0.0226},
  {"startPurchasedNumber": 1000, "endPurchasedNumber": -1,   "productPrice": 0.0216}
]
```

### 6.4 库存提示

- `gdWarehouseStockNumber` / `jsWarehouseStockNumber` 在 `query/product` 里**可能为 `null`**（实测 C2286、C25804 都是 `null`）。
- 需要分仓库存时，请用接口 1 的 HTML：`webData.gdWarehouseStockNumber` / `jsWarehouseStockNumber` / `smtStockNumber` / `totalStockNumber`。
- `stockNumber`、`validStockNumber` 口径以立创页面为准，本服务只透传。

### 6.5 `fileTypeVOList`：手册与认证文件

```json
[
  {"fileType": "pdf_property",                "detailVOList": [{"fileName": "wj1734475.pdf", "fileUrl": "/upload/public/pdf/source/…pdf"}]},
  {"fileType": "certification_data_property", "detailVOList": [{"fileName": "…ROHS认证….pdf", "fileUrl": "…"}]},
  {"fileType": "industry_information",        "detailVOList": [{"fileName": "…选型手册….pdf", "fileUrl": "…"}]}
]
```

- 数据手册取 `fileType == "pdf_property"` 的第一项；
- 文件地址拼接：`https://atta.szlcsc.com` + `fileUrl`（实测可直接下载，`200 application/pdf`）；
- `fileName` 不保证带扩展名（实测 C25804 的 `fileName` 为 `"wj01897"`，无 `.pdf`）。

---

## 7. 辅助接口

### 7.1 `GET /qrdecode/{raw}` — 编带二维码跳转

编带二维码文本形如：

```text
on:SO24051710142,pc:C16780,pm:CL21A476MQYNNNE,qty:20,mc:null,cc:1,pdi:114326866,hp:0
```

服务端用正则 `pc:([^,}]+)` 取出 C 号，然后 `302` 到 `/item/{C号}`：

```http
GET /qrdecode/on:SO24051710142,pc:C16780,pm:CL21A476MQYNNNE,qty:20,mc:null,cc:1,pdi:114326866,hp:0
→ 302 Location: /item/C16780
```

文本里没有合法 C 号 → `400 INVALID_CID`。
客户端也可以自己解析（正则同上），直接请求 `/item/{cid}`，效果一致。

### 7.2 `GET /url/{cid}` — 跳转到立创商品页

```http
GET /url/C2286 → 302 Location: https://item.szlcsc.com/2659.html
```

用于"在立创商城打开"按钮；不会再经过搜索页。

### 7.3 `GET /`、`GET /health` — 健康检查

```json
{"service":"zlcsc_api","version":"2.0.0","status":"ok","upstream":"https://item.szlcsc.com"}
```

---

## 8. 客户端解析指南（HTML）

### 8.1 解析入口

HTML 里有三块结构化数据，按优先级使用：

| 数据块 | 选择器 | 内容 |
|---|---|---|
| ① 页面主数据 | `script#__NEXT_DATA__` | 商品记录、参数表、库存、手册、图片 |
| ② JSON-LD | `script[type="application/ld+json"]` | 商品图（大图）、手册、价格、品牌（兜底） |
| ③ 单价格 | `__NEXT_DATA__.props.pageProps.price` | **一个**单价（最低档），不是阶梯价 |

`__NEXT_DATA__` 的实际标签（2026-12-01）：

```html
<script id="__NEXT_DATA__" type="application/json" crossorigin="anonymous">{…}</script>
```

**浏览器 / 有 DOM 的环境：**

```js
const html = await (await fetch(`/item/${cid}`)).text();
const doc = new DOMParser().parseFromString(html, 'text/html');
const node = doc.querySelector('script#__NEXT_DATA__');
if (!node) throw new Error('页面结构变化：未找到 __NEXT_DATA__');
const next = JSON.parse(node.textContent);
const webData = next.props.pageProps.webData;
```

**Node / Python / Go 等无 DOM 环境：**

```js
const m = html.match(/<script id="__NEXT_DATA__"[^>]*>([\s\S]*?)<\/script>/);
const next = JSON.parse(m[1]);
```

> `__NEXT_DATA__` 里可能出现 `\u003c` 之类的 JSON 转义，`JSON.parse` 会自动还原；
> 抓取时按"第一个 `</script>` 结束"即可，页面里没有嵌套 script。

### 8.2 路径总览

```text
__NEXT_DATA__
└─ props
   └─ pageProps
      ├─ price                       # 单个价格（最低档，CNY）
      ├─ productPdfDesc              # 手册描述（可选）
      └─ webData
         ├─ productRecord            # 商品主记录
         │  ├─ productId / productCode / productModel / productName
         │  ├─ productType / encapsulationModel / productGradePlateName
         │  ├─ productUnit / productMinEncapsulationUnit
         │  ├─ minBuyNumber / convesionRatio / productMinEncapsulationNumber
         │  ├─ remark
         │  ├─ stockNumber / validStockNumber / hasStockNow
         │  ├─ luceneBreviaryImageUrls
         │  └─ fileTypeVOList[]
         ├─ paramList[]              # 规格参数表
         ├─ pdfFileDetailVO          # 主数据手册
         ├─ brandVO
         ├─ gdWarehouseStockNumber / jsWarehouseStockNumber
         ├─ smtStockNumber / totalStockNumber
         └─ currentCatalog
```

### 8.3 字段映射表（v1 字段 → v2 提取位置）

| v1 字段 | v2 来源（`webData` 简写） | 规则 |
|---|---|---|
| 商品编号 | `productRecord.productCode` | 原样 |
| 名称 / 型号 | `productRecord.productModel` | 原样（= MPN） |
| 商品名 | `productRecord.productName` | 原样 |
| 品牌 | `productRecord.productGradePlateName` | 原样（如 `UNI-ROYAL(厚声)`） |
| 分类 | `productRecord.productType` | 原样（如 `发光二极管/LED`） |
| 封装 | `productRecord.encapsulationModel` | 原样（如 `0603`） |
| 描述 | `productRecord.remark` | 原样 |
| 商品参数 | `paramList[]` | `{parameterName: parameterValue}`，**跳过值为 `-` 的项** |
| 库存 | `gdWarehouseStockNumber` / `jsWarehouseStockNumber` / `smtStockNumber` / `totalStockNumber` | 原样；含义见 §8.7 |
| 图片链接 | `productRecord.luceneBreviaryImageUrls`（`<$>` 分隔）或 JSON-LD `image[]` | 见 §8.5 |
| 数据手册 | `pdfFileDetailVO.fileUrl` | 拼 `https://atta.szlcsc.com` |
| 数据手册名称 | `pdfFileDetailVO.fileName` | 可能无扩展名 |
| PID | `productRecord.productId` | 也可读响应头 `X-Lcsc-Product-Id` |
| 价格 | 接口 `/item/{cid}/price` 的 `productPriceList` | 见 §9 |
| `sch_svg` / `pcb_svg` | **不再提供** | 本期未接入 |

字段路径完整前缀：`__NEXT_DATA__.props.pageProps.webData.productRecord.productCode` 等。

### 8.4 规格参数 `paramList`

```json
[
  {"parameterName": "灯头类型", "parameterValue": "1.6mmx0.8mm方形灯头", "parameterDetailValue": "1.6mmx0.8mm方形灯头", "parameterCode": "param_14897"},
  {"parameterName": "正向压降(Vf)", "parameterValue": "1.8V~2.4V", "parameterDetailValue": "1.8V~2.4V", "parameterCode": "param_13421_s"},
  {"parameterName": "色温", "parameterValue": "-", "parameterDetailValue": "-", "parameterCode": "param_13422_n"}
]
```

- 转成对象：`Object.fromEntries(paramList.map(p => [p.parameterName, p.parameterValue]))`；
- **推荐跳过值为 `-` 的项**（与 v1 行为一致：C2286 的 `色温`、`载带方式` 会被剔除，最终 12 项）；
- `parameterValue` 与 `parameterDetailValue` 实测基本一致，取 `parameterValue` 即可；
- **顺序不稳定**（上游是 map 语义），客户端不要依赖顺序，按名称取用。

### 8.5 图片

两个来源：

| 来源 | 路径 | 特点 |
|---|---|---|
| 页面记录 | `productRecord.luceneBreviaryImageUrls` | 字符串，`<$>` 分隔，`/product/breviary/` 缩略图；**可能混入认证证书图**（路径含 `/brand/product/certificate/`） |
| JSON-LD | `@graph` 中 `@type == "Product"` 节点的 `image[]` | `/product/source/` 大图，**只含商品图**，推荐优先使用 |

```js
const images = webData.productRecord.luceneBreviaryImageUrls.split('<$>').filter(Boolean);
const productOnly = images.filter(u => u.includes('/product/breviary/'));
```

实测 C2286 两个来源的图片文件名一一对应，只是 `breviary`（缩略图）与 `source`（大图）目录不同。

### 8.6 数据手册

```json
"pdfFileDetailVO": {
  "fileName": "wj1734475.pdf",
  "fileUrl": "/upload/public/pdf/source/20250710/341BE2DA62FEA2703A5826A4929F82B0.pdf",
  "urlSign": "?Expires=4070880000&OSSAccessKeyId=…&Signature=…&response-content-disposition=attachment%3Bfilename%3D…"
}
```

两种拼法（实测均 200 `application/pdf`）：

| 用途 | URL | 行为 |
|---|---|---|
| 页面内预览 / 在线打开 | `https://atta.szlcsc.com` + `fileUrl` | inline 显示 |
| 下载并保留中文文件名 | `https://atta.szlcsc.com` + `fileUrl` + `urlSign` | `Content-Disposition: attachment`，文件名在 `urlSign` 里 |

- 多份手册/认证：`productRecord.fileTypeVOList[]`，按 `fileType` 分组
  （`pdf_property` 规格书、`certification_data_property` 认证、`industry_information` 选型手册）；
- JSON-LD 兜底：`Product.subjectOf.url` 是同一份规格书。

### 8.7 库存

| 字段 | 含义 | 实测 C2286 |
|---|---|---|
| `gdWarehouseStockNumber` | 广东仓库存 | `5445200` |
| `jsWarehouseStockNumber` | 江苏仓库存 | `0` |
| `totalStockNumber` | 现货仓合计（≈ 广东 + 江苏） | `5445200` |
| `smtStockNumber` | SMT 仓库存（嘉立创 SMT 备料） | `8129910` |
| `productRecord.stockNumber` | 立创总库存（原样） | `5445269` |
| `productRecord.validStockNumber` | 有效库存（原样） | `54452` |
| `productRecord.hasStockNow` | `"yes"` / `"no"` | `"yes"` |

> `stockNumber` 与 `validStockNumber` 的口径由立创定义，本服务不解释；
> 需要"能不能买"的判断时，优先看 `hasStockNow` 和页面展示。

### 8.8 JSON-LD（兜底）

`<script type="application/ld+json">` 是一个 `@graph` 文档，其中 `@type == "Product"` 的节点：

```json
{
  "@type": "Product",
  "name": "KENTO KT-0603R",
  "url": "https://item.szlcsc.com/2659.html",
  "image": ["https://alimg.szlcsc.com/upload/public/product/source/…jpg", "…"],
  "sku": "C2286",
  "mpn": "KT-0603R",
  "brand": {"@type": "Brand", "name": "KENTO"},
  "manufacturer": {"@type": "Organization", "name": "KENTO"},
  "category": "发光二极管/LED",
  "subjectOf": {"@type": "CreativeWork", "url": "https://atta.szlcsc.com/upload/public/pdf/…pdf"},
  "offers": {
    "@type": "Offer",
    "priceCurrency": "CNY",
    "price": 0.0216,
    "availability": "https://schema.org/InStock",
    "inventoryLevel": {"@type": "QuantitativeValue", "value": 5445269}
  }
}
```

注意：

- `image[]` 是 **source 大图**，适合详情展示；
- `offers.price` 是**单个价格**（最低档），不是阶梯价；
- 规格参数**不在** JSON-LD 里，必须读 `paramList`。

### 8.9 解析注意事项

| 注意点 | 说明 |
|---|---|
| `null` | `pdfFileDetailVO`、某些库存字段、`productPdfDesc` 都可能为 `null`，取值前判空 |
| `-` | 参数值可能是 `"-"`，表示无此项，建议过滤 |
| `<$>` | 多图分隔符，是字面量三个字符，不是 HTML 实体 |
| 大文件 | HTML ~150 KB，建议只 `JSON.parse` `__NEXT_DATA__`，不要挂整个 DOM 树（除非用 DOMParser 后立即丢弃） |
| 顺序 | `paramList` / 对象键顺序不稳定，按 key 取，不按位置 |
| 编码 | 响应头已声明 UTF-8；`fetch().text()` 默认正确 |
| 变更 | 上游随时可能改字段；解析失败要有兜底（见 §13） |

### 8.10 完整解析示例（JS，示意）

```js
async function fetchPart(cid) {
  const res = await fetch(`http://127.0.0.1:8000/item/${cid}`);
  if (!res.ok) throw new Error((await res.json()).error.message);

  const html = await res.text();
  const next = JSON.parse(
    html.match(/<script id="__NEXT_DATA__"[^>]*>([\s\S]*?)<\/script>/)[1]
  );

  const { webData, price } = next.props.pageProps;
  const p = webData.productRecord;

  const specs = Object.fromEntries(
    webData.paramList
      .filter(x => x.parameterValue && x.parameterValue !== '-')
      .map(x => [x.parameterName, x.parameterValue])
  );

  return {
    lcscPartNumber: p.productCode,          // C2286
    pid: p.productId,                       // 2659
    name: p.productModel,                   // KT-0603R
    productName: p.productName,             // 0603 红灯 高亮
    manufacturer: p.productGradePlateName,  // KENTO
    category: p.productType,
    package: p.encapsulationModel,
    description: p.remark,
    specifications: specs,
    stock: {
      guangdong: webData.gdWarehouseStockNumber,
      jiangsu: webData.jsWarehouseStockNumber,
      smt: webData.smtStockNumber,
      total: webData.totalStockNumber,
    },
    datasheetUrl: webData.pdfFileDetailVO
      ? 'https://atta.szlcsc.com' + webData.pdfFileDetailVO.fileUrl
      : null,
    images: p.luceneBreviaryImageUrls.split('<$>').filter(u => u.includes('/product/breviary/')),
    unitPrice: price,                        // 最低档单价，不是阶梯价
  };
}

async function fetchPrice(cid) {
  const product = await (await fetch(`http://127.0.0.1:8000/item/${cid}/price`)).json();
  const ratio = product.convesionRatio || 1;
  return product.productPriceList.map(t => ({
    minQuantity: t.startPurchasedNumber * ratio,   // 换算成"个"
    unitPrice: t.productPrice,
  }));
}
```

---

## 9. 价格与单位换算

### 9.1 口径

`productPriceList[].startPurchasedNumber` / `endPurchasedNumber` / `minBuyNumber` 都是**包装单位**，
不是"个"。1 包装单位 = `convesionRatio` 个。

### 9.2 公式

```text
minQuantity（个）      = startPurchasedNumber × convesionRatio
minOrderQuantity（个） = minBuyNumber × convesionRatio
orderMultiple          = convesionRatio
整包数量（个）          = productMinEncapsulationNumber
整包价（元/包）         = minEncapsulationUnitPrice
```

### 9.3 实测对照

| 料号 | `convesionRatio` | 上游 `productPriceList`（包装单位 → 元/个） | 换算后 `minQuantity`（个） |
|---|---|---|---|
| C2286（LED） | 100 | 1→0.0466 / 10→0.0356 / 40→0.0278 / 80→0.0241 / 480→0.0226 / 1000→0.0216 | 100 / 1000 / 4000 / 8000 / 48000 / 100000 |
| C25804（电阻） | 100 | 1→0.0101 / 10→0.0079 / 50→0.0069 / 100→0.0063 / 500→0.0058 | 100 / 1000 / 5000 / 10000 / 50000 |
| C1581167（电容，报告样本） | 1 | 1→1.4352 / 200→0.5554 / 500→0.5359 / 1000→0.5263 | 1 / 200 / 500 / 1000 |

C2286 起订量：`minBuyNumber = 1` × `convesionRatio = 100` → **100 个**；整包 `4000` 个。

> 价格是浮点数，直接展示时按需 `toFixed(4)`；不要用价格做等值比较。

### 9.4 为什么价格不在 HTML 里

商品页的阶梯价由 `GET https://item.szlcsc.com/product/stock/price/sign?productId=…&cvt=…&nonce=…&sign=…`
下发，参数需要页面 JS 生成，**直接请求返回 403**（实测）。因此：

- HTML 里只有 `pageProps.price` 一个单价；
- 阶梯价请走 `/item/{cid}/price`，不要试图自己调签名接口。

---

## 10. 缓存、刷新与限流

### 10.1 服务端缓存

| 缓存 | 键 | 默认 TTL | 命中表现 |
|---|---|---|---|
| C 号 → PID | C 号 | 7 天 | 不再调 `query/product` |
| `productVO`（价格） | C 号 | 10 分钟 | `X-Lcsc-Cache: HIT` |
| 商品页 HTML | PID | 10 分钟 | `X-Lcsc-Cache: HIT` |

- 同一 C 号并发请求只会回源一次（单飞），其余请求等待结果；
- 服务端对上游并发上限默认 4，避免触发立创风控；
- `X-Lcsc-Fetched-At` 在 `HIT` 时是**首次抓取**时间，可用于展示"数据时间"。

### 10.2 刷新语义

| 请求 | 行为 |
|---|---|
| 默认 | 命中缓存直接返回 |
| `?refresh=1` | 跳过三层缓存，强制回源，回写缓存，`X-Lcsc-Cache: BYPASS` |

### 10.3 客户端建议

- 本地再缓存一层（如 5~30 分钟），批量导入 BOM 时去重后再请求；
- 并发建议 ≤ 4，失败按指数退避重试（见 §11.2）；
- 不要对同一 C 号高频 `refresh=1`，上游会限流。

---

## 11. 错误处理

### 11.1 错误码总表

| HTTP | code | 触发条件 | 客户端处理 |
|---|---|---|---|
| 400 | `INVALID_CID` | 不是 `C+数字`；二维码里没有 C 号 | 修正输入，不要重试 |
| 404 | `NOT_FOUND` | 立创无此 C 号 / 商品下架 / 商品页 404 | 提示"未找到"，不要重试 |
| 422 | —（FastAPI 校验） | `refresh` 取值非法 | 修正参数 |
| 502 | `UPSTREAM_BLOCKED` | 上游 403/429、返回 HTML 挑战页、非 JSON | 稍后重试（退避） |
| 502 | `UPSTREAM_ERROR` | 连接失败、上游 5xx、字段异常 | 稍后重试（退避） |
| 504 | `UPSTREAM_TIMEOUT` | 连接/读取超时 | 稍后重试（退避） |
| 500 | `INTERNAL_ERROR` | 服务内部异常 | 记录后反馈，可重试一次 |

示例：

```json
// 404
{"error":{"code":"NOT_FOUND","message":"未找到立创商城商品 C99999999","detail":null}}

// 400
{"error":{"code":"INVALID_CID","message":"请输入以 C 开头、后接数字的立创商城商品编号","detail":"收到: 'KT-0603R'"}}

// 502
{"error":{"code":"UPSTREAM_BLOCKED","message":"上游限流或风控拦截（HTTP 403）","detail":"https://so.szlcsc.com/query/product"}}
```

### 11.2 重试建议

```text
400 / 404      → 不重试
502 / 504      → 重试 3 次，间隔 1s / 2s / 4s（加随机抖动）
500            → 重试 1 次
```

批量任务遇到 `UPSTREAM_BLOCKED` 时，建议把并发降到 1，并暂停 30~60 秒。

---

## 12. 从 v1 迁移

### 12.1 端点变化

| v1 | v2 | 说明 |
|---|---|---|
| `GET /item/{CID}` → JSON | `GET /item/{cid}` → **HTML** | 破坏性变更：返回类型变了 |
| —— | `GET /item/{cid}/price` → JSON | 新增：阶梯价/主数据 |
| `GET /qrdecode/{str}` → JSON | `GET /qrdecode/{raw}` → 302 | 改为跳转 |
| `GET /url/{cid}` → 302 | 不变 | 不再经过搜索页 |
| `GET /component_picture/{PID}` | **移除** | 图片从 HTML 解析（§8.5） |

### 12.2 字段迁移

| v1 JSON 字段 | v2 获取方式 |
|---|---|
| `商品编号` | HTML `webData.productRecord.productCode` |
| `商品参数` | HTML `webData.paramList`，按 §8.4 拼 |
| `价格` | `/price` → `productPriceList`，按 §9 换算 |
| `库存` | HTML `gdWarehouseStockNumber` / `jsWarehouseStockNumber` |
| `图片链接` | HTML `luceneBreviaryImageUrls` 或 JSON-LD `image[]` |
| `描述` | HTML `productRecord.remark` |
| `数据手册` | HTML `pdfFileDetailVO.fileUrl` → 拼 `https://atta.szlcsc.com` |
| `数据手册名称` | HTML `pdfFileDetailVO.fileName` |
| `PID` | HTML `productRecord.productId` 或响应头 |
| `sch_svg` / `pcb_svg` | 不再提供（如需可后续单独加接口） |

---

## 13. 稳定性建议

1. **只依赖结构化数据**：`__NEXT_DATA__` 与 JSON-LD；**不要**依赖 CSS class / DOM 层级（上游改版最先变的是 DOM）。
2. **解析失败可观测**：客户端捕获"找不到 `__NEXT_DATA__` / 字段缺失"，上报样本，便于判断上游改版。
3. **兜底链**：`productRecord` → JSON-LD；`pdfFileDetailVO` → `fileTypeVOList` → JSON-LD `subjectOf.url`。
4. **数据时间**：展示时带上 `X-Lcsc-Fetched-At`，价格类数据不要长时间缓存。
5. **批量场景**：先本地去重，再小并发请求；对 404 的 C 号本地缓存"不存在"，避免反复打上游。
6. **合规**：数据来自立创商城公开页面，按需查询、控制频率；不要做全量爬取或高频刷新。

---

## 14. 附录

### A. curl 速查

```bash
# 健康检查
curl -s http://127.0.0.1:8000/health

# HTML（命中缓存 / 强制回源）
curl -s  http://127.0.0.1:8000/item/C2286 -o C2286.html
curl -s 'http://127.0.0.1:8000/item/C2286?refresh=1' -o C2286.html

# 价格 JSON
curl -s http://127.0.0.1:8000/item/C25804/price | jq '.productPriceList'

# 错误分支
curl -s -i http://127.0.0.1:8000/item/C99999999
curl -s -i http://127.0.0.1:8000/item/KT-0603R

# 跳转
curl -s -o /dev/null -w '%{redirect_url}\n' 'http://127.0.0.1:8000/qrdecode/on:SO1,pc:C16780,pm:X'
curl -s -o /dev/null -w '%{redirect_url}\n' http://127.0.0.1:8000/url/C2286
```

### B. 编带二维码文本格式

```text
on:SO24051710142,pc:C16780,pm:CL21A476MQYNNNE,qty:20,mc:null,cc:1,pdi:114326866,hp:0
```

| 键 | 含义 |
|---|---|
| `on` | 订单号 |
| `pc` | **立创 C 号**（要取的就是它） |
| `pm` | 型号 |
| `qty` | 数量 |
| `pdi` | 立创明细 ID |

解析正则：`pc:([^,}]+)`（兼容带 `}` 包裹的文本）。

### C. 字段路径速查（HTML）

```text
props.pageProps.webData.productRecord.productId
props.pageProps.webData.productRecord.productCode
props.pageProps.webData.productRecord.productModel
props.pageProps.webData.productRecord.productName
props.pageProps.webData.productRecord.productType
props.pageProps.webData.productRecord.encapsulationModel
props.pageProps.webData.productRecord.productGradePlateName
props.pageProps.webData.productRecord.productUnit
props.pageProps.webData.productRecord.productMinEncapsulationUnit
props.pageProps.webData.productRecord.productMinEncapsulationNumber
props.pageProps.webData.productRecord.minBuyNumber
props.pageProps.webData.productRecord.convesionRatio
props.pageProps.webData.productRecord.remark
props.pageProps.webData.productRecord.stockNumber
props.pageProps.webData.productRecord.validStockNumber
props.pageProps.webData.productRecord.hasStockNow
props.pageProps.webData.productRecord.luceneBreviaryImageUrls
props.pageProps.webData.productRecord.fileTypeVOList[]
props.pageProps.webData.paramList[]
props.pageProps.webData.pdfFileDetailVO.fileName
props.pageProps.webData.pdfFileDetailVO.fileUrl
props.pageProps.webData.pdfFileDetailVO.urlSign
props.pageProps.webData.brandVO.brandName
props.pageProps.webData.gdWarehouseStockNumber
props.pageProps.webData.jsWarehouseStockNumber
props.pageProps.webData.smtStockNumber
props.pageProps.webData.totalStockNumber
props.pageProps.price
```

### D. 实测样本（C2286，2026-12-01）

| 项 | 值 |
|---|---|
| C 号 / PID | `C2286` / `2659` |
| 型号 / 品牌 / 封装 | `KT-0603R` / `KENTO` / `0603` |
| 分类 | `发光二极管/LED` |
| 参数数量 | 14（剔除 2 个 `-` 后 12） |
| 现货 | 广东仓 `5445200`，江苏仓 `0`，SMT 仓 `8129910` |
| 包装倍数 | `100` |
| 起订 | `1` 包 = `100` 个 |
| 整包 | `4000` 个（圆盘） |
| HTML 大小 | `157124` 字节（与上游 sha256 一致） |
| 阶梯价（包装单位） | 1/10/40/80/480/1000 → 0.0466/0.0356/0.0278/0.0241/0.0226/0.0216 |

### E. 术语

| 术语 | 含义 |
|---|---|
| C 号 | 立创商城商品编号，`C` + 数字，如 `C2286` |
| PID | 立创商品页 ID，纯数字，如 `2659`（`item.szlcsc.com/2659.html`） |
| `convesionRatio` | 包装倍数（上游拼写如此），1 包装单位 = N 个 |
| breviary / source | 缩略图目录 / 大图目录 |
| SMT 仓 | 嘉立创 SMT 备料仓，`smtStockNumber` |

---

**变更记录**

| 版本 | 日期 | 说明 |
|---|---|---|
| 2.0.0 | 2026-12-01 | 服务端改为 HTML/JSON 原样透传；新增 `/item/{cid}/price`；解析交给客户端 |
| 1.x | — | 旧实现，依赖搜索页 HTML 与 `entireProductPriceList`，已于立创改版后失效 |
