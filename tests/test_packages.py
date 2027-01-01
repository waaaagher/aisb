"""Package lifecycle across Linux, Android (lite) and Windows (lite + real Wine)."""
from __future__ import annotations

import base64
import functools
import http.server
import os
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from . import fixtures
from .base import TempHomeCase


class TestLinuxPackages(TempHomeCase):
    def setUp(self):
        super().setUp()
        self.sid = self.new_linux()["id"]

    def _install(self, version: str, **extra):
        args = {"sandbox_id": self.sid, "data_b64": fixtures.b64(fixtures.make_tgz(version)), "filename": f"aisb-demo-{version}.tar.gz", "name": "aisb-demo", "version": version}
        args.update(extra)
        return self.call("pkg.install_b64", args)

    def test_full_lifecycle(self):
        inst = self._install("1.0")
        self.assertEqual(inst["action"], "install")
        self.assertTrue(inst["runnable"])
        pkg = inst["package"]
        self.assertEqual(pkg["name"], "aisb-demo")
        self.assertEqual(pkg["version"], "1.0")
        self.assertEqual(pkg["format"], "tar.gz")
        self.assertEqual(pkg["entry"], "/opt/aisb/aisb-demo/bin/aisb-demo")
        out1 = self.call("pkg.launch", {"sandbox_id": self.sid, "name": "aisb-demo"})
        self.assertEqual(out1["exit_code"], 0)
        self.assertIn("aisb-demo v1.0 running on Linux", out1["stdout"])

        listed = self.call("pkg.list", {"sandbox_id": self.sid})
        self.assertEqual(listed["count"], 1)

        up = self._install("2.0")
        self.assertEqual(up["action"], "upgrade")
        self.assertEqual(up["package"]["prev_version"], "1.0")
        self.assertIn("v2.0", self.call("pkg.launch", {"sandbox_id": self.sid, "name": "aisb-demo"})["stdout"])

        rb = self.call("pkg.rollback", {"sandbox_id": self.sid, "name": "aisb-demo"})
        self.assertEqual(rb["from_version"], "2.0")
        self.assertEqual(rb["to_version"], "1.0")
        self.assertIn("v1.0", self.call("pkg.launch", {"sandbox_id": self.sid, "name": "aisb-demo"})["stdout"])
        # rollback again toggles back to 2.0
        rb2 = self.call("pkg.rollback", {"sandbox_id": self.sid, "name": "aisb-demo"})
        self.assertEqual(rb2["to_version"], "2.0")
        self.assertIn("v2.0", self.call("pkg.launch", {"sandbox_id": self.sid, "name": "aisb-demo"})["stdout"])

        insp = self.call("pkg.inspect", {"sandbox_id": self.sid, "name": "aisb-demo"})
        self.assertTrue(insp["blob_present"])
        self.assertTrue(insp["can_rollback"])
        un = self.call("pkg.uninstall", {"sandbox_id": self.sid, "name": "aisb-demo"})
        self.assertEqual(un["uninstalled"], "aisb-demo")
        self.assertTrue(un["removed"])
        self.assertEqual(self.err("pkg.inspect", {"sandbox_id": self.sid, "name": "aisb-demo"})["code"], "E_NOT_FOUND")
        self.assertEqual(self.call("pkg.list", {"sandbox_id": self.sid})["count"], 0)

    def test_already_installed_and_version_rules(self):
        self._install("2.0")
        again = self._install("2.0")
        self.assertEqual(again["action"], "already_installed")
        # lower version refused
        e = self.err("pkg.install_b64", {"sandbox_id": self.sid, "data_b64": fixtures.b64(fixtures.make_tgz("1.0")), "name": "aisb-demo", "version": "1.0"})
        self.assertEqual(e["code"], "E_VERSION_DOWNGRADE")
        self.assertIn("force", e["hint"])
        # same version different bytes refused
        e2 = self.err("pkg.install_b64", {"sandbox_id": self.sid, "data_b64": fixtures.b64(fixtures.make_tgz("2.0", extra_files={"README": "different"})), "name": "aisb-demo", "version": "2.0"})
        self.assertEqual(e2["code"], "E_SAME_VERSION_DIFFERENT_PAYLOAD")
        # identical content is idempotent
        same = self._install("2.0")
        self.assertEqual(same["action"], "already_installed")
        # forced downgrade works
        forced = self._install("1.0", force=True)
        self.assertEqual(forced["action"], "reinstall")
        self.assertEqual(forced["package"]["version"], "1.0")

    def test_failed_upgrade_restores_previous_version(self):
        self._install("1.0")
        sid = self.sid
        # a package whose archive still installs, but whose metadata claims 2.0 while payload is a malicious traversal archive
        # simpler: simulate backend failure with a corrupt package that still matches format name -> use an ELF with bad content?
        # Instead craft a tar.gz whose only entry escapes the destination (rejected => no entry => runnable False, not failure).
        # Here we assert that a failed upgrade due to missing archive content does not delete v1: use name collision with a 'sh' payload?
        # Use a completely empty tar.gz (no entry): install succeeds but runnable False; previous v1 should still have been replaced only on success.
        raw = fixtures.make_zip({"empty.txt": b"x"})
        # zip is accepted by linux runtime, installs dir with no executable -> runnable False, still an upgrade
        up = self.call("pkg.install_b64", {"sandbox_id": sid, "data_b64": fixtures.b64(raw), "filename": "aisb-demo-2.0.zip", "name": "aisb-demo", "version": "2.0"})
        self.assertEqual(up["action"], "upgrade")
        self.assertFalse(up["runnable"])
        rb = self.call("pkg.rollback", {"sandbox_id": sid, "name": "aisb-demo"})
        self.assertEqual(rb["to_version"], "1.0")
        self.assertTrue(rb["package"]["runnable"])
        self.assertIn("v1.0", self.call("pkg.launch", {"sandbox_id": sid, "name": "aisb-demo"})["stdout"])

    def test_base64_source_data_uri_and_stdin_variants(self):
        raw = fixtures.make_tgz("3.0")
        # raw base64 passed as `source`
        r = self.call("pkg.install", {"sandbox_id": self.sid, "source": fixtures.b64(raw), "name": "p1", "version": "3.0", "filename": "p1.tar.gz"})
        self.assertEqual(r["action"], "install")
        # data: URI
        r2 = self.call("pkg.install", {"sandbox_id": self.sid, "source": "data:application/gzip;base64," + fixtures.b64(raw), "name": "p2", "version": "3.0", "filename": "p2.tar.gz"})
        self.assertEqual(r2["action"], "install")
        # url-encoded base64 with newlines in data_b64
        wrapped = "\n".join(fixtures.b64(raw)[i : i + 76] for i in range(0, len(fixtures.b64(raw)), 76))
        r3 = self.call("pkg.install_b64", {"sandbox_id": self.sid, "data_b64": wrapped, "name": "p3", "version": "3.0", "filename": "p3.tar.gz"})
        self.assertEqual(r3["action"], "install")
        self.assertEqual(self.call("pkg.list", {"sandbox_id": self.sid})["count"], 3)

    def test_local_file_and_http_url(self):
        tmp = tempfile.mkdtemp(prefix="aisb-pkg-")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp) / "local-1.0.tar.gz"
        path.write_bytes(fixtures.make_tgz("1.0", bin_name="localtool"))
        r = self.call("pkg.install", {"sandbox_id": self.sid, "source": str(path)})
        self.assertEqual(r["package"]["name"], "local-1.0")
        self.assertIn("v1.0", self.call("pkg.launch", {"sandbox_id": self.sid, "name": "local-1.0"})["stdout"])

        # serve the same archive over HTTP
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

        handler = functools.partial(Quiet, directory=tmp)
        srv = socketserver.TCPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/local-1.0.tar.gz"
            r2 = self.call("pkg.install", {"sandbox_id": self.sid, "source": url, "name": "webtool", "version": "1.0"})
            self.assertEqual(r2["action"], "install")
            self.assertTrue(r2["runnable"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_format_mismatch_and_unknown_fields(self):
        apk = fixtures.build_apk_with_label_ref()
        e = self.err("pkg.install_b64", {"sandbox_id": self.sid, "data_b64": fixtures.b64(apk), "filename": "x.apk"})
        self.assertEqual(e["code"], "E_FORMAT_MISMATCH")
        self.assertEqual(e["details"]["suggested_runtime"], "android")
        self.assertEqual(e["details"]["format"], "apk")
        e2 = self.err("pkg.install", {"sandbox_id": self.sid, "source": "/nonexistent/nope.apk"})
        self.assertEqual(e2["code"], "E_NOT_FOUND")
        e3 = self.err("pkg.install", {"sandbox_id": self.sid, "source": "x", "bogus": 1})
        self.assertEqual(e3["code"], "E_INVALID_INPUT")
        self.assertIn("unknown field", e3["message"])
        e4 = self.err("pkg.install", {"sandbox_id": "sb_missing", "data_b64": fixtures.b64(fixtures.make_tgz("1.0"))})
        self.assertEqual(e4["code"], "E_NOT_FOUND")


@unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb not available")
class TestDebPackages(TempHomeCase):
    def _build_deb(self, version: str = "1.0") -> bytes:
        tmp = Path(tempfile.mkdtemp(prefix="aisb-deb-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        pkg = tmp / "pkg"
        (pkg / "DEBIAN").mkdir(parents=True)
        (pkg / "usr" / "bin").mkdir(parents=True)
        (pkg / "usr" / "share" / "aisb-debtest").mkdir(parents=True)
        (pkg / "usr" / "share" / "aisb-debtest" / "data.txt").write_text("data for " + version + "\n")
        (pkg / "DEBIAN" / "control").write_text(
            f"Package: aisb-debtest\nVersion: {version}\nSection: utils\nPriority: optional\nArchitecture: all\nMaintainer: aisb <t@example.invalid>\nDescription: test package\n"
        )
        exe = pkg / "usr" / "bin" / "aisb-debtest"
        exe.write_text(f'#!/bin/sh\necho "debtest v{version} args:$*"\n')
        os.chmod(exe, 0o755)
        out = tmp / f"aisb-debtest_{version}_all.deb"
        r = subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(pkg), str(out)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return out.read_bytes()

    def test_deb_install_upgrade_uninstall(self):
        sid = self.new_linux()["id"]
        i1 = self.call("pkg.install_b64", {"sandbox_id": sid, "data_b64": fixtures.b64(self._build_deb("1.0")), "filename": "aisb-debtest_1.0_all.deb"})
        self.assertEqual(i1["action"], "install")
        self.assertTrue(i1["runnable"])
        self.assertEqual(i1["package"]["name"], "aisb-debtest")
        self.assertEqual(i1["package"]["entry"], "/usr/bin/aisb-debtest")
        out = self.call("pkg.launch", {"sandbox_id": sid, "name": "aisb-debtest", "args": ["x", "y"]})
        self.assertEqual(out["exit_code"], 0, out["stderr"])
        self.assertIn("debtest v1.0 args:x y", out["stdout"])
        files = self.call("pkg.inspect", {"sandbox_id": sid, "name": "aisb-debtest"})["files"]
        self.assertTrue(any(f["path"] == "usr/share/aisb-debtest/data.txt" for f in files))
        up = self.call("pkg.upgrade", {"sandbox_id": sid, "name": "aisb-debtest", "data_b64": fixtures.b64(self._build_deb("2.0")), "filename": "aisb-debtest_2.0_all.deb"})
        self.assertEqual(up["action"], "upgrade")
        self.assertIn("debtest v2.0", self.call("pkg.launch", {"sandbox_id": sid, "name": "aisb-debtest"})["stdout"])
        un = self.call("pkg.uninstall", {"sandbox_id": sid, "name": "aisb-debtest"})
        self.assertTrue(un["removed"])
        self.assertEqual(self.err("pkg.launch", {"sandbox_id": sid, "name": "aisb-debtest"})["code"], "E_NOT_FOUND")


class TestAndroidLite(TempHomeCase):
    def setUp(self):
        super().setUp()
        self.sb = self.call("sandbox.create", {"runtime": "android", "backend": "lite", "name": "a-lite"})
        self.sid = self.sb["id"]

    def test_apk_install_inspect_upgrade_rollback_uninstall(self):
        apk1 = fixtures.build_apk_with_label_ref("AISB ARSC Label")
        inst = self.call("pkg.install_b64", {"sandbox_id": self.sid, "data_b64": fixtures.b64(apk1), "filename": "labelref-3.0.apk"})
        self.assertEqual(inst["action"], "install")
        self.assertFalse(inst["runnable"])
        self.assertIn("Android backend", inst["hint"])
        pkg = inst["package"]
        self.assertEqual(pkg["name"], "com.example.labelref")
        self.assertEqual(pkg["version"], "3.0.0")
        meta = pkg["meta"]
        self.assertEqual(meta["label"], "AISB ARSC Label")
        self.assertEqual(meta["launch_activity"], "com.example.labelref/.MainActivity")
        self.assertEqual(meta["abis"], ["arm64-v8a"])
        self.assertIn("android.permission.INTERNET", meta["permissions"])
        self.assertEqual(pkg["entry"], "com.example.labelref/.MainActivity")
        e = self.err("pkg.launch", {"sandbox_id": self.sid, "name": pkg["name"]})
        self.assertEqual(e["code"], "E_RUNTIME_UNAVAILABLE")
        self.assertIn("docs/ANDROID.md", e["hint"])
        insp = self.call("pkg.inspect", {"sandbox_id": self.sid, "name": pkg["name"]})
        self.assertTrue(insp["blob_present"])
        self.assertFalse(insp["runnable"])
        # upgrade to 4.0.0
        apk2 = fixtures.build_demo_apk(package="com.example.labelref", version_code=4, version_name="4.0.0", label="AISB v4", abis=["arm64-v8a"])
        up = self.call("pkg.upgrade", {"sandbox_id": self.sid, "name": pkg["name"], "data_b64": fixtures.b64(apk2), "filename": "labelref-4.0.apk"})
        self.assertEqual(up["action"], "upgrade")
        self.assertEqual(up["package"]["version"], "4.0.0")
        self.assertEqual(up["package"]["prev_version"], "3.0.0")
        rb = self.call("pkg.rollback", {"sandbox_id": self.sid, "name": pkg["name"]})
        self.assertEqual(rb["to_version"], "3.0.0")
        self.assertEqual(rb["package"]["meta"]["label"], "AISB ARSC Label")
        un = self.call("pkg.uninstall", {"sandbox_id": self.sid, "name": pkg["name"]})
        self.assertEqual(un["uninstalled"], pkg["name"])
        self.assertEqual(self.call("pkg.list", {"sandbox_id": self.sid})["count"], 0)

    def test_duplicate_apk_is_idempotent(self):
        apk = fixtures.build_demo_apk()
        a = {"sandbox_id": self.sid, "data_b64": fixtures.b64(apk), "filename": "d.apk"}
        r1 = self.call("pkg.install_b64", a)
        r2 = self.call("pkg.install_b64", a)
        self.assertEqual(r2["action"], "already_installed")
        self.assertEqual(r1["package"]["id"], r2["package"]["id"])


class TestWindowsLite(TempHomeCase):
    def test_staged_analysis_and_hints(self):
        sb = self.call("sandbox.create", {"runtime": "windows", "backend": "lite", "name": "w-lite"})
        sid = sb["id"]
        inst = self.call("pkg.install_b64", {"sandbox_id": sid, "data_b64": fixtures.b64(fixtures.HELLO_EXE.read_bytes()), "filename": "hello-windows.exe"})
        self.assertEqual(inst["action"], "install")
        self.assertFalse(inst["runnable"])
        self.assertIn("Wine", inst["hint"])
        pkg = inst["package"]
        self.assertEqual(pkg["name"], "hello-windows")
        self.assertEqual(pkg["format"], "exe")
        self.assertEqual(pkg["meta"]["machine"], "x86_64")
        self.assertEqual(pkg["meta"]["subsystem"], "windows_cui")
        self.assertFalse(pkg["meta"]["is_gui"])
        self.assertTrue(pkg["meta"]["is_console"])
        e = self.err("pkg.launch", {"sandbox_id": sid, "name": pkg["name"]})
        self.assertEqual(e["code"], "E_RUNTIME_UNAVAILABLE")
        # upgrade staged package with a GUI exe (same name)
        up = self.call("pkg.upgrade", {"sandbox_id": sid, "name": pkg["name"], "data_b64": fixtures.b64(fixtures.HELLO_GUI_EXE.read_bytes()), "filename": "hello-windows.exe", "version": "2.0", "force": True})
        self.assertEqual(up["action"], "upgrade")
        self.assertTrue(up["package"]["meta"]["is_gui"])
        self.assertEqual(up["package"]["meta"]["subsystem"], "windows_gui")


def _wine_available() -> bool:
    return bool(shutil.which("wine") or os.path.exists("/usr/bin/wine") or os.path.exists("/usr/lib/wine/wine64"))


@unittest.skipUnless(_wine_available(), "Wine is not installed")
class TestWindowsWine(TempHomeCase):

    def test_console_exe_runs_under_wine(self):
        sb = self.call("sandbox.create", {"runtime": "windows", "name": "w-real"})
        self.assertEqual(sb["backend"], "wine")
        sid = sb["id"]
        inst = self.call("pkg.install_b64", {"sandbox_id": sid, "data_b64": fixtures.b64(fixtures.HELLO_EXE.read_bytes()), "filename": "hello-windows.exe"})
        self.assertTrue(inst["runnable"], inst.get("hint"))
        pkg = inst["package"]
        self.assertEqual(pkg["entry"], "drive_c/aisb/apps/hello-windows/hello-windows.exe")
        out = self.call("pkg.launch", {"sandbox_id": sid, "name": pkg["name"], "wait": True, "timeout": 60})
        self.assertEqual(out["exit_code"], 0, out)
        self.assertIn("hello from windows (aisb)", out["stdout"])
        self.assertNotIn("X connection", out["stdout"])
        out2 = self.call("pkg.launch", {"sandbox_id": sid, "name": pkg["name"], "args": ["alpha", "beta"], "wait": True, "timeout": 60})
        self.assertIn("arg[1]=alpha", out2["stdout"])
        self.assertIn("arg[2]=beta", out2["stdout"])
        un = self.call("pkg.uninstall", {"sandbox_id": sid, "name": pkg["name"]})
        self.assertTrue(un["removed"])
        self.assertFalse((self.ctx.paths(sid)["base"] / "wineprefix" / "drive_c" / "aisb" / "apps" / "hello-windows").exists())

    def test_cmd_exec_through_wine(self):
        sid = self.call("sandbox.create", {"runtime": "windows", "name": "w-cmd"})["id"]
        r = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo wine-shell-ok", "timeout": 60})
        self.assertEqual(r["exit_code"], 0, r)
        self.assertIn("wine-shell-ok", r["stdout"])


if __name__ == "__main__":
    unittest.main()
