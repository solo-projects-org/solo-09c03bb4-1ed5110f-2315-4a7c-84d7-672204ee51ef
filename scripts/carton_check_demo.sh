#!/usr/bin/env bash
# 外箱贴版核对端到端演示：直接调用 data/carton-check-example.json。
# 用法：BASE_URL=http://localhost:8000 ./scripts/carton_check_demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXAMPLE="$ROOT_DIR/data/carton-check-example.json"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

say() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }

say "核对示例整单（POST /api/carton-plate-checks）"
curl -fsS -X POST "$BASE_URL/api/carton-plate-checks" \
  -H 'Content-Type: application/json' \
  --data @"$EXAMPLE" > "$TMP_DIR/check.json"

python3 - "$TMP_DIR/check.json" <<'PY'
import json
import sys

d = json.load(open(sys.argv[1], encoding="utf-8"))
print("status:", d["status"], "version:", d["version"])
print("summary:", json.dumps(d["summary"], ensure_ascii=False))
for c in d["cartons"]:
    print(
        "  {no} {batch} -> {v}/{zh} feasible={f} missing={m} infeasible={i}".format(
            no=c["carton_no"],
            batch=c["batch_no"],
            v=c["verdict"],
            zh=c["conclusion"],
            f=c["feasible_plate_numbers"],
            m=c["missing_by_plate"],
            i=c["infeasible_plate_numbers"],
        )
    )
PY

say "未知批号示例（只报原因，无逐箱结论）"
curl -sS -X POST "$BASE_URL/api/carton-plate-checks" \
  -H 'Content-Type: application/json' \
  -d '{"cartons":[{"carton_no":"X-1","batch_no":"B-UNKNOWN","possible_plates":["P1"]}],"plates":[{"plate_no":"P1","carton_count":1,"printed_allergens":[]}]}' \
  > "$TMP_DIR/unknown.json"
python3 - "$TMP_DIR/unknown.json" <<'PY'
import json
import sys

d = json.load(open(sys.argv[1], encoding="utf-8"))
print(d["status"], d["reason_codes"], "cartons=", d["cartons"])
PY
