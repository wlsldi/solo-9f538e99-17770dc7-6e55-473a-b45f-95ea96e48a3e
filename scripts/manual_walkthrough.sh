#!/usr/bin/env bash
# 值班员手工动线演示：正常扩容/缩容（回执认定）+ 丢回执后主动核查。
# 前提：服务已启动（docker compose up --build 或 python -m uvicorn app.main:app --port 8000）。
# 用法：bash scripts/manual_walkthrough.sh [BASE_URL]
set -u

BASE_URL="${1:-http://127.0.0.1:8000}"
CT="Content-Type: application/json"

pp() { python3 -m json.tool 2>/dev/null || cat; }
step() { printf '\n---------------- %s ----------------\n' "$1"; }

step "0. 健康检查"
curl -sS "$BASE_URL/api/health" | pp

step "1. /docs 可访问性（HTTP 状态码）"
curl -sS -o /dev/null -w 'GET /docs -> %{http_code}\n' "$BASE_URL/docs"

step "2. 设置节点容量 2048 MiB；web=512、worker=768（重置演练）"
curl -sS -X POST "$BASE_URL/api/setup" -H "$CT" \
  -d '{"node_name":"node-drill-01","node_capacity_mib":2048,
       "pods":[{"name":"web","memory_mib":512},{"name":"worker","memory_mib":768}]}' | pp

step "3. 正常扩容单 ORD-0001：web 512 -> 768，最晚第 3 轮下发（受理即预留 256）"
curl -sS -X POST "$BASE_URL/api/orders" -H "$CT" \
  -d '{"pod":"web","target_mib":768,"deadline_round":3}' | pp

step "4. 推进到 R1，注入 success 回执 -> 控制端凭回执认定成功"
curl -sS -X POST "$BASE_URL/api/rounds/advance" -H "$CT" \
  -d '{"max_verifications":1,"events":[{"order_id":"ORD-0001","mode":"success"}]}' | pp

step "5. 正常缩容单 ORD-0002：worker 768 -> 512，最晚第 4 轮（确认后才腾 256）"
curl -sS -X POST "$BASE_URL/api/orders" -H "$CT" \
  -d '{"pod":"worker","target_mib":512,"deadline_round":4}' | pp

step "6. 推进到 R2，ORD-0002 success 回执 -> 缩容生效、额度腾出"
curl -sS -X POST "$BASE_URL/api/rounds/advance" -H "$CT" \
  -d '{"max_verifications":1,"events":[{"order_id":"ORD-0002","mode":"success"}]}' | pp

step "7. 丢回执单 ORD-0003：web 768 -> 1024（+256 预留），R3 注入 lost（节点成功、回执丢失）"
curl -sS -X POST "$BASE_URL/api/orders" -H "$CT" \
  -d '{"pod":"web","target_mib":1024,"deadline_round":5}' | pp
curl -sS -X POST "$BASE_URL/api/rounds/advance" -H "$CT" \
  -d '{"max_verifications":1,"events":[{"order_id":"ORD-0003","mode":"lost"}]}' | pp

step "8. 查询 ORD-0003：状态 dispatched（结果未明，控制端不猜测）"
curl -sS "$BASE_URL/api/orders/ORD-0003" | pp

step "9. 主动核查 ORD-0003（消耗本轮 1 次配额）-> 核查到节点已生效，认定成功"
curl -sS -X POST "$BASE_URL/api/orders/ORD-0003/verify" | pp

step "10. 查询节点可分配内存与全部订单状态"
curl -sS "$BASE_URL/api/node" | pp
curl -sS "$BASE_URL/api/orders" | pp

printf '\n手工动线演示完成。Swagger 控制台：%s/docs\n' "$BASE_URL"
