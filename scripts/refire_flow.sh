#!/usr/bin/env bash
# 复烧专项演示：混填新片/复烧片、旧片号唯一接续、两窑同时引用同一旧片号。
#
# 用法（需先启动服务）：
#   docker compose up --build       或   uvicorn app.main:app --port 8000
#   bash scripts/refire_flow.sh [BASE_URL]
#
# 期望：混填批次逐片列出片号/烧成次数/上次片号；复烧不扣余量、新片破片也扣；
# 同区不同烧成次数不算完成对照；并发抢同一旧片号时恰好一窑入账、另一窑整窑退回。
set -euo pipefail

BASE_URL="${1:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"
CURL="curl -sS --fail-with-body"

pp() { "$PY" -m json.tool; }
jget() { "$PY" -c "import sys,json;d=json.load(sys.stdin);print($1)"; }

echo "### 0. 重置演示数据"
$CURL -X POST "$BASE_URL/api/reset" | pp || true

echo; echo "### 1. 登记两釉各 3 片余量"
$CURL -X POST "$BASE_URL/api/glazes" -H 'Content-Type: application/json' -d '{
  "glazes":[
    {"code":"G1","name":"月白","remaining":3},
    {"code":"G2","name":"兔毫","remaining":3}
  ]
}' | jget '[(g["code"],g["remaining"]) for g in d["glazes"]]'

echo; echo "### 2. K1 首次出窑：P-1 完好，P-2 破片（新片破片也扣 1）"
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' -d '{
  "kiln_no":"K1",
  "pieces":[
    {"piece_no":"P-1","glaze_code":"G1","zone":"A","intact":true},
    {"piece_no":"P-2","glaze_code":"G2","zone":"A","intact":false}
  ]
}' | jget '{"new":d["new_piece_count"],"resumed":d["resumed_piece_count"],"deductions":[(x["glaze_code"],x["remaining_now"]) for x in d["deductions"]],"done":d["completed_pairs_after"]}'

echo; echo "### 3. K2 混填：复烧 P-1 -> P-3（2 次），另加新片 Q-2；只扣新片"
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' -d '{
  "kiln_no":"K2",
  "pieces":[
    {"piece_no":"P-3","glaze_code":"G1","zone":"A","intact":true,"fire_count":2,"prev_piece_no":"P-1"},
    {"piece_no":"Q-2","glaze_code":"G2","zone":"A","intact":true}
  ]
}' | jget '{"new":d["new_piece_count"],"resumed":d["resumed_piece_count"],"pieces":[(p["piece_no"],p["glaze_code"],p["fire_count"],p["prev_piece_no"],p["intact"]) for p in d["pieces"]],"deductions":[(x["glaze_code"],x["remaining_now"]) for x in d["deductions"]],"done":d["completed_pairs_after"],"warnings":d["warnings"]}'

echo; echo "### 4. 复用最近片号规则：再用 P-1 复烧应被整窑退回（最近片号已是 P-3）"
set +e
HTTP=$($CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' \
  -o /tmp/refire-bad.json -w '%{http_code}' -d '{
  "kiln_no":"K3",
  "pieces":[
    {"piece_no":"P-4","glaze_code":"G1","zone":"A","intact":true,"fire_count":2,"prev_piece_no":"P-1"}
  ]
}')
set -e
echo "HTTP $HTTP"; pp < /tmp/refire-bad.json

echo; echo "### 5. 并发：K4 与 K5 同时引用同一旧片号 P-3（合法层面前值完好）"
set +e
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' \
  -o /tmp/refire-k4.json -w 'K4 HTTP %{http_code}\n' -d '{
  "kiln_no":"K4",
  "pieces":[
    {"piece_no":"P-4","glaze_code":"G1","zone":"A","intact":true,"fire_count":3,"prev_piece_no":"P-3"}
  ]
}' &
C4=$!
$CURL -X POST "$BASE_URL/api/reports" -H 'Content-Type: application/json' \
  -o /tmp/refire-k5.json -w 'K5 HTTP %{http_code}\n' -d '{
  "kiln_no":"K5",
  "pieces":[
    {"piece_no":"P-5","glaze_code":"G1","zone":"A","intact":true,"fire_count":3,"prev_piece_no":"P-3"}
  ]
}' &
C5=$!
wait $C4 $C5
set -e
echo "--- K4 body ---"; pp < /tmp/refire-k4.json || true
echo "--- K5 body ---"; pp < /tmp/refire-k5.json || true

echo; echo "### 6. 落库核对：P-3 的后继恰有一条；K4/K5 只有一窑入账；复烧无流水"
$CURL "$BASE_URL/api/state" | jget '{"reports":[(r["kiln_no"],r["piece_count"]) for r in d["reports"]],"glazes":[(g["code"],g["remaining"]) for g in d["glazes"]],"done":d["completed_pairs"]}'

echo; echo "复烧专项演示完成。交互式文档：$BASE_URL/docs"
