"""Tests for the host networking gateway (net.*) and cgroup-aware host info."""
from __future__ import annotations

import http.client
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aisb.core import hostinfo
from aisb.net import NetProxy, host_allowed, is_private_address
from tests.base import TempHomeCase


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # pragma: no cover
        return

    def do_GET(self):  # noqa: N802
        body = b"hello-from-upstream:" + self.path.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("X-Upstream", "1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n)
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Upstream:
    def __enter__(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        return False


class TestHostInfo(unittest.TestCase):
    def test_cgroup_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "memory.max").write_text("536870912\n")
            (root / "cpu.max").write_text("150000 100000\n")
            self.assertEqual(hostinfo.cgroup_memory_limit_mb(root=root), 512)
            self.assertAlmostEqual(hostinfo.cgroup_cpu_quota(root=root), 1.5)
            (root / "memory.max").write_text("max\n")
            (root / "cpu.max").write_text("max 100000\n")
            self.assertIsNone(hostinfo.cgroup_memory_limit_mb(root=root))
            self.assertIsNone(hostinfo.cgroup_cpu_quota(root=root))

    def test_cgroup_v1_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "memory"
            mem.mkdir()
            (mem / "memory.limit_in_bytes").write_text(str(2 * 1024 ** 3))
            (root / "cpu").mkdir()
            (root / "cpu" / "cpu.cfs_quota_us").write_text("300000")
            (root / "cpu" / "cpu.cfs_period_us").write_text("100000")
            self.assertEqual(hostinfo.cgroup_memory_limit_mb(root=root), 2048)
            self.assertAlmostEqual(hostinfo.cgroup_cpu_quota(root=root), 3.0)
            (mem / "memory.limit_in_bytes").write_text(str(1 << 62))
            self.assertIsNone(hostinfo.cgroup_memory_limit_mb(root=root))

    def test_emulator_suggestions(self):
        self.assertEqual(hostinfo.suggest_emulator_memory(4096), 1024)
        self.assertEqual(hostinfo.suggest_emulator_memory(6144), 1536)
        self.assertEqual(hostinfo.suggest_emulator_memory(16384), 2048)
        self.assertEqual(hostinfo.suggest_emulator_memory(None), 1536)
        self.assertEqual(hostinfo.suggest_emulator_cores(1, 1024), 1)
        self.assertEqual(hostinfo.suggest_emulator_cores(2, 1024), 2)
        self.assertEqual(hostinfo.suggest_emulator_cores(8, 2048), 4)
        self.assertEqual(hostinfo.suggest_emulator_cores(4, 2048), 3)

    def test_host_info_shape(self):
        info = hostinfo.host_info()
        for key in ("platform", "arch", "kernel", "cpu_count", "memory_mb", "container", "cloud", "kvm"):
            self.assertIn(key, info)
        self.assertGreaterEqual(info["cpu_count"], 1)
        self.assertIsInstance(info["container"], dict)


class TestPolicy(unittest.TestCase):
    def test_private_detection(self):
        self.assertTrue(is_private_address("127.0.0.1"))
        self.assertTrue(is_private_address("10.0.0.5"))
        self.assertTrue(is_private_address("169.254.1.1"))
        self.assertTrue(is_private_address("::1"))
        self.assertFalse(is_private_address("93.184.216.34"))

    def test_allow_hosts(self):
        self.assertTrue(host_allowed("example.com", allow_hosts=[], block_private=False))
        self.assertTrue(host_allowed("api.example.com", allow_hosts=["example.com"], block_private=False))
        self.assertTrue(host_allowed("example.com", allow_hosts=["*.example.com"], block_private=False))
        self.assertFalse(host_allowed("evil-example.com", allow_hosts=["example.com"], block_private=False))
        self.assertFalse(host_allowed("localhost", block_private=True))
        self.assertFalse(host_allowed("127.0.0.1", block_private=True))
        self.assertTrue(host_allowed("127.0.0.1", block_private=False))
        self.assertTrue(host_allowed("127.0.0.1", allow_hosts=["127.0.0.1"], block_private=False))


class TestNetProxy(unittest.TestCase):
    def setUp(self):
        self.proxy = NetProxy(host="127.0.0.1", port=0, allow_hosts=["127.0.0.1"], block_private=False)

    def tearDown(self):
        self.proxy.stop()

    def test_http_forward_and_policy(self):
        with _Upstream() as up:
            st = self.proxy.start()
            self.assertTrue(st["running"])
            self.assertEqual(st["url"], f"http://127.0.0.1:{self.proxy.port}")
            conn = http.client.HTTPConnection("127.0.0.1", self.proxy.port, timeout=5)
            conn.request("GET", f"http://127.0.0.1:{up.port}/hello")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertIn(b"hello-from-upstream:/hello", body)
            self.assertEqual(resp.getheader("X-Upstream"), "1")
            conn.close()
            self.assertGreaterEqual(self.proxy.stats["requests"], 1)
            self.assertGreater(self.proxy.stats["bytes_out"], 0)
            env = self.proxy.env()
            self.assertEqual(env["HTTP_PROXY"], st["url"])
            self.assertEqual(env["HTTPS_PROXY"], st["url"])
            self.proxy.stop()
            self.assertFalse(self.proxy.running)

    def test_denies_private_when_blocked(self):
        p = NetProxy(host="127.0.0.1", port=0, allow_hosts=[], block_private=True)
        st = p.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", st["port"], timeout=5)
            conn.request("GET", "http://127.0.0.1:9/x")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
            conn.close()
            # CONNECT to a public-looking name that is not in allow list is denied too
            s = socket.create_connection(("127.0.0.1", st["port"]), timeout=5)
            try:
                s.sendall(b"CONNECT localhost:443 HTTP/1.1\r\nHost: localhost:443\r\n\r\n")
                data = s.recv(128)
            finally:
                s.close()
            self.assertIn(b"403", data)
            self.assertGreaterEqual(p.stats["denied"], 2)
        finally:
            p.stop()


class TestNetTools(TempHomeCase):
    def test_status_and_proxy_lifecycle(self):
        data = self.call("net.status", {})
        self.assertIn("host", data)
        self.assertIn("proxy", data)
        self.assertFalse(data["proxy"]["running"])
        self.assertEqual(data["endpoints"]["android_emulator"].split(" ")[0], "10.0.2.2")

        started = self.call("net.proxy_start", {})
        self.assertTrue(started["running"])
        self.assertTrue(started["url"].startswith("http://127.0.0.1:"))
        self.assertEqual(started["env"]["HTTP_PROXY"], started["url"])
        again = self.call("net.proxy_start", {})
        self.assertEqual(again["url"], started["url"])
        stopped = self.call("net.proxy_stop", {})
        self.assertFalse(stopped["running"])

    def test_fetch_local_and_policy(self):
        with _Upstream() as up:
            url = f"http://127.0.0.1:{up.port}/data"
            err = self.err("net.fetch", {"url": url})
            self.assertEqual(err["code"], "E_POLICY_DENIED")
            res = self.call("net.fetch", {"url": url, "allow_private": True})
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], 200)
            self.assertIn("hello-from-upstream:/data", res["text"])
            self.assertIn("elapsed_ms", res)
            posted = self.call("net.fetch", {"url": url, "method": "POST", "body": '{"a":1}', "allow_private": True})
            self.assertEqual(posted["status"], 201)
            self.assertIn('{"a":1}', posted["text"])
            err = self.err("net.fetch", {"url": "ftp://example.com/x"})
            self.assertEqual(err["code"], "E_INVALID_INPUT")

    def test_exec_proxy_flag_injects_env(self):
        sb = self.new_linux("net-linux")
        r = self.call("sandbox.exec", {"sandbox_id": sb["id"], "cmd": 'printf "%s" "$HTTP_PROXY"'})
        self.assertEqual(r["stdout"], "")
        r = self.call("sandbox.exec", {"sandbox_id": sb["id"], "cmd": 'printf "%s" "$HTTP_PROXY"', "proxy": True})
        self.assertTrue(r["stdout"].startswith("http://127.0.0.1:"), r)
        self.assertTrue(self.ctx.net.proxy_running)

    def test_system_host_tool(self):
        data = self.call("system.host", {})
        self.assertIn("cpu_count", data["host"])
        self.assertIn("memory_mb", data["host"])
        rep = self.call("system.doctor", {})
        self.assertIn("resources", rep["host"])
        self.assertIn("memory_mb", rep["host"]["resources"])


class TestProcFastPath(unittest.TestCase):
    def test_run_process_and_missing_binary(self):
        from aisb.runtimes.proc import run_process

        r = run_process(["sh", "-c", "echo hi; echo err >&2; exit 3"], timeout=10)
        self.assertEqual(r["exit_code"], 3)
        self.assertEqual(r["stdout"].strip(), "hi")
        self.assertEqual(r["stderr"].strip(), "err")
        with self.assertRaises(FileNotFoundError):
            run_process(["definitely-not-a-real-binary-xyz"], timeout=5)
        # timeout still kills the whole process group
        r = run_process(["sh", "-c", "sleep 30"], timeout=0.4)
        self.assertTrue(r["timed_out"])
        # argv as absolute path works too
        r = run_process(["/bin/sh", "-c", "echo abs"], timeout=5)
        self.assertEqual(r["stdout"].strip(), "abs")


if __name__ == "__main__":
    unittest.main()
