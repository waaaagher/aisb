"""Self-description, MCP, HTTP and CLI contracts."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from aisb import __version__
from aisb.api.http_server import make_server
from aisb.api.manifest import REPO_ROOT_PATH
from aisb.api.mcp_server import handle_message
from aisb.api.tools import TOOLS, call_tool

from . import fixtures
from .base import TempHomeCase


class TestManifestAndSource(TempHomeCase):
    def test_manifest_is_complete_and_source_pointers_resolve(self):
        m = self.call("system.manifest", {})
        self.assertEqual(m["name"], "aisb")
        self.assertEqual(m["version"], __version__)
        self.assertEqual(m["tools_count"], len(TOOLS))
        self.assertEqual(len(m["tools"]), len(TOOLS))
        paths = {f["path"]: f for f in m["source_map"]}
        self.assertIn("aisb/api/tools.py", paths)
        self.assertIn("aisb/runtimes/linux.py", paths)
        self.assertIn("aisb/memory/store.py", paths)
        self.assertIn("pyproject.toml", paths)
        for t in m["tools"]:
            src = t["source"]
            self.assertTrue(src["file"], t["name"])
            self.assertIn(src["file"], paths, f"source of {t['name']} missing from source_map")
            with open(REPO_ROOT_PATH / src["file"], "r", encoding="utf-8") as f:
                total = len(f.read().splitlines())
            self.assertGreaterEqual(src["line"], 1, t["name"])
            self.assertLessEqual(src["end_line"], total, t["name"])
            self.assertIn("input_schema", t)
            self.assertEqual(t["input_schema"].get("type"), "object")
        self.assertIn("runtimes", m)
        self.assertIn("workflows", m)
        self.assertTrue(m["workflows"])
        self.assertEqual(m["license"], "MIT")

    def test_source_tree_and_read_source(self):
        tree = self.call("system.source_tree", {"prefix": "aisb/runtimes/"})
        names = [f["path"] for f in tree["files"]]
        self.assertIn("aisb/runtimes/windows.py", names)
        self.assertTrue(all(n.startswith("aisb/runtimes/") for n in names))
        win = next(f for f in tree["files"] if f["path"] == "aisb/runtimes/windows.py")
        self.assertIsNotNone(win["sha256"])
        self.assertTrue(any(s["name"] == "WindowsRuntime" for s in win["symbols"]))
        r = self.call("system.read_source", {"path": "aisb/__init__.py"})
        self.assertIn("__version__", r["content"])
        self.assertEqual(r["language"], "python")
        r2 = self.call("system.read_source", {"path": "aisb/api/tools.py", "start": 1, "end": 5, "max_lines": 5})
        self.assertEqual(r2["start"], 1)
        self.assertEqual(r2["end"], 5)
        self.assertEqual(len(r2["content"].splitlines()), 5)
        self.assertTrue(r2["truncated"])
        self.assertEqual(r2["next"]["start"], 6)

    def test_read_source_restrictions(self):
        for bad in ("/etc/passwd", "../etc/passwd", "aisb/../../etc/passwd", ".git/config", "aisb/__pycache__/x.pyc"):
            e = self.err("system.read_source", {"path": bad})
            self.assertEqual(e["code"], "E_INVALID_INPUT", bad)
        e = self.err("system.read_source", {"path": "aisb/does_not_exist.py"})
        self.assertEqual(e["code"], "E_NOT_FOUND")
        e = self.err("system.read_source", {"path": "aisb/__init__.py", "start": 99999})
        self.assertEqual(e["code"], "E_INVALID_INPUT")

    def test_tool_listing_and_unknown_tool(self):
        t = self.call("system.tools", {})
        self.assertEqual(t["count"], len(TOOLS))
        groups = {x["name"]: x for x in t["tools"]}
        self.assertIn("pkg.install_b64", groups)
        self.assertEqual(groups["pkg.install_b64"]["group"], "package")
        full = self.call("system.tools", {"group": "memory", "full": True})
        self.assertTrue(all(x["group"] == "memory" for x in full["tools"]))
        self.assertTrue(all("input_schema" in x for x in full["tools"]))
        e = self.err("system.read_sourc", {"path": "README.md"})
        self.assertEqual(e["code"], "E_UNKNOWN_TOOL")
        self.assertIn("system.read_source", e["hint"])

    def test_call_tool_validation(self):
        e = self.err("sandbox.exec", {})
        self.assertEqual(e["code"], "E_INVALID_INPUT")
        self.assertIn("missing required field", e["message"])
        e2 = self.err("sandbox.exec", {"sandbox_id": "sb_x", "cmd": 123})
        self.assertEqual(e2["code"], "E_INVALID_INPUT")
        e3 = self.err("memory.search", {"query": "x", "mode": "bogus"})
        self.assertEqual(e3["code"], "E_INVALID_INPUT")
        self.assertIn("must be one of", e3["message"].lower())


class TestMcp(TempHomeCase):
    def _mcp(self, method, params=None, msg_id=1):
        return handle_message(self.ctx, {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}})

    def test_initialize_and_capabilities(self):
        r = self._mcp("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(r["result"]["serverInfo"]["name"], "aisb")
        caps = r["result"]["capabilities"]
        self.assertIn("tools", caps)
        self.assertIn("resources", caps)
        self.assertIn("prompts", caps)
        self.assertIn("aisb", r["result"]["instructions"])
        # notification gets no response
        self.assertIsNone(handle_message(self.ctx, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self._mcp("ping")["result"], {})
        self.assertEqual(self._mcp("unknown/method")["error"]["code"], -32601)

    def test_tools_list_and_call(self):
        tl = self._mcp("tools/list")
        tools = tl["result"]["tools"]
        self.assertEqual(len(tools), len(TOOLS))
        for t in tools:
            self.assertIn("inputSchema", t)
            self.assertIn("annotations", t)
        spec = next(t for t in tools if t["name"] == "memory.put")
        self.assertTrue(spec["annotations"]["destructiveHint"])
        call = self._mcp("tools/call", {"name": "memory.put", "arguments": {"content": "MCP 写入的记忆", "tags": ["mcp"]}})
        self.assertFalse(call["result"]["isError"])
        env = json.loads(call["result"]["content"][0]["text"])
        self.assertTrue(env["ok"])
        self.assertEqual(env["tool"], "memory.put")
        search = self._mcp("tools/call", {"name": "memory.search", "arguments": {"query": "MCP 写入"}})
        env2 = json.loads(search["result"]["content"][0]["text"])
        self.assertEqual(env2["data"]["count"], 1)
        # tool error is an MCP result with isError=true, not a protocol error
        bad = self._mcp("tools/call", {"name": "pkg.launch", "arguments": {"sandbox_id": "sb_nope", "name": "x"}})
        self.assertTrue(bad["result"]["isError"])
        err_env = json.loads(bad["result"]["content"][0]["text"])
        self.assertEqual(err_env["error"]["code"], "E_NOT_FOUND")
        # missing name is a protocol error
        self.assertEqual(self._mcp("tools/call", {"arguments": {}})["error"]["code"], -32602)

    def test_resources_and_prompts(self):
        rl = self._mcp("resources/list")["result"]["resources"]
        uris = {r["uri"] for r in rl}
        self.assertIn("aisb://manifest", uris)
        self.assertIn("aisb://source/tree", uris)
        rr = self._mcp("resources/read", {"uri": "aisb://manifest"})["result"]["contents"][0]
        self.assertEqual(rr["mimeType"], "application/json")
        self.assertEqual(json.loads(rr["text"])["name"], "aisb")
        rr2 = self._mcp("resources/read", {"uri": "aisb://source/aisb/__init__.py"})["result"]["contents"][0]
        self.assertIn("__version__", rr2["text"])
        bad = self._mcp("resources/read", {"uri": "aisb://source/../etc/passwd"})
        self.assertIn("error", bad)
        pl = self._mcp("prompts/list")["result"]["prompts"]
        self.assertTrue(any(p["name"] == "aisb-quickstart" for p in pl))
        pg = self._mcp("prompts/get", {"name": "aisb-quickstart", "arguments": {"goal": "install an APK"}})["result"]
        self.assertIn("install an APK", pg["messages"][0]["content"]["text"])
        self.assertEqual(self._mcp("prompts/get", {"name": "nope"})["error"]["code"], -32602)

    def test_stdio_subprocess_roundtrip(self):
        env = dict(os.environ, AISB_HOME=self.home, PYTHONPATH=str(REPO_ROOT_PATH))
        proc = subprocess.Popen([sys.executable, "-m", "aisb", "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(REPO_ROOT_PATH))
        try:
            msgs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "system.info", "arguments": {}}},
            ]
            payload = "".join(json.dumps(m) + "\n" for m in msgs)
            out, errout = proc.communicate(payload, timeout=20)
            lines = [json.loads(l) for l in out.strip().splitlines() if l.strip()]
            self.assertEqual(len(lines), 3, (out, errout))
            self.assertEqual(lines[0]["id"], 1)
            self.assertGreaterEqual(len(lines[1]["result"]["tools"]), 40)
            env3 = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertTrue(env3["ok"])
            self.assertEqual(env3["data"]["name"], "aisb")
            self.assertEqual(errout.strip(), "", "server must not write logs to stdout/stderr on success")
        finally:
            if proc.poll() is None:
                proc.kill()


class TestHttp(TempHomeCase):
    def setUp(self):
        super().setUp()
        self.srv = make_server(self.ctx, "127.0.0.1", 0)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def _req(self, method: str, path: str, body=None, headers=None, expect_status=200):
        data = None
        h = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.status
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read()
            ctype = exc.headers.get("Content-Type", "")
        self.assertEqual(status, expect_status, raw[:300])
        return json.loads(raw.decode("utf-8")) if "json" in ctype else raw.decode("utf-8")

    def test_health_manifest_and_tools(self):
        h = self._req("GET", "/health")
        self.assertTrue(h["ok"])
        self.assertEqual(h["version"], __version__)
        m = self._req("GET", "/ai/manifest?source_map=0")
        self.assertEqual(m["name"], "aisb")
        self.assertNotIn("source_map", m)
        self.assertEqual(m["tools_count"], len(TOOLS))
        tl = self._req("GET", "/ai/tools?group=package")
        self.assertTrue(all(t["group"] == "package" for t in tl["tools"]))
        oa = self._req("GET", "/openapi.json")
        self.assertEqual(oa["openapi"], "3.1.0")
        self.assertIn("/ai/call", oa["paths"])
        self.assertIn("pkg.install_b64", oa["x-aisb-tools"])
        html = self._req("GET", "/")
        self.assertIn("aisb", html)
        self.assertIn("pkg.install", html)

    def test_ai_call_flow(self):
        r = self._req("POST", "/ai/call", {"tool": "system.info", "arguments": {}})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["name"], "aisb")
        sid = self._req("POST", "/ai/call", {"tool": "sandbox.create", "arguments": {"runtime": "linux", "name": "http"}})["data"]["id"]
        ex = self._req("POST", "/ai/call", {"tool": "sandbox.exec", "arguments": {"sandbox_id": sid, "cmd": "echo http-ok"}})
        self.assertTrue(ex["ok"])
        self.assertIn("http-ok", ex["data"]["stdout"])
        # install via base64 over HTTP (copy-paste path)
        raw = fixtures.make_tgz("1.0")
        inst = self._req("POST", "/ai/call", {"tool": "pkg.install_b64", "arguments": {"sandbox_id": sid, "data_b64": fixtures.b64(raw), "filename": "aisb-demo-1.0.tar.gz", "name": "aisb-demo", "version": "1.0"}})
        self.assertTrue(inst["ok"], inst)
        self.assertTrue(inst["data"]["runnable"])
        ln = self._req("POST", "/ai/call", {"tool": "pkg.launch", "arguments": {"sandbox_id": sid, "name": "aisb-demo"}})
        self.assertIn("v1.0", ln["data"]["stdout"])
        # tool-level error stays HTTP 200 with ok:false
        bad = self._req("POST", "/ai/call", {"tool": "pkg.launch", "arguments": {"sandbox_id": sid, "name": "ghost"}})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "E_NOT_FOUND")
        # malformed requests
        e = self._req("POST", "/ai/call", {"arguments": {}}, expect_status=422)
        self.assertEqual(e["error"]["code"], "E_INVALID_INPUT")
        nf = self._req("GET", "/nope", expect_status=404)
        self.assertEqual(nf["error"]["code"], "E_NOT_FOUND")

    def test_source_endpoints(self):
        t = self._req("GET", "/source/tree?prefix=aisb/memory/")
        self.assertTrue(any(f["path"] == "aisb/memory/store.py" for f in t["files"]))
        r = self._req("GET", "/source/aisb/__init__.py")
        self.assertTrue(r["ok"])
        self.assertIn("__version__", r["data"]["content"])
        e = self._req("GET", "/source/../etc/passwd", expect_status=400)
        self.assertEqual(e["error"]["code"], "E_INVALID_INPUT")

    def test_bearer_token(self):
        self.ctx.cfg.data["http_token"] = "s3cret"
        self._req("GET", "/health")  # exempt
        e = self._req("GET", "/ai/tools", expect_status=401)
        self.assertEqual(e["error"]["code"], "E_UNAUTHORIZED")
        self._req("POST", "/ai/call", {"tool": "system.info", "arguments": {}}, expect_status=401)
        ok = self._req("GET", "/ai/tools", headers={"Authorization": "Bearer s3cret"})
        self.assertGreater(ok["count"], 0)
        ok2 = self._req("POST", "/ai/call", {"tool": "system.info", "arguments": {}}, headers={"Authorization": "Bearer s3cret"})
        self.assertTrue(ok2["ok"])
        bad = self._req("GET", "/ai/tools", headers={"Authorization": "Bearer wrong"}, expect_status=401)


class TestCli(TempHomeCase):
    def _cli(self, *args, stdin=None, expect=0):
        env = dict(os.environ, AISB_HOME=self.home, PYTHONPATH=str(REPO_ROOT_PATH))
        r = subprocess.run([sys.executable, "-m", "aisb", "--compact", *args], input=stdin, capture_output=True, text=True, env=env, cwd=str(REPO_ROOT_PATH), timeout=60)
        self.assertEqual(r.returncode, expect, f"args={args} stdout={r.stdout[:500]} stderr={r.stderr[:500]}")
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def test_cli_end_to_end(self):
        v = self._cli("version")
        self.assertEqual(v["version"], __version__)
        sb = self._cli("sb", "create", "--runtime", "linux", "--name", "cli")
        self.assertTrue(sb["ok"])
        sid = sb["data"]["id"]
        r = self._cli("exec", sid, "-c", "echo cli-ok")
        self.assertIn("cli-ok", r["data"]["stdout"])
        # package installed from base64 piped over stdin
        raw = fixtures.make_tgz("1.0", bin_name="clitool")
        b64 = fixtures.b64(raw)
        p = self._cli("pkg", "install-b64", sid, "-", "--filename", "clitool-1.0.tar.gz", "--name", "clitool", "--version", "1.0", stdin=b64)
        self.assertTrue(p["ok"])
        self.assertEqual(p["data"]["action"], "install")
        ln = self._cli("pkg", "launch", sid, "clitool")
        self.assertIn("clitool v1.0", ln["data"]["stdout"])
        lst = self._cli("pkg", "list", sid)
        self.assertEqual(lst["data"]["count"], 1)
        # memory
        mp = self._cli("mem", "put", "CLI 记忆：用户喜欢乌龙茶", "--tags", "drink,pref")
        self.assertTrue(mp["ok"])
        ms = self._cli("mem", "search", "乌龙茶")
        self.assertEqual(ms["data"]["count"], 1)
        ctx = self._cli("mem", "context", "喜欢什么茶", "--budget", "200")
        self.assertIn("乌龙茶", ctx["data"]["text"])
        # error path exits non-zero with structured error
        bad = self._cli("pkg", "inspect", sid, "ghost", expect=1)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "E_NOT_FOUND")
        bad2 = self._cli("sb", "create", "--runtime", "plan9", expect=2)
        self.assertEqual(bad2, {})

    def test_manifest_cli(self):
        m = self._cli("manifest", "--no-source")
        self.assertEqual(m["data"]["name"], "aisb")
        self.assertNotIn("source_map", m["data"])
        t = self._cli("tools", "--group", "system")
        self.assertTrue(all(x["group"] == "system" for x in t["data"]["tools"]))
        d = self._cli("doctor", "--brief")
        self.assertIn("runtimes", d["data"])


if __name__ == "__main__":
    unittest.main()
