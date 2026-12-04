# 交付说明：Pod 内存原地调额 · 单节点演练（FastAPI + Docker Compose）

- 交付时间：2026-12-04（UTC）
- 工作区：`/workspace`（git 仓库，分支 `main`）
- 技术栈：FastAPI 0.165.1 / Pydantic 2.14.4 / Uvicorn 0.55.0 / Python 3.11 / Docker Compose
- 版本：v1.1.0（在 v1.0 基线之上新增“缩容单撤回 + 扩容恢复”能力，原有规则与接口保持兼容）
- 结论：**本次新增的撤回/恢复规则全部实现；端到端 126 项断言与 26 个 pytest 用例全部通过；
  正常调额、丢回执核查、撤回（两种核查结果）、内存争用、恢复失败重试等主线已在真实 HTTP
  服务上试跑留档。** 唯一未在本机完成的是 `docker compose up` 的实际构建/启动
  （本沙箱无容器运行时且无 root，见第三节）。

---

## 一、本次完成内容（对照撤回/恢复需求逐条落地）

### 1. 按单号撤回已下发、结果未明的缩容单；查询与重复撤回沿用同一笔记录

- 新接口 `POST /api/orders/{order_id}/withdrawals`，请求体
  `{"reserve_memory": true|false}`，返回撤回单 `WDR-####`（`app/store.py:create_withdrawal`）。
- **受理条件**：原单必须存在、是普通缩容单（`delta_mib < 0`）、且状态为 `dispatched`
  （已下发、回执丢失、结果未明）。否则分别返回
  `404 ORDER_NOT_FOUND` / `409 WITHDRAWAL_NOT_SCALE_DOWN`（扩容单、恢复单）/
  `409 WITHDRAWAL_ORDER_NOT_DISPATCHED`（pending 或已终态）。
- **幂等**：同一原单再次撤回不新建记录，返回首笔撤回单并带 `"reused": true`，
  仅追加一条 `withdrawal_repeated` 时间线；首次为 `"reused": false`。
- 撤回单独立聚合（`Withdrawal` dataclass），与原缩容单通过 `order_id` 关联、
  与后续恢复单通过 `recovery_order_id` / `Order.withdrawal_id` 双向关联。

### 2. 撤回核查沿用原接口、照常占用本轮配额

- 撤回挂接后**不新增核查入口**，仍调 `POST /api/orders/{order_id}/verify`
  （`app/store.py:verify_order` → `_verify_withdrawal_locked`）。
- 核查仍消耗本轮 `max_verifications` 配额：配额耗尽返回
  `409 VERIFY_QUOTA_EXHAUSTED`（与普通单、恢复单共享同一配额，已实测）。
- **核查结果两条分支**：
  - 节点**没缩容**（`lost_failed` 真值）：原单认定 `failed`（保留发单前额度），
    撤回单 `closed`，**流程结束、不产生恢复单**；该 Pod 随即恢复可接普通调额单。
    核查结果码 `confirmed_not_scaled`。
  - 节点**已缩容**（`lost` 真值）：原单认定 `succeeded`（`current_mib` 下调、
    差额腾出），撤回单进入 `waiting`；结果码 `confirmed_scaled` /
    `confirmed_scaled_reserved` / `confirmed_scaled_waiting`。

### 3. 恢复内存的两种预留时机

- **核查确认缩容时先预留**：建撤回单传 `reserve_memory=true`（或核查请求体
  `POST /verify` 带 `{"reserve_memory": true}` 覆盖建单选择）。核查确认缩容后，
  若可分配足够则当场预留 `need_mib`，由撤回单持有（计入节点 `reserved_mib`）；
  提交恢复单时该预留**原样转交**恢复单，记账总额不变。
- **提交恢复单时再申请**：`reserve_memory=false`（默认）。核查时不动账簿，
  撤回单 `waiting` 且 `reserved_mib=0`；调 `POST /api/withdrawals/{id}/recovery`
  时才按当时可分配余量申请预留。

### 4. 恢复额度不足：保留缩容后额度并显示“正在等内存”

- 无论哪种预留时机，可分配不足时都**不改变 Pod 的缩容后额度**：
  - 核查时预留不足 → 撤回单 `waiting`、`reserved_mib=0`，结果码
    `confirmed_scaled_waiting`；
  - 提交恢复单时不足 → `409 INSUFFICIENT_MEMORY`（详情含 need/allocatable/...），
    撤回单保持 `waiting`。
- `GET /api/node` 新增 `waiting_recoveries` 数组，逐条给出撤回单 ID、Pod、
  原额/缩容后额度、缺口 `need_mib`、已预留与中文等待说明；腾出余量后可再试。
- 记账说明（已在 README 边界节写明）：缩容腾出量恒等于恢复需求量，因此仅凭缩容
  自身腾出的量、`reserve_memory=true` 时核查预留必然成功；“等内存”稳定出现在
  腾出的余量被其他 Pod 争用、提交恢复单时可分配不足的情形（试跑 11f 实测覆盖）。

### 5. 恢复单恢复到发单前额度，沿用原有下发/回执/核查流程

- `POST /api/withdrawals/{id}/recovery` 生成一笔特殊扩容单
  （`Order.kind="recovery"`），目标额 = 原缩容单受理时的 `current_at_create_mib`，
  即“发单前的额度”。
- 恢复单复用 `POST /api/rounds/advance`（`success/failed/lost/lost_failed` 注入）
  与 `POST /api/orders/{id}/verify`，回执/核查两条认定路径与普通单完全一致。
- 恢复单 `deadline_round` 取大哨兵值、**不参与普通过期清扫**（实测连续 100 轮空推进
  仍保持 pending 可下发）；`attempts` 累计每次下发，`recovery_attempts` 累计建单次数。
- **确认恢复才报完成**：恢复单 `succeeded` 时撤回单才置 `completed`；
  恢复失败（失败回执或核查确认失败）则恢复单 `failed`、预留清零、撤回单回 `waiting`，
  可通过 `POST /api/withdrawals/{id}/recovery/retry` 重新建单重试（无次数上限）。

### 6. 同一 Pod 撤回完成前只接恢复单；其他 Pod 按实际余量调额

- 撤回单处于 `verifying/waiting` 期间，该 Pod 的普通 `POST /api/orders` 一律
  `409 POD_BUSY`（详情带 `active_withdrawal_id`）；仅其恢复单可被受理/下发。
- 其他 Pod 不受影响，按节点真实 `allocatable` 正常受理：可争用缩容刚释放的内存，
  超额仍返回 `409 INSUFFICIENT_MEMORY`（试跑 11d/11f 实测）。
- 节点快照各 Pod 新增 `active_withdrawal_id`；`GET /api/state` 增加 `withdrawals` 全集；
  新增 `GET /api/withdrawals`（可按 `pod`/`status` 过滤）与
  `GET /api/withdrawals/{id}`（含撤回时间线）。

### 7. 守卫与错误码（均有测试/试跑覆盖）

| 场景 | HTTP / code |
| --- | --- |
| 撤回未知单 | 404 `ORDER_NOT_FOUND` |
| 撤回 pending/已终态单 | 409 `WITHDRAWAL_ORDER_NOT_DISPATCHED` |
| 撤回扩容单/恢复单 | 409 `WITHDRAWAL_NOT_SCALE_DOWN` / `WITHDRAWAL_NOT_ALLOWED` |
| verifying 阶段提交恢复 | 409 `RECOVERY_NOT_READY` |
| 终态撤回单提交/重试恢复 | 409 `WITHDRAWAL_ALREADY_FINALIZED` / `RECOVERY_NOT_RETRYABLE` |
| 恢复单在途时重复提交 | 409 `RECOVERY_ORDER_IN_FLIGHT` |
| 恢复/预留内存不足 | 409 `INSUFFICIENT_MEMORY` |
| 撤回核查配额耗尽 | 409 `VERIFY_QUOTA_EXHAUSTED` |
| 撤回期同 Pod 普通调额 | 409 `POD_BUSY` |

### 8. 文档与脚本同步

- README 新增“/docs 撤回与恢复动线”“撤回单状态机”，规则表、断言数、目录与边界同步更新；
  `/docs` 的 OpenAPI 描述（v1.1.0）补全中文流程说明，新增“撤回与恢复”接口分组。
- `scripts/manual_walkthrough.sh` 增加第 11–19 步撤回/恢复 curl 动线；
  `scripts/drill_check.py` 新增第 11 章（11a–11g）共 42 项新断言。

---

## 二、实测结果（均为本机真实执行）

### 环境

见 `reports/env_info.txt`：Linux 7.0.0-44-generic，Python 3.11.2；
fastapi 0.165.1、uvicorn 0.55.0、pydantic 2.14.4、starlette 1.10.0、
httpx 0.29.0、pytest 9.2.0。沙箱初始无 pip，经官方 get-pip.py 以
`--user --break-system-packages` 引导后安装锁定依赖；**无 docker 命令**。

### 1. 静态检查与 pytest 回归

- `python3 -m compileall app scripts tests` 通过（无语法错误）。
- `python3 -m pytest tests/ -q` → **26 passed, 1 warning**
  （唯一 warning 为 Starlette 对 httpx/TestClient 的版本提示，不影响结果）。
  原始输出：`reports/pytest_run.log`。
- 其中撤回/恢复专用 11 个用例：
  `test_withdraw_guards`、`test_withdraw_idempotent_same_record`、
  `test_withdraw_verify_not_scaled_closes`、`test_withdraw_verify_consumes_quota`、
  `test_withdraw_reserve_at_verify_then_recovery_success`、
  `test_other_pod_contention_for_freed_memory`、
  `test_recovery_failure_then_retry_succeeds`、
  `test_recovery_order_skips_expiry_sweep`、
  `test_recovery_in_flight_blocks_second_submit`、
  `test_withdraw_then_verify_with_body_override`、
  `test_reserve_at_verify_and_recovery_after_claims_release`。
- 原有 15 个用例零改动通过，基线行为（预留/腾额/过期/配额/回执认定）无回归。

### 2. 端到端断言脚本（进程内与真实 HTTP 两种模式）

- `python3 scripts/drill_check.py --inproc` → **126 通过 / 0 失败 ✅**
- 真实服务 `python3 scripts/drill_check.py --base-url http://127.0.0.1:8000`
  → **126 通过 / 0 失败 ✅**，完整输出 `reports/drill_check_run.log`
  （`PASS` 126 条、`FAIL` 0 条）。
- 断言构成：v1.0 基线 84 项（1–10 章，原样保留）+ 撤回/恢复 42 项（第 11 章）。
- 第 11 章关键实测链路（容量 2048，web512/worker768/cache512）：
  - **11a/11b 守卫与“没缩容”分支**：pending 单/未知单撤回被拒；S1 worker 768→512
    注入 `lost_failed`，首次撤回 `reused=false`、再次撤回同 ID `reused=true`；
    核查 `confirmed_not_scaled` → 原单 failed、撤回 closed、worker 仍 768、无预留。
  - **11c/11d “已缩容”+ 预留 + 争用**：S2 web 512→256 注入 `lost`，撤回期普通单
    `POD_BUSY`；核查 `confirmed_scaled_reserved`、waiting、预留 256；cache 超额扩容
    `INSUFFICIENT_MEMORY`、余量内 +192 受理成功（争用刚释放内存）。
  - **11e 恢复失败重试**：首笔恢复单 `failed` 回执 → 回 waiting、预留释放、
    列入 `waiting_recoveries`；retry 生成新单（`recovery_attempts=2`），重发丢回执
    `attempts=1`，核查 `confirmed_success` → 撤回 completed、web 恢复 512。
  - **11f 不预留 + 提交时不足**：S3 worker 768→512 用 `reserve_memory=false`，
    核查 `confirmed_scaled` 不预留；cache 扩占满余量后提交恢复 →
    `409 INSUFFICIENT_MEMORY`、保持 waiting、worker 留 512；cache 缩回释放后恢复成功。
  - **11g** 五个撤回/恢复 OpenAPI 路径齐全，`GET /api/withdrawals?status=completed`
    过滤返回 2 笔。
- 试跑期间真实服务共处理 154 个请求，状态码分布
  **200×102、201×33、400×2、404×2、409×15、500×0**；所有 4xx 均对应脚本故意触发的
  业务校验，无任何服务端异常。

### 3. 值班员手工动线（curl）实测

`bash scripts/manual_walkthrough.sh http://127.0.0.1:8000` 退出码 0，
完整转录 `reports/manual_demo.log`（1664 行）。撤回段实测：
ORD-0004 web 1024→512 丢回执 → WDR-0001 撤回（reused false→true）→ 核查
`confirmed_scaled_reserved`（waiting、预留 512）→ 普通单 POD_BUSY → 恢复单
ORD-0005 failed 回 waiting → retry 出 ORD-0006 success → 撤回 completed、web 回到 1024。

### 4. 记账不变量与边界抽检

- 任意时刻 `allocatable = capacity - allocated - reserved` 恒成立（脚本第 9/11 章断言）。
- 所有终态调整单 `reserved_mib=0`、时间线非空；撤回单终态（completed/closed）后
  Pod 恢复可接普通单。
- 恢复单连续 100 轮空推进不被过期清扫、之后仍可下发成功（额外抽检，未计入 126 项）。

### 5. Compose 配置校验

- `docker-compose.yml`（PyYAML 解析通过）：`drill-api` 映射 8000、healthcheck、
  `restart: unless-stopped`；profile `check` 的 `drill-check` 等 API 健康后在容器内
  对 `http://drill-api:8000` 跑同一 `drill_check.py`。
- `Dockerfile` 基于 `python:3.11-slim`，CMD 与本机实测启动命令一致；依赖按锁定版本。

---

## 三、Docker Compose 启动状态（如实说明）

本交付环境是精简沙箱：**没有 `docker`/`docker compose`/`podman`/`containerd` 等任何
容器运行时，也无 sudo/root**（`command -v docker` 确认不存在），因此无法在本机实际执行
`docker compose up --build`。

已做的等效验证：

1. Compose YAML 语法与结构解析通过，端口/健康检查/profile/依赖条件配置完整；
2. 镜像启动命令与本机真实 uvicorn 启动命令逐字相同，依赖按本机实测通过的精确版本锁定；
3. 同一套代码已在真实 uvicorn HTTP 服务上跑完 126 项断言、26 个 pytest 与 curl 动线，
   全程无 500、无 Traceback（`reports/uvicorn.log`）。

具备 Docker 的环境中，验收命令为：

```bash
docker compose up --build -d
curl http://localhost:8000/api/health          # {"status":"ok",...}
# 浏览器打开 http://localhost:8000/docs，按 README“撤回与恢复动线”操作
docker compose --profile check up --build drill-check   # 容器内跑 126 项断言
docker compose down
```

## 四、复现方式

```bash
# 方式 A：Docker Compose（推荐值班演练环境）
docker compose up --build
# 打开 http://localhost:8000/docs

# 方式 B：本机 Python（本次实测方式）
python3 -m pip install -r requirements.txt -r requirements-dev.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# 另开终端
python3 scripts/drill_check.py --base-url http://127.0.0.1:8000   # 126 项断言
python3 scripts/drill_check.py --inproc                            # 不起服务自测
bash scripts/manual_walkthrough.sh http://127.0.0.1:8000
python3 -m pytest tests/ -q                                        # 26 用例
```

## 五、待补事项 / 已知边界

1. **未在真实 Docker 守护进程中构建运行**：受沙箱无容器运行时/无 root 限制，
   Compose 仅完成静态校验与同命令本机实测；建议目标环境执行一次
   `docker compose up --build` 与 `--profile check` 验收（镜像基于官方
   `python:3.11-slim`，依赖均有 cp311 轮，预期可直接构建）。
2. **纯内存、单进程、无持久化**：重启/`docker compose down` 后数据回到内置默认场景，
   需重新 `POST /api/setup`；未做多副本/多节点（题目即单节点演练）。
3. **撤回适用范围有意收窄**：仅“已下发、结果未明的缩容单”可撤回；扩容单、未下发单、
   恢复单本身不能撤回（均有明确 409 守卫）。若业务需要撤回扩容单，需另设计预留释放语义。
4. **“核查时预留不足”是小概率边界**：因缩容腾出量恒等于恢复需求量，单凭缩容自身腾额、
   `reserve_memory=true` 时核查预留必然成功；严格的不足发生在腾出余量已被其他 Pod
   争用时（提交恢复单环节，11f 覆盖）。代码仍保留核查期不足分支
   （`confirmed_scaled_waiting`）以应对未来更复杂的多单争用记账。
5. **模拟节点网络模型较简化**：回执只在推进时“送达或丢失”一次，未模拟回执延迟跨轮、
   重复回执、核查请求本身失败/超时、节点异步应用等；核查返回确定性真值。
   后续可在 `INJECT_MODES` 与 verify 路径扩展注入。
6. **无鉴权与审计导出**：接口开放（CORS 全开），定位内网演练台；上值班环境前建议加
   反向代理/令牌与操作审计落盘。
