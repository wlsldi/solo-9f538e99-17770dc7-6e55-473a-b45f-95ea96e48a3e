"""演练核心：内存记账、调整单/撤回单状态机与模拟节点。

设计要点（对应演练规则）
------------------------
1. 每个 Pod 同一时刻至多一笔在途单（``pending`` / ``dispatched``）。
2. 扩容单在**受理时**立即按 ``target - current`` 预留差额；可分配内存
   ``allocatable = capacity - Σ 已生效额度 - Σ 在途预留``。预留不足则拒单。
3. 缩容单受理/下发都不动额度；只有**确认生效**（收到成功回执或主动核查确认）
   后才把 Pod 当前额度改为目标值，差额随之腾出。
4. 确认失败（失败回执或核查确认节点失败）时：Pod 保留原额；扩容单撤销预留。
5. 回执可能丢失：丢失后订单停在 ``dispatched``（结果未明），控制端只能通过
   ``verify_order`` 主动核查模拟节点的真实状态来认定。
6. 轮次推进是唯一的时钟：推进到 R 时先清扫 ``deadline_round < R`` 的未下发
   ``pending`` 过期单（撤预留），再处理本轮 ``events`` 中显式下发的订单。
   已下发（``dispatched``）的单子即使过了截止轮次也继续保留、继续核查。
7. 每轮有独立的核查配额 ``max_verifications``，每次核查消耗 1，推进下一轮重置。

撤回与恢复（缩容单发错、回执丢失场景）
--------------------------------------
8. 仅“已下发、结果未明（dispatched）的缩容单”可撤回：``create_withdrawal``
   生成一笔撤回单（WDR-####）；同一原单重复撤回返回**同一笔记录**（幂等）。
9. 撤回单的核查仍走 ``verify_order``，照常占用本轮核查配额：
   - 核查确认节点**未缩容**：原单认定 failed（保留原额），撤回单 ``closed``，
     流程结束，不产生恢复单；
   - 核查确认节点**已缩容**：原单认定 succeeded（额度下调、差额腾出）。
     若核查时选择 ``reserve_memory=True`` 则当场预留恢复所需内存，预留不足则
     撤回单进入 ``waiting``（保留缩容后额度，等内存）；否则也可稍后在提交恢复单
     时再申请。
10. 恢复单是一笔特殊扩容单（``order_kind='recovery'``），目标=原单受理时额度，
    沿用原有下发/回执/核查流程；确认恢复成功才把撤回单置为 ``completed``。
11. 恢复所需内存不足时：撤回单保持 ``waiting``，Pod 保留缩容后额度；待其他 Pod
    释放内存后可重试提交/重发恢复单。恢复单失败（失败回执/核查失败/丢回执后
    核查失败）会退回 ``waiting`` 并释放其预留，可反复重试。
12. 撤回完成（撤回单离开 active）前，同一 Pod 只接恢复单：普通调额单一律
    ``POD_BUSY``；其他 Pod 按实际余量正常调额，可争用刚腾出的内存。

本模块全部为进程内状态、线程安全（一把可重入锁），供 FastAPI 同步路由在
线程池中调用；单节点演练不需要持久化。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Optional

# ---- 订单状态 ----
STATUS_PENDING = "pending"            # 已受理，尚未下发（扩容已预留）
STATUS_DISPATCHED = "dispatched"      # 已下发，回执未被控制端收到/认定，结果未明
STATUS_SUCCEEDED = "succeeded"        # 终态：确认生效
STATUS_FAILED = "failed"              # 终态：确认失败，保留原额、撤预留
STATUS_EXPIRED = "expired"             # 终态：未下发且超过最晚下发轮次

ACTIVE_STATUSES = (STATUS_PENDING, STATUS_DISPATCHED)
TERMINAL_STATUSES = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_EXPIRED)

# ---- 订单种类 ----
KIND_ADJUST = "adjust"        # 普通调额单
KIND_RECOVERY = "recovery"    # 撤回缩容单后的扩容恢复单

# ---- 撤回单状态 ----
WDR_VERIFYING = "verifying"    # 已建撤回单，等待核查原缩容单结果
WDR_WAITING = "waiting"        # 确认已缩容，恢复内存不足/恢复单待重试，等待内存
WDR_COMPLETED = "completed"    # 终态：恢复单确认成功，额度恢复到发单前
WDR_CLOSED = "closed"          # 终态：核查确认未缩容，无需恢复，撤回结束

WDR_ACTIVE_STATUSES = (WDR_VERIFYING, WDR_WAITING)
WDR_TERMINAL_STATUSES = (WDR_COMPLETED, WDR_CLOSED)

# 故障注入模式 -> 模拟节点真实执行结果 + 回执投递情况
INJECT_MODES: dict[str, dict[str, Any]] = {
    "success": {"node_applied": True, "receipt": "delivered",
                "label": "节点调整成功，成功回执正常送达"},
    "failed": {"node_applied": False, "receipt": "delivered",
               "label": "节点调整失败并保留原额，失败回执正常送达"},
    "lost": {"node_applied": True, "receipt": "dropped",
             "label": "节点调整实际成功，但回执在途中丢失"},
    "lost_failed": {"node_applied": False, "receipt": "dropped",
                    "label": "节点调整实际失败，但失败回执也丢失"},
}


class DrillError(Exception):
    """领域错误，由 FastAPI 异常处理器转成 HTTP 响应。"""

    def __init__(self, status_code: int, message: str, code: str = "DRILL_ERROR",
                 details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code
        self.details = details or {}


@dataclass
class PodState:
    name: str
    initial_mib: int
    current_mib: int


@dataclass
class Order:
    id: str
    pod: str
    target_mib: int
    current_at_create_mib: int
    delta_mib: int
    deadline_round: int
    created_round: int
    status: str = STATUS_PENDING
    kind: str = KIND_ADJUST
    reserved_mib: int = 0
    dispatch_round: Optional[int] = None
    mode: Optional[str] = None
    node_applied: Optional[bool] = None
    receipt_state: Optional[str] = None  # delivered | dropped
    finalized_round: Optional[int] = None
    verify_count: int = 0
    # 恢复单专用：关联的撤回单 ID；普通调额单为 None
    withdrawal_id: Optional[str] = None
    # 恢复单已下发次数（每次重试下发累加；失败回执/核查失败后可再重试）
    attempts: int = 0
    timeline: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Withdrawal:
    """一笔缩容单撤回记录：查询与重复撤回都沿用同一实例。"""

    id: str
    order_id: str          # 被撤回的原缩容单 ID
    pod: str
    original_mib: int      # 发单前（原单受理时）Pod 额度，也是恢复目标
    scaled_down_mib: int   # 原缩容单目标值（确认缩容后的额度）
    need_mib: int          # 恢复所需内存 = original_mib - scaled_down_mib
    reserve_memory: bool   # 核查确认缩容时是否当场预留恢复内存
    created_round: int
    status: str = WDR_VERIFYING
    reserved_mib: int = 0                      # 为恢复持有的预留（恢复单或撤回单持有）
    verify_count: int = 0
    recovery_order_id: Optional[str] = None    # 当前/最近一笔恢复单
    recovery_attempts: int = 0                 # 累计发起恢复单次数
    finalized_round: Optional[int] = None
    timeline: list[dict[str, Any]] = field(default_factory=list)


class DrillStore:
    """单节点演练的全部状态与操作。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # 开箱即用的默认演练场景；POST /api/setup 会整体重置。
        self._load_default()

    # ------------------------------------------------------------------
    # 初始化 / 重置
    # ------------------------------------------------------------------
    def _load_default(self) -> None:
        self.node_name = "node-drill-01"
        self.capacity_mib = 2048
        self.round = 0
        self.verify_limit = 0
        self.verify_used = 0
        self.pods: dict[str, PodState] = {
            "web": PodState("web", 512, 512),
            "worker": PodState("worker", 768, 768),
        }
        self.orders: dict[str, Order] = {}
        self.order_seq = 0
        self.withdrawals: dict[str, Withdrawal] = {}
        self.wdr_seq = 0

    def setup(self, node_name: str, node_capacity_mib: int,
              pods: list[dict[str, int | str]]) -> dict[str, Any]:
        """按 /docs 提交的配置重建演练（重置轮次、订单与全部额度）。"""
        with self._lock:
            names = [str(p["name"]) for p in pods]
            if len(set(names)) != len(names):
                dup = {n for n in names if names.count(n) > 1}
                raise DrillError(400, f"Pod 名称重复：{sorted(dup)}", "DUPLICATE_POD")
            total_initial = sum(int(p["memory_mib"]) for p in pods)
            if total_initial > node_capacity_mib:
                raise DrillError(
                    400,
                    f"各 Pod 起始额度合计 {total_initial} MiB 超过节点容量 "
                    f"{node_capacity_mib} MiB，请调整容量或起始额度",
                    "INITIAL_OVERCOMMIT",
                    details={"total_initial_mib": total_initial,
                             "capacity_mib": node_capacity_mib},
                )
            # 校验全部通过后才整体替换，失败的 setup 不破坏当前演练。
            self.node_name = node_name
            self.capacity_mib = node_capacity_mib
            self.round = 0
            self.verify_limit = 0
            self.verify_used = 0
            self.pods = {
                str(p["name"]): PodState(str(p["name"]), int(p["memory_mib"]),
                                         int(p["memory_mib"]))
                for p in pods
            }
            self.orders = {}
            self.order_seq = 0
            self.withdrawals = {}
            self.wdr_seq = 0
            return self.state()

    # ------------------------------------------------------------------
    # 快照 / 查询
    # ------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": "ok",
                "service": "k8s-pod-memory-resize-drill",
                "round": self.round,
                "order_count": len(self.orders),
            }

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "node": self._node_snapshot_locked(),
                "orders": [self._order_dict(o) for o in self.orders.values()],
                "withdrawals": [self._withdrawal_dict(w)
                                for w in self.withdrawals.values()],
            }

    def node_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._node_snapshot_locked()

    def list_orders(self, pod: Optional[str] = None,
                    status: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            items = [self._order_dict(o) for o in self.orders.values()]
            if pod is not None:
                items = [o for o in items if o["pod"] == pod]
            if status is not None:
                items = [o for o in items if o["status"] == status]
            return {"total": len(items), "items": items}

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            return self._order_dict(self._get_order_locked(order_id))

    def list_withdrawals(self, pod: Optional[str] = None,
                         status: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            items = [self._withdrawal_dict(w) for w in self.withdrawals.values()]
            if pod is not None:
                items = [w for w in items if w["pod"] == pod]
            if status is not None:
                items = [w for w in items if w["status"] == status]
            return {"total": len(items), "items": items}

    def get_withdrawal(self, withdrawal_id: str) -> dict[str, Any]:
        with self._lock:
            return self._withdrawal_dict(self._get_withdrawal_locked(withdrawal_id))

    def _node_snapshot_locked(self) -> dict[str, Any]:
        pod_views: list[dict[str, Any]] = []
        for name, pod in self.pods.items():
            active_id: Optional[str] = None
            for o in self.orders.values():
                if o.pod == name and o.status in ACTIVE_STATUSES:
                    active_id = o.id
                    break
            active_wdr = self._active_withdrawal_for_pod_locked(name)
            pod_views.append({
                "name": name,
                "initial_mib": pod.initial_mib,
                "current_mib": pod.current_mib,
                "active_order_id": active_id,
                "active_withdrawal_id": active_wdr.id if active_wdr else None,
            })
        allocated = sum(p.current_mib for p in self.pods.values())
        # 在途预留同时包含：普通/恢复扩容单的预留，以及撤回单在 waiting 期间
        # （尚无恢复单时）为恢复持有的预留。
        reserved = sum(o.reserved_mib for o in self.orders.values()
                       if o.status in ACTIVE_STATUSES)
        reserved += sum(w.reserved_mib for w in self.withdrawals.values()
                        if w.status == WDR_WAITING and w.recovery_order_id is None)
        waiting = [
            {
                "withdrawal_id": w.id,
                "order_id": w.order_id,
                "pod": w.pod,
                "original_mib": w.original_mib,
                "scaled_down_mib": w.scaled_down_mib,
                "need_mib": w.need_mib,
                "reserved_mib": w.reserved_mib,
                "recovery_order_id": w.recovery_order_id,
                "message": (
                    f"Pod {w.pod!r} 已缩容至 {w.scaled_down_mib} MiB，"
                    f"恢复到 {w.original_mib} MiB 还需 {w.need_mib} MiB；"
                    + (f"已预留 {w.reserved_mib} MiB，" if w.reserved_mib else "")
                    + "等待节点腾出可分配内存后重试恢复单"
                ),
            }
            # 仅列入“没有在途恢复单”的 waiting 撤回单：恢复单在途时其预留由订单
            # 本身持有，靠 active_order_id / 订单查询跟踪，不在等待清单中重复显示。
            for w in self.withdrawals.values()
            if w.status == WDR_WAITING
            and (w.recovery_order_id is None
                 or self.orders[w.recovery_order_id].status not in ACTIVE_STATUSES)
        ]
        return {
            "node_name": self.node_name,
            "capacity_mib": self.capacity_mib,
            "allocated_mib": allocated,
            "reserved_mib": reserved,
            "allocatable_mib": self.capacity_mib - allocated - reserved,
            "round": self.round,
            "verify_limit": self.verify_limit,
            "verify_used": self.verify_used,
            "verify_remaining": max(0, self.verify_limit - self.verify_used),
            "pods": pod_views,
            "waiting_recoveries": waiting,
        }

    @staticmethod
    def _order_dict(o: Order) -> dict[str, Any]:
        return {
            "id": o.id,
            "pod": o.pod,
            "kind": o.kind,
            "direction": "up" if o.delta_mib > 0 else "down",
            "current_at_create_mib": o.current_at_create_mib,
            "target_mib": o.target_mib,
            "delta_mib": o.delta_mib,
            "deadline_round": o.deadline_round,
            "created_round": o.created_round,
            "dispatch_round": o.dispatch_round,
            "finalized_round": o.finalized_round,
            "status": o.status,
            "mode": o.mode,
            "node_applied": o.node_applied,
            "receipt_state": o.receipt_state,
            "reserved_mib": o.reserved_mib,
            "verify_count": o.verify_count,
            "withdrawal_id": o.withdrawal_id,
            "attempts": o.attempts,
            "timeline": list(o.timeline),
        }

    @staticmethod
    def _withdrawal_dict(w: Withdrawal) -> dict[str, Any]:
        return {
            "id": w.id,
            "order_id": w.order_id,
            "pod": w.pod,
            "status": w.status,
            "original_mib": w.original_mib,
            "scaled_down_mib": w.scaled_down_mib,
            "need_mib": w.need_mib,
            "reserve_memory": w.reserve_memory,
            "reserved_mib": w.reserved_mib,
            "verify_count": w.verify_count,
            "recovery_order_id": w.recovery_order_id,
            "recovery_attempts": w.recovery_attempts,
            "created_round": w.created_round,
            "finalized_round": w.finalized_round,
            "timeline": list(w.timeline),
        }

    def _get_order_locked(self, order_id: str) -> Order:
        o = self.orders.get(order_id)
        if o is None:
            raise DrillError(404, f"调整单 {order_id} 不存在", "ORDER_NOT_FOUND")
        return o

    def _get_withdrawal_locked(self, withdrawal_id: str) -> Withdrawal:
        w = self.withdrawals.get(withdrawal_id)
        if w is None:
            raise DrillError(404, f"撤回单 {withdrawal_id} 不存在", "WITHDRAWAL_NOT_FOUND")
        return w

    def _withdrawal_for_order_locked(self, order_id: str) -> Optional[Withdrawal]:
        # 原缩容单按 order_id 关联；恢复单在自身 withdrawal_id 字段上挂接撤回单。
        order = self.orders.get(order_id)
        if order is not None and order.withdrawal_id is not None:
            return self.withdrawals.get(order.withdrawal_id)
        for w in self.withdrawals.values():
            if w.order_id == order_id:
                return w
        return None

    def _active_withdrawal_for_pod_locked(self, pod_name: str) -> Optional[Withdrawal]:
        for w in self.withdrawals.values():
            if w.pod == pod_name and w.status in WDR_ACTIVE_STATUSES:
                return w
        return None

    def _active_order_for_pod_locked(self, pod_name: str) -> Optional[Order]:
        for o in self.orders.values():
            if o.pod == pod_name and o.status in ACTIVE_STATUSES:
                return o
        return None

    @staticmethod
    def _log(o: Order, round_no: int, kind: str, message: str) -> None:
        o.timeline.append({"round": round_no, "kind": kind, "message": message})

    @staticmethod
    def _wlog(w: Withdrawal, round_no: int, kind: str, message: str) -> None:
        w.timeline.append({"round": round_no, "kind": kind, "message": message})

    # ------------------------------------------------------------------
    # 创建调整单（受理 + 扩容预留）
    # ------------------------------------------------------------------
    def create_order(self, pod_name: str, target_mib: int,
                     deadline_round: int) -> dict[str, Any]:
        with self._lock:
            pod = self.pods.get(pod_name)
            if pod is None:
                raise DrillError(
                    404,
                    f"Pod {pod_name!r} 不存在；请先调用 POST /api/setup 配置节点与 Pod",
                    "POD_NOT_FOUND",
                    details={"known_pods": sorted(self.pods)},
                )
            busy = self._active_order_for_pod_locked(pod_name)
            if busy is not None:
                raise DrillError(
                    409,
                    f"Pod {pod_name!r} 同时只受理一笔调整：在途单 {busy.id} "
                    f"（状态 {busy.status}，目标 {busy.target_mib} MiB）尚未终态",
                    "POD_BUSY",
                    details={"active_order_id": busy.id, "status": busy.status},
                )
            active_wdr = self._active_withdrawal_for_pod_locked(pod_name)
            if active_wdr is not None:
                raise DrillError(
                    409,
                    f"Pod {pod_name!r} 的撤回单 {active_wdr.id}（状态 {active_wdr.status}）"
                    f"尚未完成：撤回完成前同一 Pod 只接受其恢复单，不接普通调额单",
                    "POD_BUSY",
                    details={"active_withdrawal_id": active_wdr.id,
                             "status": active_wdr.status},
                )
            if target_mib == pod.current_mib:
                raise DrillError(
                    400,
                    f"目标额度 {target_mib} MiB 与 {pod_name!r} 当前生效额度相同，无需调额",
                    "NO_CHANGE",
                )

            delta = target_mib - pod.current_mib
            snap = self._node_snapshot_locked()
            if delta > 0 and delta > snap["allocatable_mib"]:
                raise DrillError(
                    409,
                    f"扩容预留失败：{pod_name!r} 需预留差额 {delta} MiB，"
                    f"但当前可分配仅 {snap['allocatable_mib']} MiB "
                    f"（容量 {snap['capacity_mib']} - 已生效 {snap['allocated_mib']} "
                    f"- 在途预留 {snap['reserved_mib']}）",
                    "INSUFFICIENT_MEMORY",
                    details={
                        "need_reserve_mib": delta,
                        "allocatable_mib": snap["allocatable_mib"],
                        "capacity_mib": snap["capacity_mib"],
                        "allocated_mib": snap["allocated_mib"],
                        "reserved_mib": snap["reserved_mib"],
                    },
                )

            self.order_seq += 1
            order_id = f"ORD-{self.order_seq:04d}"
            order = Order(
                id=order_id,
                pod=pod_name,
                target_mib=target_mib,
                current_at_create_mib=pod.current_mib,
                delta_mib=delta,
                deadline_round=deadline_round,
                created_round=self.round,
                reserved_mib=delta if delta > 0 else 0,
            )
            self.orders[order_id] = order
            direction_cn = "扩容" if delta > 0 else "缩容"
            self._log(
                order, self.round, "created",
                f"受理{direction_cn}单：{pod_name} {pod.current_mib} -> {target_mib} MiB "
                f"（差额 {abs(delta)} MiB），最晚第 {deadline_round} 轮下发",
            )
            if delta > 0:
                self._log(
                    order, self.round, "reserved",
                    f"受理即预留扩容差额 {delta} MiB（可分配内存同步扣减；"
                    f"确认成功后核销为已生效，确认失败/过期则撤销）",
                )
            else:
                self._log(
                    order, self.round, "no_reservation",
                    "缩容不预留、也不在受理时腾额；须等确认生效后才把当前额度下调至目标值",
                )
            return self._order_dict(order)

    # ------------------------------------------------------------------
    # 推进轮次：过期清扫 + 下发注入 + 回执认定
    # ------------------------------------------------------------------
    def advance_round(self, max_verifications: int,
                      events: list[Any]) -> dict[str, Any]:
        """推进一轮。``events`` 为 schemas.DispatchEventIn 列表（路由层传入）。"""
        with self._lock:
            new_round = self.round + 1

            # ---- 先做整批校验，任一事件非法则本轮状态不变（含轮次不前进）----
            seen: set[str] = set()
            validated: list[tuple[Order, str]] = []
            for ev in events:
                oid = ev.order_id
                mode = ev.mode
                if oid in seen:
                    raise DrillError(400, f"本轮事件中订单 {oid} 重复出现", "DUPLICATE_EVENT")
                seen.add(oid)
                order = self.orders.get(oid)
                if order is None:
                    raise DrillError(404, f"下发事件引用的订单 {oid} 不存在", "ORDER_NOT_FOUND")
                if order.status != STATUS_PENDING:
                    raise DrillError(
                        409,
                        f"订单 {oid} 当前状态为 {order.status}，只有 pending（未下发）单"
                        f"能在本轮 events 中下发",
                        "ORDER_NOT_DISPATCHABLE",
                        details={"status": order.status},
                    )
                if order.deadline_round < new_round:
                    raise DrillError(
                        409,
                        f"订单 {oid} 的最晚下发轮次为 {order.deadline_round}，"
                        f"本轮已推进到 R={new_round}，该单将在过期清扫中失效，不能再下发",
                        "ORDER_PAST_DEADLINE",
                        details={"deadline_round": order.deadline_round, "round": new_round},
                    )
                if mode not in INJECT_MODES:  # pydantic 已拦截，双保险
                    raise DrillError(400, f"未知注入模式 {mode!r}", "BAD_MODE")
                validated.append((order, mode))

            # ---- 时钟前进，重置本轮核查配额 ----
            self.round = new_round
            self.verify_limit = max_verifications
            self.verify_used = 0

            # ---- 过期清扫：仅针对“未下发”的普通 pending 单；恢复单无截止轮次概念 ----
            expired_orders: list[dict[str, Any]] = []
            for order in list(self.orders.values()):
                if (order.status == STATUS_PENDING and order.kind == KIND_ADJUST
                        and order.deadline_round < new_round):
                    order.status = STATUS_EXPIRED
                    order.finalized_round = new_round
                    released = order.reserved_mib
                    order.reserved_mib = 0
                    self._log(
                        order, new_round, "expired",
                        f"截至第 {new_round} 轮仍未下发（最晚下发轮次 {order.deadline_round}），"
                        f"订单过期失效",
                    )
                    if released:
                        self._log(
                            order, new_round, "reservation_released",
                            f"撤销扩容预留 {released} MiB，可分配内存恢复",
                        )
                    expired_orders.append(self._order_dict(order))

            # ---- 下发本轮事件，并按注入情形处理回执 ----
            dispatched_orders: list[dict[str, Any]] = []
            for order, mode in validated:
                spec = INJECT_MODES[mode]
                order.status = STATUS_DISPATCHED
                order.dispatch_round = new_round
                order.mode = mode
                order.node_applied = bool(spec["node_applied"])
                order.receipt_state = spec["receipt"]
                if order.kind == KIND_RECOVERY:
                    order.attempts += 1
                kind_cn = "恢复单" if order.kind == KIND_RECOVERY else "调整单"
                self._log(
                    order, new_round, "dispatched",
                    f"第 {new_round} 轮下发{kind_cn}至模拟节点"
                    + (f"（第 {order.attempts} 次下发）" if order.kind == KIND_RECOVERY else "")
                    + f"；注入情形：{spec['label']}",
                )

                if spec["receipt"] == "delivered":
                    if spec["node_applied"]:
                        self._finalize_success_locked(order, new_round, via="receipt")
                        if order.kind == KIND_RECOVERY:
                            self._recovery_succeeded_locked(order)
                    else:
                        self._finalize_failure_locked(
                            order, new_round,
                            reason=(("收到节点恢复失败回执：Pod 保持缩容后额度并撤销预留，"
                                     "撤回单回到 waiting，可重试恢复单")
                                    if order.kind == KIND_RECOVERY
                                    else "收到节点失败回执：节点未应用新额度，Pod 保留原额"),
                        )
                        if order.kind == KIND_RECOVERY:
                            self._recovery_failed_locked(order)
                else:
                    # 回执丢失：控制端不猜测结果，保持 dispatched，等待主动核查。
                    self._log(
                        order, new_round, "receipt_lost",
                        "回执丢失，控制端无法凭回执认定结果；订单保持 dispatched（结果未明），"
                        "可在本轮核查配额内调用 POST /api/orders/{id}/verify 主动核查",
                    )
                dispatched_orders.append(self._order_dict(order))

            return {
                "round": new_round,
                "verify_limit": self.verify_limit,
                "verify_used": self.verify_used,
                "expired_orders": expired_orders,
                "dispatched_orders": dispatched_orders,
                "node": self._node_snapshot_locked(),
            }

    # ------------------------------------------------------------------
    # 主动核查（普通调整单 / 撤回关联的原缩容单 / 恢复单 共用同一配额）
    # ------------------------------------------------------------------
    def verify_order(self, order_id: str,
                     reserve_memory: Optional[bool] = None) -> dict[str, Any]:
        with self._lock:
            order = self._get_order_locked(order_id)
            if order.status == STATUS_PENDING:
                raise DrillError(
                    409,
                    f"订单 {order_id} 尚未下发，节点上没有可核查的调整结果；"
                    f"请先在推进轮次的 events 中下发",
                    "ORDER_NOT_DISPATCHED",
                )
            if order.status != STATUS_DISPATCHED:
                raise DrillError(
                    409,
                    f"订单 {order_id} 已终态（{order.status}），控制端已认定结果，无需再核查",
                    "ORDER_ALREADY_FINALIZED",
                    details={"status": order.status},
                )
            if self.verify_used >= self.verify_limit:
                raise DrillError(
                    409,
                    f"第 {self.round} 轮核查次数上限已用完"
                    f"（{self.verify_used}/{self.verify_limit}）；"
                    f"请推进到下一轮以获得新的核查配额",
                    "VERIFY_QUOTA_EXHAUSTED",
                    details={"round": self.round,
                            "used": self.verify_used,
                            "limit": self.verify_limit},
                )

            self.verify_used += 1
            order.verify_count += 1
            attempt = order.verify_count
            applied = bool(order.node_applied)

            # 撤回场景一：核查的是被撤回的原缩容单 -> 走撤回认定分支
            wdr = self._withdrawal_for_order_locked(order_id)
            if wdr is not None and wdr.status == WDR_VERIFYING:
                return self._verify_withdrawal_locked(
                    wdr, order, applied, attempt,
                    reserve_memory if reserve_memory is not None else wdr.reserve_memory,
                )

            via_label = "恢复单" if order.kind == KIND_RECOVERY else "调整单"
            self._log(
                order, self.round, "verify",
                f"第 {attempt} 次主动核查（本轮配额 {self.verify_used}/{self.verify_limit}）："
                + (f"模拟节点确认{via_label}目标额度已生效" if applied
                   else f"模拟节点确认{via_label}未生效（仍为原额）"),
            )

            if applied:
                self._finalize_success_locked(order, self.round, via="verify")
                result = "confirmed_success"
                if order.kind == KIND_RECOVERY:
                    self._recovery_succeeded_locked(order)
            else:
                self._finalize_failure_locked(
                    order, self.round,
                    reason=(("主动核查确认节点恢复失败：Pod 保持缩容后额度并撤销预留，"
                             "撤回单回到 waiting，可重试恢复单")
                            if order.kind == KIND_RECOVERY
                            else "主动核查确认节点调整失败：Pod 保留原额并撤销预留"),
                )
                result = "confirmed_failed"
                if order.kind == KIND_RECOVERY:
                    self._recovery_failed_locked(order)

            payload: dict[str, Any] = {
                "order": self._order_dict(order),
                "check": {
                    "round": self.round,
                    "attempt": attempt,
                    "verify_used_this_round": self.verify_used,
                    "verify_limit_this_round": self.verify_limit,
                    "node_applied": applied,
                    "result": result,
                },
            }
            if wdr is not None:
                payload["withdrawal"] = self._withdrawal_dict(wdr)
            return payload

    # ------------------------------------------------------------------
    # 撤回：建单（幂等）+ 核查认定 + 恢复单提交/重试
    # ------------------------------------------------------------------
    def create_withdrawal(self, order_id: str, reserve_memory: bool) -> dict[str, Any]:
        """对一笔已下发、结果未明的缩容单发起撤回；重复撤回返回同一笔记录。"""
        with self._lock:
            order = self._get_order_locked(order_id)
            existing = self._withdrawal_for_order_locked(order_id)
            if existing is not None:
                # 查询与重复撤回沿用同一笔记录：不新建、不改状态，仅补一条时间线。
                self._wlog(
                    existing, self.round, "withdrawal_repeated",
                    f"再次请求撤回原缩容单 {order_id}：沿用既有撤回单 {existing.id}"
                    f"（状态 {existing.status}），不重复建单",
                )
                return {
                    "withdrawal": self._withdrawal_dict(existing),
                    "order": self._order_dict(order),
                    "reused": True,
                    "node": self._node_snapshot_locked(),
                }

            if order.kind == KIND_RECOVERY:
                raise DrillError(
                    409,
                    f"订单 {order_id} 是撤回后的恢复单，不能再对其发起撤回；"
                    f"恢复失败可调用恢复重试接口",
                    "WITHDRAWAL_NOT_ALLOWED",
                    details={"order_id": order_id, "kind": order.kind},
                )
            if order.delta_mib >= 0:
                raise DrillError(
                    409,
                    f"订单 {order_id} 不是缩容单（direction="
                    f"{'up' if order.delta_mib > 0 else 'flat'}）；撤回仅适用于已下发、"
                    f"结果未明的缩容单",
                    "WITHDRAWAL_NOT_SCALE_DOWN",
                    details={"order_id": order_id, "delta_mib": order.delta_mib},
                )
            if order.status != STATUS_DISPATCHED:
                raise DrillError(
                    409,
                    f"订单 {order_id} 当前状态为 {order.status}；只有已下发、结果未明"
                    f"（dispatched）的缩容单才能撤回",
                    "WITHDRAWAL_ORDER_NOT_DISPATCHED",
                    details={"order_id": order_id, "status": order.status},
                )

            self.wdr_seq += 1
            wdr_id = f"WDR-{self.wdr_seq:04d}"
            wdr = Withdrawal(
                id=wdr_id,
                order_id=order_id,
                pod=order.pod,
                original_mib=order.current_at_create_mib,
                scaled_down_mib=order.target_mib,
                need_mib=order.current_at_create_mib - order.target_mib,
                reserve_memory=reserve_memory,
                created_round=self.round,
            )
            self.withdrawals[wdr_id] = wdr
            self._wlog(
                wdr, self.round, "withdrawal_created",
                f"受理撤回：原缩容单 {order_id}（{order.pod} "
                f"{order.current_at_create_mib} -> {order.target_mib} MiB）已下发且回执丢失；"
                f"恢复目标 {order.current_at_create_mib} MiB，需内存 {wdr.need_mib} MiB；"
                f"核查确认缩容时"
                + ("当场预留恢复内存" if reserve_memory else "不预留，待提交恢复单时再申请"),
            )
            self._log(
                order, self.round, "withdrawal_attached",
                f"控制端发起撤回，撤回单 {wdr_id} 已挂接；核查仍走原核查接口并占用本轮配额",
            )
            return {
                "withdrawal": self._withdrawal_dict(wdr),
                "order": self._order_dict(order),
                "reused": False,
                "node": self._node_snapshot_locked(),
            }

    def _verify_withdrawal_locked(self, wdr: Withdrawal, order: Order,
                                  applied: bool, attempt: int,
                                  reserve_memory: bool) -> dict[str, Any]:
        """撤回挂接期间对原缩容单的核查：按节点真值结束撤回或转入恢复。"""
        wdr.verify_count += 1
        wdr.reserve_memory = reserve_memory
        self._log(
            order, self.round, "verify",
            f"第 {attempt} 次主动核查（本轮配额 {self.verify_used}/{self.verify_limit}，"
            f"撤回单 {wdr.id}）："
            + ("模拟节点确认缩容已生效" if applied else "模拟节点确认缩容未生效（仍为原额）"),
        )

        if not applied:
            # 节点没缩容：原单按失败认定（保留原额），撤回结束，不产生恢复单。
            self._finalize_failure_locked(
                order, self.round,
                reason="撤回核查确认节点未应用缩容：Pod 保留发单前额度，无需恢复",
            )
            wdr.status = WDR_CLOSED
            wdr.finalized_round = self.round
            self._wlog(
                wdr, self.round, "withdrawal_closed_no_scale",
                f"第 {wdr.verify_count} 次核查确认节点未缩容，{wdr.pod} 仍为 "
                f"{wdr.original_mib} MiB；撤回流程结束（closed），不发起扩容恢复",
            )
            return {
                "order": self._order_dict(order),
                "withdrawal": self._withdrawal_dict(wdr),
                "check": {
                    "round": self.round,
                    "attempt": attempt,
                    "verify_used_this_round": self.verify_used,
                    "verify_limit_this_round": self.verify_limit,
                    "node_applied": applied,
                    "result": "confirmed_not_scaled",
                },
            }

        # 节点确实缩容了：原单按成功认定（额度下调、差额腾出），撤回转入恢复阶段。
        self._finalize_success_locked(order, self.round, via="verify")
        self._wlog(
            wdr, self.round, "withdrawal_confirmed_scaled",
            f"第 {wdr.verify_count} 次核查确认缩容已生效：{wdr.pod} 额度已下调至 "
            f"{wdr.scaled_down_mib} MiB，腾出 {wdr.need_mib} MiB；"
            + ("当场尝试预留恢复内存" if reserve_memory
               else "按选择不在此刻预留，待提交恢复单时再申请内存"),
        )

        insufficient = False
        # 无论是否当场预留，核查确认缩容后撤回单都进入 waiting（恢复阶段）。
        wdr.status = WDR_WAITING
        if reserve_memory:
            snap = self._node_snapshot_locked()
            if wdr.need_mib <= snap["allocatable_mib"]:
                wdr.reserved_mib = wdr.need_mib
                self._wlog(
                    wdr, self.round, "recovery_reserved",
                    f"已为恢复预留 {wdr.need_mib} MiB（可分配同步扣减），"
                    f"提交恢复单时该预留直接转交恢复单",
                )
            else:
                insufficient = True
                self._wlog(
                    wdr, self.round, "waiting_for_memory",
                    f"恢复需 {wdr.need_mib} MiB，当前可分配仅 {snap['allocatable_mib']} MiB；"
                    f"保留缩容后额度 {wdr.scaled_down_mib} MiB，撤回单保持 waiting，"
                    f"待其他 Pod 腾出内存后可重试",
                )
        else:
            self._wlog(
                wdr, self.round, "recovery_pending",
                "未在核查时预留内存；撤回单保持 waiting，可随时提交恢复单（提交时再申请内存）",
            )

        return {
            "order": self._order_dict(order),
            "withdrawal": self._withdrawal_dict(wdr),
            "check": {
                "round": self.round,
                "attempt": attempt,
                "verify_used_this_round": self.verify_used,
                "verify_limit_this_round": self.verify_limit,
                "node_applied": applied,
                "result": "confirmed_scaled_waiting" if insufficient
                else ("confirmed_scaled_reserved" if reserve_memory
                      else "confirmed_scaled"),
            },
        }

    def submit_recovery_order(self, withdrawal_id: str) -> dict[str, Any]:
        """为 waiting 的撤回单创建（或在内存腾出后重试创建）扩容恢复单。"""
        with self._lock:
            wdr = self._get_withdrawal_locked(withdrawal_id)
            if wdr.status == WDR_VERIFYING:
                raise DrillError(
                    409,
                    f"撤回单 {withdrawal_id} 尚在 verifying：请先核查原缩容单 {wdr.order_id}，"
                    f"确认是否真的缩容后再决定是否恢复",
                    "RECOVERY_NOT_READY",
                    details={"withdrawal_id": withdrawal_id, "status": wdr.status},
                )
            if wdr.status in WDR_TERMINAL_STATUSES:
                raise DrillError(
                    409,
                    f"撤回单 {withdrawal_id} 已终态（{wdr.status}），无需再提交恢复单",
                    "WITHDRAWAL_ALREADY_FINALIZED",
                    details={"withdrawal_id": withdrawal_id, "status": wdr.status},
                )
            # 已有在途恢复单（pending/dispatched）时不重复建单，引导走下发/重试接口。
            if wdr.recovery_order_id is not None:
                current = self.orders[wdr.recovery_order_id]
                if current.status in ACTIVE_STATUSES:
                    raise DrillError(
                        409,
                        f"撤回单 {withdrawal_id} 的恢复单 {current.id} 仍在途"
                        f"（{current.status}）；请在推进轮次的 events 中下发，"
                        f"若回执丢失则核查，确认失败后才能重新提交",
                        "RECOVERY_ORDER_IN_FLIGHT",
                        details={"recovery_order_id": current.id,
                                 "status": current.status},
                    )

            pod = self.pods[wdr.pod]
            # 预留来源：核查时已预留则直接转交；否则此刻按可分配余量申请。
            if wdr.reserved_mib >= wdr.need_mib:
                source = "核查时预留转交"
            else:
                snap = self._node_snapshot_locked()
                if wdr.need_mib > snap["allocatable_mib"]:
                    self._wlog(
                        wdr, self.round, "recovery_blocked_no_memory",
                        f"提交恢复单被拒：恢复需 {wdr.need_mib} MiB，"
                        f"当前可分配仅 {snap['allocatable_mib']} MiB；"
                        f"Pod {wdr.pod} 保留缩容后额度 {wdr.scaled_down_mib} MiB，"
                        f"撤回单保持 waiting，腾出余量后可再试",
                    )
                    raise DrillError(
                        409,
                        f"恢复内存不足：{wdr.pod!r} 恢复到 {wdr.original_mib} MiB 需 "
                        f"{wdr.need_mib} MiB，当前可分配仅 {snap['allocatable_mib']} MiB；"
                        f"已保留缩容后额度，撤回单 {withdrawal_id} 显示 waiting，"
                        f"待内存腾出后可重试",
                        "INSUFFICIENT_MEMORY",
                        details={
                            "withdrawal_id": withdrawal_id,
                            "need_mib": wdr.need_mib,
                            "allocatable_mib": snap["allocatable_mib"],
                            "capacity_mib": snap["capacity_mib"],
                            "allocated_mib": snap["allocated_mib"],
                            "reserved_mib": snap["reserved_mib"],
                        },
                    )
                source = "提交时申请预留"

            self.order_seq += 1
            rec_id = f"ORD-{self.order_seq:04d}"
            wdr.recovery_attempts += 1
            recovery = Order(
                id=rec_id,
                pod=wdr.pod,
                target_mib=wdr.original_mib,
                current_at_create_mib=pod.current_mib,
                delta_mib=wdr.original_mib - pod.current_mib,
                # 恢复单不受普通截止轮次约束：用一个足够大的哨兵值，避免过期清扫。
                deadline_round=10_000,
                created_round=self.round,
                kind=KIND_RECOVERY,
                reserved_mib=wdr.need_mib,
                withdrawal_id=wdr.id,
            )
            self.orders[rec_id] = recovery
            wdr.recovery_order_id = rec_id
            # 核查时由撤回单持有的预留转交给恢复单持有，记账总额不变。
            handed = wdr.reserved_mib
            wdr.reserved_mib = 0
            self._wlog(
                wdr, self.round, "recovery_order_created",
                f"第 {wdr.recovery_attempts} 次发起恢复单 {rec_id}：{wdr.pod} "
                f"{pod.current_mib} -> {wdr.original_mib} MiB（恢复发单前额度），"
                f"预留 {wdr.need_mib} MiB（{source}"
                + (f"，含核查预留转交 {handed} MiB" if handed else "")
                + "）；恢复单沿用原有下发、回执与核查流程",
            )
            self._log(
                recovery, self.round, "created",
                f"受理撤回恢复单（撤回单 {wdr.id}）：{wdr.pod} {pod.current_mib} -> "
                f"{wdr.original_mib} MiB，预留差额 {recovery.reserved_mib} MiB",
            )
            return {
                "withdrawal": self._withdrawal_dict(wdr),
                "recovery_order": self._order_dict(recovery),
                "node": self._node_snapshot_locked(),
            }

    def retry_recovery_dispatch(self, withdrawal_id: str) -> dict[str, Any]:
        """恢复单确认失败后的重试入口：保留失败单历史，重新提交一笔恢复单。"""
        with self._lock:
            wdr = self._get_withdrawal_locked(withdrawal_id)
            if wdr.status != WDR_WAITING:
                raise DrillError(
                    409,
                    f"撤回单 {withdrawal_id} 当前状态 {wdr.status}，只有 waiting "
                    f"（恢复失败/等待内存）的撤回单能重试恢复",
                    "RECOVERY_NOT_RETRYABLE",
                    details={"withdrawal_id": withdrawal_id, "status": wdr.status},
                )
            if wdr.recovery_order_id is None:
                # 从未成功建过恢复单（内存一直不足）-> 等价于重新提交。
                return self.submit_recovery_order(withdrawal_id)
            prev = self.orders[wdr.recovery_order_id]
            if prev.status in ACTIVE_STATUSES:
                raise DrillError(
                    409,
                    f"恢复单 {prev.id} 仍在途（{prev.status}），请先通过下发/核查形成"
                    f"终态后再重试",
                    "RECOVERY_ORDER_IN_FLIGHT",
                    details={"recovery_order_id": prev.id, "status": prev.status},
                )
            # 标记旧恢复单 expired（它已是 failed 终态，这里仅作替换留痕）。
            self._log(
                prev, self.round, "recovery_replaced",
                f"恢复单 {prev.id} 未能恢复额度，由撤回单 {wdr.id} 的重试替换；"
                f"历史记录保留，新恢复单重新申请预留",
            )
            return self.submit_recovery_order(withdrawal_id)

    def _recovery_succeeded_locked(self, order: Order) -> None:
        wdr = self.withdrawals[order.withdrawal_id]
        wdr.status = WDR_COMPLETED
        wdr.finalized_round = self.round
        self._wlog(
            wdr, self.round, "withdrawal_completed",
            f"恢复单 {order.id} 经确认生效：{wdr.pod} 额度已恢复到发单前 "
            f"{wdr.original_mib} MiB，撤回流程完成（completed）",
        )

    def _recovery_failed_locked(self, order: Order) -> None:
        wdr = self.withdrawals[order.withdrawal_id]
        wdr.status = WDR_WAITING
        self._wlog(
            wdr, self.round, "recovery_failed_retryable",
            f"恢复单 {order.id} 确认失败：{wdr.pod} 保持缩容后额度 "
            f"{wdr.scaled_down_mib} MiB，预留已撤销；撤回单回到 waiting，可重试恢复",
        )

    # ------------------------------------------------------------------
    # 终态认定（回执 / 核查 两条唯一认定路径共用）
    # ------------------------------------------------------------------
    def _finalize_success_locked(self, order: Order, round_no: int, *, via: str) -> None:
        pod = self.pods[order.pod]
        old_current = pod.current_mib
        pod.current_mib = order.target_mib
        released = order.reserved_mib
        order.reserved_mib = 0
        order.status = STATUS_SUCCEEDED
        order.finalized_round = round_no
        via_cn = "成功回执" if via == "receipt" else "主动核查"
        self._log(
            order, round_no, "confirmed_success",
            f"经{via_cn}认定调整生效：{order.pod} 额度 {old_current} -> {order.target_mib} MiB",
        )
        if released > 0:
            self._log(
                order, round_no, "reservation_settled",
                f"扩容预留 {released} MiB 核销（预留差额转为已生效额度，可分配内存总额不变）",
            )

    def _finalize_failure_locked(self, order: Order, round_no: int, *, reason: str) -> None:
        order.status = STATUS_FAILED
        order.finalized_round = round_no
        released = order.reserved_mib
        order.reserved_mib = 0
        self._log(
            order, round_no, "confirmed_failed",
            f"{reason}；{order.pod} 保留原额 {order.current_at_create_mib} MiB",
        )
        if released > 0:
            self._log(
                order, round_no, "reservation_released",
                f"确认失败，撤销扩容预留 {released} MiB，可分配内存恢复到受理前",
            )
