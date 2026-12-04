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
| **按单号撤回已下发、结果未明的缩容单** | `POST /api/orders/{id}/withdrawals`；仅 `dispatched` 缩容单可撤回，**查询与重复撤回沿用同一笔 WDR 记录（幂等）** |
| **撤回核查沿用原接口、照常占本轮配额** | 撤回挂接后仍调 `POST /api/orders/{id}/verify`；确认没缩容 → 原单 `failed`、撤回 `closed` 结束；确认已缩容 → 原单 `succeeded`、撤回 `waiting` |
| **恢复内存两种预留时机** | 建撤回单时 `reserve_memory=true` 则核查确认缩容当场预留；也可 `false`（默认）在提交恢复单时再申请 |
| **恢复额度不足保留缩容后额度并等内存** | 不足时撤回单保持 `waiting`，`GET /api/node` 的 `waiting_recoveries` 显示“正在等内存”；余量腾出后可重试 |
| **恢复单恢复到发单前额度** | `POST /api/withdrawals/{id}/recovery` 生成 `kind=recovery` 扩容单，目标=原单受理时额度 |
| **撤回完成前同一 Pod 只接恢复单** | 该 Pod 普通调额单一律 `409 POD_BUSY`；其他 Pod 按实际余量正常调额、可争用刚释放的内存 |
| **恢复单沿用原有下发/回执/核查，失败可重试** | 恢复单走同一 `advance`/`verify` 流程；确认恢复才 `completed`，失败回 `waiting`，`POST /api/withdrawals/{id}/recovery/retry` 重试 |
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

一键跑端到端试跑（126 项断言，含正常调额、丢回执核查、撤回与扩容恢复）：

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

## /docs 撤回与恢复动线（缩容单发错 + 丢回执）

适用于“缩容单已下发、回执丢失、结果未明”的处置，全部在 Swagger “撤回与恢复”分组下：

1. **发起撤回**：`POST /api/orders/{id}/withdrawals`，请求体
   `{"reserve_memory": true|false}`。仅 `dispatched` 的缩容单可撤回；返回撤回单
   `WDR-####`，状态 `verifying`。对同一原单再调用返回**同一笔记录**（`reused=true`）。
   - `reserve_memory=true`：核查确认缩容时当场预留恢复内存；
   - `false`（默认）：核查时不预留，提交恢复单时再申请。
2. **核查原单**：仍调 `POST /api/orders/{id}/verify`（照常消耗本轮核查配额）：
   - 节点**没缩容** → 原单 `failed`、撤回单 `closed`，流程结束、不产生恢复单；
   - 节点**已缩容** → 原单 `succeeded`（额度下调、差额腾出）、撤回单 `waiting`。
3. **观察等内存**：`GET /api/node` 的 `waiting_recoveries` 列出保留缩容后额度、
   正在等内存的撤回单；恢复预留不足时提交恢复单返回 `409 INSUFFICIENT_MEMORY`。
4. **提交恢复单**：`POST /api/withdrawals/{id}/recovery` 生成 `kind=recovery`
   扩容单，目标 = 发单前额度；在途时重复提交返回 `409 RECOVERY_ORDER_IN_FLIGHT`。
5. **下发/回执/核查**：恢复单与普通单完全复用 `POST /api/rounds/advance`
   （`success/failed/lost/lost_failed`）与 `verify`；确认恢复成功撤回单才 `completed`。
6. **失败重试**：恢复失败（失败回执或核查失败）后撤回单回 `waiting`，调
   `POST /api/withdrawals/{id}/recovery/retry` 生成新恢复单重新走流程。
7. **约束**：撤回完成（撤回单离开 active）前，同一 Pod 只接恢复单，普通调额单
   `409 POD_BUSY`；其他 Pod 按实际余量正常调额，可争用刚腾出的内存。
8. **查询**：`GET /api/withdrawals`（可按 `pod`/`status` 过滤）、
   `GET /api/withdrawals/{id}` 看撤回单时间线。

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

### 撤回单状态机（缩容单丢回执后的处置）

```
POST /api/orders/{id}/withdrawals（仅 dispatched 缩容单；重复调用幂等）
      │
      ▼
 verifying ── verify 核查原缩容单（占本轮配额）
      ├─ 节点未缩容（confirmed_not_scaled）
      │     └─ 原单 failed，撤回 closed（结束，不恢复；Pod 可接普通单）
      └─ 节点已缩容（confirmed_scaled[_reserved/_waiting]）
            └─ 原单 succeeded（腾额），撤回 waiting
                  │  POST /api/withdrawals/{id}/recovery 提交恢复单
                  │  （内存不足 -> 409，保持 waiting 等内存；可稍后重试）
                  ▼
            恢复单（kind=recovery）走 advance/verify 原有流程
                  ├─ 确认恢复成功 ──► 撤回 completed（额度恢复到发单前）
                  └─ 恢复失败/丢回执后核查失败 ──► 回 waiting
                        └─ recovery/retry 重新发起，可反复重试
```

撤回单终态：`completed`（恢复成功）/ `closed`（未缩容、无需恢复）。
`waiting` 期间该 Pod 只接恢复单；`verifying/waiting` 均为未完成态。

## 试跑与回归

```bash
# 端到端场景（真实 HTTP，需先启动服务）—— 126 项断言
python3 scripts/drill_check.py --base-url http://127.0.0.1:8000

# 进程内 TestClient 自检（无需启动服务）
python3 scripts/drill_check.py --inproc

# pytest 回归（26 个用例）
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
│   ├── drill_check.py         # 端到端 126 项断言试跑（HTTP 或 TestClient，含撤回/恢复）
│   └── manual_walkthrough.sh  # curl 手工动线（正常调额 + 丢回执核查 + 撤回恢复）
├── tests/test_api.py  # 26 个 pytest 回归用例（含 11 个撤回/恢复用例）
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
- 撤回仅针对**已下发、结果未明的缩容单**；扩容单、未下发单、恢复单本身不能撤回。
- 记账恒等式在撤回/恢复全流程保持成立：缩容腾出量恒等于恢复需求量，因此
  `reserve_memory=true` 且仅凭缩容自身腾额时核查预留必然成功；“等内存（waiting）”
  出现在腾出的余量被其他 Pod 争用、提交恢复单时可分配不足的情形（试跑 11f 覆盖）。
- 恢复单是特殊扩容单（`kind=recovery`），不参与普通截止轮次过期清扫，可用足够大的
  哨兵 `deadline_round` 长期重试，直到确认恢复。
