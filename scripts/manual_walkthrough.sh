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

step "11. 撤回场景：缩容单 ORD-0004（web 1024 -> 512）已下发但回执丢失"
curl -sS -X POST "$BASE_URL/api/orders" -H "$CT" \
  -d '{"pod":"web","target_mib":512,"deadline_round":6}' | pp
curl -sS -X POST "$BASE_URL/api/rounds/advance" -H "$CT" \
  -d '{"max_verifications":2,"events":[{"order_id":"ORD-0004","mode":"lost"}]}' | pp

step "12. 按单号发起撤回（reserve_memory=true：核查确认缩容时当场预留恢复内存）"
curl -sS -X POST "$BASE_URL/api/orders/ORD-0004/withdrawals" -H "$CT" \
  -d '{"reserve_memory":true}' | pp

step "13. 重复撤回：沿用同一笔撤回单（reused=true，不新建）"
curl -sS -X POST "$BASE_URL/api/orders/ORD-0004/withdrawals" -H "$CT" -d '{}' | pp

step "14. 主动核查原缩容单（照常占本轮配额）：确认已缩容 -> 撤回 waiting、预留 512"
curl -sS -X POST "$BASE_URL/api/orders/ORD-0004/verify" | pp

step "15. 撤回未完成，同 Pod 普通调额单被拒（POD_BUSY）；其他 Pod 仍可按余量调额"
curl -sS -X POST "$BASE_URL/api/orders" -H "$CT" \
  -d '{"pod":"web","target_mib":600,"deadline_round":7}' | pp

step "16. 提交扩容恢复单（恢复到发单前 1024 MiB；预留由撤回单转交）"
curl -sS -X POST "$BASE_URL/api/withdrawals/WDR-0001/recovery" | pp

step "17. 推进轮次下发恢复单，注入 failed：恢复失败、预留释放、撤回回到 waiting 可重试"
curl -sS -X POST "$BASE_URL/api/rounds/advance" -H "$CT" \
  -d '{"max_verifications":2,"events":[{"order_id":"ORD-0005","mode":"failed"}]}' | pp
curl -sS "$BASE_URL/api/node" | pp

step "18. 重试恢复：生成新恢复单，再推进并注入 success，确认恢复才报 completed"
curl -sS -X POST "$BASE_URL/api/withdrawals/WDR-0001/recovery/retry" | pp
curl -sS -X POST "$BASE_URL/api/rounds/advance" -H "$CT" \
  -d '{"max_verifications":2,"events":[{"order_id":"ORD-0006","mode":"success"}]}' | pp

step "19. 查询撤回单与节点总账：web 已恢复到 1024，waiting 清空"
curl -sS "$BASE_URL/api/withdrawals" | pp
curl -sS "$BASE_URL/api/node" | pp

printf '\n手工动线演示完成（含撤回与恢复）。Swagger 控制台：%s/docs\n' "$BASE_URL"
