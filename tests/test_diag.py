#!/usr/bin/env python3
"""端到端测试: 拉起诊断 API，跑通原样/隔离两条验收场景。"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(REPO, "diag", "server.py")
MAIN_BIN = os.path.join(REPO, "bin", "tn_main")
PACKER_BIN = os.path.join(REPO, "bin", "tn_packer")


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Service:
    def __init__(self):
        self.api_port = free_port()
        self.target_port = free_port()
        self.tmp = tempfile.mkdtemp(prefix="tn-diag-test-")
        self.proc = None

    def start(self):
        env = dict(os.environ)
        env.update({
            "DIAG_API_HOST": "127.0.0.1",
            "DIAG_API_PORT": str(self.api_port),
            "DIAG_TARGET_PORT": str(self.target_port),
            "TN_STATE_DIR": os.path.join(self.tmp, "state"),
            "DIAG_MAIN_BIN": MAIN_BIN,
            "DIAG_PACKER_BIN": PACKER_BIN,
        })
        self.proc = subprocess.Popen([sys.executable, SERVER], env=env,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                self.get("/health")
                return
            except urllib.error.URLError:
                time.sleep(0.05)
        raise RuntimeError("diag service did not start")

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.api_port, path)

    def request(self, method, path, body=None, timeout=60):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url(path), data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def get(self, path):
        return self.request("GET", path)[1]

    def post(self, path, body=None):
        return self.request("POST", path, body)[1]

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        shutil.rmtree(self.tmp, ignore_errors=True)


@unittest.skipUnless(os.access(MAIN_BIN, os.X_OK) and
                     os.access(PACKER_BIN, os.X_OK),
                     "build bin/tn_main and bin/tn_packer first (make all)")
class RawScenarioTest(unittest.TestCase):
    def setUp(self):
        self.svc = Service()
        self.svc.start()

    def tearDown(self):
        self.svc.stop()

    def test_raw_scenario(self):
        result = self.svc.post("/scenario/raw")
        self.assertTrue(result["ok"], json.dumps(result, ensure_ascii=False,
                                                 indent=2))
        self.assertTrue(result["all_pass"])
        failed = [a for a in result["assertions"] if not a["pass"]]
        self.assertEqual([], failed)
        self.assertEqual(30, result["archive_totals"]["B01"])
        holder = result["holder"]
        self.assertIsNotNone(holder)
        self.assertTrue(holder["descriptor_numbers"])

    def test_manual_raw_flow(self):
        self.svc.post("/reset")
        self.svc.post("/config", {"mode": "raw", "hold": True})
        main = self.svc.post("/main/start", {"mode": "raw", "hold": True})["main"]
        submit = self.svc.post("/order", {"order": "B01", "a": 12, "b": 18})
        self.assertEqual("ACK B01", submit["ack_line"])
        read = self.svc.post("/conn/read", {"order": "B01", "timeout": 1.0})
        self.assertEqual("timeout", read["result"])
        self.svc.post("/main/stop")
        status, relaunch = self.svc.request(
            "POST", "/main/start", {"mode": "raw", "hold": True})
        self.assertEqual(98, relaunch.get("errno"))
        diag = self.svc.get("/diag")
        self.assertIn(main["pid"], diag["exited_main_pids"])
        self.assertTrue(diag["port_holder_pids"])
        self.assertTrue(all(p["holds_listener"] for p in diag["packers"]
                            if p["pid"] in diag["port_holder_pids"]))
        self.svc.post("/probe/open")
        probe = self.svc.post("/probe/read", {"timeout": 1.0})
        self.assertEqual("timeout", probe["result"])
        released = self.svc.post("/packers/release", {"order": "B01"})
        self.assertTrue(released["released_pids"])
        probe = self.svc.post("/probe/read", {"timeout": 1.0})
        self.assertEqual("reset", probe["result"])
        read = self.svc.post("/conn/read", {"order": "B01", "timeout": 1.0})
        self.assertEqual("eof", read["result"])
        archive = self.svc.get("/archive")
        self.assertEqual(30, archive["orders"]["B01"]["total"])


class IsolatedScenarioTest(unittest.TestCase):
    def setUp(self):
        self.svc = Service()
        self.svc.start()

    def tearDown(self):
        self.svc.stop()

    def test_isolated_scenario(self):
        result = self.svc.post("/scenario/isolated")
        self.assertTrue(result["ok"], json.dumps(result, ensure_ascii=False,
                                                 indent=2))
        self.assertTrue(result["all_pass"])
        self.assertEqual([], [a for a in result["assertions"] if not a["pass"]])
        self.assertEqual(30, result["archive_totals"]["B01"])
        self.assertEqual(40, result["archive_totals"]["B02"])


if __name__ == "__main__":
    unittest.main()
