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
