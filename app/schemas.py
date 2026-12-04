"""请求/响应数据契约（Pydantic v2）。

这些模型直接决定 FastAPI 生成的 /docs（Swagger UI）内容，
字段描述使用中文，方便值班员在 /docs 上逐项填写演练参数。
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

# ---- 枚举字面量（与 store 中的状态机保持一致） ----

OrderStatus = Literal["pending", "dispatched", "succeeded", "failed", "expired"]
Direction = Literal["up", "down"]
InjectMode = Literal["success", "failed", "lost", "lost_failed"]
ReceiptState = Literal["delivered", "dropped"]
VerifyResult = Literal[
    "confirmed_success",
    "confirmed_failed",
    "confirmed_not_scaled",
    "confirmed_scaled",
    "confirmed_scaled_reserved",
    "confirmed_scaled_waiting",
]
OrderKind = Literal["adjust", "recovery"]
WithdrawalStatus = Literal["verifying", "waiting", "completed", "closed"]


# ---- 演练配置 ----

class PodSetupIn(BaseModel):
    """一个被演练 Pod 的起始内存额度。"""

    name: str = Field(
        ..., min_length=1, max_length=64, examples=["web"],
        description="Pod 名称（节点上唯一），后续调整单按此名称关联",
    )
    memory_mib: int = Field(
        ..., ge=1, le=1_000_000, examples=[512],
        description="该 Pod 的起始内存额度，单位 MiB（控制端认定的生效值）",
    )


class SetupIn(BaseModel):
    """POST /api/setup 请求体：初始化（或重置）整个单节点演练。"""

    node_name: str = Field(
        default="node-drill-01", min_length=1, max_length=128,
        description="演练节点名称",
    )
    node_capacity_mib: int = Field(
        ..., ge=1, le=1_000_000, examples=[4096],
        description="节点总内存容量，单位 MiB",
    )
    pods: list[PodSetupIn] = Field(
        ..., min_length=1, max_length=32,
        description="节点上各 Pod 的名称与起始内存额度；初始额度之和不得超过节点容量",
    )


# ---- 调整单 ----

class OrderCreateIn(BaseModel):
    """创建一笔 Pod 内存调额单。"""

    pod: str = Field(..., examples=["web"], description="目标 Pod 名称（须已在 /api/setup 中配置）")
    target_mib: int = Field(
        ..., ge=1, le=1_000_000, examples=[1536],
        description="目标内存额度，单位 MiB；大于当前额度为扩容，小于为缩容",
    )
    deadline_round: int = Field(
        ..., ge=1, le=10000, examples=[3],
        description="最晚下发轮次（正整数）。推进到第 R 轮时，未下发且 deadline<R 的单子过期失效；"
        "deadline=D 的单子可在推进到第 D 轮时的 events 中下发",
    )


class DispatchEventIn(BaseModel):
    """轮次推进时，对一笔本轮下发订单的故障注入。"""

    order_id: str = Field(..., examples=["ORD-0001"], description="本轮要下发的调整单 ID（须为 pending）")
    mode: InjectMode = Field(
        default="success",
        description=(
            "节点执行与回执注入：\n"
            "- success：节点调整成功，成功回执正常送达，控制端凭回执立即认定成功；\n"
            "- failed：节点调整失败（保留原额），失败回执正常送达，控制端凭回执认定失败并撤预留；\n"
            "- lost：节点调整实际成功，但回执丢失，控制端保持“结果未明”，只能靠主动核查认定；\n"
            "- lost_failed：节点调整实际失败，但回执同样丢失，核查后认定失败并回滚预留。"
        ),
    )


class AdvanceIn(BaseModel):
    """POST /api/rounds/advance 请求体：推进一个演练轮次。"""

    max_verifications: int = Field(
        default=1, ge=0, le=100,
        description="本轮允许的主动核查（POST /api/orders/{id}/verify）次数上限；每推进一轮重置",
    )
    events: list[DispatchEventIn] = Field(
        default_factory=list,
        description="本轮显式下发的订单及注入情形；未列入的 pending 单本轮不下发（仍可能因过截止轮次而过期）",
    )


# ---- 撤回与恢复 ----

class WithdrawalCreateIn(BaseModel):
    """对一笔已下发、结果未明的缩容单发起撤回。"""

    reserve_memory: bool = Field(
        default=False,
        description=(
            "恢复所需内存的预留时机：\n"
            "- true：核查确认节点确实缩容时，当场预留恢复到原额度所需的内存；"
            "若余量不足，撤回单进入 waiting（保留缩容后额度，显示正在等内存）；\n"
            "- false（默认）：核查时不预留，稍后提交恢复单时再申请内存。"
        ),
    )


class VerifyIn(BaseModel):
    """主动核查请求体（可选；不传则沿用撤回单创建时的预留选择）。"""

    reserve_memory: Optional[bool] = Field(
        default=None,
        description=(
            "仅对挂接了撤回单、且尚在 verifying 的原缩容单有意义：\n"
            "- true/false：本次核查确认缩容时是否当场预留恢复内存；\n"
            "- null（默认）：沿用创建撤回单时的 reserve_memory 选择。\n"
            "普通调整单/恢复单核查会忽略本字段。"
        ),
    )


# ---- 响应模型 ----

class TimelineEntryOut(BaseModel):
    round: int = Field(description="事件发生时的演练轮次")
    kind: str = Field(description="事件类型（created/reserved/dispatched/receipt_lost/verified/...）")
    message: str = Field(description="中文事件说明")


class OrderOut(BaseModel):
    id: str
    pod: str
    kind: OrderKind = Field(description="adjust=普通调额单，recovery=撤回缩容单后的扩容恢复单")
    direction: Direction = Field(description="up=扩容，down=缩容")
    current_at_create_mib: int = Field(description="受理时 Pod 的生效额度（失败/过期后保留的原额）")
    target_mib: int
    delta_mib: int = Field(description="目标-受理时当前，带符号差值（MiB）")
    deadline_round: int
    created_round: int
    dispatch_round: Optional[int] = None
    finalized_round: Optional[int] = None
    status: OrderStatus
    mode: Optional[InjectMode] = None
    node_applied: Optional[bool] = Field(
        default=None,
        description="模拟节点侧记录的真实执行结果（仅下发后存在）；控制端在收到回执或核查前不得据此认定",
    )
    receipt_state: Optional[ReceiptState] = None
    reserved_mib: int = Field(description="本单当前持有的扩容预留（MiB），终态后为 0")
    verify_count: int = Field(description="本单累计主动核查次数")
    withdrawal_id: Optional[str] = Field(
        default=None, description="恢复单关联的撤回单 ID；普通调额单为 null")
    attempts: int = Field(description="恢复单累计下发次数（普通单恒为 0）")
    timeline: list[TimelineEntryOut]


class WithdrawalOut(BaseModel):
    id: str = Field(description="撤回单 ID（WDR-####）；同一原单重复撤回沿用同一笔记录")
    order_id: str = Field(description="被撤回的原缩容单 ID")
    pod: str
    status: WithdrawalStatus = Field(
        description=(
            "verifying=已建撤回单、等待核查原单结果；"
            "waiting=确认已缩容，恢复内存不足或恢复单待重试（正在等内存）；"
            "completed=恢复单确认成功，额度已恢复；"
            "closed=核查确认未缩容，撤回结束、无需恢复"
        ))
    original_mib: int = Field(description="发单前 Pod 额度，也是恢复目标")
    scaled_down_mib: int = Field(description="原缩容单目标值（确认缩容后的额度）")
    need_mib: int = Field(description="恢复所需内存 = original_mib - scaled_down_mib")
    reserve_memory: bool = Field(description="核查确认缩容时是否当场预留恢复内存")
    reserved_mib: int = Field(description="撤回单当前为恢复持有的预留（MiB）")
    verify_count: int = Field(description="对原缩容单的核查次数")
    recovery_order_id: Optional[str] = Field(description="当前/最近一笔恢复单 ID")
    recovery_attempts: int = Field(description="累计发起恢复单次数")
    created_round: int
    finalized_round: Optional[int] = None
    timeline: list[TimelineEntryOut]


class WaitingRecoveryOut(BaseModel):
    withdrawal_id: str
    order_id: str
    pod: str
    original_mib: int
    scaled_down_mib: int
    need_mib: int
    reserved_mib: int
    recovery_order_id: Optional[str]
    message: str = Field(description="中文等待说明（正在等内存/待重试恢复）")


class NodePodOut(BaseModel):
    name: str
    initial_mib: int
    current_mib: int = Field(description="控制端认定的当前生效额度")
    active_order_id: Optional[str] = Field(description="该 Pod 当前在途（pending/dispatched）的调整单")
    active_withdrawal_id: Optional[str] = Field(
        default=None, description="该 Pod 当前未完成的撤回单（verifying/waiting）")


class NodeOut(BaseModel):
    node_name: str
    capacity_mib: int
    allocated_mib: int = Field(description="已生效额度合计 = 各 Pod 当前额度之和")
    reserved_mib: int = Field(description="在途扩容预留合计（含恢复预留与 waiting 撤回单预留）")
    allocatable_mib: int = Field(description="可分配内存 = 容量 - 已生效 - 在途预留")
    round: int = Field(description="当前演练轮次（0 表示尚未推进）")
    verify_limit: int = Field(description="当前轮核查次数上限")
    verify_used: int = Field(description="当前轮已用核查次数")
    verify_remaining: int
    pods: list[NodePodOut] = Field(description="各 Pod 的起始/当前额度与在途订单/撤回单")
    waiting_recoveries: list[WaitingRecoveryOut] = Field(
        default_factory=list,
        description="恢复额度不足、保留缩容后额度并正在等内存的撤回单清单")


class StateOut(BaseModel):
    node: NodeOut
    orders: list[OrderOut]
    withdrawals: list[WithdrawalOut] = Field(default_factory=list, description="全部撤回单")


class OrderListOut(BaseModel):
    total: int
    items: list[OrderOut]


class WithdrawalListOut(BaseModel):
    total: int
    items: list[WithdrawalOut]


class WithdrawalCreateOut(BaseModel):
    withdrawal: WithdrawalOut
    order: OrderOut
    reused: bool = Field(description="true=重复撤回，沿用既有撤回单；false=首次创建")
    node: NodeOut


class RecoverySubmitOut(BaseModel):
    withdrawal: WithdrawalOut
    recovery_order: OrderOut
    node: NodeOut


class VerifyCheckOut(BaseModel):
    round: int
    attempt: int = Field(description="该单第几次核查")
    verify_used_this_round: int
    verify_limit_this_round: int
    node_applied: bool = Field(description="模拟节点核查到的真实结果")
    result: VerifyResult


class VerifyOut(BaseModel):
    order: OrderOut
    check: VerifyCheckOut
    withdrawal: Optional[WithdrawalOut] = Field(
        default=None, description="若核查的是撤回挂接的原缩容单，返回关联撤回单最新状态")


class AdvanceOut(BaseModel):
    round: int
    verify_limit: int
    verify_used: int
    expired_orders: list[OrderOut] = Field(description="本轮过期失效的未下发单")
    dispatched_orders: list[OrderOut] = Field(description="本轮按下发事件处理的订单（含当场认定与回执丢失）")
    node: NodeOut


class HealthOut(BaseModel):
    status: str
    service: str
    round: int
    order_count: int
