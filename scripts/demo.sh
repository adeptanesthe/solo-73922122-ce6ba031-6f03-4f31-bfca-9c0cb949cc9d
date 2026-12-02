#!/usr/bin/env bash
# 演示脚本: 与 README 中 /docs 手动步骤一致, 用 curl 重放在途卖出与不足额签收。
# 用法: ./scripts/demo.sh [BASE_URL]   (默认 http://localhost:8000)
set -euo pipefail
BASE="${1:-http://localhost:8000}"

pp() { python3 -m json.tool 2>/dev/null || cat; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

step "1. 合成买入批次开账: A 三批, B 一批"
curl -s -X POST "$BASE/accounts/A/lots" -H 'Content-Type: application/json' \
  -d '{"buy_date":"2024-01-05","batch_no":1,"qty":1000,"cost_cents":1050}' | pp
curl -s -X POST "$BASE/accounts/A/lots" -H 'Content-Type: application/json' \
  -d '{"buy_date":"2024-01-05","batch_no":2,"qty":500,"cost_cents":1100}' | pp
curl -s -X POST "$BASE/accounts/A/lots" -H 'Content-Type: application/json' \
  -d '{"buy_date":"2024-02-01","batch_no":1,"qty":800,"cost_cents":990}' | pp
curl -s -X POST "$BASE/accounts/B/lots" -H 'Content-Type: application/json' \
  -d '{"buy_date":"2023-12-20","batch_no":1,"qty":300,"cost_cents":1500}' | pp

step "2. 申请转仓 A->B 1200 股(按买入日/批次号升序冻结 1000+200)"
curl -s -X POST "$BASE/transfers" -H 'Content-Type: application/json' \
  -d '{"from_account":"A","to_account":"B","qty":1200}' | pp

step "3. 在途卖出: A 卖 400 股(只能扣未冻结的 lot2 300 + lot3 100)"
curl -s -X POST "$BASE/accounts/A/sells" -H 'Content-Type: application/json' -d '{"qty":400}' | pp

step "3b. 在途期间 B 卖 301 股 -> 409(只有自有 300, 在途 1200 不可卖)"
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$BASE/accounts/B/sells" \
  -H 'Content-Type: application/json' -d '{"qty":301}'

step "4. 不足额签收: 申请 1200, 实收 900(余 300 解冻)"
curl -s -X POST "$BASE/transfers/1/receipt" -H 'Content-Type: application/json' \
  -d '{"received_qty":900}' | pp

step "5. 重送同一签收 -> 幂等, 不重复入账"
curl -s -X POST "$BASE/transfers/1/receipt" -H 'Content-Type: application/json' \
  -d '{"received_qty":900}' | pp

step "6. B 卖 1000 股: 原有 300@1500 先用, 再用到账批次 700@1050"
curl -s -X POST "$BASE/accounts/B/sells" -H 'Content-Type: application/json' -d '{"qty":1000}' | pp

step "7. 最终持仓"
curl -s "$BASE/accounts/A/position" | pp
curl -s "$BASE/accounts/B/position" | pp

step "8. 在途预约卖出: 新申请一笔 A->B 300 股, 并预约上限 300"
curl -s -X POST "$BASE/transfers" -H 'Content-Type: application/json' \
  -d '{"from_account":"A","to_account":"B","qty":300}' | pp
curl -s -X POST "$BASE/transfers/2/sell-reservation" -H 'Content-Type: application/json' \
  -d '{"qty_limit":300}' | pp
echo "--- 相同上限重送(应返回原预约 replay=true)"
curl -s -X POST "$BASE/transfers/2/sell-reservation" -H 'Content-Type: application/json' \
  -d '{"qty_limit":300}' | pp
echo "--- 改上限(应 409 退回)"
curl -s -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$BASE/transfers/2/sell-reservation" \
  -H 'Content-Type: application/json' -d '{"qty_limit":200}'

step "9. 不足额签收 200 -> 自动按 min(300,200)=200 卖出, 只扣本单到账批次"
curl -s -X POST "$BASE/transfers/2/receipt" -H 'Content-Type: application/json' \
  -d '{"received_qty":200}' | pp
curl -s "$BASE/transfers/2/sell-reservation" | pp

step "10. 零到账: 新申请一笔 100 股并预约, 签收 0 -> 直接结单, 不生成卖出回执"
curl -s -X POST "$BASE/transfers" -H 'Content-Type: application/json' \
  -d '{"from_account":"A","to_account":"B","qty":100}' > /dev/null
curl -s -X POST "$BASE/transfers/3/sell-reservation" -H 'Content-Type: application/json' \
  -d '{"qty_limit":100}' > /dev/null
curl -s -X POST "$BASE/transfers/3/receipt" -H 'Content-Type: application/json' \
  -d '{"received_qty":0}' | pp
curl -s "$BASE/transfers/3/sell-reservation" | pp

step "11. 最终持仓与卖出回执"
curl -s "$BASE/accounts/A/position" | pp
curl -s "$BASE/accounts/B/position" | pp
curl -s "$BASE/accounts/B/sells" | pp
