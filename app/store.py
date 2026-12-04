"""演练核心：内存记账、调整单状态机与模拟节点。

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
    reserved_mib: int = 0
    dispatch_round: Optional[int] = None
    mode: Optional[str] = None
    node_applied: Optional[bool] = None
    receipt_state: Optional[str] = None  # delivered | dropped
    finalized_round: Optional[int] = None
    verify_count: int = 0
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

    def _node_snapshot_locked(self) -> dict[str, Any]:
        pod_views: list[dict[str, Any]] = []
        for name, pod in self.pods.items():
            active_id: Optional[str] = None
            for o in self.orders.values():
                if o.pod == name and o.status in ACTIVE_STATUSES:
                    active_id = o.id
                    break
            pod_views.append({
                "name": name,
                "initial_mib": pod.initial_mib,
                "current_mib": pod.current_mib,
                "active_order_id": active_id,
            })
        allocated = sum(p.current_mib for p in self.pods.values())
        reserved = sum(o.reserved_mib for o in self.orders.values()
                       if o.status in ACTIVE_STATUSES)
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
        }

    @staticmethod
    def _order_dict(o: Order) -> dict[str, Any]:
        return {
            "id": o.id,
            "pod": o.pod,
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
            "timeline": list(o.timeline),
        }

    def _get_order_locked(self, order_id: str) -> Order:
        o = self.orders.get(order_id)
        if o is None:
            raise DrillError(404, f"调整单 {order_id} 不存在", "ORDER_NOT_FOUND")
        return o

    def _active_order_for_pod_locked(self, pod_name: str) -> Optional[Order]:
        for o in self.orders.values():
            if o.pod == pod_name and o.status in ACTIVE_STATUSES:
                return o
        return None

    @staticmethod
    def _log(o: Order, round_no: int, kind: str, message: str) -> None:
        o.timeline.append({"round": round_no, "kind": kind, "message": message})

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

            # ---- 过期清扫：仅针对“未下发”的 pending 单 ----
            expired_orders: list[dict[str, Any]] = []
            for order in list(self.orders.values()):
                if order.status == STATUS_PENDING and order.deadline_round < new_round:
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
                self._log(
                    order, new_round, "dispatched",
                    f"第 {new_round} 轮下发至模拟节点；注入情形：{spec['label']}",
                )

                if spec["receipt"] == "delivered":
                    if spec["node_applied"]:
                        self._finalize_success_locked(order, new_round, via="receipt")
                    else:
                        self._finalize_failure_locked(
                            order, new_round,
                            reason="收到节点失败回执：节点未应用新额度，Pod 保留原额",
                        )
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
    # 主动核查
    # ------------------------------------------------------------------
    def verify_order(self, order_id: str) -> dict[str, Any]:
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
            self._log(
                order, self.round, "verify",
                f"第 {attempt} 次主动核查（本轮配额 {self.verify_used}/{self.verify_limit}）："
                + ("模拟节点确认目标额度已生效" if applied
                   else "模拟节点确认调整未生效（仍为原额）"),
            )

            if applied:
                self._finalize_success_locked(order, self.round, via="verify")
                result = "confirmed_success"
            else:
                self._finalize_failure_locked(
                    order, self.round,
                    reason="主动核查确认节点调整失败：Pod 保留原额并撤销预留",
                )
                result = "confirmed_failed"

            return {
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
