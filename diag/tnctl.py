#!/usr/bin/env python3
"""tnctl - 探伤台诊断 API 命令行客户端（标准库实现）。"""

import argparse
import json
import sys
import urllib.error
import urllib.request

BASE = ""


def call(method, path, body=None, timeout=60):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"ok": False, "error": "http_error", "detail": raw}
    except urllib.error.URLError as exc:
        return 0, {"ok": False, "error": "connection_failed", "detail": str(exc.reason)}


def show(payload, compact=False):
    if compact:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv=None):
    global BASE
    parser = argparse.ArgumentParser(description="探伤台诊断 API 客户端")
    parser.add_argument("--url", default="http://127.0.0.1:18080")
    parser.add_argument("--compact", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("config")
    sub.add_parser("diag")
    sub.add_parser("packers")
    sub.add_parser("archive")
    sub.add_parser("main")
    sub.add_parser("reset")

    p = sub.add_parser("mode")
    p.add_argument("mode", choices=["raw", "isolated"])
    p.add_argument("--hold", action="store_true")

    p = sub.add_parser("start")
    p.add_argument("--mode", choices=["raw", "isolated"])
    p.add_argument("--hold", dest="hold", action="store_true", default=None)
    p.add_argument("--no-hold", dest="hold", action="store_false")

    p = sub.add_parser("stop")
    p.add_argument("--signal", default="TERM")

    p = sub.add_parser("order")
    p.add_argument("order")
    p.add_argument("a", type=int)
    p.add_argument("b", type=int)

    p = sub.add_parser("read")
    p.add_argument("--order")
    p.add_argument("--conn", dest="conn_id")
    p.add_argument("--timeout", type=float, default=2.0)

    p = sub.add_parser("release")
    p.add_argument("--order")
    p.add_argument("--pid", type=int)
    p.add_argument("--all", action="store_true")

    sub.add_parser("probe-open")
    p = sub.add_parser("probe-read")
    p.add_argument("--timeout", type=float, default=2.0)
    sub.add_parser("probe-close")

    p = sub.add_parser("scenario")
    p.add_argument("which", choices=["raw", "isolated"])
    p.add_argument("--read-timeout", type=float, default=2.0)

    args = parser.parse_args(argv)
    BASE = args.url.rstrip("/")

    if args.cmd == "health":
        status, payload = call("GET", "/health")
    elif args.cmd == "config":
        status, payload = call("GET", "/config")
    elif args.cmd == "diag":
        status, payload = call("GET", "/diag")
    elif args.cmd == "packers":
        status, payload = call("GET", "/packers")
    elif args.cmd == "archive":
        status, payload = call("GET", "/archive")
    elif args.cmd == "main":
        status, payload = call("GET", "/main")
    elif args.cmd == "reset":
        status, payload = call("POST", "/reset")
    elif args.cmd == "mode":
        status, payload = call("POST", "/config",
                               {"mode": args.mode, "hold": args.hold})
    elif args.cmd == "start":
        body = {}
        if args.mode:
            body["mode"] = args.mode
        if args.hold is not None:
            body["hold"] = args.hold
        status, payload = call("POST", "/main/start", body)
    elif args.cmd == "stop":
        status, payload = call("POST", "/main/stop", {"signal": args.signal})
    elif args.cmd == "order":
        status, payload = call("POST", "/order",
                               {"order": args.order, "a": args.a, "b": args.b})
    elif args.cmd == "read":
        body = {"timeout": args.timeout}
        if args.order:
            body["order"] = args.order
        if args.conn_id:
            body["conn_id"] = args.conn_id
        status, payload = call("POST", "/conn/read", body)
    elif args.cmd == "release":
        body = {}
        if args.order:
            body["order"] = args.order
        if args.pid:
            body["pid"] = args.pid
        if args.all:
            body["all"] = True
        status, payload = call("POST", "/packers/release", body)
    elif args.cmd == "probe-open":
        status, payload = call("POST", "/probe/open")
    elif args.cmd == "probe-read":
        status, payload = call("POST", "/probe/read",
                               {"timeout": args.timeout})
    elif args.cmd == "probe-close":
        status, payload = call("POST", "/probe/close")
    elif args.cmd == "scenario":
        status, payload = call("POST", "/scenario/" + args.which,
                               {"read_timeout": args.read_timeout}, timeout=120)
    else:
        parser.error("unknown command")

    show(payload, compact=args.compact)
    if status == 0 or not payload.get("ok"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
