"""FastAPI 入口：单节点 Pod 内存原地调额演练控制台。

启动（本地）：
    python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（Docker Compose）：
    docker compose up --build
然后打开 http://localhost:8000/docs 按中文接口说明操作。
"""

from __future__ import annotations

from typing import Optional

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from . import schemas as S
from .store import DrillError, DrillStore

app = FastAPI(
    title="Pod 内存原地调额 · 单节点演练控制台",
    description=(
        "面向值班员的 Kubernetes 单节点内存原地调额演练（FastAPI 实现，纯内存模拟）。\n\n"
        "## 演练流程\n"
        "1. `POST /api/setup` 设置节点容量与各 Pod 起始内存额度（会重置演练）；\n"
        "2. `POST /api/orders` 填写目标 MiB 与最晚下发轮次（每个 Pod 同时只受理一笔；"
        "扩容受理即预留差额，额度不足拒单）；\n"
        "3. `POST /api/rounds/advance` 推进轮次：在 `events` 中指定本轮下发的订单，"
        "并注入 `success / failed / lost / lost_failed`，同时设置本轮核查次数上限；\n"
        "4. 回执正常送达时控制端当场认定；回执丢失时订单保持 `dispatched`，"
        "用 `POST /api/orders/{id}/verify` 主动核查认定；\n"
        "5. `GET /api/node` 查看容量/已生效/预留/可分配，`GET /api/orders` 查询各笔状态。\n\n"
        "## 缩容单撤回与扩容恢复（发错单 + 丢回执）\n"
        "1. `POST /api/orders/{id}/withdrawals` 对**已下发、结果未明的缩容单**发起撤回；"
        "查询和重复撤回都沿用同一笔撤回单（WDR-####）；\n"
        "2. 撤回核查仍用 `POST /api/orders/{id}/verify`，照常占用本轮核查配额："
        "确认**没缩容**则撤回 closed 结束；确认**已缩容**则撤回单 waiting，可发起恢复单；\n"
        "3. 恢复内存可在核查确认缩容时先预留（`reserve_memory=true`），"
        "也可在 `POST /api/withdrawals/{id}/recovery` 提交恢复单时再申请；\n"
        "4. 恢复额度不足时保留缩容后额度，撤回单显示 waiting（正在等内存），"
        "其他 Pod 释放内存后可重试；恢复单复用下发/回执/核查流程，"
        "`POST /api/withdrawals/{id}/recovery/retry` 可在失败后重试。\n\n"
        "规则要点：扩容先预留；缩容确认生效才腾额；确认失败保留原额并撤预留；"
        "未下发的过期单失效、已下发的继续核实；撤回完成前同一 Pod 只接恢复单，"
        "其他 Pod 按实际余量正常调额。"
    ),
    version="1.1.0",
)

# 演练工具可能从独立页面/脚本跨端口调用，放开 CORS 仅为演练便利。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 进程内单例演练状态（单节点、单进程演练足够）。
store = DrillStore()


@app.exception_handler(DrillError)
async def drill_error_handler(_request, exc: DrillError) -> JSONResponse:
    payload: dict[str, object] = {"detail": exc.message, "code": exc.code}
    if exc.details:
        payload["details"] = exc.details
    return JSONResponse(status_code=exc.status_code, content=payload)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    """根路径直接跳到 Swagger /docs。"""
    return RedirectResponse(url="/docs")


@app.get("/api/health", response_model=S.HealthOut, tags=["系统"],
         summary="健康检查（Compose healthcheck / 试跑脚本使用）")
def health() -> S.HealthOut:
    return S.HealthOut(**store.health())


# ------------------------------------------------------------------
# 演练配置与总览
# ------------------------------------------------------------------

@app.post("/api/setup", response_model=S.StateOut, tags=["演练配置"],
          summary="设置节点容量和各 Pod 起始内存额度（重置整个演练）")
def setup(body: S.SetupIn) -> S.StateOut:
    snapshot = store.setup(
        node_name=body.node_name,
        node_capacity_mib=body.node_capacity_mib,
        pods=[{"name": p.name, "memory_mib": p.memory_mib} for p in body.pods],
    )
    return S.StateOut(**snapshot)


@app.get("/api/state", response_model=S.StateOut, tags=["演练配置"],
         summary="获取完整演练状态（节点记账 + 全部调整单）")
def get_state() -> S.StateOut:
    return S.StateOut(**store.state())


@app.get("/api/node", response_model=S.NodeOut, tags=["节点与额度"],
         summary="查询节点容量、已生效、在途预留与可分配内存")
def get_node() -> S.NodeOut:
    return S.NodeOut(**store.node_snapshot())


# ------------------------------------------------------------------
# 调整单
# ------------------------------------------------------------------

@app.post("/api/orders", response_model=S.OrderOut, status_code=201,
          tags=["调整单"],
          summary="创建调额单（目标 MiB + 最晚下发轮次；扩容立即预留差额）")
def create_order(body: S.OrderCreateIn) -> S.OrderOut:
    return S.OrderOut(**store.create_order(
        pod_name=body.pod,
        target_mib=body.target_mib,
        deadline_round=body.deadline_round,
    ))


@app.get("/api/orders", response_model=S.OrderListOut, tags=["调整单"],
         summary="查询调整单列表（可按 pod / status 过滤）")
def list_orders(
    pod: Optional[str] = Query(default=None, description="按 Pod 名称过滤"),
    status: Optional[S.OrderStatus] = Query(default=None, description="按状态过滤"),
) -> S.OrderListOut:
    return S.OrderListOut(**store.list_orders(pod=pod, status=status))


@app.get("/api/orders/{order_id}", response_model=S.OrderOut, tags=["调整单"],
         summary="查询单笔调整单详情与完整事件时间线")
def get_order(order_id: str) -> S.OrderOut:
    return S.OrderOut(**store.get_order(order_id))


@app.post("/api/orders/{order_id}/verify", response_model=S.VerifyOut,
          tags=["调整单"],
          summary="主动核查一笔结果未明（dispatched）的订单，消耗本轮核查配额")
def verify_order(order_id: str, body: Optional[S.VerifyIn] = None) -> S.VerifyOut:
    reserve_memory = body.reserve_memory if body is not None else None
    return S.VerifyOut(**store.verify_order(order_id, reserve_memory=reserve_memory))


# ------------------------------------------------------------------
# 撤回与恢复（缩容单发错、回执丢失）
# ------------------------------------------------------------------

@app.post("/api/orders/{order_id}/withdrawals", response_model=S.WithdrawalCreateOut,
          status_code=201, tags=["撤回与恢复"],
          summary="按单号撤回已下发、结果未明的缩容单（重复撤回沿用同一笔记录）")
def create_withdrawal(order_id: str, body: Optional[S.WithdrawalCreateIn] = None
                      ) -> S.WithdrawalCreateOut:
    reserve_memory = body.reserve_memory if body is not None else False
    return S.WithdrawalCreateOut(
        **store.create_withdrawal(order_id, reserve_memory=reserve_memory))


@app.get("/api/withdrawals", response_model=S.WithdrawalListOut,
         tags=["撤回与恢复"], summary="查询撤回单列表（可按 pod / status 过滤）")
def list_withdrawals(
    pod: Optional[str] = Query(default=None, description="按 Pod 名称过滤"),
    status: Optional[S.WithdrawalStatus] = Query(default=None, description="按撤回单状态过滤"),
) -> S.WithdrawalListOut:
    return S.WithdrawalListOut(**store.list_withdrawals(pod=pod, status=status))


@app.get("/api/withdrawals/{withdrawal_id}", response_model=S.WithdrawalOut,
         tags=["撤回与恢复"], summary="查询单笔撤回单详情与事件时间线")
def get_withdrawal(withdrawal_id: str) -> S.WithdrawalOut:
    return S.WithdrawalOut(**store.get_withdrawal(withdrawal_id))


@app.post("/api/withdrawals/{withdrawal_id}/recovery",
          response_model=S.RecoverySubmitOut, status_code=201,
          tags=["撤回与恢复"],
          summary="提交扩容恢复单（恢复到发单前额度；内存不足则保留缩容后额度并 waiting）")
def submit_recovery(withdrawal_id: str) -> S.RecoverySubmitOut:
    return S.RecoverySubmitOut(**store.submit_recovery_order(withdrawal_id))


@app.post("/api/withdrawals/{withdrawal_id}/recovery/retry",
          response_model=S.RecoverySubmitOut, status_code=201,
          tags=["撤回与恢复"],
          summary="恢复失败后重试：替换失败恢复单并重新申请预留、重新走下发/回执/核查")
def retry_recovery(withdrawal_id: str) -> S.RecoverySubmitOut:
    return S.RecoverySubmitOut(**store.retry_recovery_dispatch(withdrawal_id))


# ------------------------------------------------------------------
# 轮次推进
# ------------------------------------------------------------------

@app.post("/api/rounds/advance", response_model=S.AdvanceOut, tags=["轮次推进"],
          summary="推进一轮：过期清扫 + 按 events 下发并注入成功/失败/丢回执，设置核查上限")
def advance_round(body: S.AdvanceIn) -> S.AdvanceOut:
    return S.AdvanceOut(**store.advance_round(
        max_verifications=body.max_verifications,
        events=body.events,
    ))
