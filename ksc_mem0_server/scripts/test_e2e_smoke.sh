#!/usr/bin/env bash
# pg 版 mem0 端到端冒烟测试(对照 ksc-mem0 的 e2e 脚本风格)
# 用法: BASE_URL=http://127.0.0.1:8010 API_KEY=dev-admin-key PRODUCT_ID=demo_pg_test bash test_e2e_smoke.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8010}"
API_KEY="${API_KEY:-dev-admin-key}"
PRODUCT_ID="${PRODUCT_ID:-demo_pg_test}"
PASS=0; FAIL=0

assert_eq() { # <desc> <expected> <actual>
  if [ "$2" = "$3" ]; then echo "✓ $1 ($3)"; PASS=$((PASS+1))
  else echo "✗ $1 (expected=$2 actual=$3)"; FAIL=$((FAIL+1)); fi
}
assert_contains() { # <desc> <text> <substring>
  if echo "$2" | grep -q "$3"; then echo "✓ $1"; PASS=$((PASS+1))
  else echo "✗ $1 (missing: $3 in response)"; FAIL=$((FAIL+1)); fi
}

H="-H X-API-Key:$API_KEY -H X-Product-Id:$PRODUCT_ID -H Content-Type:application/json"

echo "=== 1. Health ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' $BASE_URL/health)
assert_eq "health 200" 200 "$code"
assert_contains "health product_id" "$(cat /tmp/r.json)" "product_id"

echo "=== 2. Register product ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' -X POST $BASE_URL/v1/products -H X-API-Key:$API_KEY -H Content-Type:application/json -d "{\"product_id\":\"$PRODUCT_ID\"}")
[ "$code" = "409" ] && code=200  # 已存在也算 OK
assert_eq "register product 200" 200 "$code"

echo "=== 3. Add memory ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' -X POST $BASE_URL/memories $H \
  -d '{"messages":[{"role":"user","content":"我喜欢用 Go 写后端服务，用 gin 框架。"}],"user_id":"u_e2e","agent_id":"kscc","run_id":"r_e2e_01","infer":true}')
assert_eq "add memory 200" 200 "$code"
assert_contains "add returns results" "$(cat /tmp/r.json)" "results"
MEM_ID=$(python3 -c "import json; print(json.load(open('/tmp/r.json'))['results'][0]['id'])" 2>/dev/null || echo "")
echo "  memory_id=$MEM_ID"

echo "=== 4. Search ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' -X POST $BASE_URL/search $H \
  -d '{"query":"Go 后端","user_id":"u_e2e","limit":5}')
assert_eq "search 200" 200 "$code"
assert_contains "search has results" "$(cat /tmp/r.json)" "results"

echo "=== 5. Get single memory ==="
if [ -n "$MEM_ID" ]; then
  code=$(curl -s -o /tmp/r.json -w '%{http_code}' $BASE_URL/memories/$MEM_ID $H)
  assert_eq "get memory 200" 200 "$code"
fi

echo "=== 6. List memories ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' "$BASE_URL/memories?user_id=u_e2e" $H)
assert_eq "list memories 200" 200 "$code"

echo "=== 7. Update memory ==="
if [ -n "$MEM_ID" ]; then
  code=$(curl -s -o /tmp/r.json -w '%{http_code}' -X PUT $BASE_URL/memories/$MEM_ID $H \
    -d '{"data":"用户喜欢用 Go 写后端服务，用 gin + GORM 框架。"}')
  assert_eq "update memory 200" 200 "$code"
fi

echo "=== 8. History ==="
if [ -n "$MEM_ID" ]; then
  code=$(curl -s -o /tmp/r.json -w '%{http_code}' $BASE_URL/memories/$MEM_ID/history $H)
  assert_eq "history 200" 200 "$code"
fi

echo "=== 9. Sessions list ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' "$BASE_URL/v1/sessions/?user_id=u_e2e" $H)
assert_eq "sessions list 200" 200 "$code"

echo "=== 10. Stats ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' $BASE_URL/v1/stats $H)
assert_eq "stats 200/503" 200 "$code" || assert_eq "stats 503" 503 "$code"

echo "=== 11. Strategies types ==="
code=$(curl -s -o /tmp/r.json -w '%{http_code}' $BASE_URL/v1/strategies/types -H X-API-Key:$API_KEY)
assert_eq "strategies types 200" 200 "$code"

echo "=== 12. Delete memory ==="
if [ -n "$MEM_ID" ]; then
  code=$(curl -s -o /tmp/r.json -w '%{http_code}' -X DELETE $BASE_URL/memories/$MEM_ID $H)
  assert_eq "delete memory 200" 200 "$code"
fi

echo ""
echo "===== 结果: $PASS passed, $FAIL failed ====="
[ "$FAIL" = "0" ] && exit 0 || exit 1
