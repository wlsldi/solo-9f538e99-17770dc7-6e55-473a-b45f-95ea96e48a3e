"""核心规则的 pytest 回归测试（TestClient 进程内）。

运行：
    python3 -m pytest tests/ -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import app  # noqa: E402


@pytest.fixture()
def client() -> TestClient:
    c = TestClient(app)
    c.post("/api/setup", json={
        "node_name": "test-node",
        "node_capacity_mib": 2048,
        "pods": [
            {"name": "web", "memory_mib": 512},
            {"name": "worker", "memory_mib": 768},
        ],
    })
    return c


def test_health_and_docs(client: TestClient) -> None:
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/docs").status_code == 200
    assert client.get("/").status_code == 200  # TestClient 默认跟随重定向到 /docs


def test_setup_rejects_overcommit_and_keeps_state(client: TestClient) -> None:
    r = client.post("/api/setup", json={
        "node_capacity_mib": 100,
        "pods": [{"name": "a", "memory_mib": 60}, {"name": "b", "memory_mib": 60}],
    })
    assert r.status_code == 400 and r.json()["code"] == "INITIAL_OVERCOMMIT"
    node = client.get("/api/node").json()
    assert node["capacity_mib"] == 2048 and node["round"] == 0


def test_initial_accounting(client: TestClient) -> None:
    node = client.get("/api/node").json()
    assert node["allocated_mib"] == 1280
    assert node["reserved_mib"] == 0
    assert node["allocatable_mib"] == 768


def test_unknown_pod_and_no_change(client: TestClient) -> None:
    assert client.post("/api/orders", json={"pod": "nope", "target_mib": 100,
                                           "deadline_round": 1}).status_code == 404
    r = client.post("/api/orders", json={"pod": "web", "target_mib": 512,
                                         "deadline_round": 1})
    assert r.status_code == 400 and r.json()["code"] == "NO_CHANGE"


def test_scale_up_reserves_and_insufficient_rejected(client: TestClient) -> None:
    r = client.post("/api/orders", json={"pod": "web", "target_mib": 9999,
                                         "deadline_round": 1})
    assert r.status_code == 409 and r.json()["code"] == "INSUFFICIENT_MEMORY"

    r = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                         "deadline_round": 2})
    assert r.status_code == 201
    order = r.json()
    assert order["status"] == "pending" and order["reserved_mib"] == 256
    node = client.get("/api/node").json()
    assert node["reserved_mib"] == 256 and node["allocatable_mib"] == 512
    # 同一 Pod 第二笔被拒
    r2 = client.post("/api/orders", json={"pod": "web", "target_mib": 800,
                                          "deadline_round": 2})
    assert r2.status_code == 409 and r2.json()["code"] == "POD_BUSY"


def test_normal_scale_up_receipt_finalizes(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                           "deadline_round": 2}).json()["id"]
    r = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": oid, "mode": "success"}]})
    assert r.status_code == 200
    order = r.json()["dispatched_orders"][0]
    assert order["status"] == "succeeded"
    node = client.get("/api/node").json()
    assert {p["name"]: p["current_mib"] for p in node["pods"]}["web"] == 768
    assert node["allocated_mib"] == 1536 and node["allocatable_mib"] == 512
    # 终态单不能再核查
    assert client.post(f"/api/orders/{oid}/verify").status_code == 409


def test_scale_down_frees_only_after_confirmation(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "worker", "target_mib": 512,
                                           "deadline_round": 3}).json()["id"]
    node = client.get("/api/node").json()
    assert node["allocated_mib"] == 1280 and node["allocatable_mib"] == 768
    r = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": oid, "mode": "success"}]})
    assert r.json()["dispatched_orders"][0]["status"] == "succeeded"
    node = client.get("/api/node").json()
    assert node["allocated_mib"] == 1024 and node["allocatable_mib"] == 1024
    worker = next(p for p in node["pods"] if p["name"] == "worker")
    assert worker["current_mib"] == 512


def test_lost_receipt_then_verify_success(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                           "deadline_round": 2}).json()["id"]
    r = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": oid, "mode": "lost"}]})
    order = r.json()["dispatched_orders"][0]
    assert order["status"] == "dispatched" and order["node_applied"] is True
    # 结果未明期间额度账簿仍含预留
    node = client.get("/api/node").json()
    assert node["reserved_mib"] == 256 and node["allocatable_mib"] == 512
    # 主动核查认定成功
    v = client.post(f"/api/orders/{oid}/verify")
    assert v.status_code == 200
    assert v.json()["check"]["result"] == "confirmed_success"
    assert client.get(f"/api/orders/{oid}").json()["status"] == "succeeded"
    node = client.get("/api/node").json()
    assert node["reserved_mib"] == 0 and node["allocatable_mib"] == 512


def test_verify_quota_per_round(client: TestClient) -> None:
    o1 = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                          "deadline_round": 2}).json()["id"]
    o2 = client.post("/api/orders", json={"pod": "worker", "target_mib": 1024,
                                          "deadline_round": 2}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1,
        "events": [{"order_id": o1, "mode": "lost"}, {"order_id": o2, "mode": "lost"}]})
    assert client.post(f"/api/orders/{o1}/verify").status_code == 200
    r = client.post(f"/api/orders/{o2}/verify")
    assert r.status_code == 409 and r.json()["code"] == "VERIFY_QUOTA_EXHAUSTED"
    # 下一轮配额重置
    client.post("/api/rounds/advance", json={"max_verifications": 1, "events": []})
    assert client.post(f"/api/orders/{o2}/verify").status_code == 200


def test_failed_receipt_rolls_back_reservation(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                           "deadline_round": 2}).json()["id"]
    r = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": oid, "mode": "failed"}]})
    order = r.json()["dispatched_orders"][0]
    assert order["status"] == "failed" and order["reserved_mib"] == 0
    node = client.get("/api/node").json()
    web = next(p for p in node["pods"] if p["name"] == "web")
    assert web["current_mib"] == 512
    assert node["reserved_mib"] == 0 and node["allocatable_mib"] == 768


def test_lost_failed_verify_confirms_failure(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "worker", "target_mib": 512,
                                           "deadline_round": 2}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": oid, "mode": "lost_failed"}]})
    v = client.post(f"/api/orders/{oid}/verify")
    assert v.json()["check"]["result"] == "confirmed_failed"
    node = client.get("/api/node").json()
    worker = next(p for p in node["pods"] if p["name"] == "worker")
    assert worker["current_mib"] == 768  # 缩容失败保留原额


def test_expired_undispatched_releases_reservation(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                           "deadline_round": 1}).json()["id"]
    # R1：deadline=1 当轮但 events 为空 -> 仍 pending
    r1 = client.post("/api/rounds/advance", json={"max_verifications": 1, "events": []})
    assert r1.json()["round"] == 1 and r1.json()["expired_orders"] == []
    assert client.get(f"/api/orders/{oid}").json()["status"] == "pending"
    # R2：超过 deadline -> 过期并撤预留
    r2 = client.post("/api/rounds/advance", json={"max_verifications": 1, "events": []})
    expired = r2.json()["expired_orders"]
    assert [o["id"] for o in expired] == [oid]
    assert client.get(f"/api/orders/{oid}").json()["status"] == "expired"
    node = client.get("/api/node").json()
    assert node["reserved_mib"] == 0 and node["allocatable_mib"] == 768
    # 过期单不能再下发，且轮次不前进
    r3 = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": oid, "mode": "success"}]})
    assert r3.status_code == 409
    assert client.get("/api/node").json()["round"] == 2


def test_dispatched_survives_past_deadline(client: TestClient) -> None:
    oid = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                           "deadline_round": 1}).json()["id"]
    # R1 当轮下发但丢回执
    client.post("/api/rounds/advance", json={
        "max_verifications": 0, "events": [{"order_id": oid, "mode": "lost"}]})
    # R2 空推进：已下发单不过期
    r = client.post("/api/rounds/advance", json={"max_verifications": 1, "events": []})
    assert r.json()["expired_orders"] == []
    assert client.get(f"/api/orders/{oid}").json()["status"] == "dispatched"
    # R2 核查配额为 1，核查成功
    v = client.post(f"/api/orders/{oid}/verify")
    assert v.status_code == 200 and v.json()["check"]["result"] == "confirmed_success"


def test_other_pod_can_adjust_while_result_unknown(client: TestClient) -> None:
    # web 扩容丢回执（结果未明，持有 256 预留）
    w = client.post("/api/orders", json={"pod": "web", "target_mib": 768,
                                          "deadline_round": 2}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": w, "mode": "lost"}]})
    # worker 缩容（无需预留）在 web 结果未明期间仍可受理并成功
    wk_resp = client.post("/api/orders", json={"pod": "worker", "target_mib": 512,
                                               "deadline_round": 3})
    assert wk_resp.status_code == 201
    wk = wk_resp.json()
    assert wk["status"] == "pending"
    r = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": wk["id"], "mode": "success"}]})
    assert r.json()["dispatched_orders"][0]["status"] == "succeeded"


def test_order_filters(client: TestClient) -> None:
    client.post("/api/orders", json={"pod": "web", "target_mib": 768, "deadline_round": 1})
    assert client.get("/api/orders?pod=web").json()["total"] == 1
    assert client.get("/api/orders?status=pending").json()["total"] == 1
    assert client.get("/api/orders?status=succeeded").json()["total"] == 0
    assert client.get("/api/orders/ORD-9999").status_code == 404


# ----------------------------------------------------------------------
# 撤回与恢复（缩容单发错 + 回执丢失）
# ----------------------------------------------------------------------

def _lost_scale_down(client: TestClient, pod: str, target: int,
                     mode: str = "lost", deadline: int = 5) -> str:
    oid = client.post("/api/orders", json={
        "pod": pod, "target_mib": target, "deadline_round": deadline}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 2, "events": [{"order_id": oid, "mode": mode}]})
    return oid


def test_withdraw_guards(client: TestClient) -> None:
    # 未知单
    r = client.post("/api/orders/ORD-9999/withdrawals")
    assert r.status_code == 404 and r.json()["code"] == "ORDER_NOT_FOUND"
    # pending 单不能撤回
    pending = client.post("/api/orders", json={
        "pod": "web", "target_mib": 256, "deadline_round": 3}).json()["id"]
    r = client.post(f"/api/orders/{pending}/withdrawals")
    assert r.status_code == 409 and r.json()["code"] == "WITHDRAWAL_ORDER_NOT_DISPATCHED"
    # 扩容单（dispatched）不能撤回
    up = client.post("/api/orders", json={
        "pod": "worker", "target_mib": 900, "deadline_round": 3}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": up, "mode": "lost"}]})
    r = client.post(f"/api/orders/{up}/withdrawals")
    assert r.status_code == 409 and r.json()["code"] == "WITHDRAWAL_NOT_SCALE_DOWN"


def test_withdraw_idempotent_same_record(client: TestClient) -> None:
    oid = _lost_scale_down(client, "web", 256)
    w1 = client.post(f"/api/orders/{oid}/withdrawals", json={"reserve_memory": True})
    assert w1.status_code == 201 and w1.json()["reused"] is False
    wid = w1.json()["withdrawal"]["id"]
    w2 = client.post(f"/api/orders/{oid}/withdrawals")
    assert w2.status_code == 201 and w2.json()["reused"] is True
    assert w2.json()["withdrawal"]["id"] == wid
    # 列表/过滤查询都能找到同一笔
    assert client.get("/api/withdrawals").json()["total"] == 1
    assert client.get("/api/withdrawals?status=verifying").json()["items"][0]["id"] == wid
    assert client.get(f"/api/withdrawals/{wid}").json()["order_id"] == oid
    assert client.get("/api/withdrawals/WDR-9999").status_code == 404


def test_withdraw_verify_not_scaled_closes(client: TestClient) -> None:
    # lost_failed：节点实际未缩容，核查后撤回 closed、原单 failed、额度不变
    oid = _lost_scale_down(client, "worker", 512, mode="lost_failed")
    wid = client.post(f"/api/orders/{oid}/withdrawals").json()["withdrawal"]["id"]
    v = client.post(f"/api/orders/{oid}/verify")
    assert v.status_code == 200
    assert v.json()["check"]["result"] == "confirmed_not_scaled"
    assert v.json()["withdrawal"]["status"] == "closed"
    assert client.get(f"/api/orders/{oid}").json()["status"] == "failed"
    node = client.get("/api/node").json()
    assert next(p for p in node["pods"] if p["name"] == "worker")["current_mib"] == 768
    assert node["waiting_recoveries"] == [] and node["reserved_mib"] == 0
    # closed 后不能再提交恢复单，但该 Pod 可接普通调额单
    r = client.post(f"/api/withdrawals/{wid}/recovery")
    assert r.status_code == 409 and r.json()["code"] == "WITHDRAWAL_ALREADY_FINALIZED"
    assert client.post("/api/orders", json={
        "pod": "worker", "target_mib": 700, "deadline_round": 4}).status_code == 201


def test_withdraw_verify_consumes_quota(client: TestClient) -> None:
    oid = _lost_scale_down(client, "web", 256)
    client.post(f"/api/orders/{oid}/withdrawals")
    # 当前轮 max_verifications=2（_lost_scale_down 设定），先把配额用在另一笔单上
    other = client.post("/api/orders", json={
        "pod": "worker", "target_mib": 512, "deadline_round": 4}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": other, "mode": "lost_failed"}]})
    client.post(f"/api/orders/{other}/verify")  # 用掉本轮唯一配额
    r = client.post(f"/api/orders/{oid}/verify")
    assert r.status_code == 409 and r.json()["code"] == "VERIFY_QUOTA_EXHAUSTED"
    assert client.get(f"/api/withdrawals").json()["items"][0]["status"] == "verifying"
    # 下一轮配额重置后可核查
    client.post("/api/rounds/advance", json={"max_verifications": 1, "events": []})
    v = client.post(f"/api/orders/{oid}/verify")
    assert v.status_code == 200 and v.json()["withdrawal"]["status"] == "waiting"


def test_withdraw_reserve_at_verify_then_recovery_success(client: TestClient) -> None:
    oid = _lost_scale_down(client, "web", 256)  # 512 -> 256，需恢复 256
    wid = client.post(f"/api/orders/{oid}/withdrawals",
                      json={"reserve_memory": True}).json()["withdrawal"]["id"]
    node = client.get("/api/node").json()
    assert node["reserved_mib"] == 0  # 核查前不预留
    v = client.post(f"/api/orders/{oid}/verify").json()
    assert v["check"]["result"] == "confirmed_scaled_reserved"
    assert v["withdrawal"]["status"] == "waiting" and v["withdrawal"]["reserved_mib"] == 256
    node = client.get("/api/node").json()
    web = next(p for p in node["pods"] if p["name"] == "web")
    assert web["current_mib"] == 256 and node["reserved_mib"] == 256
    # 容量 2048 - 已生效 1024（web256+worker768）- 预留 256 = 可分配 768
    assert node["allocatable_mib"] == 768
    # 撤回未完成：同 Pod 普通单 POD_BUSY
    r = client.post("/api/orders", json={"pod": "web", "target_mib": 300, "deadline_round": 5})
    assert r.status_code == 409 and r.json()["code"] == "POD_BUSY"
    # 提交恢复单：核查预留转交，账簿总额不变
    sub = client.post(f"/api/withdrawals/{wid}/recovery").json()
    rec = sub["recovery_order"]
    assert rec["kind"] == "recovery" and rec["target_mib"] == 512
    assert rec["reserved_mib"] == 256 and rec["withdrawal_id"] == wid
    assert sub["withdrawal"]["reserved_mib"] == 0
    assert client.get("/api/node").json()["reserved_mib"] == 256
    # 恢复单走原有下发 + 成功回执流程
    adv = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": rec["id"], "mode": "success"}]}).json()
    assert adv["dispatched_orders"][0]["status"] == "succeeded"
    wdr = client.get(f"/api/withdrawals/{wid}").json()
    assert wdr["status"] == "completed" and wdr["finalized_round"] is not None
    node = client.get("/api/node").json()
    assert next(p for p in node["pods"] if p["name"] == "web")["current_mib"] == 512
    assert node["reserved_mib"] == 0 and node["waiting_recoveries"] == []


def test_other_pod_contention_for_freed_memory(client: TestClient) -> None:
    # web 512->256 缩容确认后腾出 256；worker 可按实际余量争用
    oid = _lost_scale_down(client, "web", 256)
    wid = client.post(f"/api/orders/{oid}/withdrawals",
                      json={"reserve_memory": False}).json()["withdrawal"]["id"]
    client.post(f"/api/orders/{oid}/verify")  # 不预留，free 升至 1024
    # worker 768 -> 1792（+1024）恰好占满可分配
    wk = client.post("/api/orders", json={
        "pod": "worker", "target_mib": 1792, "deadline_round": 4}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": wk, "mode": "success"}]})
    node = client.get("/api/node").json()
    assert node["allocatable_mib"] == 0  # 恢复需要 256，余量已被 worker 全部挤占
    # 提交恢复单：内存不足 -> waiting 保留缩容后额度
    r = client.post(f"/api/withdrawals/{wid}/recovery")
    assert r.status_code == 409 and r.json()["code"] == "INSUFFICIENT_MEMORY"
    assert r.json()["details"]["need_mib"] == 256
    node = client.get("/api/node").json()
    assert node["waiting_recoveries"][0]["withdrawal_id"] == wid
    assert next(p for p in node["pods"] if p["name"] == "web")["current_mib"] == 256
    # worker 缩回去，腾出余量后重试恢复成功
    wk2 = client.post("/api/orders", json={
        "pod": "worker", "target_mib": 768, "deadline_round": 6}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": wk2, "mode": "success"}]})
    sub = client.post(f"/api/withdrawals/{wid}/recovery").json()
    rid = sub["recovery_order"]["id"]
    adv = client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": rid, "mode": "success"}]}).json()
    assert adv["dispatched_orders"][0]["status"] == "succeeded"
    assert client.get(f"/api/withdrawals/{wid}").json()["status"] == "completed"
    assert next(p for p in client.get("/api/node").json()["pods"]
                if p["name"] == "web")["current_mib"] == 512


def test_recovery_failure_then_retry_succeeds(client: TestClient) -> None:
    oid = _lost_scale_down(client, "web", 256)
    wid = client.post(f"/api/orders/{oid}/withdrawals").json()["withdrawal"]["id"]
    client.post(f"/api/orders/{oid}/verify")
    rid1 = client.post(f"/api/withdrawals/{wid}/recovery").json()["recovery_order"]["id"]
    # 第一次恢复：失败回执 -> 恢复单 failed、撤回单回 waiting、预留释放
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": rid1, "mode": "failed"}]})
    wdr = client.get(f"/api/withdrawals/{wid}").json()
    assert wdr["status"] == "waiting"
    assert client.get(f"/api/orders/{rid1}").json()["status"] == "failed"
    assert client.get("/api/node").json()["reserved_mib"] == 0
    # 在途恢复单不存在时可直接重新提交；retry 接口等价并留痕
    sub = client.post(f"/api/withdrawals/{wid}/recovery/retry").json()
    rid2 = sub["recovery_order"]["id"]
    assert rid2 != rid1 and sub["withdrawal"]["recovery_attempts"] == 2
    # 第二次恢复：丢回执后核查成功
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": rid2, "mode": "lost"}]})
    v = client.post(f"/api/orders/{rid2}/verify").json()
    assert v["check"]["result"] == "confirmed_success"
    assert v["withdrawal"]["status"] == "completed"
    order2 = client.get(f"/api/orders/{rid2}").json()
    assert order2["kind"] == "recovery" and order2["attempts"] == 1
    # 终态撤回单不可再重试
    r = client.post(f"/api/withdrawals/{wid}/recovery/retry")
    assert r.status_code == 409 and r.json()["code"] == "RECOVERY_NOT_RETRYABLE"


def test_recovery_order_skips_expiry_sweep(client: TestClient) -> None:
    oid = _lost_scale_down(client, "web", 256)
    wid = client.post(f"/api/orders/{oid}/withdrawals").json()["withdrawal"]["id"]
    client.post(f"/api/orders/{oid}/verify")
    rec = client.post(f"/api/withdrawals/{wid}/recovery").json()["recovery_order"]
    # 连续空推进多轮：恢复单不被过期清扫，仍可下发
    for _ in range(3):
        adv = client.post("/api/rounds/advance",
                          json={"max_verifications": 1, "events": []}).json()
        assert adv["expired_orders"] == []
    assert client.get(f"/api/orders/{rec['id']}").json()["status"] == "pending"
    adv = client.post("/api/rounds/advance", json={
        "max_verifications": 1,
        "events": [{"order_id": rec["id"], "mode": "success"}]}).json()
    assert adv["dispatched_orders"][0]["status"] == "succeeded"
    assert client.get(f"/api/withdrawals/{wid}").json()["status"] == "completed"


def test_recovery_in_flight_blocks_second_submit(client: TestClient) -> None:
    oid = _lost_scale_down(client, "web", 256)
    wid = client.post(f"/api/orders/{oid}/withdrawals").json()["withdrawal"]["id"]
    client.post(f"/api/orders/{oid}/verify")
    rid = client.post(f"/api/withdrawals/{wid}/recovery").json()["recovery_order"]["id"]
    r = client.post(f"/api/withdrawals/{wid}/recovery")
    assert r.status_code == 409 and r.json()["code"] == "RECOVERY_ORDER_IN_FLIGHT"
    # 下发丢回执后仍在途，重复提交依旧被拦，核查通道正常
    client.post("/api/rounds/advance", json={
        "max_verifications": 1, "events": [{"order_id": rid, "mode": "lost"}]})
    r = client.post(f"/api/withdrawals/{wid}/recovery")
    assert r.status_code == 409 and r.json()["code"] == "RECOVERY_ORDER_IN_FLIGHT"
    v = client.post(f"/api/orders/{rid}/verify").json()
    assert v["withdrawal"]["status"] == "completed"


def test_withdraw_then_verify_with_body_override(client: TestClient) -> None:
    # 建单时不预留，核查请求体带 reserve_memory=true 覆盖为当场预留
    oid = _lost_scale_down(client, "web", 256)
    wid = client.post(f"/api/orders/{oid}/withdrawals",
                      json={"reserve_memory": False}).json()["withdrawal"]["id"]
    v = client.post(f"/api/orders/{oid}/verify",
                    json={"reserve_memory": True}).json()
    assert v["check"]["result"] == "confirmed_scaled_reserved"
    wdr = client.get(f"/api/withdrawals/{wid}").json()
    assert wdr["reserve_memory"] is True and wdr["reserved_mib"] == 256


def test_reserve_at_verify_and_recovery_after_claims_release(client: TestClient) -> None:
    # 核查确认缩容时当场预留恢复内存；其他 Pod 的在途单过期释放后恢复单可提交。
    #
    # 记账说明：缩容腾出量恒等于恢复需求量，因此 reserve_memory=true 且仅凭缩容
    # 自身腾出的量，核查时预留必然成功（confirmed_scaled_reserved）。“额度不足、
    # 保留缩容后额度并 waiting”的分支在余量被其他 Pod 争用时于【提交恢复单】
    # 环节触发，由 test_other_pod_contention_for_freed_memory 专门覆盖。
    #
    # 容量 4096，初始合计 1792（free=2304）。
    client.post("/api/setup", json={
        "node_name": "test-node", "node_capacity_mib": 4096,
        "pods": [
            {"name": "web", "memory_mib": 512},
            {"name": "worker", "memory_mib": 768},
            {"name": "cache", "memory_mib": 512},
        ]})
    # web 缩容 512->256（恢复需求 256），R1 丢回执
    oid = client.post("/api/orders", json={
        "pod": "web", "target_mib": 256, "deadline_round": 3}).json()["id"]
    client.post("/api/rounds/advance", json={
        "max_verifications": 2, "events": [{"order_id": oid, "mode": "lost"}]})
    wid = client.post(f"/api/orders/{oid}/withdrawals",
                      json={"reserve_memory": True}).json()["withdrawal"]["id"]
    # 两笔其他 Pod 的在途扩容预留合计 2304，占满当前 free（均不下发，deadline 留短）
    h = client.post("/api/orders", json={
        "pod": "cache", "target_mib": 1792, "deadline_round": 2}).json()["id"]
    w = client.post("/api/orders", json={
        "pod": "worker", "target_mib": 1792, "deadline_round": 2}).json()["id"]
    assert client.get("/api/node").json()["allocatable_mib"] == 0
    # 核查确认缩容：web 降 256 腾出 256，当场预留恢复内存成功
    v = client.post(f"/api/orders/{oid}/verify").json()
    assert v["check"]["result"] == "confirmed_scaled_reserved"
    wdr = v["withdrawal"]
    assert wdr["status"] == "waiting" and wdr["reserved_mib"] == 256
    # 在途单 deadline=2：持续空推进直到越过 deadline，触发过期清扫
    adv = client.post("/api/rounds/advance",
                      json={"max_verifications": 2, "events": []})
    if not adv.json()["expired_orders"]:
        adv = client.post("/api/rounds/advance",
                          json={"max_verifications": 2, "events": []})
    expired_ids = [o["id"] for o in adv.json()["expired_orders"]]
    assert h in expired_ids and w in expired_ids
    # 提交恢复单：核查预留转交，恢复单走原有下发 + 成功回执
    sub = client.post(f"/api/withdrawals/{wid}/recovery").json()
    rid = sub["recovery_order"]["id"]
    assert sub["recovery_order"]["reserved_mib"] == 256
    adv = client.post("/api/rounds/advance", json={
        "max_verifications": 2, "events": [{"order_id": rid, "mode": "success"}]}).json()
    assert adv["dispatched_orders"][0]["status"] == "succeeded"
    assert client.get(f"/api/withdrawals/{wid}").json()["status"] == "completed"
    assert next(p for p in client.get("/api/node").json()["pods"]
                if p["name"] == "web")["current_mib"] == 512
