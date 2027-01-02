"""HarmonyOS NEXT (纯血鸿蒙) runtime adapter.

HarmonyOS NEXT (API 12+, "pure" HarmonyOS without AOSP) ships apps as ``.hap``
packs and is controlled through ``hdc`` (HarmonyOS Device Connector) — the
counterpart of ``adb``.  There is **no publicly runnable x86 emulator or
container** for HarmonyOS NEXT: it only runs on Huawei devices / DevEco
emulators that require a Huawei developer account and a Windows/macOS host.
This adapter therefore has two honest backends:

``hdc``    a real HarmonyOS NEXT device / DevEco emulator reachable through
           ``hdc`` (``hdc list targets`` shows an online device).  Install
           (``hdc install``), launch (``aa start``), uninstall, shell, screenshot
           and basic UI input all work against that device.
``lite``   always available: stage the HAP, parse ``module.json`` / ``pack.info``
           (bundleName, version, API level, abilities, permissions, ABIs) and
           extract the icon.  ``runnable`` stays ``false`` with a precise hint.

The refusal in ``lite`` mode is deliberate: pretending to "run" a HarmonyOS
NEXT app without a device would be fabrication.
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

DEFAULT_HDC_PATHS = (
    "~/command-line-tools/sdk/default/openharmony/toolchains/hdc",
    "~/Huawei/Sdk/openharmony/*/toolchains/hdc",
    "/opt/harmony/hdc",
)


def _which_hdc(ctx: Any) -> Optional[str]:
    configured = (ctx.cfg.get("harmony", {}) or {}).get("hdc")
    if configured and os.access(os.path.expanduser(configured), os.X_OK):
        return os.path.expanduser(configured)
    for env in ("OHOS_SDK_HOME", "HARMONY_SDK_HOME", "HOS_SDK_HOME"):
        root = os.environ.get(env)
        if root:
            for cand in (
                os.path.join(root, "toolchains", "hdc"),
                os.path.join(root, "default", "openharmony", "toolchains", "hdc"),
                os.path.join(root, "sdk", "default", "openharmony", "toolchains", "hdc"),
            ):
                if os.access(cand, os.X_OK):
                    return cand
    found = shutil.which("hdc")
    if found:
        return found
    for pat in DEFAULT_HDC_PATHS:
        import glob

        for c in sorted(glob.glob(os.path.expanduser(pat))):
            if os.access(c, os.X_OK):
                return c
    return None


def _hdc_targets(hdc: str) -> List[Dict[str, str]]:
    """Parse ``hdc list targets`` (one serial per line, "Empty" when none)."""
    try:
        r = subprocess.run([hdc, "list", "targets"], capture_output=True, text=True, timeout=8)
    except Exception:
        return []
    out: List[Dict[str, str]] = []
    for line in (r.stdout or "").splitlines():
        s = line.strip()
        if not s or s.lower().startswith("empty") or "[empty]" in s.lower():
            continue
        out.append({"serial": s, "state": "device"})
    return out


def _extract_icon_rel(hap_path: str, workspace: str, icon_ref: Optional[str]) -> Optional[str]:
    """Extract the HAP launcher icon into ``workspace/icons``; returns the relative path."""
    try:
        from ..packages.analyzers import hap as hap_tool

        out_dir = Path(workspace) / "icons"
        out_dir.mkdir(parents=True, exist_ok=True)
        icon = hap_tool.extract_hap_icon(hap_path, icon_ref, str(out_dir))
        if not icon:
            return None
        return "icons/" + os.path.basename(icon)
    except Exception:
        return None


class HarmonyRuntime(BaseRuntime):
    name = "harmony"
    formats = {"hap"}
    description = "HarmonyOS NEXT (纯血鸿蒙) apps: hdc device execution, or lite HAP staging + module.json analysis"

    # ---- probing ---------------------------------------------------------
    def backends(self, ctx: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        hdc = _which_hdc(ctx)
        targets = _hdc_targets(hdc) if hdc else []
        try:
            ver = subprocess.run([hdc, "version"], capture_output=True, text=True, timeout=5).stdout.strip().splitlines()[0] if hdc else None
        except Exception:
            ver = "hdc" if hdc else None
        ready = [t["serial"] for t in targets]
        out.append(
            {
                "name": "hdc",
                "available": bool(hdc and ready),
                "version": ver,
                "devices": targets,
                "detail": "install/launch HAP on a HarmonyOS NEXT device or DevEco emulator via hdc",
                "hint": None
                if (hdc and ready)
                else (
                    "A HarmonyOS NEXT device/DevEco emulator is connected but no target is online: check `hdc list targets` and authorize the device."
                    if hdc
                    else "Install the HarmonyOS command-line tools (hdc) and connect a HarmonyOS NEXT device; HarmonyOS NEXT has no public x86 container/emulator, so `lite` mode can only stage and analyze HAP files."
                ),
            }
        )
        out.append(
            {
                "name": "lite",
                "available": True,
                "version": "static",
                "detail": "stage + HAP/module.json analysis only (no execution)",
                "hint": None,
            }
        )
        return out

    def default_backend(self, ctx: Any) -> str:
        for b in self.backends(ctx):
            if b["name"] != "lite" and b["available"]:
                return b["name"]
        return "lite"

    # ---- hdc helpers -----------------------------------------------------
    def _serial(self, ctx: Any, sb: Dict[str, Any]) -> Tuple[str, str]:
        hdc = _which_hdc(ctx)
        if not hdc:
            raise RuntimeUnavailable("hdc is not installed", hint="Install HarmonyOS command-line tools and set harmony.hdc, or use backend=lite; see docs/HARMONY.md.")
        serial = sb.get("config", {}).get("hdc_serial") or (ctx.cfg.get("harmony", {}) or {}).get("hdc_serial")
        targets = [t["serial"] for t in _hdc_targets(hdc)]
        if serial:
            if serial in targets:
                return hdc, serial
            raise RuntimeUnavailable(f"hdc target {serial} is not online", hint="Run `hdc list targets` / reconnect the device and retry.")
        if not targets:
            raise RuntimeUnavailable("no online hdc target", hint="Connect a HarmonyOS NEXT device (enable USB debugging) or start a DevEco emulator, then `hdc list targets`.")
        return hdc, targets[0]

    def _hdc(self, hdc: str, serial: str, args: List[str], timeout: float = 120) -> subprocess.CompletedProcess:
        # `hdc -t <serial>` selects the target; global commands ignore it.
        return subprocess.run([hdc, "-t", serial, *args], capture_output=True, text=True, timeout=timeout)

    # ---- install / launch / uninstall ------------------------------------
    def install(self, ctx, sb, pkg, blob_path, filename) -> Dict[str, Any]:
        meta = dict(pkg.get("meta") or {})
        package = meta.get("package") or pkg["name"]
        if sb["backend"] == "lite":
            base = ctx.paths(sb["id"])
            staged = base["blobs_stage"]
            staged.mkdir(parents=True, exist_ok=True)
            dest = staged / (filename or f"{pkg['name']}.hap")
            shutil.copy2(blob_path, dest)
            icon_rel = _extract_icon_rel(blob_path, str(base["workspace"]), meta.get("icon"))
            return {
                "install_path": f"staged:{dest.relative_to(base['base'])}",
                "entry": meta.get("launch_activity"),
                "entry_type": "hap",
                "runnable": False,
                "meta": {
                    **meta,
                    "staged": True,
                    "icon_workspace_path": icon_rel,
                    "reason": "no HarmonyOS NEXT device is available (lite mode)",
                    "install_hint": "HarmonyOS NEXT cannot run in a Linux container (no binder/AOSP, no public x86 emulator). Connect a HarmonyOS NEXT device or DevEco emulator so `hdc list targets` shows it, then set harmony.hdc / create a sandbox with backend=hdc. See docs/HARMONY.md.",
                },
            }
        hdc, serial = self._serial(ctx, sb)
        r = self._hdc(hdc, serial, ["install", "-r", blob_path], timeout=420)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0 or "success" not in out.lower():
            raise BackendError(f"hdc install failed: {out[-400:]}", hint="Check device storage, API level (min_api) and ABI (meta.abis); HarmonyOS NEXT devices are arm64-v8a.")
        icon_rel = _extract_icon_rel(blob_path, str(ctx.paths(sb["id"])["workspace"]), meta.get("icon"))
        return {"install_path": f"hdc:{serial}:{package}", "entry": meta.get("launch_activity"), "entry_type": "hap", "runnable": True, "meta": {**meta, "icon_workspace_path": icon_rel, "backend": "hdc", "serial": serial}}

    def launch(self, ctx, sb, pkg, args=None, *, wait=True, timeout=None, new_session=False) -> Dict[str, Any]:
        if sb["backend"] == "lite" or not pkg.get("runnable"):
            hint = (pkg.get("meta") or {}).get("install_hint") or "No HarmonyOS NEXT backend is available. See docs/HARMONY.md (hdc / lite)."
            raise RuntimeUnavailable(f"package {pkg['name']} is staged only; cannot launch without a HarmonyOS NEXT device", hint=hint)
        meta = pkg.get("meta") or {}
        package = meta.get("package") or pkg["name"]
        ability = meta.get("main_ability")
        if not ability:
            raise InvalidInput(f"package {pkg['name']} has no main ability in module.json", hint="Check module.json mainElement / abilities; pass meta override if needed.")
        hdc, serial = self._serial(ctx, sb)
        r = self._hdc(hdc, serial, ["shell", "aa", "start", "-a", str(ability), "-b", str(package), *(args or [])], timeout=60)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0 or "error" in out.lower():
            raise BackendError(f"hdc launch failed: {out[-300:]}")
        return {"ok": True, "started": True, "sandbox_id": sb["id"], "runtime": "harmony", "backend": "hdc", "package": package, "activity": f"{package}/{ability}", "output": out.strip()[-400:], "hint": "Capture with android.screenshot {sandbox_id} (served by the harmony runtime) or inspect state via sandbox.exec running `hdc shell` commands."}

    def uninstall(self, ctx, sb, pkg) -> Dict[str, Any]:
        meta = pkg.get("meta") or {}
        package = meta.get("package") or pkg["name"]
        if sb["backend"] == "lite":
            base = ctx.paths(sb["id"])
            staged = base["base"] / str(pkg.get("install_path", "")).split(":", 1)[-1]
            if staged.exists():
                staged.unlink()
                return {"removed": [str(staged)]}
            return {"removed": []}
        hdc, serial = self._serial(ctx, sb)
        r = self._hdc(hdc, serial, ["shell", "bm", "uninstall", "-n", package], timeout=60)
        if "success" not in ((r.stdout or "") + (r.stderr or "")).lower():
            raise BackendError(f"hdc uninstall failed: {(r.stderr or r.stdout)[-300:]}")
        return {"removed": [package]}

    # ---- device operations ----------------------------------------------
    def exec_command(self, ctx, sb, cmd, *, shell=True, cwd=None, env=None, timeout=None, stdin=None, network=None):
        if sb["backend"] == "lite":
            raise RuntimeUnavailable("HarmonyOS lite backend has no shell", hint="Connect a HarmonyOS NEXT device via hdc; see docs/HARMONY.md.")
        hdc, serial = self._serial(ctx, sb)
        argv = ["shell", str(cmd)] if shell else ["shell", *[str(x) for x in cmd]]
        start = time.time()
        r = self._hdc(hdc, serial, argv, timeout=float(timeout or 60))
        return {
            "ok": r.returncode == 0,
            "exit_code": r.returncode,
            "stdout": r.stdout,
            "stderr": r.stderr,
            "timed_out": False,
            "duration_ms": int((time.time() - start) * 1000),
            "truncated": False,
            "sandbox_id": sb["id"],
            "runtime": "harmony",
            "backend": "hdc",
            "isolation": ["harmony-device"],
            "command": str(cmd),
        }

    def screenshot(self, ctx, sb) -> Dict[str, Any]:
        if sb["backend"] == "lite":
            raise RuntimeUnavailable("HarmonyOS screenshot needs a real HarmonyOS NEXT device via hdc", hint="Connect a device; see docs/HARMONY.md.")
        base = ctx.paths(sb["id"])
        out_dir = Path(base["workspace"]) / "screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        remote = f"/data/local/tmp/aisb_{int(time.time() * 1000)}.jpeg"
        out = out_dir / f"harmony_{int(time.time() * 1000)}.jpeg"
        hdc, serial = self._serial(ctx, sb)
        r = self._hdc(hdc, serial, ["shell", "snapshot_display", "-f", remote], timeout=30)
        if r.returncode != 0:
            raise BackendError(f"hdc snapshot_display failed: {(r.stderr or r.stdout)[-200:]}")
        r = self._hdc(hdc, serial, ["file", "recv", remote, str(out)], timeout=30)
        if r.returncode != 0 or not out.exists():
            raise BackendError(f"hdc file recv failed: {(r.stderr or r.stdout)[-200:]}")
        self._hdc(hdc, serial, ["shell", "rm", "-f", remote], timeout=15)
        return {"path": str(out), "rel_path": f"screenshots/{out.name}", "size": out.stat().st_size, "sha256": sha256_file(out), "mime": "image/jpeg"}

    def input(self, ctx, sb, action: str, **kw: Any) -> Dict[str, Any]:
        if sb["backend"] == "lite":
            raise RuntimeUnavailable("HarmonyOS input needs a real HarmonyOS NEXT device via hdc", hint="Connect a device; see docs/HARMONY.md.")
        if action == "tap":
            cmd = ["uitest", "uiInput", "click", str(int(kw["x"])), str(int(kw["y"]))]
        elif action == "swipe":
            cmd = ["uitest", "uiInput", "swipe", str(int(kw["x1"])), str(int(kw["y1"])), str(int(kw["x2"])), str(int(kw["y2"])), str(int(kw.get("duration_ms", 300)))]
        elif action == "text":
            cmd = ["uitest", "uiInput", "inputText", str(kw.get("text", ""))]
        elif action == "key":
            key = str(kw.get("keycode", "Back")).replace("KEYCODE_", "").lower()
            key = {"home": "Home", "back": "Back"}.get(key, str(kw.get("keycode", "Back")))
            cmd = ["uitest", "uiInput", "keyEvent", key]
        else:
            raise InvalidInput(f"unknown harmony input action: {action}", hint="Use tap, swipe, text or key.")
        hdc, serial = self._serial(ctx, sb)
        r = self._hdc(hdc, serial, ["shell", *cmd], timeout=30)
        if r.returncode != 0:
            raise BackendError(f"harmony input failed: {(r.stderr or r.stdout)[-200:]}")
        return {"ok": True, "action": action, **{k: v for k, v in kw.items() if k != "text"}}
