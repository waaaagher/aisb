"""Windows runtime: Wine (real, headless-capable) with a QEMU VM scaffold.

Backends
--------
``wine``  Runs PE binaries and MSI/NSIS/Inno installers inside a private
          WINEPREFIX.  GUI apps get a virtual X display that the AI can
          screenshot and control (see :mod:`aisb.runtimes.display`).
``qemu``  Optional full-Windows VM: ``sandbox.start`` boots the configured
          qcow2 in snapshot mode with an RDP port forward.  Package
          install/launch inside the VM is intentionally not automated in
          v0.1 (license-bound images, no guest agent).
``lite``  No Windows compatibility layer present: packages are still stored,
          analyzed (architecture, subsystem, .NET, installer type) and
          visible to the AI, but cannot be launched.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..core.budget import acquire_heavy, budget_active, emulator_budget, nice_prefix, release_heavy, thread_env, update_heavy_child, wine_xvfb_screen
from ..core.errors import BackendError, InvalidInput, RuntimeUnavailable
from ..core.util import gen_id, now_ts
from .base import BaseRuntime
from .proc import run_process

WINEDEBUG = "-all"
HOST_PATH = os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")


def _find_wine(ctx: Any) -> Optional[str]:
    configured = (ctx.cfg.get("wine", {}) or {}).get("binary")
    if configured and os.access(configured, os.X_OK):
        return configured
    for cand in ("/usr/bin/wine", "/usr/local/bin/wine", "/usr/lib/wine/wine64"):
        if os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("wine") or shutil.which("wine64")


def _find_qemu(ctx: Any) -> Optional[str]:
    configured = (ctx.cfg.get("windows", {}) or {}).get("qemu_binary")
    if configured and os.access(configured, os.X_OK):
        return configured
    return shutil.which("qemu-system-x86_64")


def _pid_alive(pid: Any) -> bool:
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _wine_version(exe: str) -> Optional[str]:
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10, env={**os.environ, "WINEDEBUG": WINEDEBUG})
        out = (r.stdout or r.stderr or "").strip().splitlines()
        for line in out:
            if "wine-" in line:
                return line.strip()
        return out[0] if out else None
    except Exception:
        return None


def _installer_kind(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            data = f.read(4_000_000).lower()
    except OSError:
        return None
    if b"inno setup" in data or b"innounp" in data:
        return "inno"
    if b"nullsoft" in data or b"nsis" in data:
        return "nsis"
    if b"wix" in data or b"windows installer" in data:
        return "msi_like"
    return None


def _installer_args(kind: Optional[str]) -> List[str]:
    if kind == "inno":
        return ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"]
    return ["/S"]


def _clean_stderr(text: str) -> str:
    keep = []
    for line in (text or "").splitlines():
        low = line.strip().lower()
        if low.startswith(("fixme:", "wine: reading", "wine: created", "it looks like wine32", "multiarch needs", "wine64 ")):
            continue
        keep.append(line)
    return "\n".join(keep)


def _clean_wine_stdout(text: str) -> str:
    keep = []
    for line in (text or "").splitlines():
        low = line.strip().lower()
        if low.startswith("x connection to") or low.startswith("waiting for x server") or "fixed to /tmp" in low:
            continue
        keep.append(line)
    return "\n".join(keep)


class WindowsRuntime(BaseRuntime):
    name = "windows"
    formats = {"exe", "msi", "zip", "bat", "cmd"}
    description = "Run Windows apps with Wine in a private prefix; optional QEMU VM lifecycle"

    # ---- probing ---------------------------------------------------------
    def backends(self, ctx: Any) -> List[Dict[str, Any]]:
        wine = _find_wine(ctx)
        wine_ok = bool(wine)
        version = _wine_version(wine) if wine else None
        qemu = _find_qemu(ctx)
        qcow2 = (ctx.cfg.get("windows", {}) or {}).get("qcow2")
        qemu_ok = bool(qemu and qcow2 and Path(qcow2).exists())
        return [
            {
                "name": "wine",
                "available": wine_ok,
                "version": version,
                "path": wine,
                "detail": "headless Wine prefix per sandbox; console programs avoid Xvfb, GUI installers use a budget-sized xvfb-run screen",
                "hint": None if wine_ok else "Install Wine: `sudo apt-get install -y wine64 wine` (Debian/Ubuntu) or `sudo dnf install wine`.",
            },
            {
                "name": "qemu",
                "available": qemu_ok,
                "version": (subprocess.run([qemu, "--version"], capture_output=True, text=True, timeout=5).stdout.splitlines()[0] if qemu_ok and qemu else None),
                "detail": "full Windows VM (snapshot mode + RDP forward); lifecycle only in v0.1",
                "hint": "Install qemu-system-x86 and set windows.qcow2 to a Windows image; see docs/WINDOWS.md#qemu-vm.",
            },
            {"name": "lite", "available": True, "version": "static", "detail": "stage + static analysis only (no execution)", "hint": None},
        ]

    def default_backend(self, ctx: Any) -> str:
        if _find_wine(ctx):
            return "wine"
        return "lite"

    # ---- prefix helpers --------------------------------------------------
    def _prefix(self, ctx: Any, sb: Dict[str, Any]) -> Path:
        return ctx.paths(sb["id"])["base"] / "wineprefix"

    def _env(self, ctx: Any, sb: Dict[str, Any], display: Optional[str] = None, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        base = ctx.paths(sb["id"])
        prefix = self._prefix(ctx, sb)
        env = {
            "PATH": HOST_PATH,
            "HOME": str(base["home"]),
            "USER": "aisb",
            "LOGNAME": "aisb",
            "WINEPREFIX": str(prefix),
            "WINEARCH": "win64",
            "WINEDEBUG": WINEDEBUG,
            "WINEDLLOVERRIDES": "mscoree,mshtml=;winemenubuilder.exe=d;winedbg.exe=d",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            # NOTE: do NOT set TMPDIR/TMP/TEMP here: Wine 9's wineboot aborts with
            # "free(): invalid pointer" when TMPDIR points at a custom directory.
            "XDG_CACHE_HOME": str(base["base"] / "cache"),
            "XDG_CONFIG_HOME": str(base["base"] / "config"),
            "XDG_DATA_HOME": str(base["base"] / "data"),
        }
        for k, v in thread_env(ctx).items():
            env.setdefault(k, str(v))
        if display:
            env["DISPLAY"] = display
        if extra:
            env.update({str(k): str(v) for k, v in extra.items()})
        return env

    @contextlib.contextmanager
    def _lock(self, ctx: Any, sb: Dict[str, Any]) -> Iterator[None]:
        base = ctx.paths(sb["id"])["base"]
        base.mkdir(parents=True, exist_ok=True)
        with open(base / "wine.lock", "w") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def _xvfb_prefix(self, ctx: Any, *, gui: bool = True) -> List[str]:
        """xvfb-run wrapper for GUI Wine work; console programs never start Xvfb."""
        if not gui:
            return []
        if shutil.which("xvfb-run") and (ctx.cfg.get("wine", {}) or {}).get("use_xvfb", True):
            return ["xvfb-run", "-a", "-s", f"-screen 0 {wine_xvfb_screen(ctx)} -nolisten tcp"]
        return []

    def ensure_prefix(self, ctx: Any, sb: Dict[str, Any]) -> Path:
        wine = _find_wine(ctx)
        if not wine:
            raise RuntimeUnavailable("Wine is not installed", hint="apt-get install -y wine64 wine (see docs/WINDOWS.md)")
        prefix = self._prefix(ctx, sb)
        if (prefix / "system.reg").exists():
            return prefix
        with self._lock(ctx, sb):
            if (prefix / "system.reg").exists():
                return prefix
            prefix.mkdir(parents=True, exist_ok=True)
            env = self._env(ctx, sb)
            argv = [*self._xvfb_prefix(ctx), wine, "wineboot", "-i"]
            if shutil.which("wineboot"):
                argv = [*self._xvfb_prefix(ctx), shutil.which("wineboot") or "wineboot", "-i"]
            try:
                res = run_process(argv, env=env, timeout=240, max_output=32768, log_dir=str(ctx.cfg.logs_dir), log_prefix=f"wineboot_{sb['id']}")
            except FileNotFoundError as exc:
                raise BackendError(f"cannot start wineboot: {exc}") from exc
            for _ in range(10):
                if (prefix / "system.reg").exists():
                    break
                time.sleep(0.5)
            if not (prefix / "system.reg").exists():
                raise BackendError(
                    "Wine prefix initialisation failed",
                    hint=f"Inspect {res.get('output_ref')} or run `aisb doctor --json` for the Wine backend.",
                    details={"exit_code": res.get("exit_code"), "stderr": _clean_stderr(res.get("stderr", ""))[-500:]},
                )
        return prefix

    def _run_wine(self, ctx, sb, wine_args: List[str], *, timeout: float = 240, display: Optional[str] = None, extra_env: Optional[Dict[str, str]] = None, stdin: Optional[bytes] = None, gui: bool = False) -> Dict[str, Any]:
        wine = _find_wine(ctx)
        if not wine:
            raise RuntimeUnavailable("Wine is not installed", hint="apt-get install -y wine64 wine")
        env = self._env(ctx, sb, display=display, extra=extra_env)
        prefix = self._xvfb_prefix(ctx, gui=True) if (display is None and gui) else []
        argv = [*prefix, wine, *wine_args]
        try:
            res = run_process(argv, env=env, timeout=timeout, stdin=stdin, max_output=int(ctx.cfg.get("max_output_bytes", 262144)), log_dir=str(ctx.cfg.logs_dir / "exec"), log_prefix=f"wine_{sb['id']}")
        except FileNotFoundError as exc:
            raise BackendError(f"cannot execute wine: {exc}") from exc
        res["stderr"] = _clean_stderr(res.get("stderr", ""))
        res["stdout"] = _clean_wine_stdout(res.get("stdout", ""))
        return res

    def _exe_index(self, prefix: Path) -> Dict[str, Tuple[int, float]]:
        out: Dict[str, Tuple[int, float]] = {}
        drive_c = prefix / "drive_c"
        if not drive_c.exists():
            return out
        for p in drive_c.rglob("*.exe"):
            try:
                rel = str(p.relative_to(prefix))
                st = p.stat()
                out[rel] = (st.st_size, st.st_mtime)
            except OSError:
                continue
            if len(out) > 20000:
                break
        return out

    def _pick_entry(self, prefix: Path, new_rels: List[str]) -> Optional[str]:
        def score(rel: str) -> Tuple[int, int, int]:
            low = rel.lower()
            bad = any(k in low for k in ("\\unins", "/unins", "vcredist", "dotnet", "setup", "update", "crash", "redist", "report", "helper", "driver", "install"))
            prog = 0 if ("program files" in low or "appdata" in low) else 1
            try:
                size = (prefix / rel).stat().st_size
            except OSError:
                size = 0
            return (1 if bad else 0, prog, -size)

        cands = [r for r in new_rels if not r.lower().endswith("unins000.exe")]
        if not cands:
            return None
        cands.sort(key=score)
        return cands[0]

    def _record_created(self, prefix: Path, new_rels: List[str]) -> Dict[str, Any]:
        uninstaller = None
        dirs = set()
        drive_c = prefix / "drive_c"
        for rel in new_rels:
            low = rel.lower()
            if "unins" in low and low.endswith(".exe"):
                uninstaller = rel
            try:
                rel_inside = Path(rel).relative_to("drive_c")
                if len(rel_inside.parts) >= 2:
                    dirs.add(str(Path("drive_c") / rel_inside.parts[0] / rel_inside.parts[1]))
            except Exception:
                pass
        return {"created_dirs": sorted(dirs), "uninstaller": uninstaller, "created_exes": new_rels[:200]}

    # ---- install ---------------------------------------------------------
    def install(self, ctx, sb, pkg, blob_path, filename) -> Dict[str, Any]:
        fmt = pkg["format"]
        backend = sb["backend"]
        meta = pkg.get("meta") or {}
        base = ctx.paths(sb["id"])
        if backend != "wine":
            if backend == "qemu":
                raise RuntimeUnavailable(
                    "QEMU backend does not automate package installation in v0.1",
                    hint="Use backend=wine for install/launch, or copy the installer into the VM via RDP. See docs/WINDOWS.md#qemu-vm.",
                )
            staged = base["blobs_stage"]
            staged.mkdir(parents=True, exist_ok=True)
            dest = staged / (filename or "package.bin")
            shutil.copy2(blob_path, dest)
            return {
                "install_path": f"staged:{dest.relative_to(base['base'])}",
                "entry": None,
                "entry_type": "staged",
                "runnable": False,
                "meta": {
                    "staged": True,
                    "reason": "wine backend unavailable",
                    "install_hint": "Install Wine (`sudo apt-get install -y wine64 wine`) and re-create the sandbox with backend=wine, or use a host with Wine; run `aisb doctor --json`.",
                },
            }
        prefix = self.ensure_prefix(ctx, sb)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", pkg["name"]).strip("._") or "app"
        with self._lock(ctx, sb):
            before = self._exe_index(prefix)
            drive_c = prefix / "drive_c"
            if fmt == "exe":
                app_dir = drive_c / "aisb" / "apps" / safe_name
                app_dir.mkdir(parents=True, exist_ok=True)
                dest = app_dir / (filename or f"{safe_name}.exe")
                shutil.copy2(blob_path, dest)
                installer = bool(meta.get("installer_hint")) or _installer_kind(blob_path) is not None
                if installer:
                    kind = _installer_kind(blob_path)
                    res = self._run_wine(ctx, sb, [str(dest), *_installer_args(kind)], timeout=300, gui=True)
                    after = self._exe_index(prefix)
                    new_rels = sorted(set(after) - set(before))
                    entry = self._pick_entry(prefix, new_rels)
                    info = self._record_created(prefix, new_rels)
                    info["installer"] = kind or "generic"
                    info["silent_args"] = _installer_args(kind)
                    info["install_exit_code"] = res.get("exit_code")
                    info["install_log"] = res.get("output_ref")
                    info["portable"] = False
                    if not entry:
                        return {
                            "install_path": str(dest.relative_to(prefix)), "entry": None, "entry_type": "exe", "runnable": False,
                            "meta": {**meta, **info, "warning": "installer finished but no new .exe was detected; check install_log"},
                        }
                    return {"install_path": str(dest.relative_to(prefix)), "entry": entry, "entry_type": "exe", "runnable": True, "meta": {**meta, **info, "windows_path": _win_path(entry)}}
                return {
                    "install_path": str(dest.relative_to(prefix)), "entry": str(dest.relative_to(prefix)), "entry_type": "exe", "runnable": True,
                    "meta": {**meta, "portable": True, "windows_path": _win_path(str(dest.relative_to(prefix)))},
                }
            if fmt == "msi":
                msi_dir = drive_c / "aisb" / "msi"
                msi_dir.mkdir(parents=True, exist_ok=True)
                dest = msi_dir / (filename or f"{safe_name}.msi")
                shutil.copy2(blob_path, dest)
                win_msi = "Z:" + str(dest).replace("/", "\\")
                res = self._run_wine(ctx, sb, ["msiexec", "/i", win_msi, "/qn", "/norestart"], timeout=360)
                after = self._exe_index(prefix)
                new_rels = sorted(set(after) - set(before))
                entry = self._pick_entry(prefix, new_rels)
                info = self._record_created(prefix, new_rels)
                info.update({"installer": "msi", "install_exit_code": res.get("exit_code"), "install_log": res.get("output_ref"), "portable": False, "msi": str(dest.relative_to(prefix))})
                if not entry:
                    return {"install_path": str(dest.relative_to(prefix)), "entry": None, "entry_type": "msi", "runnable": False, "meta": {**meta, **info, "warning": "msi install produced no new exe"}}
                return {"install_path": str(dest.relative_to(prefix)), "entry": entry, "entry_type": "exe", "runnable": True, "meta": {**meta, **info, "windows_path": _win_path(entry)}}
            if fmt == "zip":
                app_dir = drive_c / "aisb" / "apps" / safe_name
                app_dir.mkdir(parents=True, exist_ok=True)
                _safe_unzip(blob_path, app_dir)
                after = self._exe_index(prefix)
                new_rels = sorted(set(after) - set(before))
                entry = self._pick_entry(prefix, new_rels)
                return {"install_path": str(app_dir.relative_to(prefix)), "entry": entry, "entry_type": "exe", "runnable": bool(entry), "meta": {**meta, "portable": True}}
            if fmt in ("bat", "cmd"):
                app_dir = drive_c / "aisb" / "apps" / safe_name
                app_dir.mkdir(parents=True, exist_ok=True)
                dest = app_dir / (filename or f"{safe_name}.bat")
                shutil.copy2(blob_path, dest)
                return {"install_path": str(dest.relative_to(prefix)), "entry": str(dest.relative_to(prefix)), "entry_type": "batch", "runnable": True, "meta": {**meta, "portable": True}}
        raise RuntimeUnavailable(f"format {fmt} is not installable on windows", hint="Supported: exe, msi, zip, bat, cmd")

    # ---- launch ----------------------------------------------------------
    def launch(self, ctx, sb, pkg, args=None, *, wait: Optional[bool] = None, timeout=None, new_session=False) -> Dict[str, Any]:
        if not pkg.get("runnable") or sb["backend"] != "wine":
            hint = (pkg.get("meta") or {}).get("install_hint") or "This package is staged only. Install Wine (apt-get install -y wine64 wine) or use a Windows/Wine-capable host; run `aisb doctor`."
            raise RuntimeUnavailable(f"package {pkg['name']} is not runnable on backend {sb['backend']}", hint=hint)
        prefix = self._prefix(ctx, sb)
        entry = pkg.get("entry") or ""
        full = (prefix / entry).resolve()
        base = ctx.paths(sb["id"])
        if not str(full).startswith(str(prefix.resolve())):
            raise InvalidInput("package entry escapes the Wine prefix")
        if not full.exists():
            raise BackendError(f"entry binary missing: {entry}", hint="Reinstall the package; the prefix may have been reset.")
        wine = _find_wine(ctx)
        pmeta = pkg.get("meta") or {}
        is_gui = bool(pmeta.get("is_gui")) or pmeta.get("subsystem") == "windows_gui"
        if wait is None:
            wait = not is_gui
        if pkg.get("entry_type") == "batch":
            wine_args = ["cmd", "/c", str(full), *(args or [])]
        else:
            wine_args = [str(full), *(args or [])]
        display_info = None
        display_ready = False
        d = sb.get("config", {}).get("display")
        if d and d.get("pid"):
            try:
                os.kill(int(d["pid"]), 0)
                display_ready = True
                display_info = d
            except OSError:
                display_ready = False
        if is_gui and not display_ready:
            try:
                display_info = ctx.display.start(sb)
                display_ready = True
            except Exception:
                display_info = None
        display = display_info["display"] if display_ready else None
        env = self._env(ctx, sb, display=display)
        # Console programs run headless without Xvfb; GUI programs use the virtual
        # display when available, falling back to a budget-sized xvfb-run.
        gui_xvfb = self._xvfb_prefix(ctx, gui=True) if (display is None and is_gui) else []
        argv = [*gui_xvfb, wine or "wine", *wine_args]
        log_dir = ctx.cfg.logs_dir / "exec"
        if not wait:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"wine_{sb['id']}_{int(now_ts())}.log"
            with open(log_path, "wb") as logf:
                proc = subprocess.Popen(argv, env=env, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
            return {
                "ok": True, "started": True, "detached": True, "pid": proc.pid, "sandbox_id": sb["id"], "runtime": "windows", "backend": "wine",
                "entry": entry, "gui": is_gui, "display": display_info, "log": str(log_path),
                "hint": ("GUI app started on the virtual display. Call display.screenshot to see it, then display.click/type/key to operate it." if is_gui else "Process started detached; read the log file for output."),
            }
        t = float(timeout if timeout is not None else ctx.cfg.get("default_timeout", 60))
        t = min(t, float(ctx.cfg.get("max_timeout", 1800)))
        try:
            res = run_process(argv, env=env, timeout=t, max_output=int(ctx.cfg.get("max_output_bytes", 262144)), log_dir=str(log_dir), log_prefix=f"wine_{sb['id']}")
        except FileNotFoundError as exc:
            raise BackendError(f"cannot start wine: {exc}") from exc
        res["stderr"] = _clean_stderr(res.get("stderr", ""))
        res["stdout"] = _clean_wine_stdout(res.get("stdout", ""))
        return {
            "ok": res["exit_code"] == 0 and not res["timed_out"], **res,
            "sandbox_id": sb["id"], "runtime": "windows", "backend": "wine", "entry": entry,
            "gui": is_gui, "display": display_info, "isolation": ["wine-prefix"],
        }

    # ---- uninstall -------------------------------------------------------
    def uninstall(self, ctx, sb, pkg) -> Dict[str, Any]:
        base = ctx.paths(sb["id"])
        pmeta = pkg.get("meta") or {}
        removed: List[str] = []
        if sb["backend"] == "wine":
            prefix = self._prefix(ctx, sb)
            if pmeta.get("staged"):
                staged = base["base"] / str(pkg.get("install_path", "")).split(":", 1)[-1]
                if staged.exists():
                    staged.unlink()
                    removed.append(str(staged))
                return {"removed": removed}
            if pmeta.get("uninstaller"):
                unins = prefix / pmeta["uninstaller"]
                if unins.exists():
                    self._run_wine(ctx, sb, [str(unins), "/S"], timeout=120, gui=True)
                    removed.append(str(unins))
            for rel in pmeta.get("created_dirs") or []:
                d = prefix / rel
                if d.exists() and d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
                    removed.append(str(d))
            app_dir = prefix / "drive_c" / "aisb" / "apps" / re.sub(r"[^A-Za-z0-9._-]+", "_", pkg["name"]).strip("._")
            if app_dir.exists():
                shutil.rmtree(app_dir, ignore_errors=True)
                removed.append(str(app_dir))
            msi = pmeta.get("msi")
            if msi:
                f = prefix / msi
                if f.exists():
                    self._run_wine(ctx, sb, ["msiexec", "/x", "Z:" + str(f).replace("/", "\\"), "/qn"], timeout=180)
                    f.unlink()
                    removed.append(str(f))
        return {"removed": removed}

    # ---- vm lifecycle ----------------------------------------------------
    def start(self, ctx, sb):
        if sb["backend"] == "qemu":
            existing = sb.get("config", {}).get("qemu_pid")
            if existing and _pid_alive(existing):
                return {"status": "running", "pid": int(existing), "rdp": sb.get("config", {}).get("rdp"), "reused": True, "note": "VM is already running; reuse the existing instance or sandbox.stop it first."}
            wcfg = ctx.cfg.get("windows", {}) or {}
            qemu = _find_qemu(ctx)
            qcow2 = wcfg.get("qcow2")
            if not qemu or not qcow2 or not Path(qcow2).exists():
                raise RuntimeUnavailable("QEMU backend is not configured", hint="Set windows.qcow2 and install qemu-system-x86; see docs/WINDOWS.md#qemu-vm.")
            base = ctx.paths(sb["id"])
            rdp_port = int(wcfg.get("rdp_port", 13389))
            accel = ["-enable-kvm"] if os.path.exists("/dev/kvm") else ["-accel", "tcg"]
            qb = emulator_budget(ctx, int(wcfg.get("qemu_memory_mb", 4096)), 2)
            nice = nice_prefix(ctx)
            # One heavy backend at a time on small hosts; raises E_BUSY when another is live.
            acquire_heavy(ctx, sb["id"], "windows", "qemu")
            argv = [
                *nice, qemu, *accel,
                "-m", str(qb["memory_mb"]), "-smp", str(qb["cores"]), "-snapshot",
                "-drive", f"file={qcow2},format=qcow2,if=virtio",
                "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{rdp_port}-:3389",
                "-display", "none", "-vga", "std",
            ]
            log_path = ctx.cfg.logs_dir / f"qemu_{sb['id']}.log"
            try:
                with open(log_path, "wb") as logf:
                    proc = subprocess.Popen(argv, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
            except Exception:
                release_heavy(ctx, sb["id"])
                raise
            update_heavy_child(ctx, sb["id"], proc.pid)
            self.sandboxes_update(ctx, sb, {"qemu_pid": proc.pid, "rdp": f"127.0.0.1:{rdp_port}", "memory_mb": qb["memory_mb"], "cores": qb["cores"], "qemu_budget": {"profile": qb["profile"], "active": qb["active"], "capped_memory": qb["capped_memory"], "capped_cores": qb["capped_cores"]}})
            return {"status": "running", "pid": proc.pid, "rdp": f"127.0.0.1:{rdp_port}", "memory_mb": qb["memory_mb"], "cores": qb["cores"], "note": "Connect with any RDP client; VM runs in snapshot mode so disk changes are discarded on stop."}
        return {"status": "running"}

    def stop(self, ctx, sb):
        info = sb.get("config", {}).get("qemu_pid")
        if info:
            try:
                os.killpg(int(info), 15)
            except Exception:
                try:
                    os.kill(int(info), 15)
                except OSError:
                    pass
            self.sandboxes_update(ctx, sb, {"qemu_pid": None})
        if sb.get("backend") == "qemu":
            release_heavy(ctx, sb["id"])
        return {"status": "stopped"}

    def cleanup(self, ctx, sb):
        try:
            if sb.get("backend") == "qemu" and sb.get("config", {}).get("qemu_pid"):
                self.stop(ctx, sb)
        finally:
            if sb.get("backend") == "qemu":
                release_heavy(ctx, sb["id"])

    @staticmethod
    def sandboxes_update(ctx, sb, patch):
        ctx.sandboxes.update_config(sb["id"], patch)
        sb.setdefault("config", {}).update(patch)

    def exec_command(self, ctx, sb, cmd, *, shell=True, cwd=None, env=None, timeout=None, stdin=None, network=None):
        if sb["backend"] == "wine":
            prefix = self._prefix(ctx, sb)
            cmdline = str(cmd)
            res = self._run_wine(ctx, sb, ["cmd", "/c", cmdline], timeout=float(timeout or ctx.cfg.get("default_timeout", 60)), extra_env=env)
            return {"ok": res["exit_code"] == 0 and not res["timed_out"], **res, "sandbox_id": sb["id"], "runtime": "windows", "backend": "wine", "cwd": "C:\\", "isolation": ["wine-prefix"]}
        raise RuntimeUnavailable("exec is only implemented for the wine backend in v0.1", hint="Use `sandbox.launch` for installed apps or start the QEMU VM via sandbox.start and connect over RDP.")


def _win_path(rel: str) -> str:
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if parts and parts[0].lower() == "drive_c":
        parts = parts[1:]
    return "C:\\" + "\\".join(parts)


def _safe_unzip(archive: str, dest: Path) -> None:
    dest_abs = os.path.realpath(str(dest))
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            target = os.path.realpath(os.path.join(dest_abs, info.filename))
            if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
                continue
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
