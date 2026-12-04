# Pod 内存原地调额 · 单节点演练（FastAPI + Docker Compose）

给值班员用的 Kubernetes **单节点 Pod 内存原地调额**演练台：用 FastAPI 实现一个“控制端 + 模拟节点”，
在 Swagger（`/docs`）里设置节点容量与各 Pod 起始内存额度，提交目标 MiB 和最晚下发轮次，
推进轮次时注入节点成功 / 失败 / 丢回执，再凭回执或主动核查认定结果。

> 本项目是**流程演练/教学沙箱**：节点与 Pod、回执与核查全部为进程内模拟，不触碰真实 Kubernetes。

## 需求与规则落地

| 演练要求 | 实现位置与行为 |
| --- | --- |
| 从 `/docs` 设置节点容量和各 Pod 起始内存额度 | `POST /api/setup`（同时重置演练）；`GET /api/state` 查看 |
| 填写目标 MiB 和最晚下发轮次 | `POST /api/orders`，字段 `target_mib` / `deadline_round` |
| 每个 Pod 同时只受理一笔 | 同一 Pod 存在 `pending`/`dispatched` 在途单时，再下单返回 `409 POD_BUSY` |
| 扩容须先预留差额 | 扩容单受理即按 `target-current` 预留；`allocatable = capacity - 已生效 - 在途预留`，不足返回 `409 INSUFFICIENT_MEMORY` |
| 缩容确认生效才腾出额度 | 缩容受理/下发不动账簿；`succeeded` 认定时才把 `current_mib` 改为目标值 |
| 确认失败保留原额并撤预留 | 失败回执或核查确认失败 → 订单 `failed`，Pod 额度不变，扩容预留清零 |
| 推进轮次可让节点成功/失败/丢回执 | `POST /api/rounds/advance` 的 `events[].mode`：`success` / `failed` / `lost` / `lost_failed` |
| 控制端只凭回执或主动核查认定 | 送达回执当场认定；丢回执后订单保持 `dispatched`，只有 `POST /api/orders/{id}/verify` 能认定 |
| 每轮可设核查次数上限 | 推进时 `max_verifications`；核查每次消耗 1，耗尽返回 `409 VERIFY_QUOTA_EXHAUSTED`，下一轮重置 |
| 结果未明时其他额度足够的 Pod 仍可调整 | 在途预留/保守记账已反映在 `allocatable`；其他 Pod 可正常受理与推进（见试跑 4b 节） |
| 未下发的过期单失效，已下发的继续核实 | 推进到 R 时清扫 `pending 且 deadline_round < R` → `expired`（撤预留）；`dispatched` 单不受截止轮次影响 |
| 查询各笔状态和可分配内存 | `GET /api/orders`（可过滤）、`GET /api/orders/{id}`（含时间线）、`GET /api/node` |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`，含 healthcheck 与可选 `check` 试跑服务 |

## 快速开始（Docker Compose，推荐）

```bash
# 构建并启动演练 API（默认映射宿主机 8000 端口）
docker compose up --build -d
# 查看状态 / 日志
docker compose ps
docker compose logs -f drill-api
```

打开 <http://localhost:8000/docs> 即可操作。健康检查：<http://localhost:8000/api/health>。

一键跑端到端试跑（84 项断言，含正常调额与丢回执核查）：

```bash
docker compose --profile check up --build drill-check
# 或
docker compose --profile check run --rm drill-check
```

停止：`docker compose down`（演练状态在内存中，停止即清空）。

## 本地运行（无 Docker 时）

需要 Python 3.11+：

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 打开 http://127.0.0.1:8000/docs
```

## /docs 标准操作动线

1. **配置初始状态**：`POST /api/setup`
   ```json
   {
     "node_name": "node-drill-01",
     "node_capacity_mib": 2048,
     "pods": [
       {"name": "web", "memory_mib": 512},
       {"name": "worker", "memory_mib": 768}
     ]
   }
   ```
2. **下单**：`POST /api/orders`
   ```json
   {"pod": "web", "target_mib": 768, "deadline_round": 3}
   ```
   记下返回的 `id`（形如 `ORD-0001`）。
3. **推进轮次并注入节点行为**：`POST /api/rounds/advance`
   ```json
   {
     "max_verifications": 1,
     "events": [{"order_id": "ORD-0001", "mode": "success"}]
   }
   ```
   - `success`：节点成功 + 成功回执送达 → 订单当场 `succeeded`；
   - `failed`：节点失败 + 失败回执送达 → `failed` 并回滚预留；
   - `lost`：节点实际成功但回执丢失 → 订单 `dispatched`，等待核查；
   - `lost_failed`：节点实际失败且回执丢失 → 核查后 `failed`。
   - 本轮**未列入 `events` 的 pending 单不会下发**；推进到 `R` 时，`deadline_round < R`
     的未下发单先被过期清扫。`deadline=D` 的单可在推进到第 D 轮的那次 `events` 中下发。
4. **主动核查**（仅对 `dispatched` 单，消耗本轮配额）：
   `POST /api/orders/ORD-0003/verify`
5. **查询**：`GET /api/node` 看 `capacity/allocated/reserved/allocatable`；
   `GET /api/orders?pod=web&status=dispatched` 过滤订单；
   `GET /api/orders/ORD-0003` 看完整事件时间线。

也可以直接跑 curl 手工动线脚本：

```bash
bash scripts/manual_walkthrough.sh http://127.0.0.1:8000
```

## 状态机

```
POST /api/orders
      │  扩容：受理即预留差额
      ▼
 pending ── advance(events 含本单) ──► dispatched（已下发，结果未明）
   │                                     │
   │ 推进到 R 且 deadline < R（仍未下发）  │ 回执送达(success/failed)
   ▼                                     ├─ success 回执 ──► succeeded（生效/核销预留）
 expired（撤预留）                        ├─ failed 回执 ──► failed（保留原额/撤预留）
                                         │ 回执丢失(lost / lost_failed)
                                         ▼
                                   verify 主动核查
                                     ├─ 节点已应用 ──► succeeded
                                     └─ 节点未应用 ──► failed（撤预留）
```

终态：`succeeded` / `failed` / `expired`。终态后该 Pod 可再下新单。

## 试跑与回归

```bash
# 端到端场景（真实 HTTP，需先启动服务）—— 84 项断言
python3 scripts/drill_check.py --base-url http://127.0.0.1:8000

# 进程内 TestClient 自检（无需启动服务）
python3 scripts/drill_check.py --inproc

# pytest 回归（15 个用例）
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
```

实测留档见 [`DELIVERY.md`](./DELIVERY.md) 与 `reports/`（`drill_check_run.log`、`pytest_run.log`、
`manual_demo.log`、`uvicorn.log`）。

## 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、/docs 元信息
│   ├── schemas.py     # Pydantic 契约（/docs 表单与响应模型）
│   └── store.py       # 状态机、额度记账、模拟节点与故障注入
├── scripts/
│   ├── drill_check.py         # 端到端 84 项断言试跑（HTTP 或 TestClient）
│   └── manual_walkthrough.sh  # curl 手工动线（正常调额 + 丢回执核查）
├── tests/test_api.py  # 15 个 pytest 回归用例
├── reports/           # 本次交付的实测日志
├── Dockerfile
├── docker-compose.yml
├── requirements.txt / requirements-dev.txt
├── README.md
└── DELIVERY.md        # 已实现 / 实测结果 / 待补事项
```

## 说明与边界

- 单进程、内存状态、无鉴权、无持久化：面向单机演练，不用于生产。
- 模拟节点的执行结果在下发时确定性记录，核查返回该“节点真值”；暂未模拟重复回执、
  回执延迟跨轮、核查本身失败等更复杂网络情形（见 DELIVERY.md 待补事项）。
