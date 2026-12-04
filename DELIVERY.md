# 交付说明：Pod 内存原地调额 · 单节点演练（FastAPI + Docker Compose）

- 交付时间：2026-12-04（UTC）
- 工作区：`/workspace`（git 仓库，分支 `main`，基线提交 `2d61566`）
- 技术栈：FastAPI 0.165.1 / Pydantic 2.14.4 / Uvicorn 0.55.0 / Python 3.11 / Docker Compose
- 结论：**需求规定的演练规则全部实现，端到端 84 项断言与 15 个 pytest 用例全部通过；
  正常调额与丢回执两条主线已在真实 HTTP 服务上试跑留档。** 唯一未在本机完成的是
  `docker compose up` 的实际构建/启动（本沙箱无容器运行时且无 root，见第三节）。

---

## 一、已实现清单（对照原始需求）

### 1. FastAPI 单节点演练，/docs 可操作

- `app/main.py`：FastAPI 应用，中文 OpenAPI 描述与分组标签；根路径 `/` 跳转 `/docs`，
  `/docs` 与 `/openapi.json` 实测 200。
- `POST /api/setup`（`app/schemas.py:SetupIn`）：在 Swagger 中填写
  `node_name`、`node_capacity_mib`、`pods=[{name, memory_mib}]`，一次性设置节点容量与
  各 Pod **起始内存额度**，并整体重置演练（轮次、订单、记账归零）。
  - 校验：Pod 名非空且唯一；初始额度合计不得超过容量，否则 `400 INITIAL_OVERCOMMIT`，
    且校验失败不破坏当前演练状态（已实测）。
- 开箱自带一个默认场景（2048 MiB，web=512、worker=768），便于直接打开 `/docs` 试手。

### 2. 下单：目标 MiB + 最晚下发轮次；每 Pod 同时只受理一笔

- `POST /api/orders`：`{pod, target_mib, deadline_round}`，返回 `ORD-####` 与完整订单视图。
- 同一 Pod 存在 `pending`/`dispatched` 在途单时，再次下单返回
  `409 POD_BUSY`，错误详情带 `active_order_id`（实测 A1 在途时重复下单被拒）。
- 目标与当前额度相同 → `400 NO_CHANGE`；Pod 不存在 → `404 POD_NOT_FOUND`。
- 终态单（成功/失败/过期）之后，该 Pod 可重新下单。

### 3. 额度记账：扩容先预留、缩容确认才腾额、失败撤预留

核心恒等式（`app/store.py:_node_snapshot_locked`）：

```
allocatable_mib = capacity_mib - Σ pod.current_mib(控制端认定的生效额)
                                - Σ 在途扩容单 reserved_mib
```

- **扩容**（target > current）：受理时立即预留差额并写入 `order.reserved_mib`；
  预留不足返回 `409 INSUFFICIENT_MEMORY`（详情含 need/allocatable/capacity/allocated/reserved）。
- **缩容**（target < current）：受理与下发均不改动 `current_mib`、不预留；
  只有认定成功后才把 Pod 额度改为目标值，差额此时才进入可分配。
- **确认失败**：Pod 保留受理时原额；扩容单 `reserved_mib` 清零（撤预留），可分配恢复。
- **过期失效**：未下发的过期单同样撤预留（与失败回滚一致）。
- 每笔订单带 `timeline` 中文事件流（created/reserved/dispatched/receipt_lost/verify/
  confirmed_success/confirmed_failed/expired/reservation_released/reservation_settled 等）。

### 4. 轮次推进与故障注入

- `POST /api/rounds/advance`：请求体 `{max_verifications, events[]}`。
  - 每调用一次轮次 `round + 1`；`max_verifications` 设置**本轮**核查上限并重置已用计数。
  - `events[]` 显式指定本轮下发的 `pending` 订单及注入模式 `mode`：
    | mode | 模拟节点真实结果 | 回执 | 控制端当场结果 |
    | --- | --- | --- | --- |
    | `success` | 应用目标额度 | 正常送达成功回执 | `succeeded` |
    | `failed` | 不应用、保留原额 | 正常送达失败回执 | `failed` + 撤预留 |
    | `lost` | 实际应用目标额度 | **丢失** | 保持 `dispatched`，待核查 |
    | `lost_failed` | 实际失败 | **丢失** | 保持 `dispatched`，核查后 `failed` |
  - 整批事件先校验后落库：订单不存在/非 pending/已过截止轮次/重复 ID 均返回 4xx，
    且**轮次不前进、状态不变**（已实测原子性）。

### 5. 只凭回执或主动核查认定结果；每轮核查次数上限

- 回执送达的结果在推进时按回执认定；回执丢失后系统**不猜测**，订单停在 `dispatched`，
  `node_applied`（模拟节点真值）虽在响应中可见，但控制状态不据此翻转。
- `POST /api/orders/{id}/verify`：对 `dispatched` 单做一次主动核查，
  返回 `check.{round,attempt,verify_used_this_round,verify_limit_this_round,node_applied,result}`，
  并走与回执相同的终态认定/记账路径。
- 核查消耗本轮配额：`used >= limit` 时 `409 VERIFY_QUOTA_EXHAUSTED`；
  配额为每轮全局共享（同一轮可核查多笔单但总次数受限），推进下一轮自动重置。
  对终态单核查返回 `409 ORDER_ALREADY_FINALIZED`；对未下发单返回 `409`。

### 6. 结果未明不阻塞其他 Pod；过期与跨轮核实语义

- 结果未明期间，记账仍保持保守且正确：扩容预留已扣减可分配（与节点实际占用一致），
  缩容仍按旧额计入已生效（偏保守）。脚本实测：C1 丢回执未核查时，D1/D2 两笔其他 Pod
  的扩容单仍成功受理，且额度边界（恰好占满/不足）均符合预期。
- 截止轮次语义（已在接口描述与 README 写明）：推进到第 R 轮时，先清扫
  `status=pending 且 deadline_round < R` 的未下发单 → `expired`；
  `deadline=D` 的单可在推进到 R=D 的那次 `events` 中下发；
  **已 `dispatched` 的单即使越过 deadline 也不过期**，可在后续轮次继续核查
  （脚本中 D2 跨 R4→R5、I1 跨 R10→R11 两处实证）。

### 7. 查询

- `GET /api/node`：节点容量、`allocated_mib`、`reserved_mib`、`allocatable_mib`、
  当前轮次与核查配额/已用/剩余、各 Pod 起始/当前额度与在途订单 ID。
- `GET /api/orders?pod=&status=` 列表过滤；`GET /api/orders/{id}` 详情+时间线。
- `GET /api/state`：节点快照 + 全部订单；`GET /api/health`：健康检查。

### 8. Docker Compose 交付

- `Dockerfile`：`python:3.11-slim`，按层拷贝 `requirements.txt` 安装锁定依赖，
  拷贝 `app/`、`scripts/`，内置 `HEALTHCHECK`，CMD 即
  `uvicorn app.main:app --host 0.0.0.0 --port 8000`（与本机实测命令一致）。
- `docker-compose.yml`：服务 `drill-api` 映射 `8000:8000`、`restart: unless-stopped`、
  健康检查；可选 profile `check` 的 `drill-check` 服务等 API 健康后，
  在容器内对 `http://drill-api:8000` 跑 84 项断言试跑。
- `requirements.txt` 锁定实测版本；`requirements-dev.txt` 另含 pytest。
- `.dockerignore` 排除 `.git`、缓存、虚拟环境、报告与文档。

### 9. 试跑与回归资产

- `scripts/drill_check.py`：固定场景的端到端断言脚本（535 行），支持
  `--base-url` 打真实 HTTP 或 `--inproc` 用 TestClient；覆盖 11 个章节、84 项断言，
  任何失败以退出码 1 结束。
- `scripts/manual_walkthrough.sh`：值班员可照做的 curl 手工动线（正常扩容/缩容 + 丢回执核查）。
- `tests/test_api.py`：15 个 pytest 用例，逐条锁定上述核心规则。
- `reports/`：本次实测原始日志（见第二节）。

---

## 二、实测结果（均为本机真实执行）

### 环境

见 `reports/env_info.txt`：Linux 7.0.0-44-generic，Python 3.11.2；
fastapi 0.165.1、uvicorn 0.55.0、pydantic 2.14.4、starlette 1.10.0、
httpx 0.29.0、pytest 9.2.0、PyYAML 6.0.4。
（沙箱初始无 pip/venv，通过官方 get-pip.py 以 `--user --break-system-packages` 引导后安装。）

### 1. 静态检查与单元/回归测试

- `python3 -m compileall app scripts tests` → **COMPILE_OK**。
- `python3 -m pytest tests/ -v` → **15 passed, 1 warning**
  （唯一 warning 是 Starlette 对 httpx/TestClient 的版本提示，不影响结果）。
  原始输出：`reports/pytest_run.log`。覆盖：健康检查/docs、超配 setup 拒绝且不破坏状态、
  初始记账、未知 Pod/同额、扩容预留与不足拒单、正常扩容回执、缩容确认才腾额、
  丢回执+核查成功、每轮核查配额、失败回执回滚、lost_failed 核查失败、
  过期撤预留与原子拒绝、已下发跨 deadline、结果未明其他 Pod 可调、列表过滤。

### 2. 端到端脚本（进程内）

`python3 scripts/drill_check.py --inproc` →
**断言合计：84 通过 / 0 失败，结果：全部通过 ✅**（退出码 0）。

场景编号与关键数字（容量 4096；web/worker/cache 起始 1024/1024/512，初始可分配 1536）：

- A1 web 1024→1536 扩容，R1 `success` 回执 → `succeeded`；
  已生效 3072、预留 0、可分配 1024；同 Pod 第二单 409。
- B1 worker 1024→768 缩容，受理后可分配仍 1024（不腾额），R2 成功后
  已生效 2816、可分配 1280。
- C1 cache 512→1024 扩容，R3 `lost` → `dispatched`；账簿保持 cache=512、
  预留 512、可分配 768；随后在其结果未明期间 D1(web+256)、D2(worker+256)
  相继受理，预留合计 1024、可分配 256。
- R4 核查上限=2（跨单共享）：核查 C1、D1 均 `confirmed_success`（配额 1/2、2/2），
  第三次核查 D2 → `409 VERIFY_QUOTA_EXHAUSTED`，D2 保持 `dispatched`；
  R5 空推进重置配额后核查 D2 成功（跨轮继续核实），总账
  web1792/worker1024/cache1024、已生效 3840、可分配 256。
- E1 cache 1024→1280（+256 恰好占满）R6 `failed` 回执 → `failed`，
  cache 保留 1024、预留清零、可分配恢复 256。
- F1 web 1792→1536 缩容 R7 `lost_failed`，核查 → `confirmed_failed`，web 保留 1792。
- G1 worker 1024→1280 deadline=8：R8（=deadline）空事件仍 pending；
  R9（>deadline）过期并撤预留，可分配恢复 256；对过期单再下发 → 409 且轮次仍为 9（原子）。
- H1（cache 缩容、deadline=1）在 R10 事件中下发 → `409 ORDER_PAST_DEADLINE`，
  轮次仍 9；I1（web→2048，deadline=10）R10 当轮 `lost` 下发成功，
  同轮清扫把 H1 置 expired；R11 空推进后 I1 越过 deadline 仍 dispatched，核查成功。
- 终态分布：10 单 = succeeded 6 / failed 2 / expired 2；web 过滤 4 笔顺序正确；
  最终 web2048+worker1024+cache1024=4096，可分配 0；
  全局不变量（容量恒等式、终态无预留、时间线完整）通过；最后 `POST /api/setup`
  重置为 1024 容量两 Pod 场景，订单清零。

### 3. 真实 HTTP 服务试跑（与 Docker CMD 同一启动方式）

以 `python3 -m uvicorn --app-dir /workspace app.main:app --host 127.0.0.1 --port 8000`
启动真实服务（日志 `reports/uvicorn.log`：`Application startup complete` /
`Uvicorn running on http://127.0.0.1:8000`，无 Traceback、无 500），
再执行 `python3 scripts/drill_check.py --base-url http://127.0.0.1:8000`：

- 结果：**84 通过 / 0 失败，`DRILL_EXIT=0`**；完整输出 `reports/drill_check_run.log`
  （其中 `PASS` 行 84 条、`FAIL` 0 条）。
- 服务端共记录 75 个请求，状态码分布：**200×55、201×10、400×2、404×1、409×7、500×0**。
  其中 4xx 与脚本故意触发的业务校验一一对应（超配 setup、同额下单、未知 Pod、
  容量不足、POD_BUSY×2、终态核查、配额耗尽、过期单下发、过截止下发等）。

### 4. 值班员手工动线（curl）实测

`bash scripts/manual_walkthrough.sh http://127.0.0.1:8000` → 退出码 0，
完整转录 `reports/manual_demo.log`。关键读数（容量 2048，web=512、worker=768）：

1. setup 后 `allocatable_mib=768`；`GET /docs -> 200`。
2. ORD-0001 `web 512→768`：受理 `pending`、预留 256；R1 `success` 后
   `status=succeeded`，节点 `allocatable_mib=512`。
3. ORD-0002 `worker 768→512`：R2 `success` 后 `succeeded`，
   缩容腾额，`allocatable_mib=768`。
4. ORD-0003 `web 768→1024`：R3 注入 `lost` 后订单 `dispatched`、
   `receipt_state=dropped`、`node_applied=true`，此时节点 `allocatable_mib=512`
   （256 扩容预留仍在）；`GET /api/orders/ORD-0003` 时间线完整记录
   created→reserved→dispatched→receipt_lost。
5. `POST /verify` → `check.result=confirmed_success`、订单 `succeeded`、
   `verify_count=1`、本轮配额 1/1；最终 `GET /api/node`：web=1024、worker=512、
   `reserved_mib=0`、`allocatable_mib=512`（=2048-1024-512），三笔订单均 succeeded。

### 5. Compose 配置校验

- 用 PyYAML 解析 `docker-compose.yml` 成功：服务 `drill-api`（端口 `8000:8000`）
  与 profile `check` 的 `drill-check` 均被正确识别。
- `Dockerfile` 指令与 `requirements.txt` 版本经过本机同版本依赖实测；
  应用在 Python 3.11 下导入、OpenAPI 生成、TestClient 与真实 uvicorn 均正常。

---

## 三、Docker Compose 启动状态（如实说明）

本交付环境是精简沙箱：**没有 `docker`/`docker compose`/`podman`/`containerd` 等任何
容器运行时，也没有 sudo/root 权限**（已用 `which` 与目录检查确认），因此无法在本机
实际执行 `docker compose up --build` 构建镜像或启动容器。

已做的等效验证：

1. Compose YAML 语法与结构解析通过，端口/健康检查/profile/依赖条件配置完整；
2. 镜像启动命令与本机实测命令完全相同（`uvicorn app.main:app --host 0.0.0.0 --port 8000`），
   依赖按本机实测通过的精确版本锁定；
3. 同一套代码已在真实 uvicorn HTTP 服务上跑完 84 项断言与 curl 动线。

在具备 Docker 的环境中，验收命令为：

```bash
docker compose up --build -d
curl http://localhost:8000/api/health          # {"status":"ok",...}
# 浏览器打开 http://localhost:8000/docs 按 README 动线操作
docker compose --profile check up --build drill-check   # 容器内跑 84 项断言
docker compose down
```

## 四、复现方式

```bash
# 方式 A：Docker Compose（推荐给值班演练环境）
docker compose up --build
# 打开 http://localhost:8000/docs

# 方式 B：本机 Python
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# 另开终端试跑
python3 scripts/drill_check.py --base-url http://127.0.0.1:8000
bash scripts/manual_walkthrough.sh http://127.0.0.1:8000
python3 -m pytest tests/ -q
```

## 五、待补事项 / 已知边界

1. **未在真实 Docker 守护进程中构建运行**：受沙箱无容器运行时/无 root 限制，
   Compose 仅完成静态校验与同命令本机实测；建议在目标环境执行一次
   `docker compose up --build` 与 `--profile check` 验收（镜像基于官方 `python:3.11-slim`，
   依赖均有 cp311 轮，预期可直接构建）。
2. **纯内存、单进程、无持久化**：重启/`docker compose down` 后演练数据回到内置默认场景，
   需重新 `POST /api/setup`；未做多副本/多节点（题目即单节点演练）。
3. **无鉴权与审计导出**：接口开放（CORS 全开），定位为内网演练台；如需上值班环境，
   建议加反向代理/简单令牌与操作审计落盘。
4. **模拟节点的网络模型较简化**：回执只在推进时“送达或丢失”一次，暂未模拟回执延迟到
   后续轮次、重复回执、核查请求本身失败/超时、节点异步应用等情形；核查结果为确定性真值。
   后续可在 `INJECT_MODES` 与 verify 路径上扩展这些注入。
5. **交互入口为 Swagger + 脚本**：未做定制可视化页面（题目指定从 `/docs` 操作）；
   如需看板，可基于 `GET /api/state` 加一个静态仪表盘。
6. **git 未自动提交**：按协作约定未在用户未明确要求时创建 commit；当前全部交付物为
   工作区未跟踪文件（`git status` 可见 `app/ scripts/ tests/ reports/ Dockerfile ...`），
   核对无误后可由交付方统一提交（提交信息需附 `Co-Authored-By: Claude Code <noreply@anthropic.com>`）。

## 六、交付前核对记录

- 改动文件：`app/`（3 个模块）、`scripts/`（2 个脚本）、`tests/`（1 个测试文件）、
  `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`、
  `requirements.txt`、`requirements-dev.txt`、`README.md`、`DELIVERY.md`、`reports/`（5 份日志）。
- 全量字节码编译通过；pytest 15/15；端到端 84/84（inproc 与真实 HTTP 各一次）；
  手工 curl 动线退出码 0；服务日志无 500/Traceback；4xx 分布与设计的业务错误一一对应。
  原始证据在 `reports/`：`drill_check_run.log`（HTTP 84 项断言）、`pytest_run.log`、
  `manual_demo.log`（curl 动线）、`uvicorn.log` / `uvicorn_manual.log`（两次服务访问日志）、
  `env_info.txt`（环境与版本）。
- 需求逐条映射见 `README.md` 顶部表格与本说明第一节，无遗漏项。
