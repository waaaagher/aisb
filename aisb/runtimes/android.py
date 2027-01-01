"""Android runtime adapters.

Real backends (in order of preference): an already-connected ``adb`` device or
emulator, ``waydroid`` (container), ``redroid`` (Docker + binderfs), or a
``qemu`` Android-x86 image.  When none is present the ``lite`` backend still
ingests APKs, parses the binary manifest/resources, extracts icons and records
full metadata — every mutation is a no-op and ``launch`` explains exactly what
to install to become runnable.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import BackendError, InvalidInput, RuntimeUnavailable
from ..core.util import sha256_file
from .base import BaseRuntime
from .proc import run_process

HOST_PATH = os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")


def _which_adb(ctx: Any) -> Optional[str]:
    configured = (ctx.cfg.get("android", {}) or {}).get("adb")
    if configured and os.access(configured, os.X_OK):
        return configured
    return shutil.which("adb")


def _which_waydroid(ctx: Any) -> Optional[str]:
    configured = (ctx.cfg.get("android", {}) or {}).get("waydroid")
    if configured and os.access(configured, os.X_OK):
        return configured
    return shutil.which("waydroid")


def _adb_devices(adb: str) -> List[Dict[str, str]]:
    try:
        r = subprocess.run([adb, "devices"], capture_output=True, text=True, timeout=8)
    except Exception:
        return []
    out = []
    for line in r.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            out.append({"serial": parts[0], "state": parts[1]})
    return out


def _binder_ok() -> bool:
    try:
        return "binder" in Path("/proc/filesystems").read_text()
    except OSError:
        return False


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=4).returncode == 0
    except Exception:
        return False


class AndroidRuntime(BaseRuntime):
    name = "android"
    formats = {"apk"}
    description = "Run Android apps through adb/waydroid/redroid/QEMU, or stage+analyze APKs in lite mode"

    # ---- probing ---------------------------------------------------------
    def backends(self, ctx: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        adb = _which_adb(ctx)
        devs: List[Dict[str, str]] = []
        if adb:
            devs = _adb_devices(adb)
            try:
                adb_ver = subprocess.run([adb, "version"], capture_output=True, text=True, timeout=5).stdout.splitlines()[0]
            except Exception:
                adb_ver = "adb"
        else:
            adb_ver = None
        ready = [d["serial"] for d in devs if d["state"] == "device"]
        out.append(
            {
                "name": "adb",
                "available": bool(adb and ready),
                "version": adb_ver,
                "devices": devs,
                "detail": "install/launch on a connected Android device or emulator via adb",
                "hint": None if (adb and ready) else ("Install platform-tools and connect a device/emulator (`adb connect host:5555`)." if adb else "Install Android platform-tools (adb); see docs/ANDROID.md."),
            }
        )
        wd = _which_waydroid(ctx)
        wd_ok = False
        wd_detail = "waydroid container session"
        if wd:
            try:
                r = subprocess.run([wd, "status"], capture_output=True, text=True, timeout=6)
                wd_ok = r.returncode == 0 and "RUNNING" in (r.stdout + r.stderr).upper()
                wd_detail = (r.stdout or r.stderr).strip().splitlines()[0][:120] if (r.stdout or r.stderr).strip() else wd_detail
            except Exception as exc:
                wd_detail = str(exc)[:120]
        out.append(
            {
                "name": "waydroid",
                "available": wd_ok,
                "version": "waydroid",
                "detail": wd_detail,
                "hint": None if wd_ok else "Install waydroid + a system image on a host with binder/ashmem; see docs/ANDROID.md#waydroid.",
            }
        )
        rimg = (ctx.cfg.get("android", {}) or {}).get("redroid_image", "redroid/redroid:13.0.0_64only-latest")
        rimg_ok = False
        if _docker_ok() and _binder_ok():
            try:
                rimg_ok = subprocess.run(["docker", "image", "inspect", rimg], capture_output=True, timeout=8).returncode == 0
            except Exception:
                rimg_ok = False
        redroid_ok = bool(_docker_ok() and _binder_ok() and rimg_ok)
        out.append(
            {
                "name": "redroid",
                "available": redroid_ok,
                "version": rimg,
                "detail": "Docker + binderfs container (adb over TCP)" + ("" if rimg_ok else "; image not pulled locally"),
                "hint": None if redroid_ok else (f"Needs Docker daemon, binderfs in the kernel and the image locally: `docker pull {rimg}`; see docs/ANDROID.md#redroid."),
            }
        )
        qemu = shutil.which("qemu-system-x86_64")
        img = (ctx.cfg.get("android", {}) or {}).get("avd_image")
        out.append(
            {
                "name": "qemu",
                "available": bool(qemu and img and Path(img).exists()),
                "version": "qemu" if qemu else None,
                "detail": "Android-x86/Bliss OS image booted with adb port forward (slow without KVM)",
                "hint": None if (qemu and img) else "Install qemu-system-x86 and set android.avd_image to an Android-x86 image; see docs/ANDROID.md#qemu.",
            }
        )
        out.append({"name": "lite", "available": True, "version": "static", "detail": "stage + APK/ABI/permission analysis only (no execution)", "hint": None})
        return out

    def default_backend(self, ctx: Any) -> str:
        for b in self.backends(ctx):
            if b["name"] != "lite" and b["available"]:
                return b["name"]
        return "lite"

    # ---- backend helpers -------------------------------------------------
    def _adb_serial(self, ctx: Any, sb: Dict[str, Any]) -> Tuple[str, str]:
        adb = _which_adb(ctx)
        if not adb:
            raise RuntimeUnavailable("adb is not installed", hint="Install Android platform-tools (adb) or use backend=lite; see docs/ANDROID.md.")
        serial = sb.get("config", {}).get("adb_serial") or (ctx.cfg.get("android", {}) or {}).get("adb_serial")
        devs = _adb_devices(adb)
        if serial:
            if any(d["serial"] == serial and d["state"] == "device" for d in devs):
                return adb, serial
            raise RuntimeUnavailable(f"adb device {serial} is not online", hint="Run `adb devices` / `adb connect` and retry.", details={"devices": devs})
        ready = [d["serial"] for d in devs if d["state"] == "device"]
        if not ready:
            raise RuntimeUnavailable("no online adb device", hint="Connect an emulator/device (`adb connect host:5555`) or install a container backend (waydroid/redroid).", details={"devices": devs})
        return adb, ready[0]

    def _redroid_serial(self, ctx: Any, sb: Dict[str, Any]) -> Tuple[str, str]:
        adb = _which_adb(ctx)
        if not adb:
            adb = "adb"
        acfg = ctx.cfg.get("android", {}) or {}
        image = acfg.get("redroid_image", "redroid/redroid:13.0.0_64only-latest")
        port = int(sb.get("config", {}).get("redroid_port") or acfg.get("redroid_port", 5555))
        cname = f"aisb_redroid_{sb['id']}"
        insp = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", cname], capture_output=True, text=True, timeout=10)
        if insp.returncode != 0:
            if subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=10).returncode != 0:
                pull = subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=900)
                if pull.returncode != 0:
                    raise BackendError(f"cannot pull redroid image {image}: {pull.stderr[-300:]}")
            r = subprocess.run(
                ["docker", "run", "-d", "--privileged", "--name", cname, "-p", f"127.0.0.1:{port}:5555", image,
                 "androidboot.redroid_gpu_mode=guest", "androidboot.redroid_width=1080", "androidboot.redroid_height=1920"],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode != 0:
                raise BackendError(f"redroid container failed: {r.stderr[-300:]}", hint="binderfs/privileged mode may be unavailable on this host; use waydroid/adb/lite.")
        elif insp.stdout.strip() != "true":
            subprocess.run(["docker", "start", cname], capture_output=True, timeout=30)
        serial = f"127.0.0.1:{port}"
        subprocess.run([adb, "connect", serial], capture_output=True, text=True, timeout=15)
        deadline = time.time() + 120
        while time.time() < deadline:
            st = subprocess.run([adb, "-s", serial, "get-state"], capture_output=True, text=True, timeout=8)
            if st.returncode == 0 and "device" in st.stdout:
                boot = subprocess.run([adb, "-s", serial, "shell", "getprop", "sys.boot_completed"], capture_output=True, text=True, timeout=8)
                if boot.stdout.strip() == "1":
                    return adb, serial
            time.sleep(3)
        raise BackendError("redroid did not finish booting within 120s", hint="Check `docker logs aisb_redroid_<sid>`; binderfs is required on the host.")

    def _qemu_serial(self, ctx: Any, sb: Dict[str, Any]) -> Tuple[str, str]:
        acfg = ctx.cfg.get("android", {}) or {}
        qemu = shutil.which("qemu-system-x86_64")
        img = acfg.get("avd_image")
        if not qemu or not img:
            raise RuntimeUnavailable("QEMU Android image is not configured", hint="Set android.avd_image in config; see docs/ANDROID.md#qemu.")
        port = int(sb.get("config", {}).get("adb_port") or acfg.get("adb_port", 5555))
        base = ctx.paths(sb["id"])["base"]
        if not sb.get("config", {}).get("qemu_pid"):
            accel = ["-enable-kvm"] if os.path.exists("/dev/kvm") else ["-accel", "tcg"]
            argv = [
                qemu, *accel, "-m", str(int(acfg.get("memory_mb", 4096))), "-smp", "2", "-snapshot",
                "-drive", f"file={img},format=qcow2,if=virtio",
                "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{port}-:5555",
                "-display", "none", "-vga", "std",
            ]
            logf = open(ctx.cfg.logs_dir / f"qemu_android_{sb['id']}.log", "wb")
            proc = subprocess.Popen(argv, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
            ctx.sandboxes.update_config(sb["id"], {"qemu_pid": proc.pid, "adb_port": port})
            sb.setdefault("config", {})["qemu_pid"] = proc.pid
        adb = _which_adb(ctx) or "adb"
        serial = f"127.0.0.1:{port}"
        subprocess.run([adb, "connect", serial], capture_output=True, timeout=15)
        deadline = time.time() + float(acfg.get("boot_timeout", 240))
        while time.time() < deadline:
            r = subprocess.run([adb, "-s", serial, "shell", "getprop", "sys.boot_completed"], capture_output=True, text=True, timeout=8)
            if r.stdout.strip() == "1":
                return adb, serial
            time.sleep(4)
        raise BackendError("Android emulator did not boot in time", hint="Without /dev/kvm an Android-x86 VM is very slow; consider waydroid/redroid or a remote adb device.")

    def _serial(self, ctx: Any, sb: Dict[str, Any]) -> Tuple[str, str, str]:
        backend = sb["backend"]
        if backend == "adb":
            adb, serial = self._adb_serial(ctx, sb)
            return "adb", adb, serial
        if backend == "redroid":
            adb, serial = self._redroid_serial(ctx, sb)
            return "redroid", adb, serial
        if backend == "qemu":
            adb, serial = self._qemu_serial(ctx, sb)
            return "qemu", adb, serial
        if backend == "waydroid":
            return "waydroid", _which_waydroid(ctx) or "waydroid", ""
        raise RuntimeUnavailable(f"backend {backend} has no Android device")

    def _adb(self, adb: str, serial: str, args: List[str], timeout: float = 120) -> subprocess.CompletedProcess:
        return subprocess.run([adb, "-s", serial, *args], capture_output=True, text=True, timeout=timeout)

    # ---- install / launch / uninstall ------------------------------------
    def install(self, ctx, sb, pkg, blob_path, filename) -> Dict[str, Any]:
        backend = sb["backend"]
        base = ctx.paths(sb["id"])
        meta = dict(pkg.get("meta") or {})
        package = meta.get("package") or pkg["name"]
        if backend == "lite":
            staged = base["blobs_stage"]
            staged.mkdir(parents=True, exist_ok=True)
            dest = staged / (filename or f"{pkg['name']}.apk")
            shutil.copy2(blob_path, dest)
            icon_rel = None
            try:
                icon = _extract_icon(blob_path, base["workspace"], meta.get("icon"))
                icon_rel = icon
            except Exception:
                pass
            return {
                "install_path": f"staged:{dest.relative_to(base['base'])}",
                "entry": meta.get("launch_activity"),
                "entry_type": "apk",
                "runnable": False,
                "meta": {
                    **meta,
                    "staged": True,
                    "icon_workspace_path": icon_rel,
                    "reason": "no Android backend is available (lite mode)",
                    "install_hint": "Enable a real Android backend: connect `adb` device, run waydroid, use redroid (Docker+binderfs), or configure android.avd_image for QEMU. Then create/recreate the sandbox with that backend. See docs/ANDROID.md.",
                },
            }
        if backend == "waydroid":
            wd = _which_waydroid(ctx) or "waydroid"
            r = subprocess.run([wd, "app", "install", blob_path], capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                raise BackendError(f"waydroid install failed: {(r.stderr or r.stdout)[-300:]}")
            return {"install_path": "waydroid:" + package, "entry": meta.get("launch_activity"), "entry_type": "apk", "runnable": True, "meta": {**meta, "backend": "waydroid"}}
        kind, adb, serial = self._serial(ctx, sb)
        r = self._adb(adb, serial, ["install", "-r", "-g", blob_path], timeout=420)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0 or "Success" not in out:
            raise BackendError(f"adb install failed: {out[-400:]}", hint="Check device storage, Android version (minSdk) and ABI compatibility (see meta.abis).")
        return {"install_path": f"{kind}:{serial}:{package}", "entry": meta.get("launch_activity"), "entry_type": "apk", "runnable": True, "meta": {**meta, "backend": kind, "serial": serial}}

    def launch(self, ctx, sb, pkg, args=None, *, wait=True, timeout=None, new_session=False) -> Dict[str, Any]:
        if sb["backend"] == "lite" or not pkg.get("runnable"):
            hint = (pkg.get("meta") or {}).get("install_hint") or "No Android backend is available. See docs/ANDROID.md (adb / waydroid / redroid / qemu)."
            raise RuntimeUnavailable(f"package {pkg['name']} is staged only; cannot launch without an Android backend", hint=hint)
        meta = pkg.get("meta") or {}
        package = meta.get("package") or pkg["name"]
        activity = pkg.get("entry") or meta.get("launch_activity")
        if sb["backend"] == "waydroid":
            wd = _which_waydroid(ctx) or "waydroid"
            cmd = [wd, "app", "launch", package] if not args else [wd, "app", "launch", package, *args]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise BackendError(f"waydroid launch failed: {(r.stderr or r.stdout)[-300:]}")
            return {"ok": True, "started": True, "sandbox_id": sb["id"], "runtime": "android", "backend": "waydroid", "package": package, "activity": activity}
        kind, adb, serial = self._serial(ctx, sb)
        if activity and "/" in activity:
            r = self._adb(adb, serial, ["shell", "am", "start", "-n", activity, *(["-a", "android.intent.action.MAIN"] if False else [])], timeout=60)
        else:
            r = self._adb(adb, serial, ["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"], timeout=60)
        if r.returncode != 0:
            raise BackendError(f"launch failed: {(r.stderr or r.stdout)[-300:]}")
        return {"ok": True, "started": True, "sandbox_id": sb["id"], "runtime": "android", "backend": kind, "package": package, "activity": activity, "output": (r.stdout or "").strip()[-500:], "hint": "Use android.screenshot / android.input to interact with the app."}

    def uninstall(self, ctx, sb, pkg) -> Dict[str, Any]:
        meta = pkg.get("meta") or {}
        package = meta.get("package") or pkg["name"]
        base = ctx.paths(sb["id"])
        removed: List[str] = []
        if sb["backend"] == "lite":
            staged = base["base"] / str(pkg.get("install_path", "")).split(":", 1)[-1]
            if staged.exists():
                staged.unlink()
                removed.append(str(staged))
            return {"removed": removed}
        if sb["backend"] == "waydroid":
            wd = _which_waydroid(ctx) or "waydroid"
            r = subprocess.run([wd, "app", "remove", package], capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                raise BackendError(f"waydroid remove failed: {(r.stderr or r.stdout)[-300:]}")
            return {"removed": [package]}
        kind, adb, serial = self._serial(ctx, sb)
        r = self._adb(adb, serial, ["uninstall", package], timeout=120)
        if "Success" not in ((r.stdout or "") + (r.stderr or "")):
            raise BackendError(f"adb uninstall failed: {(r.stderr or r.stdout)[-300:]}")
        return {"removed": [package]}

    # ---- device operations ----------------------------------------------
    def exec_command(self, ctx, sb, cmd, *, shell=True, cwd=None, env=None, timeout=None, stdin=None, network=None):
        if sb["backend"] == "lite":
            raise RuntimeUnavailable("Android lite backend has no shell", hint="Connect an adb device/emulator or run waydroid/redroid; see docs/ANDROID.md.")
        if sb["backend"] == "waydroid":
            wd = _which_waydroid(ctx) or "waydroid"
            r = subprocess.run([wd, "shell", str(cmd)], capture_output=True, text=True, timeout=float(timeout or 60))
            return {"ok": r.returncode == 0, "exit_code": r.returncode, "stdout": r.stdout, "stderr": r.stderr, "timed_out": False, "duration_ms": 0, "truncated": False, "sandbox_id": sb["id"], "runtime": "android", "backend": "waydroid", "isolation": ["android-container"]}
        kind, adb, serial = self._serial(ctx, sb)
        r = run_process([adb, "-s", serial, "shell", str(cmd)], timeout=float(timeout or ctx.cfg.get("default_timeout", 60)), max_output=int(ctx.cfg.get("max_output_bytes", 262144)), log_dir=str(ctx.cfg.logs_dir / "exec"), log_prefix=f"adb_{sb['id']}")
        return {"ok": r["exit_code"] == 0 and not r["timed_out"], **r, "sandbox_id": sb["id"], "runtime": "android", "backend": kind, "isolation": ["android-device"], "command": str(cmd)}

    def screenshot(self, ctx, sb) -> Dict[str, Any]:
        if sb["backend"] == "lite":
            raise RuntimeUnavailable("Android screenshot needs a real Android backend", hint="Connect adb/waydroid/redroid; see docs/ANDROID.md.")
        base = ctx.paths(sb["id"])
        out_dir = Path(base["workspace"]) / "screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"android_{int(time.time() * 1000)}.png"
        if sb["backend"] == "waydroid":
            wd = _which_waydroid(ctx) or "waydroid"
            r = subprocess.run([wd, "screenshot", str(out)], capture_output=True, text=True, timeout=30)
            if r.returncode != 0 or not out.exists():
                raise BackendError(f"waydroid screenshot failed: {(r.stderr or r.stdout)[-200:]}")
        else:
            kind, adb, serial = self._serial(ctx, sb)
            r = subprocess.run([adb, "-s", serial, "exec-out", "screencap", "-p"], capture_output=True, timeout=30)
            if r.returncode != 0 or not r.stdout.startswith(b"\x89PNG"):
                raise BackendError("adb screencap failed")
            out.write_bytes(r.stdout)
        return {"path": str(out), "rel_path": f"screenshots/{out.name}", "size": out.stat().st_size, "sha256": sha256_file(out), "mime": "image/png"}

    def input(self, ctx, sb, action: str, **kw: Any) -> Dict[str, Any]:
        if sb["backend"] == "lite":
            raise RuntimeUnavailable("Android input needs a real Android backend", hint="Connect adb/waydroid/redroid; see docs/ANDROID.md.")
        args: List[str]
        if action == "tap":
            args = ["input", "tap", str(int(kw["x"])), str(int(kw["y"]))]
        elif action == "swipe":
            args = ["input", "swipe", str(int(kw["x1"])), str(int(kw["y1"])), str(int(kw["x2"])), str(int(kw["y2"])), str(int(kw.get("duration_ms", 300)))]
        elif action == "text":
            text = str(kw.get("text", "")).replace(" ", "%s")
            args = ["input", "text", text]
        elif action == "key":
            args = ["input", "keyevent", str(kw.get("keycode", "KEYCODE_HOME"))]
        else:
            raise InvalidInput(f"unknown android input action: {action}", hint="Use tap, swipe, text or key.")
        kind, adb, serial = self._serial(ctx, sb)
        r = self._adb(adb, serial, ["shell", *args], timeout=30)
        if r.returncode != 0:
            raise BackendError(f"android input failed: {(r.stderr or r.stdout)[-200:]}")
        return {"ok": True, "action": action, **{k: v for k, v in kw.items() if k != "text"}}

    def start(self, ctx, sb):
        if sb["backend"] in ("redroid", "qemu"):
            self._serial(ctx, sb)
        return {"status": "running"}

    def stop(self, ctx, sb):
        if sb["backend"] == "qemu":
            pid = sb.get("config", {}).get("qemu_pid")
            if pid:
                try:
                    os.killpg(int(pid), 15)
                except Exception:
                    pass
                ctx.sandboxes.update_config(sb["id"], {"qemu_pid": None})
        return {"status": "stopped"}


def _extract_icon(apk_path: str, workspace: str, icon_name: Optional[str]) -> Optional[str]:
    """Extract the launcher icon into workspace for AI preview; returns relative path."""
    import zipfile

    if not icon_name:
        return None
    with zipfile.ZipFile(apk_path) as zf:
        if icon_name not in zf.namelist():
            return None
        ext = os.path.splitext(icon_name)[1] or ".png"
        out_dir = Path(workspace) / "icons"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / ("icon" + ext)
        out.write_bytes(zf.read(icon_name))
        return f"icons/{out.name}"
