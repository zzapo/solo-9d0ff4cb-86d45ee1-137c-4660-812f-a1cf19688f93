#!/usr/bin/env bash
# verify.sh - 对运行中的诊断 API 执行原样/隔离两条验收场景。
# 用法: ./scripts/verify.sh [API_BASE]   默认 http://127.0.0.1:18080
set -euo pipefail

BASE="${1:-http://127.0.0.1:18080}"
PY="${PYTHON:-python3}"

"$PY" - "$BASE" <<'PY'
import json, sys, urllib.request

base = sys.argv[1].rstrip("/")

def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"}
                                 if data else {})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode())

def report(title, result):
    print("== %s ==" % title)
    print("all_pass:", result.get("all_pass"))
    for item in result.get("assertions", []):
        mark = "PASS" if item["pass"] else "FAIL"
        print("  %-5s %-42s expected=%r actual=%r"
              % (mark, item["name"], item["expected"], item["actual"]))
    if not result.get("all_pass"):
        sys.exit(1)

report("scenario/raw", call("POST", "/scenario/raw"))
report("scenario/isolated", call("POST", "/scenario/isolated"))
print("OK: both scenarios passed")
PY
