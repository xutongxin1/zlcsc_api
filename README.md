# zlcsc_api

按立创商城 C 号获取元器件信息的本地 HTTP 服务（**v2**）。

> **v2 只搬运、不解析**：服务端返回立创商品页的原始 HTML 和上游产品主数据的原始 JSON，
> 字段提取、规格整理、价格单位换算全部由客户端完成。
> 完整契约、字段路径与示例见 **[API.md](API.md)**。

## 接口一览

| 接口 | 返回 | 说明 |
|---|---|---|
| `GET /item/{cid}` | `text/html` | 立创商品页原始 HTML（`__NEXT_DATA__` + JSON-LD） |
| `GET /item/{cid}/price` | `application/json` | 上游 `productVO` 原始对象，阶梯价在 `productPriceList` |
| `GET /qrdecode/{raw}` | `302` | 从编带二维码文本解析 C 号并跳转 `/item/{C号}` |
| `GET /url/{cid}` | `302` | 跳转到立创商品页 |
| `GET /`、`GET /health` | `application/json` | 健康检查 |

两个数据接口都支持 `?refresh=1` 跳过服务端缓存。

```bash
curl -s http://127.0.0.1:8000/item/C2286 -o C2286.html
curl -s http://127.0.0.1:8000/item/C2286/price | jq '.productPriceList'
```

## 运行

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

- 交互式文档：<http://127.0.0.1:8000/docs>
- 可选环境变量（超时、缓存 TTL、上游并发等）见 [API.md §3](API.md#3-启动服务)。

## 测试

```bash
python -m pytest tests -q
```

单测全部离线运行（上游请求被替换为假响应），不依赖网络。

## 目录

| 文件 | 说明 |
|---|---|
| `main.py` | FastAPI 路由、异常映射、CORS/GZip |
| `lcsc_client.py` | 上游访问层：CID→PID、取页、TTL 缓存、单飞、重试、并发限制 |
| `API.md` | **接口手册**（客户端开发按此实现） |
| `tests/test_api.py` | 离线单测 |
| `.doc/新抓取接口-实施计划.md` | 本次改造的实施计划 |
| `.doc/PartLab-技术栈与元器件抓取实现-调研报告.md` | 上游接口调研报告 |

## 旧实现（legacy，已不再被服务引用）

| 文件 | 状态 |
|---|---|
| `spider.py` | v1 抓取/解析实现，依赖搜索页 HTML 与商品页 `entireProductPriceList`，立创改版后已失效 |
| `eda_svg.py` | v1 的 `sch_svg` / `pcb_svg` 生成，需要 `cairosvg` 与 GTK runtime |
| `sever_test.py` | v1 的并发压测脚本 |
| `consoleServer.py` | 嘉立创 EDA 扩展的日志收集小服务（与抓取无关，可独立使用） |

> 旧链路失效原因（实测）：`so.szlcsc.com/global.html?k=...` 返回 203 + WAF challenge，
> `item.szlcsc.com` 商品页已移除 `entireProductPriceList` 字段。
