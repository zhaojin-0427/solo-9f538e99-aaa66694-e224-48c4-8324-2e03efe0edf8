# 作坊柜台单批分油接口（FastAPI + SQLite）

几户合批榨油的柜台分账服务：开批登记各户净籽重，滤好的桶油逐桶入账（整数克），
按净籽重比例向下取整分油；柜员按户开领单预留、回报实领，少领自动退回可领量；
封账时把取整余下的整克按规则补给各户。SQLite 落盘，重启续办。

## 业务规则

| 主题 | 规则 |
| --- | --- |
| 开批 | `POST /api/batch` 登记各户净籽重（固定），户号正整数且不重复；单服务只支持一个批次 |
| 桶油入账 | `POST /api/oil/barrels`，每桶按桶号只入账一次（重复 409）；封账后停记（409） |
| 比例分油 | 封账前份额 = `floor(已入账总油 × 本户净籽 / 总净籽)`，向下取整，随入账动态重算 |
| 可领量 | `可领 = 应得份额 − 已实领 − 待回报领单的预留` |
| 开领单 | `POST /api/slips` 按户预留；预留超可领量拒绝（422）。写事务 `BEGIN IMMEDIATE`，并发开单串行化，不会超领 |
| 回报实领 | `POST /api/slips/report`；实领 ≤ 预留，少领克数退回可领量；超预留 409 且不改账 |
| 同单重报 | 同单号同重量：回放原结果（`replayed=true`），不新增账目；改报重量：409 且不改账 |
| 封账 | `POST /api/batch/close`：停记新油；取整余下的油按**分摊余数从大到小、同余按户号升序**每户补 1 克，油全部分完 |
| 待办领单 | 默认有待回报领单时退回封账请求（409）并列出待办单号；`force=true` 可保留预留先封账，之后仍可回报实领 |
| 封账后 | 余下份额仍可开单领取；待办领单仍可回报 |
| 持久化 | SQLite（WAL 模式），账册在挂载卷 `/data/oilshop.db`，进程/容器重启后继续办理 |

所有重量均为**正整数克**（Pydantic 校验，非法值 422）。

## 启动

### Docker Compose（交付方式）

```bash
docker compose up --build
# 服务：http://localhost:8000
# 接口文档（可直接 Try it out 演示）：http://localhost:8000/docs
```

账册存于命名卷 `oilshop-data`（容器内 `/data`），`docker compose restart` 或重建容器后账目保留。

### 本地直接运行

```bash
pip install -r requirements.txt
export OILSHOP_DB=/tmp/oilshop.db          # 可选，默认 /data/oilshop.db
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 在 /docs 演示完整领油 + 封账流程

打开 `http://localhost:8000/docs`，按顺序使用各接口的 **Try it out**：

1. **开批** `POST /api/batch`
   ```json
   {"households":[{"household_no":1,"net_seed_g":300},
                  {"household_no":2,"net_seed_g":500},
                  {"household_no":3,"net_seed_g":200}]}
   ```
2. **桶油入账** `POST /api/oil/barrels`：`{"barrel_no":1,"net_oil_g":600}`，再来 `{"barrel_no":2,"net_oil_g":350}`
   - 各户份额随总油重算（950g 时为 285/475/190 克）
3. **开领单** `POST /api/slips`：户1 预留 `{"household_no":1,"reserved_g":200}`，可领量降为 85
4. **回报实领** `POST /api/slips/report`：`{"slip_no":1,"actual_g":180}`，少领 20 克退回
   - 再发一次相同报文：`replayed=true` 回放；改成 190：409 不改账
5. **封账** `POST /api/batch/close`：无待办即封，查看 `bonuses` 余数补克
   - 若先给户2开一张待回报领单，封账会 409 并列出待办单号；加 `"force":true` 可保留预留先封
6. **封账后**：新桶入账 409；待办领单仍可回报；剩余可领量仍可开单领取
7. 任意时刻 `GET /api/status` 查全量账目（份额、实领、预留、可领量、领单清单）

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/batch` | 开批（201） |
| GET | `/api/status` | 查账 |
| POST | `/api/oil/barrels` | 桶油入账（201） |
| POST | `/api/slips` | 开领单预留（201） |
| POST | `/api/slips/report` | 回报实领 |
| POST | `/api/batch/close` | 封账 |
| GET | `/docs` | Swagger UI 演示 |

状态码：`404` 资源不存在（未开批/户号或单号不存在）、`409` 账态冲突（重复入账、封账、改报、超预留等）、
`422` 入参/业务校验失败（非正整数、户号重复、预留超可领）。

## 测试

```bash
pip install pytest httpx
python -m pytest tests/ -v
```

9 个用例覆盖：比例取整与领油全流程、重放/改报/超预留、20 线程并发开单不超领、
余数补克排序与同余户号升序、待办领单退回与强制封账、重复桶号/户号、错误码、重启持久化。

## 目录

```
app/
  main.py        FastAPI 路由与异常映射
  service.py     分油核心规则（事务内执行）
  database.py    SQLite 连接、建表、WAL/忙等配置
  schemas.py     请求/响应模型（正整数克校验）
tests/test_api.py
Dockerfile  docker-compose.yml  requirements.txt
```
