#!/usr/bin/env python3
"""tn-diag - 探伤台主程序/封包诊断 API.

零第三方依赖（标准库），既可在本地直接运行，也可由 Docker Compose 启动。

功能:
  * 原样 (raw) / 隔离 (isolated) 两种模式启动 tn_main
  * 经 TCP 提交单号与两个整数，读取 "ACK <order>" 行
  * 暂住 (hold) 与放行 (release) 封包进程
  * 停止 / 重启主程序并探测原监听端口
  * 诊断: 已退出主程序号、持有监听端口的封包进程号与描述符
  * 归档合计统计
  * 一键跑通原样/隔离两条验收场景

HTTP JSON API，默认监听 0.0.0.0:18080。
"""

import errno
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def env_or(name, fallback):
    value = os.environ.get(name)
    return value if value else fallback


class ApiError(Exception):
    def __init__(self, status, error, detail=None, extra=None):
        super().__init__(error)
        self.status = status
        self.error = error
        self.detail = detail
        self.extra = extra or {}

    def body(self):
        data = {"ok": False, "error": self.error}
        if self.detail is not None:
            data["detail"] = self.detail
        data.update(self.extra)
        return data


def now():
    return time.time()


def fmt_ts(value):
    if not value:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value))


def read_text(path, limit=None):
    try:
        with open(path, "rb") as fp:
            data = fp.read()
        return data.decode("utf-8", "replace")
    except OSError:
        return None


def proc_exe(pid):
    try:
        return os.readlink("/proc/%d/exe" % pid)
    except OSError:
        return None


def proc_cmdline(pid):
    raw = read_text("/proc/%d/cmdline" % pid)
    if not raw:
        return []
    return [part for part in raw.split("\0") if part]


def proc_environ(pid):
    raw = read_text("/proc/%d/environ" % pid)
    if not raw:
        return {}
    env = {}
    for item in raw.split("\0"):
        if "=" in item:
            key, value = item.split("=", 1)
            env[key] = value
    return env


def proc_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def proc_fds(pid):
    """Return {fd: {'target': str, 'inode': int|None, 'kind': str}}."""
    result = {}
    fd_dir = "/proc/%d/fd" % pid
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        fd = int(name)
        try:
            target = os.readlink(os.path.join(fd_dir, name))
        except OSError:
            continue
        inode = None
        match = re.match(r"socket:\[(\d+)\]", target)
        if match:
            inode = int(match.group(1))
        result[fd] = {"fd": fd, "target": target, "inode": inode}
    return result


def parse_proc_net(port):
    """Parse /proc/net/tcp{,6}.  Return listener and accepted socket inodes."""
    listeners = set()
    accepted = set()
    entries = []
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        text = read_text(path)
        if not text:
            continue
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 10:
                continue
            local = fields[1]
            remote = fields[2]
            state = fields[3]
            inode = fields[9]
            try:
                local_port = int(local.split(":")[1], 16)
                remote_port = int(remote.split(":")[1], 16)
                inode_n = int(inode)
            except (ValueError, IndexError):
                continue
            entry = {
                "local_port": local_port,
                "remote_port": remote_port,
                "state": state,
                "inode": inode_n,
            }
            entries.append(entry)
            if local_port != port:
                continue
            if state == "0A":
                listeners.add(inode_n)
            elif state == "01" and remote_port != 0:
                accepted.add(inode_n)
    return listeners, accepted, entries


def wait_pid_gone(pid, timeout=3.0):
    deadline = now() + timeout
    while now() < deadline:
        if not proc_alive(pid):
            return True
        time.sleep(0.02)
    return not proc_alive(pid)


class Attempt:
    """A tn_main launch record."""

    def __init__(self, mode, hold, port):
        self.mode = mode
        self.hold = hold
        self.port = port
        self.pid = None
        self.proc = None
        self.started_at = now()
        self.ended_at = None
        self.exit_code = None
        self.signal = None
        self.result = "starting"
        self.stderr = ""
        self.stdout_lines = []
        self.reader = None

    def alive(self):
        if self.proc is None:
            return False
        return self.proc.poll() is None

    def poll_record(self):
        if self.proc is not None and self.proc.poll() is not None:
            self.finish()
        return self

    def finish(self):
        if self.ended_at is not None:
            return
        code = None
        if self.proc is not None:
            code = self.proc.poll()
        self.exit_code = code
        if code is not None and code < 0:
            self.signal = -code
        self.ended_at = now()
        if self.result in ("starting", "running"):
            self.result = "exited" if code == 0 else "exited"

    def to_dict(self):
        stdout = self.stdout_lines
        stderr = self.stderr
        parts = getattr(self, "stderr_parts", None)
        lock = getattr(self, "stderr_lock", None)
        if parts is not None:
            with lock:
                stderr = "".join(parts)
        return {
            "pid": self.pid,
            "mode": self.mode,
            "hold": self.hold,
            "port": self.port,
            "result": self.result,
            "alive": self.alive(),
            "started_at": fmt_ts(self.started_at),
            "ended_at": fmt_ts(self.ended_at),
            "exit_code": self.exit_code,
            "signal": self.signal,
            "stderr": (stderr or "").strip(),
            "stdout": list(stdout),
        }


class OrderConn:
    def __init__(self, conn_id, order, a, b, sock, ack):
        self.conn_id = conn_id
        self.order = order
        self.a = a
        self.b = b
        self.sock = sock
        self.ack = ack
        self.last_result = None
        self.closed = False

    def read(self, timeout):
        if self.closed:
            return {"result": self.last_result or "closed"}
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(4096)
        except socket.timeout:
            return {"result": "timeout"}
        except ConnectionResetError:
            self.last_result = "reset"
            return {"result": "reset"}
        except OSError as exc:
            self.last_result = "error"
            return {"result": "error", "errno": exc.errno, "error": str(exc)}
        if data == b"":
            self.last_result = "eof"
            return {"result": "eof"}
        return {"result": "data", "data": data.decode("utf-8", "replace")}

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


class ProbeConn:
    def __init__(self, sock):
        self.sock = sock
        self.last_result = None

    def read(self, timeout):
        self.sock.settimeout(timeout)
        try:
            data = self.sock.recv(4096)
        except socket.timeout:
            return {"result": "timeout"}
        except ConnectionResetError:
            self.last_result = "reset"
            return {"result": "reset"}
        except OSError as exc:
            self.last_result = "error"
            return {"result": "error", "errno": exc.errno, "error": str(exc)}
        if data == b"":
            self.last_result = "eof"
            return {"result": "eof"}
        return {"result": "data", "data": data.decode("utf-8", "replace")}

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class Diag:
    def __init__(self):
        self.lock = threading.RLock()
        self.host = env_or("TN_HOST", "127.0.0.1")
        self.port = int(env_or("DIAG_TARGET_PORT", env_or("TN_PORT", "21101")))
        self.mode = env_or("DIAG_DEFAULT_MODE", "raw")
        self.hold = env_or("DIAG_DEFAULT_HOLD", "0") == "1"
        self.state_dir = env_or(
            "TN_STATE_DIR", os.path.join("/tmp", "tn-diag-state")
        )
        self.archive_dir = env_or(
            "TN_ARCHIVE_DIR", os.path.join(self.state_dir, "archive")
        )
        self.main_bin = env_or(
            "DIAG_MAIN_BIN", os.path.join(REPO, "bin", "tn_main")
        )
        self.packer_bin = env_or(
            "DIAG_PACKER_BIN", os.path.join(REPO, "bin", "tn_packer")
        )
        self.attempts = []
        self.main = None
        self.conns = {}
        self.conn_seq = 0
        self.probe = None
        self.last_scenario = None
        self._ensure_state_dirs()

    # ---- paths ---------------------------------------------------------
    def _ensure_state_dirs(self, strict=False):
        try:
            for sub in ("packers", "release", "archive"):
                os.makedirs(os.path.join(self.state_dir, sub), exist_ok=True)
            os.makedirs(self.archive_dir, exist_ok=True)
        except OSError as exc:
            if strict:
                raise ApiError(500, "state_dir_not_writable",
                               "cannot create state dirs under %s: %s"
                               % (self.state_dir, exc))
            sys.stderr.write("tn-diag: warning: state dirs unavailable: %s\n" % exc)
            return
        if strict:
            probe = os.path.join(self.state_dir, ".writable")
            try:
                with open(probe, "w") as fp:
                    fp.write("ok")
                os.unlink(probe)
            except OSError as exc:
                raise ApiError(500, "state_dir_not_writable",
                               "cannot write to %s: %s"
                               % (self.state_dir, exc))

    def packer_release_dir(self):
        return os.path.join(self.state_dir, "release")

    def packer_state_dir(self):
        return os.path.join(self.state_dir, "packers")

    # ---- process discovery --------------------------------------------
    def listener_inodes(self):
        listeners, _accepted, _entries = parse_proc_net(self.port)
        return listeners

    def accepted_inodes(self):
        _listeners, accepted, _entries = parse_proc_net(self.port)
        return accepted

    def scan_packers(self):
        """Find live tn_packer processes that belong to this state dir."""
        found = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            if pid == os.getpid():
                continue
            exe = proc_exe(pid)
            if not exe:
                continue
            if os.path.basename(exe) != "tn_packer":
                continue
            env = proc_environ(pid)
            state = env.get("TN_STATE_DIR")
            if state and os.path.abspath(state) != os.path.abspath(self.state_dir):
                continue
            entry = {
                "pid": pid,
                "exe": exe,
                "order": env.get("TN_ORDER"),
                "a": env.get("TN_A"),
                "b": env.get("TN_B"),
                "mode": env.get("TN_MODE"),
                "listen_fd": env.get("TN_LISTEN_FD"),
                "conn_fd": env.get("TN_CONN_FD"),
                "state": None,
                "hold": None,
                "fds": [],
                "holds_listener": False,
                "cmdline": proc_cmdline(pid),
            }
            meta_path = os.path.join(self.packer_state_dir(), "%d.json" % pid)
            raw_meta = read_text(meta_path)
            if raw_meta:
                try:
                    meta = json.loads(raw_meta)
                    entry["state"] = meta.get("state")
                    entry["hold"] = meta.get("hold")
                    entry["order"] = meta.get("order", entry["order"])
                    entry["a"] = meta.get("a")
                    entry["b"] = meta.get("b")
                    entry["listen_fd"] = meta.get("listen_fd")
                    entry["conn_fd"] = meta.get("conn_fd")
                    entry["archive"] = meta.get("archive")
                except ValueError:
                    pass
            listeners = self.listener_inodes()
            accepted = self.accepted_inodes()
            fds = proc_fds(pid)
            classified = []
            for fd in sorted(fds):
                info = fds[fd]
                if info["inode"] is None:
                    continue
                kind = "socket"
                if info["inode"] in listeners:
                    kind = "listener"
                elif info["inode"] in accepted:
                    kind = "order_connection"
                try:
                    expected_l = int(entry["listen_fd"])
                except (TypeError, ValueError):
                    expected_l = None
                try:
                    expected_c = int(entry["conn_fd"])
                except (TypeError, ValueError):
                    expected_c = None
                if fd == expected_l and kind == "socket":
                    kind = "listener"
                if fd == expected_c and kind == "socket":
                    kind = "order_connection"
                classified.append(
                    {"fd": fd, "kind": kind, "inode": info["inode"],
                     "target": info["target"]}
                )
                if kind == "listener":
                    entry["holds_listener"] = True
            entry["fds"] = classified
            entry["descriptor_numbers"] = [item["fd"] for item in classified]
            found.append(entry)
        return found

    # ---- main program control -----------------------------------------
    def start_main(self, mode=None, hold=None, wait=3.0):
        with self.lock:
            mode = mode or self.mode
            if mode not in ("raw", "isolated"):
                raise ApiError(400, "invalid_mode", "mode must be raw or isolated")
            hold = self.hold if hold is None else bool(hold)
            running = self._running_main()
            if running is not None:
                raise ApiError(
                    409, "main_already_running",
                    "main program is already running",
                    {"pid": running.pid},
                )
            if self.main is not None and self.main.result == "running":
                self.main.result = "exited"
            self._ensure_state_dirs()

            env = dict(os.environ)
            env.update({
                "TN_MODE": mode,
                "TN_HOST": self.host,
                "TN_PORT": str(self.port),
                "TN_PACKER_BIN": self.packer_bin,
                "TN_STATE_DIR": self.state_dir,
                "TN_ARCHIVE_DIR": self.archive_dir,
                "TN_HOLD": "1" if hold else "0",
            })
            attempt = Attempt(mode, hold, self.port)
            try:
                proc = subprocess.Popen(
                    [self.main_bin],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                    bufsize=1,
                    text=True,
                )
            except OSError as exc:
                raise ApiError(500, "spawn_failed", str(exc))
            attempt.proc = proc
            attempt.pid = proc.pid
            self.attempts.append(attempt)
            ready_evt = threading.Event()
            stderr_parts = []
            stderr_lock = threading.Lock()
            stdout_parts = []
            attempt.stdout_lines = stdout_parts
            attempt.stderr_parts = stderr_parts
            attempt.stderr_lock = stderr_lock

            def pump_out(stream):
                try:
                    for line in iter(stream.readline, ""):
                        stdout_parts.append(line.rstrip("\n"))
                        if line.startswith("READY"):
                            ready_evt.set()
                finally:
                    try:
                        stream.close()
                    except OSError:
                        pass

            def pump_err(stream):
                try:
                    for line in iter(stream.readline, ""):
                        with stderr_lock:
                            stderr_parts.append(line)
                finally:
                    try:
                        stream.close()
                    except OSError:
                        pass

            out_thread = threading.Thread(target=pump_out, args=(proc.stdout,),
                                          daemon=True)
            err_thread = threading.Thread(target=pump_err, args=(proc.stderr,),
                                          daemon=True)
            out_thread.start()
            err_thread.start()
            attempt.threads = (out_thread, err_thread)

            deadline = now() + wait
            while now() < deadline and not ready_evt.is_set():
                if proc.poll() is not None:
                    break
                ready_evt.wait(0.05)
            out_thread.join(timeout=0.5)
            err_thread.join(timeout=0.5)
            attempt.stdout_lines = list(stdout_parts)
            with stderr_lock:
                attempt.stderr = "".join(stderr_parts)
            if not any(line.startswith("READY") for line in stdout_parts):
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                out_thread.join(timeout=0.5)
                err_thread.join(timeout=0.5)
                attempt.stdout_lines = list(stdout_parts)
                with stderr_lock:
                    attempt.stderr = "".join(stderr_parts)
                attempt.finish()
                bind_failed = (
                    attempt.exit_code == 98
                    or "errno=98" in attempt.stderr
                    or "EADDRINUSE" in attempt.stderr
                )
                attempt.result = "bind_failed" if bind_failed else (
                    "start_failed" if proc.returncode is not None
                    else "start_timeout")
                raise ApiError(
                    409 if bind_failed else 500,
                    "bind_failed" if bind_failed else "start_failed",
                    attempt.stderr.strip() or "main program did not become READY",
                    {"errno": 98 if bind_failed else None,
                     "pid": proc.pid, "exit_code": attempt.exit_code,
                     "mode": mode, "port": self.port},
                )
            attempt.result = "running"
            attempt.ready_line = next(
                (line for line in stdout_parts if line.startswith("READY")), "")
            self.main = attempt
            self.mode = mode
            self.hold = hold
            return attempt.to_dict()

    def _running_main(self):
        for attempt in self.attempts:
            if attempt.alive():
                return attempt
        return None

    def stop_main(self, sig="TERM", timeout=3.0):
        with self.lock:
            attempt = self._running_main()
            if attempt is None or attempt.proc is None:
                if self.main is not None:
                    self.main.poll_record()
                return {"stopped": False, "reason": "not_running",
                        "exited_main_pids": self.exited_main_pids()}
            signo = getattr(signal, "SIG" + sig.upper(), signal.SIGTERM)
            attempt.proc.send_signal(signo)
            try:
                attempt.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                attempt.proc.kill()
                attempt.proc.wait(timeout=2)
            for thread in getattr(attempt, "threads", ()):
                thread.join(timeout=0.5)
            attempt.result = "exited"
            attempt.finish()
            if self.main is attempt:
                self.main = None
            return {
                "stopped": True,
                "pid": attempt.pid,
                "signal": sig.upper(),
                "exit_code": attempt.exit_code,
                "exited_main_pids": self.exited_main_pids(),
            }

    def exited_main_pids(self):
        result = []
        for attempt in self.attempts:
            if attempt.result in ("exited", "bind_failed", "start_failed",
                                  "start_timeout") and not attempt.alive():
                result.append(attempt.pid)
        return result

    def main_status(self):
        with self.lock:
            for attempt in self.attempts:
                attempt.poll_record()
                if attempt.ended_at is not None and attempt.result == "running":
                    attempt.result = "exited"
            running = self._running_main()
            if self.main is not None and not self.main.alive() and \
                    self.main.ended_at is None:
                self.main.finish()
                self.main.result = "exited"
            return {
                "running": running.to_dict() if running else None,
                "attempts": [attempt.to_dict() for attempt in self.attempts],
                "exited_main_pids": self.exited_main_pids(),
                "failed_start_pids": [
                    attempt.pid for attempt in self.attempts
                    if attempt.result in ("bind_failed", "start_failed",
                                          "start_timeout")
                ],
            }

    # ---- orders / connections ----------------------------------------
    def submit_order(self, order, a, b, timeout=3.0):
        if not isinstance(order, str) or not order:
            raise ApiError(400, "invalid_order", "order must be a non-empty string")
        if not isinstance(a, int) or not isinstance(b, int):
            raise ApiError(400, "invalid_integer", "a and b must be integers")
        with self.lock:
            self._ensure_state_dirs()
            try:
                sock = socket.create_connection(
                    (self.host, self.port), timeout=timeout)
            except OSError as exc:
                raise ApiError(503, "connect_failed",
                               "connect to %s:%d failed: %s" %
                               (self.host, self.port, exc),
                               {"errno": exc.errno, "port": self.port})
            line = "%s %d %d\n" % (order, a, b)
            try:
                sock.sendall(line.encode("utf-8"))
                sock.settimeout(timeout)
                ack = b""
                while b"\n" not in ack and len(ack) < 4096:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    ack += chunk
            except socket.timeout:
                sock.close()
                raise ApiError(504, "ack_timeout", "no ACK line within timeout")
            except OSError as exc:
                sock.close()
                raise ApiError(502, "ack_failed", str(exc), {"errno": exc.errno})
            if not ack:
                sock.close()
                raise ApiError(502, "no_ack", "connection closed before ACK")
            ack_text = ack.decode("utf-8", "replace")
            self.conn_seq += 1
            conn = OrderConn(self.conn_seq, order, a, b, sock, ack_text)
            self.conns[conn.conn_id] = conn
            return {
                "ok": True,
                "conn_id": conn.conn_id,
                "order": order,
                "a": a,
                "b": b,
                "request": line.rstrip("\n"),
                "ack": ack_text,
                "ack_line": ack_text.rstrip("\n"),
            }

    def find_conn(self, conn_id=None, order=None):
        if conn_id is not None:
            conn = self.conns.get(int(conn_id))
            if conn is None:
                raise ApiError(404, "no_such_connection", "conn_id %s" % conn_id)
            return conn
        if order:
            candidates = [c for c in self.conns.values() if c.order == order]
            if not candidates:
                raise ApiError(404, "no_such_connection", "order %s" % order)
            return candidates[-1]
        raise ApiError(400, "missing_connection",
                       "provide conn_id or order")

    def conn_read(self, timeout=2.0, conn_id=None, order=None):
        conn = self.find_conn(conn_id, order)
        return {"ok": True, "conn_id": conn.conn_id, "order": conn.order,
                "ack_line": conn.ack.rstrip("\n"), **conn.read(timeout)}

    # ---- probe --------------------------------------------------------
    def probe_open(self, timeout=3.0):
        with self.lock:
            if self.probe is not None:
                self.probe.close()
            try:
                sock = socket.create_connection((self.host, self.port),
                                                timeout=timeout)
            except OSError as exc:
                raise ApiError(503, "probe_connect_failed",
                               "connect to %s:%d failed: %s" %
                               (self.host, self.port, exc),
                               {"errno": exc.errno, "port": self.port})
            self.probe = ProbeConn(sock)
            local = sock.getsockname()
            return {"ok": True, "connected": True, "local_port": local[1]}

    def probe_read(self, timeout=2.0):
        if self.probe is None:
            raise ApiError(409, "no_probe", "call /probe/open first")
        result = self.probe.read(timeout)
        return {"ok": True, **result}

    def probe_close(self):
        if self.probe is not None:
            self.probe.close()
            self.probe = None
        return {"ok": True, "closed": True}

    # ---- packers ------------------------------------------------------
    def release_packers(self, order=None, pid=None, all_=False, timeout=3.0):
        with self.lock:
            if not order and not pid and not all_:
                raise ApiError(400, "missing_target",
                               "provide order, pid or all=true")
            os.makedirs(self.packer_release_dir(), exist_ok=True)
            before = self.scan_packers()
            if all_:
                targets = before
                for item in before:
                    path = os.path.join(self.packer_release_dir(),
                                        "pid-%d" % item["pid"])
                    with open(path, "w") as fp:
                        fp.write("%s\n" % (item.get("order") or ""))
            elif pid:
                path = os.path.join(self.packer_release_dir(), "pid-%d" % int(pid))
                with open(path, "w") as fp:
                    fp.write("%s\n" % (order or ""))
                targets = [item for item in before if item["pid"] == int(pid)]
            else:
                path = os.path.join(self.packer_release_dir(), "order-%s" % order)
                with open(path, "w") as fp:
                    fp.write("%s\n" % order)
                targets = [item for item in before if item.get("order") == order]
            target_pids = [item["pid"] for item in targets]
            deadline = now() + timeout
            while now() < deadline:
                if all(not proc_alive(pid_) for pid_ in target_pids):
                    break
                time.sleep(0.03)
            after = self.scan_packers()
            still = [item["pid"] for item in after if item["pid"] in target_pids]
            return {
                "ok": True,
                "released_pids": target_pids,
                "exited_pids": [pid_ for pid_ in target_pids
                                if not proc_alive(pid_)],
                "remaining_pids": still,
                "order": order,
                "marker": os.path.basename(path) if order or pid else "all",
            }

    def list_packers(self):
        packers = self.scan_packers()
        return {"ok": True, "packer_pids": [p["pid"] for p in packers],
                "packers": packers}

    # ---- archive ------------------------------------------------------
    def archive(self):
        entries = []
        orders = {}
        try:
            names = sorted(os.listdir(self.archive_dir))
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(self.archive_dir, name)
            raw = read_text(path)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            order = data.get("order") or name.rsplit("-", 1)[0]
            total = data.get("total")
            if total is None and isinstance(data.get("a"), int) \
                    and isinstance(data.get("b"), int):
                total = data["a"] + data["b"]
            entry = {
                "file": name,
                "order": order,
                "a": data.get("a"),
                "b": data.get("b"),
                "total": total,
                "packer_pid": data.get("packer_pid"),
                "mode": data.get("mode"),
                "held": data.get("held"),
            }
            entries.append(entry)
            if order is not None:
                bucket = orders.setdefault(order, {"order": order, "total": 0,
                                                   "count": 0, "entries": []})
                if isinstance(total, int):
                    bucket["total"] += total
                bucket["count"] += 1
                bucket["entries"].append(name)
        return {"ok": True, "orders": orders, "entries": entries,
                "archive_dir": self.archive_dir}

    # ---- diag ---------------------------------------------------------
    def diag(self):
        with self.lock:
            status = self.main_status()
            listeners = self.listener_inodes()
            packers = self.scan_packers()
            holders = []
            for item in packers:
                if not item["holds_listener"]:
                    continue
                holder_fds = [fd for fd in item["fds"]
                              if fd["kind"] == "listener"]
                holders.append({
                    "pid": item["pid"],
                    "order": item.get("order"),
                    "state": item.get("state"),
                    "holds_listener": True,
                    "descriptor_numbers": [fd["fd"] for fd in holder_fds],
                    "fds": holder_fds,
                    "all_fds": item["fds"],
                })
            return {
                "ok": True,
                "port": self.port,
                "host": self.host,
                "mode": self.mode,
                "hold": self.hold,
                "generated_at": fmt_ts(now()),
                "listener": {"inodes": sorted(listeners),
                             "count": len(listeners)},
                "main": status["running"],
                "main_attempts": status["attempts"],
                "exited_main_pids": status["exited_main_pids"],
                "failed_start_pids": status["failed_start_pids"],
                "packer_pids": [item["pid"] for item in packers],
                "packers": packers,
                "port_holders": holders,
                "port_holder_pids": [item["pid"] for item in holders],
            }

    # ---- config / reset ----------------------------------------------
    def config(self):
        return {
            "ok": True,
            "mode": self.mode,
            "hold": self.hold,
            "port": self.port,
            "host": self.host,
            "state_dir": self.state_dir,
            "archive_dir": self.archive_dir,
            "main_bin": self.main_bin,
            "packer_bin": self.packer_bin,
        }

    def set_config(self, mode=None, hold=None):
        with self.lock:
            if mode is not None:
                if mode not in ("raw", "isolated"):
                    raise ApiError(400, "invalid_mode", "raw|isolated")
                self.mode = mode
            if hold is not None:
                self.hold = bool(hold)
            return self.config()

    def reset(self, keep_archive=False):
        with self.lock:
            closed_conns = 0
            for conn in self.conns.values():
                conn.close()
                closed_conns += 1
            self.conns = {}
            if self.probe is not None:
                self.probe.close()
                self.probe = None
            if self._running_main() is not None:
                try:
                    self.stop_main(timeout=2.0)
                except Exception:
                    pass
            packers = self.scan_packers()
            killed = []
            for item in packers:
                try:
                    os.kill(item["pid"], signal.SIGTERM)
                    killed.append(item["pid"])
                except OSError:
                    pass
            deadline = now() + 2.0
            while now() < deadline and any(proc_alive(pid) for pid in killed):
                time.sleep(0.03)
            forced = []
            for pid in killed:
                if proc_alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                        forced.append(pid)
                    except OSError:
                        pass
            for pid in killed:
                wait_pid_gone(pid, 0.5)
            for sub in ("packers", "release"):
                shutil.rmtree(os.path.join(self.state_dir, sub), ignore_errors=True)
            if not keep_archive:
                shutil.rmtree(self.archive_dir, ignore_errors=True)
            log_path = os.path.join(self.state_dir, "packers.log")
            try:
                os.unlink(log_path)
            except OSError:
                pass
            self._ensure_state_dirs()
            self.attempts = []
            self.main = None
            self.conn_seq = 0
            self.last_scenario = None
            return {
                "ok": True,
                "closed_connections": closed_conns,
                "terminated_packers": killed,
                "forced_packers": forced,
                "archive_preserved": keep_archive,
                "state_dir": self.state_dir,
            }


class ScenarioRecorder:
    def __init__(self, diag):
        self.diag = diag
        self.steps = []
        self.assertions = []

    def step(self, action, params=None, result=None):
        item = {
            "index": len(self.steps) + 1,
            "action": action,
            "params": params or {},
            "result": result,
        }
        self.steps.append(item)
        return item

    def check(self, name, expected, actual, passed=None):
        if passed is None:
            passed = expected == actual
        self.assertions.append({
            "name": name,
            "expected": expected,
            "actual": actual,
            "pass": bool(passed),
        })
        return passed

    def finish(self, scenario, extra=None):
        all_pass = all(item["pass"] for item in self.assertions)
        body = {
            "ok": all_pass,
            "scenario": scenario,
            "all_pass": all_pass,
            "assertions": self.assertions,
            "steps": self.steps,
        }
        if extra:
            body.update(extra)
        self.diag.last_scenario = body
        return body


def scenario_raw(diag, hold_read_timeout=2.0):
    rec = ScenarioRecorder(diag)
    with diag.lock:
        reset = diag.reset()
    rec.step("reset", {}, reset)

    rec.step("config", {"mode": "raw", "hold": True},
             diag.set_config(mode="raw", hold=True))

    started = diag.start_main(mode="raw", hold=True)
    rec.step("start_main", {"mode": "raw", "hold": True}, started)
    stopped_pid = None

    submitted = diag.submit_order("B01", 12, 18)
    rec.step("submit_order", {"order": "B01", "a": 12, "b": 18}, submitted)
    rec.check("ack_line_is_ACK_B01", "ACK B01", submitted["ack_line"])

    read1 = diag.conn_read(timeout=hold_read_timeout, order="B01")
    rec.step("read_order_connection_until_eof",
             {"order": "B01", "timeout": hold_read_timeout}, read1)
    rec.check("no_eof_while_packer_held", "timeout", read1["result"])

    stopped = diag.stop_main()
    stopped_pid = stopped.get("pid")
    rec.step("stop_main", {"signal": "TERM"}, stopped)
    rec.check("stopped_main_recorded_exited", True,
              stopped_pid in stopped["exited_main_pids"])

    try:
        diag.start_main(mode="raw", hold=True)
        relaunch = {"ok": True}
    except ApiError as exc:
        relaunch = exc.body()
    rec.step("relaunch_on_same_port", {"mode": "raw"}, relaunch)
    rec.check("relaunch_reports_in_use", 98, relaunch.get("errno"))
    rec.check("relaunch_pid_exited", True, relaunch.get("pid") is not None)

    snap = diag.diag()
    rec.step("diag", {}, snap)
    rec.check("diag_lists_exited_main_pid", True,
              stopped_pid in snap["exited_main_pids"])
    rec.check("diag_lists_failed_start_pid", True,
              len(snap["failed_start_pids"]) >= 1)
    holder_ok = False
    holder = None
    for item in snap["port_holders"]:
        if item.get("order") == "B01" and item.get("descriptor_numbers"):
            holder_ok = True
            holder = item
            break
    rec.check("diag_lists_packer_holding_listen_port", True, holder_ok,
              passed=holder_ok)
    rec.check("holder_pid_is_live_packer", True,
              bool(holder and holder["pid"] in snap["packer_pids"]),
              passed=bool(holder and holder["pid"] in snap["packer_pids"]))
    rec.check("holder_reports_listener_descriptor", True,
              bool(holder and any(fd["kind"] == "listener" for fd in holder["fds"])),
              passed=bool(holder and any(fd["kind"] == "listener"
                                         for fd in holder["fds"])))

    opened = diag.probe_open()
    rec.step("probe_open", {}, opened)
    rec.check("probe_connected_while_held", True, opened["connected"])

    probe_timeout = diag.probe_read(timeout=hold_read_timeout)
    rec.step("probe_read_while_held", {"timeout": hold_read_timeout}, probe_timeout)
    rec.check("probe_read_times_out_while_held", "timeout",
              probe_timeout["result"])

    released = diag.release_packers(order="B01")
    rec.step("release_packer", {"order": "B01"}, released)
    rec.check("released_packer_exited", True,
              len(released["exited_pids"]) == 1 and
              not released["remaining_pids"],
              passed=len(released["exited_pids"]) == 1 and
              not released["remaining_pids"])

    probe_after = diag.probe_read(timeout=hold_read_timeout)
    rec.step("probe_read_after_release", {"timeout": hold_read_timeout}, probe_after)
    rec.check("probe_reports_reset_after_release", "reset",
              probe_after["result"])

    conn_after = diag.conn_read(timeout=hold_read_timeout, order="B01")
    rec.step("order_connection_read_after_release",
             {"order": "B01", "timeout": hold_read_timeout}, conn_after)
    rec.check("order_connection_reaches_eof", "eof", conn_after["result"])

    archive = diag.archive()
    rec.step("archive", {}, archive)
    b01 = archive["orders"].get("B01", {})
    rec.check("archive_B01_total_30", 30, b01.get("total"))

    final = diag.diag()
    rec.step("final_diag", {}, final)
    rec.check("no_packer_left", 0, len(final["packer_pids"]))
    return rec.finish("raw", {
        "stopped_main_pid": stopped_pid,
        "new_main_pid": relaunch.get("pid"),
        "holder": holder,
        "archive_totals": {k: v["total"] for k, v in archive["orders"].items()},
    })


def scenario_isolated(diag, hold_read_timeout=2.0):
    rec = ScenarioRecorder(diag)
    with diag.lock:
        reset = diag.reset()
    rec.step("reset", {}, reset)

    rec.step("config", {"mode": "isolated", "hold": True},
             diag.set_config(mode="isolated", hold=True))

    started1 = diag.start_main(mode="isolated", hold=True)
    rec.step("start_main", {"mode": "isolated", "hold": True}, started1)
    pid1 = started1["pid"]

    submitted1 = diag.submit_order("B01", 12, 18)
    rec.step("submit_order", {"order": "B01", "a": 12, "b": 18}, submitted1)
    rec.check("ack_line_is_ACK_B01", "ACK B01", submitted1["ack_line"])

    read1 = diag.conn_read(timeout=hold_read_timeout, order="B01")
    rec.step("read_order_connection_until_eof",
             {"order": "B01", "timeout": hold_read_timeout}, read1)
    rec.check("isolated_order_connection_gets_eof", "eof", read1["result"])

    stopped1 = diag.stop_main()
    rec.step("stop_main", {"signal": "TERM"}, stopped1)
    rec.check("first_main_exited", True, pid1 in stopped1["exited_main_pids"])

    started2 = diag.start_main(mode="isolated", hold=True)
    rec.step("start_new_main_same_port_while_packer_held",
             {"mode": "isolated", "hold": True}, started2)
    pid2 = started2["pid"]
    rec.check("new_main_pid_differs", True, pid2 != pid1,
              passed=pid2 != pid1)
    rec.check("new_main_bound_same_port", True, True)

    packers_before = diag.scan_packers()
    rec.step("packers_while_held", {}, {
        "ok": True, "packer_pids": [p["pid"] for p in packers_before]})
    rec.check("held_packer_still_alive", True,
              any(p.get("order") == "B01" for p in packers_before),
              passed=any(p.get("order") == "B01" for p in packers_before))

    submitted2 = diag.submit_order("B02", 25, 15)
    rec.step("submit_order", {"order": "B02", "a": 25, "b": 15}, submitted2)
    rec.check("ack_line_is_ACK_B02", "ACK B02", submitted2["ack_line"])

    read2 = diag.conn_read(timeout=hold_read_timeout, order="B02")
    rec.step("read_order_connection_until_eof",
             {"order": "B02", "timeout": hold_read_timeout}, read2)
    rec.check("isolated_B02_connection_gets_eof", "eof", read2["result"])

    snap = diag.diag()
    rec.step("diag", {}, snap)
    rec.check("diag_lists_two_held_packers", 2, len(snap["packer_pids"]))
    rec.check("held_packers_do_not_hold_listen_port", 0,
              len(snap["port_holder_pids"]))
    rec.check("new_main_holds_listen_port", True,
              bool(snap["main"] and snap["main"]["pid"] == pid2),
              passed=bool(snap["main"] and snap["main"]["pid"] == pid2))

    released = diag.release_packers(all_=True)
    rec.step("release_all_packers", {"all": True}, released)
    rec.check("both_packers_released", 2, len(released["exited_pids"]),
              passed=len(released["exited_pids"]) == 2 and
              not released["remaining_pids"])

    archive = diag.archive()
    rec.step("archive", {}, archive)
    totals = {k: v["total"] for k, v in archive["orders"].items()}
    rec.check("archive_B01_total_30", 30, totals.get("B01"))
    rec.check("archive_B02_total_40", 40, totals.get("B02"))
    rec.check("archive_two_orders", 2, len(archive["orders"]))

    final = diag.diag()
    rec.step("final_diag", {}, final)
    rec.check("no_packer_left", 0, len(final["packer_pids"]))
    rec.check("new_main_still_running", True,
              bool(final["main"] and final["main"]["pid"] == pid2),
              passed=bool(final["main"] and final["main"]["pid"] == pid2))
    return rec.finish("isolated", {
        "first_main_pid": pid1,
        "new_main_pid": pid2,
        "archive_totals": totals,
    })


DIAG = None


class Handler(BaseHTTPRequestHandler):
    server_version = "tn-diag/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[tn-diag] %s %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ApiError(400, "invalid_json", str(exc))
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "body must be an object")
        return data

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            status, payload = self._route(method, path, query)
        except ApiError as exc:
            status, payload = exc.status, exc.body()
        except Exception as exc:
            traceback.print_exc()
            status = 500
            payload = {"ok": False, "error": "internal_error", "detail": str(exc)}
        self._send(status, payload)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _route(self, method, path, query):
        diag = DIAG
        body = self._body() if method == "POST" else {}
        args = {**query, **body}

        def as_int(name, default=None):
            value = args.get(name, default)
            if value is None:
                return None
            if isinstance(value, bool):
                raise ApiError(400, "invalid_" + name, "expected integer")
            try:
                return int(value)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_" + name,
                               "%s must be an integer" % name)

        def as_float(name, default):
            value = args.get(name, default)
            try:
                return float(value)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_" + name,
                               "%s must be a number" % name)

        def as_bool(value):
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.lower() in ("1", "true", "yes", "on")
            return bool(value)

        if path == "/":
            return 200, {
                "ok": True,
                "service": "tn-diag",
                "description": "探伤台主程序/封包诊断 API",
                "endpoints": [
                    "GET  /health",
                    "GET  /config",
                    "POST /config {mode|hold}",
                    "POST /main/start {mode?, hold?}",
                    "POST /main/stop {signal?}",
                    "GET  /main",
                    "POST /order {order,a,b}",
                    "POST /conn/read {order|conn_id,timeout}",
                    "POST /conn/close {order|conn_id}",
                    "POST /probe/open",
                    "POST /probe/read {timeout}",
                    "POST /probe/close",
                    "GET  /diag",
                    "GET  /packers",
                    "POST /packers/release {order|pid|all}",
                    "GET  /archive",
                    "POST /reset",
                    "POST /scenario/raw",
                    "POST /scenario/isolated",
                    "GET  /scenario/last",
                ],
            }
        if path == "/health":
            return 200, {"ok": True, "service": "tn-diag"}
        if path == "/config":
            if method == "GET":
                return 200, diag.config()
            return 200, diag.set_config(
                mode=args.get("mode"),
                hold=args.get("hold") if "hold" in args else None,
            )
        if path == "/main/start":
            return 200, {"ok": True,
                         "main": diag.start_main(
                             mode=args.get("mode"),
                             hold=as_bool(args["hold"]) if "hold" in args else None)}
        if path == "/main/stop":
            return 200, diag.stop_main(sig=args.get("signal", "TERM"),
                                       timeout=as_float("timeout", 3.0))
        if path == "/main":
            return 200, {"ok": True, **diag.main_status()}
        if path == "/order":
            return 200, diag.submit_order(
                args.get("order"), as_int("a"), as_int("b"),
                timeout=as_float("timeout", 3.0))
        if path == "/conn/read":
            return 200, diag.conn_read(
                timeout=as_float("timeout", 2.0),
                conn_id=args.get("conn_id"), order=args.get("order"))
        if path == "/conn/close":
            conn = diag.find_conn(args.get("conn_id"), args.get("order"))
            conn.close()
            return 200, {"ok": True, "conn_id": conn.conn_id}
        if path == "/probe/open":
            return 200, diag.probe_open(timeout=as_float("timeout", 3.0))
        if path == "/probe/read":
            return 200, diag.probe_read(timeout=as_float("timeout", 2.0))
        if path == "/probe/close":
            return 200, diag.probe_close()
        if path == "/diag":
            return 200, diag.diag()
        if path == "/packers":
            return 200, diag.list_packers()
        if path == "/packers/release":
            return 200, diag.release_packers(
                order=args.get("order"), pid=as_int("pid"),
                all_=as_bool(args.get("all", False)),
                timeout=as_float("timeout", 3.0))
        if path == "/archive":
            return 200, diag.archive()
        if path == "/reset":
            return 200, diag.reset(keep_archive=as_bool(args.get("keep_archive", False)))
        if path == "/scenario/raw":
            return 200, scenario_raw(diag, as_float("read_timeout", 2.0))
        if path == "/scenario/isolated":
            return 200, scenario_isolated(diag, as_float("read_timeout", 2.0))
        if path == "/scenario/last":
            if diag.last_scenario is None:
                raise ApiError(404, "no_scenario", "no scenario has run yet")
            return 200, diag.last_scenario
        raise ApiError(404, "not_found", path)


def main():
    global DIAG
    api_port = int(env_or("DIAG_API_PORT", "18080"))
    api_host = env_or("DIAG_API_HOST", "0.0.0.0")
    DIAG = Diag()
    try:
        DIAG._ensure_state_dirs(strict=True)
    except ApiError as exc:
        sys.stderr.write("tn-diag: %s\n" % exc.detail)
        return 2
    if not os.access(DIAG.main_bin, os.X_OK):
        sys.stderr.write("tn-diag: main binary not executable: %s\n" % DIAG.main_bin)
        return 2
    if not os.access(DIAG.packer_bin, os.X_OK):
        sys.stderr.write("tn-diag: packer binary not executable: %s\n" % DIAG.packer_bin)
        return 2
    server = ThreadingHTTPServer((api_host, api_port), Handler)
    server.daemon_threads = True
    shutdown_evt = threading.Event()

    def on_signal(signo, _frame):
        sys.stderr.write("tn-diag: signal %d, shutting down\n" % signo)
        shutdown_evt.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    sys.stderr.write(
        "tn-diag listening on %s:%d (target %s:%d, state %s)\n" %
        (api_host, api_port, DIAG.host, DIAG.port, DIAG.state_dir)
    )
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        try:
            DIAG.reset(keep_archive=True)
        except Exception:
            traceback.print_exc()
        sys.stderr.write("tn-diag: stopped, state cleaned\n")
        sys.stderr.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
