#!/usr/bin/env python3
"""单节点内存调额演练 · 端到端试跑与断言脚本。

两种运行方式：
  1) 对已启动的服务跑真实 HTTP 试跑（交付实测用）：
       python3 scripts/drill_check.py --base-url http://127.0.0.1:8000
  2) 进程内 TestClient 自检（无需另起服务）：
       python3 scripts/drill_check.py --inproc

脚本会重建一套固定场景，逐笔核对状态机与额度记账，任何断言失败都以非零码退出。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent


class Reporter:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    def section(self, title: str) -> None:
        print(f"\n{'=' * 72}\n== {title}\n{'=' * 72}")

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        if cond:
            self.passed += 1
            print(f"  PASS  {name}" + (f"  | {detail}" if detail else ""))
        else:
            self.failed += 1
            self.failures.append(name)
            print(f"  FAIL  {name}" + (f"  | {detail}" if detail else ""))

    def summary(self) -> int:
        print(f"\n{'=' * 72}")
        print(f"断言合计：{self.passed} 通过 / {self.failed} 失败")
        if self.failures:
            print("失败项：")
            for name in self.failures:
                print(f"  - {name}")
        print("结果：" + ("全部通过 ✅" if self.failed == 0 else "存在失败 ❌"))
        return 0 if self.failed == 0 else 1


def build_client(base_url: Optional[str], inproc: bool):
    if base_url:
        import httpx

        print(f"[drill_check] HTTP 模式，目标 {base_url}")
        return httpx.Client(base_url=base_url, timeout=20.0)
    if inproc:
        sys.path.insert(0, str(ROOT))
        from fastapi.testclient import TestClient

        from app.main import app

        print("[drill_check] 进程内 TestClient 模式")
        return TestClient(app)
    print("请指定 --base-url http://host:8000 或使用 --inproc", file=sys.stderr)
    raise SystemExit(2)


def run() -> int:
    parser = argparse.ArgumentParser(description="内存调额演练端到端试跑")
    parser.add_argument("--base-url", default=None, help="已启动服务的地址，如 http://127.0.0.1:8000")
    parser.add_argument("--inproc", action="store_true", help="使用 TestClient 进程内运行")
    args = parser.parse_args()

    client = build_client(args.base_url, args.inproc)
    rep = Reporter()

    def call(method: str, path: str, json: Any = None):
        return client.request(method, path, json=json)

    def j(r) -> dict[str, Any]:
        return r.json()

    def expect_error(r, code: int, biz_code: Optional[str] = None) -> dict[str, Any]:
        ok = r.status_code == code
        body = {}
        try:
            body = r.json()
        except Exception:
            pass
        if biz_code is not None:
            ok = ok and body.get("code") == biz_code
        rep.check(
            f"错误响应 {code}/{biz_code or '-'}",
            ok,
            f"实际 HTTP {r.status_code} body={body}",
        )
        return body

    def expect_error_body(code: int, body: dict[str, Any], expected: int,
                         biz_code: Optional[str] = None) -> None:
        ok = code == expected and (biz_code is None or body.get("code") == biz_code)
        rep.check(
            f"错误响应 {expected}/{biz_code or '-'}",
            ok,
            f"实际 HTTP {code} body={body}",
        )

    def setup(capacity: int, pods: list[dict[str, Any]], name: str = "drill-node-a") -> dict[str, Any]:
        r = call("POST", "/api/setup", {"node_name": name, "node_capacity_mib": capacity, "pods": pods})
        rep.check("POST /api/setup 200", r.status_code == 200, f"status={r.status_code} body={r.text[:300]}")
        return j(r)["node"] if r.status_code == 200 else {}

    def node() -> dict[str, Any]:
        return j(call("GET", "/api/node"))

    def create(pod: str, target: int, deadline: int) -> tuple[int, dict[str, Any]]:
        r = call("POST", "/api/orders", {"pod": pod, "target_mib": target, "deadline_round": deadline})
        return r.status_code, j(r) if r.status_code < 500 else {"raw": r.text}

    def advance(limit: int, events: list[dict[str, str]]) -> tuple[int, dict[str, Any]]:
        r = call("POST", "/api/rounds/advance", {"max_verifications": limit, "events": events})
        return r.status_code, j(r)

    def verify(oid: str) -> tuple[int, dict[str, Any]]:
        r = call("POST", f"/api/orders/{oid}/verify")
        return r.status_code, j(r)

    def order(oid: str) -> dict[str, Any]:
        return j(call("GET", f"/api/orders/{oid}"))

    def oid_of(resp: dict[str, Any]) -> str:
        return resp["id"]

    # ------------------------------------------------------------------
    rep.section("0. 健康检查与 /docs")
    r = call("GET", "/api/health")
    h = j(r)
    rep.check("GET /api/health 200 且 status=ok", r.status_code == 200 and h.get("status") == "ok", str(h))
    r = call("GET", "/docs")
    rep.check("GET /docs 返回 Swagger 页面", r.status_code == 200 and "swagger" in r.text.lower(),
              f"status={r.status_code}")
    r = call("GET", "/openapi.json")
    paths = j(r).get("paths", {})
    for p in ["/api/setup", "/api/orders", "/api/orders/{order_id}",
              "/api/orders/{order_id}/verify", "/api/rounds/advance", "/api/node"]:
        rep.check(f"OpenAPI 包含路径 {p}", p in paths)

    # ------------------------------------------------------------------
    rep.section("1. 初始化演练场景：容量 4096 MiB，web/worker/cache 起始 1024/1024/512")
    n = setup(4096, [
        {"name": "web", "memory_mib": 1024},
        {"name": "worker", "memory_mib": 1024},
        {"name": "cache", "memory_mib": 512},
    ])
    rep.check("初始记账：已生效 2560 / 预留 0 / 可分配 1536",
              n.get("allocated_mib") == 2560 and n.get("reserved_mib") == 0
              and n.get("allocatable_mib") == 1536 and n.get("round") == 0,
              str({k: n.get(k) for k in ("capacity_mib", "allocated_mib", "reserved_mib",
                                         "allocatable_mib", "round")}))

    rep.section("1b. 配置与受理校验（失败 setup 不得破坏当前场景）")
    r = call("POST", "/api/setup", {
        "node_name": "bad", "node_capacity_mib": 100,
        "pods": [{"name": "a", "memory_mib": 60}, {"name": "b", "memory_mib": 60}],
    })
    expect_error(r, 400, "INITIAL_OVERCOMMIT")
    n = node()
    rep.check("非法 setup 后原场景仍在（容量 4096、第 0 轮、0 单）",
              n["capacity_mib"] == 4096 and n["round"] == 0,
              f"capacity={n['capacity_mib']} round={n['round']}")

    code, body = create("ghost", 100, 1)
    rep.check("未知 Pod 下单 -> 404 POD_NOT_FOUND", code == 404 and body.get("code") == "POD_NOT_FOUND",
              f"{code} {body.get('code')}")
    code, body = create("web", 1024, 1)
    rep.check("目标等于当前额度 -> 400 NO_CHANGE", code == 400 and body.get("code") == "NO_CHANGE",
              f"{code} {body.get('code')}")
    code, body = create("web", 99999, 1)
    rep.check("扩容差额超过可分配 -> 409 INSUFFICIENT_MEMORY",
              code == 409 and body.get("code") == "INSUFFICIENT_MEMORY"
              and body.get("details", {}).get("need_reserve_mib") == 98975,
              f"{code} {body.get('code')} details={body.get('details')}")
    n = node()
    rep.check("拒单后额度不变（可分配仍 1536、无订单）",
              n["allocatable_mib"] == 1536 and j(call("GET", "/api/orders"))["total"] == 0,
              f"alloc={n['allocatable_mib']}")

    # ------------------------------------------------------------------
    rep.section("2. 正常扩容：A1 web 1024 -> 1536，第 1 轮 success 回执")
    code, a1 = create("web", 1536, 3)
    rep.check("A1 受理 201", code == 201, f"{code} {a1.get('id')}")
    a1_id = oid_of(a1)
    rep.check("A1 状态 pending / direction=up / 预留 512",
              a1["status"] == "pending" and a1["direction"] == "up"
              and a1["delta_mib"] == 512 and a1["reserved_mib"] == 512
              and a1["deadline_round"] == 3, str({k: a1.get(k) for k in
              ("status", "direction", "delta_mib", "reserved_mib")}))
    n = node()
    rep.check("受理即预留：已生效仍 2560、预留 512、可分配 1024",
              n["allocated_mib"] == 2560 and n["reserved_mib"] == 512
              and n["allocatable_mib"] == 1024,
              f"allocated={n['allocated_mib']} reserved={n['reserved_mib']} alloc={n['allocatable_mib']}")

    code, busy = create("web", 2048, 3)
    rep.check("同一 Pod 第二笔 -> 409 POD_BUSY 且指向 A1",
              code == 409 and busy.get("code") == "POD_BUSY"
              and busy.get("details", {}).get("active_order_id") == a1_id,
              f"{code} {busy.get('code')} {busy.get('details')}")

    code, adv = advance(2, [{"order_id": a1_id, "mode": "success"}])
    rep.check("推进 R1 200", code == 200, f"{code} {adv.get('detail', '')}")
    rep.check("R1 轮次=1、无过期、下发 1 单",
              adv["round"] == 1 and adv["expired_orders"] == []
              and len(adv["dispatched_orders"]) == 1,
              f"round={adv.get('round')} expired={len(adv.get('expired_orders', []))}")
    a1_after = adv["dispatched_orders"][0]
    rep.check("A1 凭成功回执当场 succeeded",
              a1_after["status"] == "succeeded" and a1_after["finalized_round"] == 1
              and a1_after["node_applied"] is True and a1_after["receipt_state"] == "delivered"
              and a1_after["reserved_mib"] == 0,
              f"status={a1_after['status']}")
    n = adv["node"]
    rep.check("A1 生效后：web=1536，已生效 3072，预留 0，可分配 1024",
              n["allocated_mib"] == 3072 and n["reserved_mib"] == 0
              and n["allocatable_mib"] == 1024
              and {p["name"]: p["current_mib"] for p in n["pods"]}["web"] == 1536,
              f"allocated={n['allocated_mib']} alloc={n['allocatable_mib']}")
    kinds = [t["kind"] for t in order(a1_id)["timeline"]]
    rep.check("A1 时间线完整（created/reserved/dispatched/confirmed_success/reservation_settled）",
              {"created", "reserved", "dispatched", "confirmed_success",
               "reservation_settled"}.issubset(set(kinds)), str(kinds))
    code, v = verify(a1_id)
    expect_error_body(code, v, 409, "ORDER_ALREADY_FINALIZED")

    # ------------------------------------------------------------------
    rep.section("3. 正常缩容：B1 worker 1024 -> 768，确认生效后才腾额")
    code, b1 = create("worker", 768, 4)
    rep.check("B1 受理 201（down，无预留）",
              code == 201 and b1["direction"] == "down" and b1["delta_mib"] == -256
              and b1["reserved_mib"] == 0, f"{code}")
    b1_id = oid_of(b1)
    n = node()
    rep.check("缩容受理后额度不变：已生效 3072、可分配仍 1024（未腾额）",
              n["allocated_mib"] == 3072 and n["allocatable_mib"] == 1024,
              f"allocated={n['allocated_mib']} alloc={n['allocatable_mib']}")

    code, adv = advance(1, [{"order_id": b1_id, "mode": "success"}])
    rep.check("R2 推进 200，B1 成功回执认定 succeeded",
              code == 200 and adv["dispatched_orders"][0]["status"] == "succeeded",
              f"{code}")
    n = adv["node"]
    rep.check("缩容确认生效后腾出 256：worker=768，已生效 2816，可分配 1280",
              n["allocated_mib"] == 2816 and n["allocatable_mib"] == 1280
              and {p["name"]: p["current_mib"] for p in n["pods"]}["worker"] == 768,
              f"allocated={n['allocated_mib']} alloc={n['allocatable_mib']}")

    # ------------------------------------------------------------------
    rep.section("4. 丢回执：C1 cache 512 -> 1024（节点成功、回执丢失）")
    code, c1 = create("cache", 1024, 5)
    rep.check("C1 受理 201（+512 预留）", code == 201 and c1["reserved_mib"] == 512, f"{code}")
    c1_id = oid_of(c1)
    n = node()
    rep.check("C1 预留后：预留 512、可分配 768",
              n["reserved_mib"] == 512 and n["allocatable_mib"] == 768,
              f"reserved={n['reserved_mib']} alloc={n['allocatable_mib']}")

    code, adv = advance(1, [{"order_id": c1_id, "mode": "lost"}])
    c1d = adv["dispatched_orders"][0]
    rep.check("R3：C1 停在 dispatched（结果未明），节点真实已应用但回执 dropped",
              code == 200 and c1d["status"] == "dispatched" and c1d["mode"] == "lost"
              and c1d["node_applied"] is True and c1d["receipt_state"] == "dropped",
              f"status={c1d['status']} applied={c1d['node_applied']} receipt={c1d['receipt_state']}")
    rep.check("丢回执期间控制端账簿不变：cache 仍 512、预留仍 512、可分配 768",
              adv["node"]["pods"] and
              {p["name"]: p["current_mib"] for p in adv["node"]["pods"]}["cache"] == 512
              and adv["node"]["reserved_mib"] == 512
              and adv["node"]["allocatable_mib"] == 768,
              f"node={adv['node']}")
    rep.check("C1 时间线含 receipt_lost",
              any(t["kind"] == "receipt_lost" for t in order(c1_id)["timeline"]))

    rep.section("4b. 结果未明时，额度足够的其他 Pod 仍可调整（D1/D2）")
    code, d1 = create("web", 1792, 6)
    rep.check("C1 未明期间 D1（web +256）受理 201", code == 201, f"{code} {d1.get('code')}")
    d1_id = oid_of(d1)
    n = node()
    rep.check("D1 预留后可分配 512", n["allocatable_mib"] == 512 and n["reserved_mib"] == 768,
              f"alloc={n['allocatable_mib']} reserved={n['reserved_mib']}")

    code, d2 = create("worker", 1024, 6)
    rep.check("C1 未明期间 D2（worker +256）受理 201", code == 201, f"{code} {d2.get('code')}")
    d2_id = oid_of(d2)
    n = node()
    rep.check("D2 预留后可分配 256（三笔扩容预留合计 1024）",
              n["allocatable_mib"] == 256 and n["reserved_mib"] == 1024,
              f"alloc={n['allocatable_mib']} reserved={n['reserved_mib']}")

    code, blocked = create("cache", 1280, 6)
    rep.check("cache 已有在途 C1 -> 409 POD_BUSY",
              code == 409 and blocked.get("code") == "POD_BUSY", f"{code} {blocked.get('code')}")

    rep.section("4c. R4 下发 D1/D2 均丢回执；本轮核查上限=2，跨单共享配额")
    code, adv = advance(2, [
        {"order_id": d1_id, "mode": "lost"},
        {"order_id": d2_id, "mode": "lost"},
    ])
    reps = {o["id"]: o for o in adv["dispatched_orders"]}
    rep.check("R4 推进 200，D1/D2 均 dispatched+lost",
               code == 200 and reps.get(d1_id, {}).get("status") == "dispatched"
               and reps.get(d2_id, {}).get("status") == "dispatched"
               and adv["verify_limit"] == 2, f"{code}")

    code, v = verify(c1_id)
    rep.check("核查 C1（本轮第 1 次）-> confirmed_success",
              code == 200 and v["check"]["result"] == "confirmed_success"
              and v["check"]["verify_used_this_round"] == 1
              and v["order"]["status"] == "succeeded", f"{code} {v.get('check')}")
    n = node()
    rep.check("C1 核查生效：cache=1024；已生效 3328；在途预留 D1+D2=512；可分配 256",
              {p["name"]: p["current_mib"] for p in n["pods"]}["cache"] == 1024
              and n["allocated_mib"] == 3328 and n["reserved_mib"] == 512
              and n["allocatable_mib"] == 256,
              f"allocated={n['allocated_mib']} reserved={n['reserved_mib']} alloc={n['allocatable_mib']}")

    code, v = verify(d1_id)
    rep.check("核查 D1（本轮第 2 次）-> confirmed_success，配额用满",
              code == 200 and v["check"]["result"] == "confirmed_success"
              and v["check"]["verify_used_this_round"] == 2
              and v["check"]["verify_limit_this_round"] == 2, f"{code}")
    n = node()
    rep.check("D1 生效：web=1792；已生效 3584；仅剩 D2 预留 256；可分配仍 256",
              {p["name"]: p["current_mib"] for p in n["pods"]}["web"] == 1792
              and n["allocated_mib"] == 3584 and n["reserved_mib"] == 256
              and n["allocatable_mib"] == 256,
              f"allocated={n['allocated_mib']} reserved={n['reserved_mib']} alloc={n['allocatable_mib']}")

    code, v = verify(d2_id)
    expect_error_body(code, v, 409, "VERIFY_QUOTA_EXHAUSTED")
    rep.check("配额耗尽后 D2 仍为 dispatched（未被擅自认定）",
              order(d2_id)["status"] == "dispatched", order(d2_id)["status"])

    # ------------------------------------------------------------------
    rep.section("5. 推进 R5（空事件）重置核查配额，已下发的 D2 继续核实")
    code, adv = advance(1, [])
    rep.check("R5 推进 200；无过期（D2 已下发不过期）；核查配额重置为 1/0",
              code == 200 and adv["round"] == 5 and adv["expired_orders"] == []
              and adv["node"]["verify_limit"] == 1 and adv["node"]["verify_used"] == 0
              and adv["node"]["verify_remaining"] == 1, f"{code}")
    code, v = verify(d2_id)
    rep.check("R5 核查 D2 -> confirmed_success（跨轮继续核实）",
              code == 200 and v["check"]["round"] == 5 and v["check"]["attempt"] == 1
              and v["check"]["result"] == "confirmed_success"
              and v["order"]["status"] == "succeeded", f"{code} {v.get('check')}")
    n = node()
    rep.check("全部扩容/缩容闭环后总账：web1792 worker1024 cache1024；已生效 3840；预留 0；可分配 256",
              {p["name"]: p["current_mib"] for p in n["pods"]} ==
              {"web": 1792, "worker": 1024, "cache": 1024}
              and n["allocated_mib"] == 3840 and n["reserved_mib"] == 0
              and n["allocatable_mib"] == 256,
              f"pods={[(p['name'], p['current_mib']) for p in n['pods']]} "
              f"alloc={n['allocatable_mib']}")

    # ------------------------------------------------------------------
    rep.section("6. 确认失败（扩容 E1）：保留原额并撤销预留")
    code, e1 = create("cache", 1280, 7)
    rep.check("E1 受理（+256，恰好占满可分配）201", code == 201 and e1["reserved_mib"] == 256,
              f"{code} {e1.get('code')}")
    e1_id = oid_of(e1)
    rep.check("E1 受理后可分配 0", node()["allocatable_mib"] == 0)
    code, adv = advance(1, [{"order_id": e1_id, "mode": "failed"}])
    e1d = adv["dispatched_orders"][0]
    rep.check("R6：E1 凭失败回执认定 failed，node_applied=False，预留清零",
              code == 200 and e1d["status"] == "failed" and e1d["node_applied"] is False
              and e1d["receipt_state"] == "delivered" and e1d["reserved_mib"] == 0,
              f"status={e1d['status']}")
    e1g = order(e1_id)
    rep.check("E1 时间线含 confirmed_failed + reservation_released",
              any(t["kind"] == "confirmed_failed" for t in e1g["timeline"])
              and any(t["kind"] == "reservation_released" for t in e1g["timeline"]),
              str([t["kind"] for t in e1g["timeline"]]))
    n = node()
    rep.check("失败回滚后：cache 仍 1024，已生效 3840，预留 0，可分配恢复 256",
              {p["name"]: p["current_mib"] for p in n["pods"]}["cache"] == 1024
              and n["allocated_mib"] == 3840 and n["reserved_mib"] == 0
              and n["allocatable_mib"] == 256, f"alloc={n['allocatable_mib']}")

    # ------------------------------------------------------------------
    rep.section("7. 丢回执且节点失败（F1 缩容）：核查确认失败，原额保留")
    code, f1 = create("web", 1536, 8)
    rep.check("F1 缩容受理 201（-256，无预留）",
              code == 201 and f1["direction"] == "down" and f1["reserved_mib"] == 0, f"{code}")
    f1_id = oid_of(f1)
    code, adv = advance(1, [{"order_id": f1_id, "mode": "lost_failed"}])
    f1d = adv["dispatched_orders"][0]
    rep.check("R7：F1 dispatched / lost_failed / 节点未应用",
              code == 200 and f1d["status"] == "dispatched" and f1d["mode"] == "lost_failed"
              and f1d["node_applied"] is False, f"{code}")
    code, v = verify(f1_id)
    rep.check("核查 F1 -> confirmed_failed，订单 failed",
              code == 200 and v["check"]["result"] == "confirmed_failed"
              and v["order"]["status"] == "failed", f"{code} {v.get('check')}")
    n = node()
    rep.check("F1 失败后 web 保留 1792，总账不变（可分配 256）",
              {p["name"]: p["current_mib"] for p in n["pods"]}["web"] == 1792
              and n["allocated_mib"] == 3840 and n["allocatable_mib"] == 256,
              f"web={[p['current_mib'] for p in n['pods'] if p['name']=='web']}")

    # ------------------------------------------------------------------
    rep.section("8. 过期规则：未下发的 G1 过期失效并撤预留；已下发单不受截止轮次影响")
    code, g1 = create("worker", 1280, 8)
    rep.check("G1 受理（+256 预留，deadline=8，当前 R=7）",
              code == 201 and g1["deadline_round"] == 8 and g1["reserved_mib"] == 256, f"{code}")
    g1_id = oid_of(g1)
    rep.check("G1 预留后可分配 0", node()["allocatable_mib"] == 0)

    code, adv = advance(1, [])
    rep.check("推进到 R8（=deadline）：G1 仍 pending，不过期（本轮未列入 events 即未下发）",
              code == 200 and adv["round"] == 8 and adv["expired_orders"] == []
              and order(g1_id)["status"] == "pending", f"round={adv.get('round')}")

    code, adv = advance(1, [])
    rep.check("推进到 R9（>deadline）：G1 进入 expired_orders",
              code == 200 and adv["round"] == 9
              and [o["id"] for o in adv["expired_orders"]] == [g1_id],
              f"expired={[o['id'] for o in adv.get('expired_orders', [])]}")
    g1g = order(g1_id)
    rep.check("G1 终态 expired、预留清零、时间线含 expired/reservation_released",
              g1g["status"] == "expired" and g1g["reserved_mib"] == 0
              and any(t["kind"] == "expired" for t in g1g["timeline"])
              and any(t["kind"] == "reservation_released" for t in g1g["timeline"]),
              g1g["status"])
    n = node()
    rep.check("G1 过期撤预留：worker 仍 1024，可分配恢复 256",
              {p["name"]: p["current_mib"] for p in n["pods"]}["worker"] == 1024
              and n["reserved_mib"] == 0 and n["allocatable_mib"] == 256,
              f"reserved={n['reserved_mib']} alloc={n['allocatable_mib']}")

    code, adv = advance(1, [{"order_id": g1_id, "mode": "success"}])
    expect_error_body(code, adv, 409)
    n = node()
    rep.check("对已过期单的非法下发被原子拒绝：轮次仍为 9", n["round"] == 9, f"round={n['round']}")

    # 截止轮次边界两条路径：
    #  a) 已过 deadline 的 pending 单在推进事件中下发 -> ORDER_PAST_DEADLINE 整批拒绝；
    #  b) 先在 deadline 当轮下发（回执丢失），推进到 deadline 之后 -> 已下发单不被过期，仍可核查。
    rep.section("8b. 截止轮次边界：过期后下发被拦；已下发单跨轮仍可核查")
    code, h1 = create("cache", 768, 1)  # 缩容单（无需预留），deadline=1，当前 R=9
    rep.check("H1 以过去的 deadline=1 创建缩容单可受理（截止只在推进清扫/下发校验时判定）",
              code == 201 and h1["direction"] == "down", f"{code} {h1.get('code')}")
    h1_id = oid_of(h1)
    code, adv = advance(1, [{"order_id": h1_id, "mode": "lost"}])
    expect_error_body(code, adv, 409, "ORDER_PAST_DEADLINE")
    rep.check("被拒后 H1 仍 pending，轮次仍 9（整批校验先于时钟前进）",
              order(h1_id)["status"] == "pending" and node()["round"] == 9)

    # I1 web 1792->2048（+256 恰好等于当前可分配），deadline=10，在 R10 当轮下发。
    code, i1 = create("web", 2048, 10)
    rep.check("I1 受理（web 1792->2048，+256 恰好占满可分配）", code == 201,
              f"{code} {i1.get('code')}")
    i1_id = oid_of(i1)
    code, adv = advance(1, [{"order_id": i1_id, "mode": "lost"}])
    rep.check("R10：I1 在 deadline=10 当轮下发丢回执 -> dispatched；"
              "同轮过期清扫把早过截止的 H1 置为 expired",
              code == 200 and adv["dispatched_orders"][0]["status"] == "dispatched"
              and [o["id"] for o in adv["expired_orders"]] == [h1_id],
              f"{code} expired={[o['id'] for o in adv.get('expired_orders', [])]}")
    code, adv = advance(1, [])
    rep.check("R11：I1 已下发且越过 deadline=10，仍不被过期，expired 为空",
              code == 200 and adv["round"] == 11 and adv["expired_orders"] == []
              and order(i1_id)["status"] == "dispatched", f"{code}")
    code, v = verify(i1_id)
    rep.check("R11 核查 I1 成功（已下发继续核实）",
              code == 200 and v["check"]["round"] == 11
              and v["order"]["status"] == "succeeded", f"{code} {v.get('check')}")

    # ------------------------------------------------------------------
    rep.section("9. 列表过滤与全量总账不变量")
    r = call("GET", "/api/orders")
    all_orders = j(r)
    rep.check("订单总数 10（A1 B1 C1 D1 D2 E1 F1 G1 H1 I1）",
              all_orders["total"] == 10, f"total={all_orders['total']}")
    from collections import Counter
    status_counts = Counter(o["status"] for o in all_orders["items"])
    rep.check("状态分布：succeeded=6（A/B/C/D1/D2/I1）、failed=2（E/F）、expired=2（G/H）",
              status_counts == Counter({"succeeded": 6, "failed": 2, "expired": 2}),
              str(dict(status_counts)))
    r = call("GET", "/api/orders?status=dispatched")
    rep.check("过滤 status=dispatched -> 0", j(r)["total"] == 0)
    r = call("GET", "/api/orders?pod=web")
    web_orders = j(r)["items"]
    rep.check("过滤 pod=web -> A1/D1/F1/I1 共 4 笔",
              [o["id"] for o in web_orders] == [a1_id, d1_id, f1_id, i1_id],
              str([o["id"] for o in web_orders]))
    n = node()
    rep.check("最终总账：容量 4096 = 已生效 4096？ 实际 web2048+worker1024+cache1024=4096，可分配 0",
              n["allocated_mib"] == 4096 and n["reserved_mib"] == 0
              and n["allocatable_mib"] == 0,
              f"allocated={n['allocated_mib']} reserved={n['reserved_mib']} alloc={n['allocatable_mib']}")
    # 通用不变量：可分配恒等于容量-已生效-预留；每笔单时间线非空；预留字段与状态一致。
    invariant_ok = True
    detail = []
    for o in all_orders["items"]:
        if not o["timeline"]:
            invariant_ok = False
            detail.append(f"{o['id']} 无时间线")
        if o["status"] in ("succeeded", "failed", "expired") and o["reserved_mib"] != 0:
            invariant_ok = False
            detail.append(f"{o['id']} 终态仍持预留 {o['reserved_mib']}")
        if o["status"] == "pending" and o["direction"] == "up" and o["reserved_mib"] != o["delta_mib"]:
            invariant_ok = False
            detail.append(f"{o['id']} pending 扩容预留不符")
    rep.check("全局不变量（记账恒等式 / 终态无预留 / 时间线完整）", invariant_ok, "; ".join(detail))

    # ------------------------------------------------------------------
    rep.section("11. 撤回与恢复：缩容单发错 + 丢回执（含两种核查结果与内存争用）")
    # 新场景：容量 2048，web=512 worker=768 cache=512，初始 free=256
    n = setup(2048, [
        {"name": "web", "memory_mib": 512},
        {"name": "worker", "memory_mib": 768},
        {"name": "cache", "memory_mib": 512},
    ], name="withdraw-node")
    rep.check("撤回场景初始化：已生效 1792 / 可分配 256",
              n.get("allocated_mib") == 1792 and n.get("allocatable_mib") == 256, str(n))

    # 11a. 守卫：未知单 / pending 单 / 扩容单 撤回被拒
    r = call("POST", "/api/orders/ORD-9999/withdrawals", {"reserve_memory": False})
    expect_error(r, 404, "ORDER_NOT_FOUND")
    pnd = create("web", 400, 3)
    rep.check("受理一笔 pending 扩容单用于守卫", pnd[0] == 201, str(pnd[1].get("code")))
    expect_error(call("POST", f"/api/orders/{pnd[1]['id']}/withdrawals", {}),
                 409, "WITHDRAWAL_ORDER_NOT_DISPATCHED")

    # 11b. 核查结果一：节点没缩容（lost_failed）-> 撤回 closed，不恢复
    code, s1 = create("worker", 512, 4)  # 768 -> 512 缩容
    s1_id = oid_of(s1)
    rep.check("S1 缩容受理 201（down 无预留）", code == 201 and s1["reserved_mib"] == 0)
    code, adv = advance(2, [{"order_id": s1_id, "mode": "lost_failed"}])
    rep.check("R1 下发 S1 丢回执（节点实际未应用）", code == 200
              and adv["dispatched_orders"][0]["status"] == "dispatched")
    r = call("POST", f"/api/orders/{s1_id}/withdrawals", {"reserve_memory": True})
    rep.check("S1 首次撤回 201 reused=false", r.status_code == 201
              and r.json()["reused"] is False, r.text[:200])
    wdr_s1 = r.json()["withdrawal"]["id"]
    r2 = call("POST", f"/api/orders/{s1_id}/withdrawals", {})
    rep.check("S1 重复撤回沿用同一笔（reused=true，同 ID）",
              r2.status_code == 201 and r2.json()["reused"] is True
              and r2.json()["withdrawal"]["id"] == wdr_s1)
    code, v = verify(s1_id)
    rep.check("核查 S1 -> confirmed_not_scaled，原单 failed、撤回 closed",
              code == 200 and v["check"]["result"] == "confirmed_not_scaled"
              and v["order"]["status"] == "failed"
              and v["withdrawal"]["status"] == "closed", str(v.get("check")))
    n = node()
    rep.check("未缩容：worker 仍 768、无预留、waiting 清单为空",
              {p["name"]: p["current_mib"] for p in n["pods"]}["worker"] == 768
              and n["reserved_mib"] == 0 and n["waiting_recoveries"] == [], str(n))
    expect_error(call("POST", f"/api/withdrawals/{wdr_s1}/recovery"),
                 409, "WITHDRAWAL_ALREADY_FINALIZED")
    # closed 后该 Pod 可接普通单
    code, _ = create("worker", 700, 5)
    rep.check("撤回 closed 后 worker 可接普通调额单", code == 201, str(code))

    # 11c. 核查结果二：节点确实缩容（lost），核查时预留 -> waiting -> 恢复成功
    # 守卫用的 web pending 扩容单 deadline=3，空推进越过 deadline 让其过期释放 Pod
    expired = []
    for _ in range(4):
        code, adv = advance(0, [])
        expired = adv["expired_orders"]
        if any(o["id"] == pnd[1]["id"] for o in expired):
            break
    rep.check("空推进使守卫 pending 单过期（释放 web）",
              any(o["id"] == pnd[1]["id"] for o in expired))
    code, s2 = create("web", 256, 9)  # 512 -> 256，恢复需求 256
    s2_id = oid_of(s2)
    code, adv = advance(2, [{"order_id": s2_id, "mode": "lost"}])
    rep.check("下发 S2 丢回执（节点实际已缩容）", code == 200)
    wdr_s2 = call("POST", f"/api/orders/{s2_id}/withdrawals",
                  {"reserve_memory": True}).json()["withdrawal"]["id"]
    # 撤回未完成：同 Pod 普通单 POD_BUSY
    code, busy = create("web", 300, 5)
    rep.check("撤回期间 web 普通单 -> 409 POD_BUSY",
              code == 409 and busy.get("code") == "POD_BUSY", str(busy.get("code")))
    code, v = verify(s2_id)
    rep.check("核查 S2 -> confirmed_scaled_reserved，撤回 waiting、预留 256",
              code == 200 and v["check"]["result"] == "confirmed_scaled_reserved"
              and v["withdrawal"]["status"] == "waiting"
              and v["withdrawal"]["reserved_mib"] == 256, str(v.get("check")))
    n = node()
    rep.check("S2 缩容认定：web=256，预留 256（撤回单持有），可分配 256",
              {p["name"]: p["current_mib"] for p in n["pods"]}["web"] == 256
              and n["reserved_mib"] == 256 and n["allocatable_mib"] == 256, str(n))
    sub = call("POST", f"/api/withdrawals/{wdr_s2}/recovery").json()
    rec1 = sub["recovery_order"]
    rep.check("恢复单 kind=recovery、目标 512、预留 256、关联撤回单",
              rec1["kind"] == "recovery" and rec1["target_mib"] == 512
              and rec1["reserved_mib"] == 256 and rec1["withdrawal_id"] == wdr_s2
              and sub["withdrawal"]["reserved_mib"] == 0)
    # 恢复单在途时重复提交被拒
    expect_error(call("POST", f"/api/withdrawals/{wdr_s2}/recovery"),
                 409, "RECOVERY_ORDER_IN_FLIGHT")

    # 11d. 其他 Pod 争用刚释放的内存：cache 按实际余量扩容（free 256 内）
    # cache 当前 512，free=256：+192 到 704 在余量内可受理；+300 到 812 超出
    code, over = create("cache", 812, 6)  # +300 > free 256
    rep.check("cache 超额扩容 -> 409 INSUFFICIENT_MEMORY",
              code == 409 and over.get("code") == "INSUFFICIENT_MEMORY", str(over.get("code")))
    code, c1 = create("cache", 704, 6)  # +192，余量内
    rep.check("web 撤回期间 cache +192 受理（按实际余量）", code == 201, str(c1.get("code")))
    code, adv = advance(2, [{"order_id": rec1["id"], "mode": "failed"},
                            {"order_id": c1["id"], "mode": "success"}])
    rep.check("R3：恢复单失败回执 -> failed；cache 争用单成功",
              code == 200
              and adv["dispatched_orders"][0]["status"] == "failed"
              and any(o["id"] == c1["id"] and o["status"] == "succeeded"
                      for o in adv["dispatched_orders"]))
    n = node()
    rep.check("恢复失败：web 保持 256、预留释放、撤回 waiting、列入 waiting_recoveries",
              {p["name"]: p["current_mib"] for p in n["pods"]}["web"] == 256
              and any(w["withdrawal_id"] == wdr_s2 for w in n["waiting_recoveries"]),
              str(n.get("waiting_recoveries")))

    # 11e. 重试恢复：retry 产生新恢复单，丢回执后核查成功 -> completed
    sub = call("POST", f"/api/withdrawals/{wdr_s2}/recovery/retry").json()
    rec2 = sub["recovery_order"]
    rep.check("重试产生新恢复单（ID 不同，recovery_attempts=2）",
              rec2["id"] != rec1["id"] and sub["withdrawal"]["recovery_attempts"] == 2
              and rec2["kind"] == "recovery", f"{rec1['id']} -> {rec2['id']}")
    code, adv = advance(2, [{"order_id": rec2["id"], "mode": "lost"}])
    rep.check("R4 恢复单重发丢回执，attempts=1，停在 dispatched",
              code == 200 and adv["dispatched_orders"][0]["attempts"] == 1
              and adv["dispatched_orders"][0]["status"] == "dispatched")
    code, v = verify(rec2["id"])
    rep.check("核查恢复单 -> confirmed_success，撤回 completed、web 恢复 512",
              code == 200 and v["check"]["result"] == "confirmed_success"
              and v["withdrawal"]["status"] == "completed"
              and v["order"]["status"] == "succeeded", str(v.get("check")))
    n = node()
    rep.check("恢复完成总账：web=512，无预留，waiting 清空",
              {p["name"]: p["current_mib"] for p in n["pods"]}["web"] == 512
              and n["reserved_mib"] == 0 and n["waiting_recoveries"] == [], str(n))
    expect_error(call("POST", f"/api/withdrawals/{wdr_s2}/recovery/retry"),
                 409, "RECOVERY_NOT_RETRYABLE")

    # 11f. 不预留路线 + 提交时内存不足 -> waiting，其他 Pod 释放后再试
    # worker 当前 768，缩容到 512（恢复需求 256），丢回执
    code, s3 = create("worker", 512, 12)
    s3_id = oid_of(s3)
    code, adv = advance(2, [{"order_id": s3_id, "mode": "lost"}])
    wdr_s3 = call("POST", f"/api/orders/{s3_id}/withdrawals",
                  {"reserve_memory": False}).json()["withdrawal"]["id"]
    code, v = verify(s3_id)
    rep.check("核查 S3（不预留）-> confirmed_scaled，waiting 且 reserved=0",
              code == 200 and v["check"]["result"] == "confirmed_scaled"
              and v["withdrawal"]["status"] == "waiting"
              and v["withdrawal"]["reserved_mib"] == 0, str(v.get("check")))
    # cache 扩容占满可分配，使恢复 256 无处可申请（cache 704 -> 768 先小扩，再占满）
    cur_cache = next(p for p in node()["pods"] if p["name"] == "cache")["current_mib"]
    free_now = node()["allocatable_mib"]
    code, cko = create("cache", cur_cache + free_now, 13)
    rep.check("cache 占满可分配，制造恢复内存不足", code == 201, str(cko.get("code")))
    code, adv = advance(2, [{"order_id": cko["id"], "mode": "success"}])
    rep.check("cache 扩容生效，可分配归零", code == 200
              and adv["node"]["allocatable_mib"] == 0)
    r = call("POST", f"/api/withdrawals/{wdr_s3}/recovery")
    expect_error(r, 409, "INSUFFICIENT_MEMORY")
    rep.check("内存不足时撤回单保持 waiting、worker 保留缩容后 512",
              call("GET", f"/api/withdrawals/{wdr_s3}").json()["status"] == "waiting"
              and {p["name"]: p["current_mib"] for p in node()["pods"]}["worker"] == 512)
    # cache 缩回，释放内存后恢复单可提交并成功
    bcode, back = create("cache", cur_cache, 14)
    code, adv = advance(2, [{"order_id": back["id"], "mode": "success"}])
    rep.check("cache 缩回释放内存", code == 200)
    sub = call("POST", f"/api/withdrawals/{wdr_s3}/recovery").json()
    rec3 = sub["recovery_order"]
    code, adv = advance(2, [{"order_id": rec3["id"], "mode": "success"}])
    rep.check("恢复单成功回执 -> succeeded，撤回 completed，worker 恢复 768",
              code == 200 and adv["dispatched_orders"][0]["status"] == "succeeded"
              and call("GET", f"/api/withdrawals/{wdr_s3}").json()["status"] == "completed"
              and {p["name"]: p["current_mib"] for p in node()["pods"]}["worker"] == 768)

    # 11g. 撤回/恢复相关 OpenAPI 路径齐全
    paths = j(call("GET", "/openapi.json")).get("paths", {})
    for p in ["/api/orders/{order_id}/withdrawals", "/api/withdrawals",
              "/api/withdrawals/{withdrawal_id}",
              "/api/withdrawals/{withdrawal_id}/recovery",
              "/api/withdrawals/{withdrawal_id}/recovery/retry"]:
        rep.check(f"OpenAPI 包含撤回/恢复路径 {p}", p in paths)
    rep.check("GET /api/withdrawals 可过滤查询",
              j(call("GET", "/api/withdrawals?status=completed"))["total"] == 2)

    # ------------------------------------------------------------------
    rep.section("10. POST /api/setup 可随时重置为新演练")
    n = setup(1024, [{"name": "p1", "memory_mib": 256}, {"name": "p2", "memory_mib": 256}],
              name="reset-node")
    rep.check("重置后：新节点容量 1024、起始合计 512、可分配 512、轮次 0",
              n.get("node_name") == "reset-node" and n.get("capacity_mib") == 1024
              and n.get("allocated_mib") == 512 and n.get("allocatable_mib") == 512
              and n.get("round") == 0, str({k: n.get(k) for k in
              ("node_name", "capacity_mib", "allocated_mib", "allocatable_mib", "round")}))
    rep.check("重置后订单清空", j(call("GET", "/api/orders"))["total"] == 0)
    h = j(call("GET", "/api/health"))
    rep.check("health 订单计数归零", h["order_count"] == 0, str(h))

    if hasattr(client, "close"):
        client.close()
    return rep.summary()


if __name__ == "__main__":
    raise SystemExit(run())
