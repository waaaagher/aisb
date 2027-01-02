"""Host profiles, resource budget, heavy-backend lock and Wine/emulator tuning."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

from aisb.core.budget import (
    acquire_heavy,
    budget_active,
    budget_summary,
    emulator_budget,
    heavy_status,
    host_profile,
    nice_prefix,
    release_heavy,
    thread_env,
    update_heavy_child,
    wine_xvfb_screen,
)
from aisb.core.errors import Conflict
from aisb.runtimes.android import _build_emulator_argv
from aisb.runtimes.windows import WindowsRuntime

from .base import TempHomeCase


class TestHostProfileAndPolicy(TempHomeCase):
    def test_host_profile_classification(self):
        small_cpu = host_profile({"cpu_count": 2, "memory_mb": 16384})
        self.assertEqual(small_cpu["profile"], "small")
        self.assertTrue(small_cpu["small"])
        self.assertTrue(any("cpu_count" in r for r in small_cpu["reasons"]))
        self.assertIn("proot", small_cpu["compat"])
        small_mem = host_profile({"cpu_count": 8, "memory_mb": 4096})
        self.assertEqual(small_mem["profile"], "small")
        std = host_profile({"cpu_count": 4, "memory_mb": 8192})
        self.assertEqual(std["profile"], "standard")
        self.assertFalse(std["small"])
        self.assertEqual(std["reasons"], [])

    def test_profile_override_switches_budget(self):
        self.ctx.cfg.set("budget.profile_override", "standard")
        self.assertFalse(budget_active(self.ctx))
        self.assertEqual(thread_env(self.ctx), {})
        self.assertEqual(nice_prefix(self.ctx), [])
        self.assertEqual(wine_xvfb_screen(self.ctx), "1280x800x24")
        self.ctx.cfg.set("budget.profile_override", "small")
        self.assertTrue(budget_active(self.ctx))
        env = thread_env(self.ctx)
        self.assertEqual(env["OMP_NUM_THREADS"], "1")
        self.assertEqual(env["OPENBLAS_NUM_THREADS"], "1")
        self.assertEqual(env["MKL_NUM_THREADS"], "1")
        self.assertEqual(env["NUMEXPR_NUM_THREADS"], "1")
        self.assertEqual(nice_prefix(self.ctx)[-1], "10")
        self.assertEqual(wine_xvfb_screen(self.ctx), "800x600x16")
        self.ctx.cfg.set("budget.enabled", False)
        self.assertFalse(budget_active(self.ctx))
        self.assertEqual(thread_env(self.ctx), {})

    def test_emulator_budget_caps(self):
        self.ctx.cfg.set("budget.profile_override", "standard")
        std = emulator_budget(self.ctx, 4096, 8)
        self.assertEqual(std["memory_mb"], 4096)
        self.assertEqual(std["cores"], 8)
        self.assertFalse(std["capped_memory"])
        self.assertFalse(std["capped_cores"])
        self.assertEqual(std["nice_prefix"], [])
        self.ctx.cfg.set("budget.profile_override", "small")
        small = emulator_budget(self.ctx, 4096, 8)
        self.assertLessEqual(small["memory_mb"], 1024)
        self.assertGreaterEqual(small["memory_mb"], 512)
        self.assertEqual(small["cores"], 2)
        self.assertTrue(small["capped_memory"])
        self.assertTrue(small["capped_cores"])
        self.assertEqual(small["nice_prefix"], ["nice", "-n", "10"])
        auto = emulator_budget(self.ctx)
        self.assertLessEqual(auto["memory_mb"], 1024)
        self.assertLessEqual(auto["cores"], 2)

    def test_android_emulator_argv_uses_budget(self):
        self.ctx.cfg.set("budget.profile_override", "small")
        b = emulator_budget(self.ctx, 4096, 8)
        argv = _build_emulator_argv(
            "/opt/android/emulator", "small_avd",
            snap_args=["-snapshot", "quick", "-no-snapshot-save"],
            use_tcg=True, gpu="swiftshader_indirect",
            mem_mb=b["memory_mb"], cores=b["cores"], port=5556,
            proxy_url="http://127.0.0.1:9999", extra_flags=["-verbose"], nice=b["nice_prefix"],
        )
        self.assertEqual(argv[:3], ["nice", "-n", "10"])
        self.assertEqual(argv[argv.index("-memory") + 1], str(b["memory_mb"]))
        self.assertEqual(argv[argv.index("-cores") + 1], "2")
        self.assertIn("-no-snapshot-save", argv)
        self.assertIn("-accel", argv)
        self.assertEqual(argv[argv.index("-accel") + 1], "off")
        self.assertEqual(argv[argv.index("-http-proxy") + 1], "http://127.0.0.1:9999")
        self.assertEqual(argv[argv.index("-port") + 1], "5556")
        self.assertIn("-verbose", argv)

    def test_system_host_and_doctor_expose_budget(self):
        self.ctx.cfg.set("budget.profile_override", "small")
        h = self.call("system.host", {})
        self.assertIn("host", h)
        self.assertIn("budget", h)
        self.assertEqual(h["budget"]["profile"]["profile"], "small")
        self.assertTrue(h["budget"]["active"])
        self.assertTrue(h["budget"]["single_heavy"])
        self.assertIn("android/emulator", h["budget"]["heavy_backends"])
        self.assertEqual(h["budget"]["wine"]["xvfb_screen"], "800x600x16")
        doc = self.call("system.doctor", {})
        self.assertEqual(doc["host"]["profile"]["profile"], "small")
        self.assertIn("budget", doc)
        self.assertTrue(doc["budget"]["active"])
        brief = self.call("system.doctor", {"brief": True})
        self.assertIn("notes", brief)


class TestHeavyLock(TempHomeCase):
    def test_single_heavy_lock_and_stale_recovery(self):
        self.ctx.cfg.set("budget.profile_override", "small")
        r1 = acquire_heavy(self.ctx, "sb_one", "android", "emulator")
        self.assertTrue(r1["acquired"])
        with self.assertRaises(Conflict) as cm:
            acquire_heavy(self.ctx, "sb_two", "windows", "qemu")
        self.assertEqual(cm.exception.code, "E_BUSY")
        self.assertIn("sb_one", cm.exception.message)
        self.assertIn("sandbox.stop", cm.exception.hint)
        st = heavy_status(self.ctx)
        self.assertEqual(st["sandbox_id"], "sb_one")
        self.assertEqual(st["backend"], "emulator")
        # a starting record with a live owner is considered busy even before child_pid is recorded
        self.assertTrue(st["alive"])
        # recording a dead child turns the record stale -> next acquire succeeds
        update_heavy_child(self.ctx, "sb_one", 2 ** 22 - 1)
        r2 = acquire_heavy(self.ctx, "sb_two", "windows", "qemu")
        self.assertTrue(r2["acquired"])
        self.assertEqual(heavy_status(self.ctx)["sandbox_id"], "sb_two")
        update_heavy_child(self.ctx, "sb_two", os.getpid())
        # releasing a different sandbox must not drop the live holder
        release_heavy(self.ctx, "sb_one")
        self.assertEqual(heavy_status(self.ctx)["sandbox_id"], "sb_two")
        release_heavy(self.ctx, "sb_two")
        self.assertIsNone(heavy_status(self.ctx))
        # non-heavy backends never take the lock
        self.assertFalse(acquire_heavy(self.ctx, "sb_linux", "linux", "native")["acquired"])

    def test_external_backend_lock_survives_owner_exit(self):
        self.ctx.cfg.set("budget.profile_override", "small")
        acquire_heavy(self.ctx, "sb_waydroid", "android", "waydroid", external=True)
        st = heavy_status(self.ctx)
        self.assertTrue(st["alive"])
        self.assertTrue(st["external"])
        with self.assertRaises(Conflict) as cm:
            acquire_heavy(self.ctx, "sb_other", "android", "emulator")
        self.assertEqual(cm.exception.code, "E_BUSY")
        release_heavy(self.ctx, "sb_waydroid")
        self.assertIsNone(heavy_status(self.ctx))

    def test_lock_is_inactive_on_standard_profile(self):
        self.ctx.cfg.set("budget.profile_override", "standard")
        self.assertFalse(acquire_heavy(self.ctx, "sb_a", "android", "emulator")["acquired"])
        self.assertFalse(acquire_heavy(self.ctx, "sb_b", "android", "emulator")["acquired"])
        self.assertIsNone(heavy_status(self.ctx))

    def test_windows_qemu_start_busy_stop_release(self):
        self.ctx.cfg.set("budget.profile_override", "small")
        td = tempfile.mkdtemp(prefix="aisb-fakeqemu-")
        self.addCleanup(lambda: __import__("shutil").rmtree(td, ignore_errors=True))
        qemu = Path(td) / "qemu-system-x86_64"
        qemu.write_text("#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo \"QEMU emulator version 9.0 (fake)\"; exit 0; fi\nexec sleep 30\n")
        qemu.chmod(qemu.stat().st_mode | stat.S_IXUSR)
        img = Path(td) / "win.qcow2"
        img.write_bytes(b"fake-qcow2")
        self.ctx.cfg.set("windows.qemu_binary", str(qemu))
        self.ctx.cfg.set("windows.qcow2", str(img))
        sb1 = self.call("sandbox.create", {"runtime": "windows", "backend": "qemu", "name": "vm1"})
        sb2 = self.call("sandbox.create", {"runtime": "windows", "backend": "qemu", "name": "vm2"})
        try:
            st = self.call("sandbox.start", {"sandbox_id": sb1["id"]})
            self.assertEqual(st["status"], "running")
            self.assertIn("pid", st)
            self.assertIn("memory_mb", st)
            self.assertLessEqual(st["memory_mb"], 1024)
            again = self.call("sandbox.start", {"sandbox_id": sb1["id"]})
            self.assertTrue(again.get("reused"))
            self.assertEqual(again["pid"], st["pid"])
            holder = self.call("system.host", {})["budget"]["heavy"]
            self.assertEqual(holder["sandbox_id"], sb1["id"])
            self.assertEqual(holder["backend"], "qemu")
            err = self.err("sandbox.start", {"sandbox_id": sb2["id"]})
            self.assertEqual(err["code"], "E_BUSY")
            self.assertIn(sb1["id"], err["message"])
            self.call("sandbox.stop", {"sandbox_id": sb1["id"]})
            self.assertIsNone(heavy_status(self.ctx))
            st2 = self.call("sandbox.start", {"sandbox_id": sb2["id"]})
            self.assertEqual(st2["status"], "running")
            self.assertEqual(heavy_status(self.ctx)["sandbox_id"], sb2["id"])
            self.call("sandbox.stop", {"sandbox_id": sb2["id"]})
            self.assertIsNone(heavy_status(self.ctx))
        finally:
            for sb in (sb1, sb2):
                try:
                    self.call("sandbox.stop", {"sandbox_id": sb["id"]})
                except Exception:
                    pass
                release_heavy(self.ctx, sb["id"])


class TestLinuxBudgetExecution(TempHomeCase):
    def test_thread_env_and_nice_for_sandbox_exec(self):
        sid = self.new_linux("budget-linux")["id"]
        self.ctx.cfg.set("budget.profile_override", "standard")
        base_nice = int(self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "python3 -c 'import os; print(os.nice(0))'"})["stdout"].strip())
        r0 = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo \"${OMP_NUM_THREADS:-unset}:${MKL_NUM_THREADS:-unset}\""})
        self.assertEqual(r0["stdout"].strip(), "unset:unset")
        self.ctx.cfg.set("budget.profile_override", "small")
        r1 = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo \"$OMP_NUM_THREADS:$MKL_NUM_THREADS:$OPENBLAS_NUM_THREADS:$NUMEXPR_NUM_THREADS\""})
        self.assertEqual(r1["stdout"].strip(), "1:1:1:1")
        # explicit user env still wins over budget defaults
        r2 = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo \"$OMP_NUM_THREADS:$MKL_NUM_THREADS\"", "env": {"OMP_NUM_THREADS": "3"}})
        self.assertEqual(r2["stdout"].strip(), "3:1")
        small_nice = int(self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "python3 -c 'import os; print(os.nice(0))'"})["stdout"].strip())
        self.assertEqual(small_nice, min(19, base_nice + 10))
        # disabling the thread cap keeps nice but stops env injection
        self.ctx.cfg.set("budget.thread_cap", False)
        r3 = self.call("sandbox.exec", {"sandbox_id": sid, "cmd": "echo \"${OMP_NUM_THREADS:-unset}\""})
        self.assertEqual(r3["stdout"].strip(), "unset")


class TestWineTuning(TempHomeCase):
    def test_xvfb_prefix_gui_only_and_sized(self):
        rt = WindowsRuntime()
        sb = {"id": "sb_fake", "runtime": "windows", "backend": "wine", "config": {}}
        self.ctx.cfg.set("budget.profile_override", "small")
        gui = rt._xvfb_prefix(self.ctx)
        self.assertEqual(gui[:2], ["xvfb-run", "-a"])
        self.assertIn("-screen 0 800x600x16 -nolisten tcp", gui)
        self.assertEqual(rt._xvfb_prefix(self.ctx, gui=False), [])
        self.ctx.cfg.set("budget.profile_override", "standard")
        std = rt._xvfb_prefix(self.ctx)
        self.assertIn("-screen 0 1280x800x24 -nolisten tcp", std)
        self.ctx.cfg.set("wine.use_xvfb", False)
        self.assertEqual(rt._xvfb_prefix(self.ctx), [])
        self.ctx.cfg.set("wine.use_xvfb", True)
        env = rt._env(self.ctx, sb)
        self.assertIn("winemenubuilder.exe=d", env["WINEDLLOVERRIDES"])
        self.assertIn("winedbg.exe=d", env["WINEDLLOVERRIDES"])
        self.ctx.cfg.set("budget.profile_override", "small")
        env_small = rt._env(self.ctx, sb)
        self.assertEqual(env_small["OMP_NUM_THREADS"], "1")
        env_override = rt._env(self.ctx, sb, extra={"OMP_NUM_THREADS": "4"})
        self.assertEqual(env_override["OMP_NUM_THREADS"], "4")


if __name__ == "__main__":
    unittest.main()
