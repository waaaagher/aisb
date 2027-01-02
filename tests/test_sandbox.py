"""Sandbox lifecycle, exec isolation, workspace files, snapshots, rootfs backend."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from aisb.runtimes.linux import _unshare_ok

from .base import TempHomeCase

_PID_NS = _unshare_ok(("--pid", "--fork", "--ipc", "--uts"))
_NET_NS = _PID_NS and _unshare_ok(("--pid", "--fork", "--ipc", "--uts", "--net"))


class TestSandbox(TempHomeCase):
    def test_create_list_inspect_and_delete(self):
        sb = self.new_linux("main")
        self.assertEqual(sb["runtime"], "linux")
        self.assertEqual(sb["backend"], "native")
        self.assertEqual(sb["status"], "running")
        listed = self.call("sandbox.list", {})
        self.assertEqual(listed["count"], 1)
        insp = self.call("sandbox.inspect", {"sandbox_id": sb["id"]})
        self.assertEqual(insp["sandbox"]["id"], sb["id"])
        self.assertIn("workspace", insp["paths"])
        self.call("sandbox.delete", {"sandbox_id": sb["id"], "force": True})
        err = self.err("sandbox.inspect", {"sandbox_id": sb["id"]})
        self.assertEqual(err["code"], "E_NOT_FOUND")

    def test_exec_basic_and_pid_namespace(self):
        sid = self.new_linux()["id"]
        r = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo hello && pwd"})
        self.assertEqual(r["exit_code"], 0)
        self.assertTrue(r["ok"])
        self.assertIn("hello", r["stdout"])
        self.assertEqual(r["runtime"], "linux")
        if _PID_NS:
            self.assertIn("pid", r["isolation"])
            pid = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo $$"})
            self.assertEqual(pid["stdout"].strip(), "1", "PID namespace should make the shell PID 1")
        else:
            # Host blocks unprivileged user namespaces (e.g. Ubuntu 24.04 AppArmor default):
            # aisb must degrade honestly to plain subprocess and say so in result + doctor.
            self.assertEqual(r["isolation"], [], "no namespaces should be claimed when unshare is blocked")
            doc = self.call("system.doctor", {})
            native = {b["name"]: b for b in doc["runtimes"]["linux"]["backends"]}["native"]
            self.assertEqual(native["isolation"], [])
            self.assertTrue(native["hint"], "doctor should explain why namespace isolation is unavailable")
        argv = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": ["printf", "%s-%s", "a", "b"]})
        self.assertEqual(argv["stdout"], "a-b")
        self.assertEqual(argv["exit_code"], 0)

    def test_exec_failure_env_cwd_stdin(self):
        sid = self.new_linux()["id"]
        self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "sub/dir/keep.txt", "content": "x"})
        r = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "pwd; echo \"$MYVAR\"; cat", "cwd": "sub/dir", "env": {"MYVAR": "val-1"}, "stdin": "from-stdin"})
        self.assertEqual(r["exit_code"], 0)
        self.assertIn("sub/dir", r["stdout"])
        self.assertIn("val-1", r["stdout"])
        self.assertIn("from-stdin", r["stdout"])
        bad = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo oops >&2; exit 7"})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["exit_code"], 7)
        self.assertIn("oops", bad["stderr"])
        self.assertEqual(self.err("sandbox.exec", {"sandbox_id": sid, "cmd": "true", "cwd": "nope"})["code"], "E_NOT_FOUND")

    def test_exec_timeout_kills_process_group(self):
        sid = self.new_linux()["id"]
        t0 = time.time()
        r = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "sleep 5", "timeout": 0.6})
        self.assertTrue(r["timed_out"])
        self.assertFalse(r["ok"])
        self.assertLess(time.time() - t0, 4.0)
        # a second command must still work (no leftovers blocking the sandbox)
        self.assertEqual(self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo alive"})["stdout"].strip(), "alive")

    def test_exec_output_truncation_and_log(self):
        self.ctx.cfg.data["max_output_bytes"] = 2048
        sid = self.new_linux()["id"]
        r = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "python3 -c \"print('A'*20000)\""})
        self.assertTrue(r["truncated"])
        self.assertLess(len(r["stdout"]), 3000)
        self.assertIn("truncated", r["stdout"])
        self.assertTrue(r["output_ref"] and Path(r["output_ref"]).exists())
        self.assertGreater(Path(r["output_ref"]).stat().st_size, 20000)

    def test_exec_batch(self):
        sid = self.new_linux()["id"]
        res = self.call("sandbox.exec_batch", {"sandbox_id": sid, "commands": ["echo one", "echo two", "false", "echo never"]})
        self.assertTrue(res["failed"])
        self.assertEqual(res["steps"], 3)
        self.assertFalse(res["results"][-1]["ok"])
        res2 = self.call("sandbox.exec_batch", {"sandbox_id": sid, "commands": ["echo a", "echo b"], "stop_on_error": True})
        self.assertFalse(res2["failed"])

    def test_network_isolation_toggle(self):
        sid = self.new_linux()["id"]
        probe = "python3 -c \"import socket; print([n for _, n in socket.if_nameindex()])\""
        if _NET_NS:
            off = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": probe, "network": False})
            self.assertEqual(off["exit_code"], 0, off["stderr"])
            self.assertNotIn("eth0", off["stdout"])
            self.assertIn("net", off["isolation"])
        else:
            # Without netns support network=false must refuse loudly instead of running with real network access.
            err = self.err("sandbox.exec", {"sandbox_id": sid, "cmd": probe, "network": False})
            self.assertEqual(err["code"], "E_BACKEND")
            self.assertIn("network", err["message"].lower())
        on = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": probe})
        self.assertNotIn("net", on["isolation"])
        self.assertEqual(on["exit_code"], 0, on["stderr"])

    def test_fs_operations_and_traversal_guard(self):
        sid = self.new_linux()["id"]
        w = self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "a/b.txt", "content": "你好\n"})
        self.assertEqual(w["size"], 7)
        self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "a/b.txt", "content": "more\n", "append": True})
        r = self.call("sandbox.fs_read", {"sandbox_id": sid, "path": "a/b.txt"})
        self.assertEqual(r["content"], "你好\nmore\n")
        raw = self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "bin.dat", "data_b64": "AAECAw=="})
        self.assertEqual(raw["size"], 4)
        b = self.call("sandbox.fs_read", {"sandbox_id": sid, "path": "bin.dat", "encoding": "base64"})
        self.assertEqual(b["content"], "AAECAw==")
        many = self.call("sandbox.fs_write_many", {"sandbox_id": sid, "files": [{"path": "m/1.txt", "content": "1"}, {"path": "m/2.txt", "content": "2"}]})
        self.assertEqual(many["ok_count"], 2)
        ls = self.call("sandbox.fs_list", {"sandbox_id": sid, "recursive": True})
        paths = {e["path"] for e in ls["entries"]}
        self.assertTrue({"a", "a/b.txt", "bin.dat", "m/1.txt", "m/2.txt"} <= paths)
        st = self.call("sandbox.fs_stat", {"sandbox_id": sid, "path": "m/1.txt"})
        self.assertEqual(st["size"], 1)
        # traversal and absolute paths are rejected as invalid input, not internal errors
        for bad in ("../outside.txt", "/etc/passwd", "a/../../x"):
            e = self.err("sandbox.fs_read", {"sandbox_id": sid, "path": bad})
            self.assertEqual(e["code"], "E_INVALID_INPUT", bad)
            e2 = self.err("sandbox.fs_write", {"sandbox_id": sid, "path": bad, "content": "x"})
            self.assertEqual(e2["code"], "E_INVALID_INPUT", bad)
        self.call("sandbox.fs_delete", {"sandbox_id": sid, "path": "m", "recursive": True})
        self.assertEqual(self.err("sandbox.fs_stat", {"sandbox_id": sid, "path": "m"})["code"], "E_NOT_FOUND")
        self.assertEqual(self.err("sandbox.fs_delete", {"sandbox_id": sid, "path": "."})["code"], "E_INVALID_INPUT")

    def test_stop_and_start(self):
        sid = self.new_linux()["id"]
        self.call("sandbox.stop", {"sandbox_id": sid})
        e = self.err("sandbox.exec", {"sandbox_id": sid, "cmd": "echo hi"})
        self.assertEqual(e["code"], "E_SANDBOX_STOPPED")
        self.call("sandbox.start", {"sandbox_id": sid})
        self.assertEqual(self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo hi"})["stdout"].strip(), "hi")

    def test_snapshot_restore_roundtrip(self):
        sid = self.new_linux()["id"]
        self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "keep.txt", "content": "v1"})
        snap = self.call("sandbox.snapshot_create", {"sandbox_id": sid, "label": "v1"})
        self.assertGreater(snap["size"], 0)
        self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "keep.txt", "content": "v2"})
        self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "new.txt", "content": "new"})
        res = self.call("sandbox.snapshot_restore", {"snapshot_id": snap["id"]})
        self.assertEqual(res["restored"], snap["id"])
        self.assertEqual(self.call("sandbox.fs_read", {"sandbox_id": sid, "path": "keep.txt"})["content"], "v1")
        self.assertEqual(self.err("sandbox.fs_stat", {"sandbox_id": sid, "path": "new.txt"})["code"], "E_NOT_FOUND")
        snaps = self.call("sandbox.snapshot_list", {"sandbox_id": sid})
        self.assertEqual(snaps["count"], 1)
        self.call("sandbox.snapshot_delete", {"snapshot_id": snap["id"]})
        self.assertEqual(self.call("sandbox.snapshot_list", {"sandbox_id": sid})["count"], 0)

    def test_events_are_recorded(self):
        sid = self.new_linux()["id"]
        self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo event"})
        ev = self.call("events.tail", {"limit": 50, "sandbox_id": sid})
        kinds = [e["kind"] for e in ev["events"]]
        self.assertIn("sandbox.create", kinds)
        self.assertIn("sandbox.exec", kinds)
        self.assertTrue(any(e["kind"] == "tool.call" for e in ev["events"]))
        pkg_ev = self.call("events.tail", {"limit": 50, "kind": "sandbox."})
        self.assertTrue(all(e["kind"].startswith("sandbox.") for e in pkg_ev["events"]))

    @unittest.skipUnless(shutil.which("busybox") or Path("/bin/busybox").exists(), "busybox not installed")
    @unittest.skipUnless(os.geteuid() == 0, "rootfs backend needs root for mount/chroot")
    def test_rootfs_backend_chroot(self):
        bb = shutil.which("busybox") or "/bin/busybox"
        rootfs = Path(tempfile.mkdtemp(prefix="aisb-rootfs-"))
        self.addCleanup(shutil.rmtree, rootfs, True)
        for d in ("bin", "proc", "tmp", "dev", "workspace", "etc", "root", "opt"):
            (rootfs / d).mkdir(parents=True, exist_ok=True)
        shutil.copy2(bb, rootfs / "bin" / "busybox")
        for app in "sh ls echo cat uname pwd id mkdir rm grep tr env sleep".split():
            os.symlink("busybox", rootfs / "bin" / app)
        (rootfs / "etc" / "issue").write_text("jail-root\n")
        sid = self.call("sandbox.create", {"runtime": "linux", "backend": "rootfs", "rootfs": str(rootfs), "name": "jail", "network": False})["id"]
        r = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "cat /etc/issue; echo $$; ls / | tr '\\n' ' '"})
        self.assertEqual(r["exit_code"], 0, r["stderr"])
        self.assertIn("jail-root", r["stdout"])
        self.assertIn("chroot", r["isolation"])
        self.assertIn("net", r["isolation"])
        self.call("sandbox.fs_write", {"sandbox_id": sid, "path": "bound.txt", "content": "host-bound"})
        self.assertEqual(self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "cat /workspace/bound.txt"})["stdout"].strip(), "host-bound")
        e = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "ls /etc/passwd 2>&1 || true"})
        self.assertNotIn("root:", e["stdout"] + e["stderr"])


if __name__ == "__main__":
    unittest.main()
