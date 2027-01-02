"""Host-size profiles, resource budgets and heavy-backend admission control.

A 2 vCPU / 4 GB cloud host can run the compatibility backends (native, chroot,
Wine, Android lite/adb) comfortably, but only one heavy backend at a time:
Android Emulator, Android QEMU, Waydroid or the Windows QEMU VM.  This module
turns :mod:`aisb.core.hostinfo` into one deterministic policy snapshot:

* ``small`` / ``standard`` host profile (cgroup-aware CPU + memory);
* per-command CPU/RAM thread caps and ``nice`` for sandboxed commands;
* a persistent single-instance lock for heavy backends (``E_BUSY``);
* emulator guest memory/core caps and the Xvfb screen budget for Wine.

Facts are measured from the host; policy values are defaults that can be
overridden through the ``budget.*`` config section.
"""
from __future__ import annotations

import copy
import fcntl
import functools
import json
import os
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .errors import Conflict
from .hostinfo import effective_cpu_count, effective_memory_mb, host_info

# (runtime, backend) pairs that each reserve a large slice of host CPU/RAM.
HEAVY_BACKENDS = frozenset(
    {
        ("android", "emulator"),
        ("android", "qemu"),
        ("android", "waydroid"),
        ("windows", "qemu"),
    }
)

SMALL_CPU_MAX = 2
SMALL_MEM_MAX_MB = 4608
DEFAULT_THREAD_ENV = {
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
}
HEAVY_START_GRACE_S = 120.0


def is_heavy(runtime: str, backend: str) -> bool:
    return (str(runtime), str(backend)) in HEAVY_BACKENDS


def _budget_cfg(ctx: Any) -> Dict[str, Any]:
    return dict(ctx.cfg.get("budget", {}) or {}) if ctx is not None else {}


def _profile_from_info(info: Dict[str, Any], *, quick: bool = True) -> Dict[str, Any]:
    cpu = int(info.get("cpu_count") or 1)
    mem = info.get("memory_mb")
    mem_i = int(mem) if mem else 0
    reasons: List[str] = []
    if cpu <= SMALL_CPU_MAX:
        reasons.append(f"cpu_count={cpu} <= {SMALL_CPU_MAX}")
    if mem_i and mem_i <= SMALL_MEM_MAX_MB:
        reasons.append(f"memory_mb={mem_i} <= {SMALL_MEM_MAX_MB}")
    small = bool(reasons)
    return {
        "profile": "small" if small else "standard",
        "small": small,
        "reasons": reasons,
        "cpu_count": cpu,
        "memory_mb": mem_i or None,
        "kvm": bool(info.get("kvm")),
        "binder": bool(info.get("binder")),
        "compat": {
            "proot": bool(shutil.which("proot")),
            "bwrap": bool(shutil.which("bwrap")),
            "qemu_user_x86_64": bool(shutil.which("qemu-x86_64")),
            "qemu_user_aarch64": bool(shutil.which("qemu-aarch64")),
        },
    }


@functools.lru_cache(maxsize=1)
def _detected_profile() -> Dict[str, Any]:
    # Host resources and installed compatibility binaries do not change during a process
    # run; cache once so hot paths (sandbox.exec / system.host) stay sub-millisecond.
    return _profile_from_info(host_info())


def host_profile(info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Classify a host as ``small`` (<=2 effective vCPU or <=4.5 GB RAM) or ``standard``."""
    if info is None:
        cached = _detected_profile()
        return {**cached, "reasons": list(cached["reasons"]), "compat": dict(cached["compat"])}
    return _profile_from_info(info)


def resolve_profile(ctx: Any) -> Dict[str, Any]:
    """Host profile with optional ``budget.profile_override`` for reproducible runs/tests."""
    prof = host_profile()
    override = _budget_cfg(ctx).get("profile_override")
    if override in ("small", "standard"):
        prof["detected_profile"] = prof["profile"]
        prof["profile"] = override
        prof["small"] = override == "small"
        prof["override"] = override
    return prof


def budget_active(ctx: Any, profile: Optional[Dict[str, Any]] = None) -> bool:
    """Whether the small-host budget policy applies to this context."""
    bcfg = _budget_cfg(ctx)
    if not bcfg.get("enabled", True):
        return False
    if not bcfg.get("only_small", True):
        return True
    prof = profile or resolve_profile(ctx)
    return prof["profile"] == "small"


def thread_env(ctx: Any) -> Dict[str, str]:
    """Default per-command thread caps on small hosts (empty when inactive/disabled)."""
    if not budget_active(ctx):
        return {}
    bcfg = _budget_cfg(ctx)
    if not bcfg.get("thread_cap", True):
        return {}
    out = dict(DEFAULT_THREAD_ENV)
    custom = bcfg.get("thread_env") or {}
    if isinstance(custom, dict):
        for k, v in custom.items():
            if isinstance(k, str) and k and v is not None:
                out[k] = str(v)
    return out


@functools.lru_cache(maxsize=1)
def _nice_bin() -> Optional[str]:
    return shutil.which("nice")


def nice_prefix(ctx: Any) -> List[str]:
    """``["nice", "-n", N]`` prefix for heavy/sandbox commands when budget is active."""
    if not budget_active(ctx):
        return []
    bcfg = _budget_cfg(ctx)
    if not bcfg.get("nice", True):
        return []
    if not _nice_bin():
        return []
    try:
        n = int(bcfg.get("nice_value", 10))
    except (TypeError, ValueError):
        n = 10
    return ["nice", "-n", str(max(0, min(19, n)))]


def wine_xvfb_screen(ctx: Any) -> str:
    """Xvfb ``WxHxD`` geometry: lighter 16-bit 800x600 on small hosts."""
    wcfg = ctx.cfg.get("wine", {}) or {} if ctx is not None else {}
    explicit = wcfg.get("xvfb_screen") or _budget_cfg(ctx).get("wine_xvfb_screen")
    if explicit:
        return str(explicit)
    if budget_active(ctx):
        return "800x600x16"
    return "1280x800x24"


def emulator_budget(ctx: Any, memory_mb: Optional[int] = None, cores: Optional[int] = None) -> Dict[str, Any]:
    """Effective Android Emulator guest RAM / vCPU count under the host budget.

    On small hosts the guest RAM is capped at 1024 MB (and at most 25% of
    effective RAM, rounded up to 128 MB with a 512 MB floor) and vCPUs at 2.
    """
    from .hostinfo import suggest_emulator_cores, suggest_emulator_memory

    prof = resolve_profile(ctx)
    host_mem = prof.get("memory_mb")
    host_cpus = int(prof.get("cpu_count") or 1)
    if memory_mb is None:
        mem = suggest_emulator_memory(host_mem)
        cores_val = suggest_emulator_cores(host_cpus, mem)
    else:
        mem = int(memory_mb)
        cores_val = int(cores) if cores else suggest_emulator_cores(host_cpus, mem)
    cores_val = int(cores_val or 1)
    capped_mem = False
    capped_cores = False
    active = budget_active(ctx, prof)
    if active:
        cap = 1024
        if host_mem:
            raw = min(1024, int(host_mem * 0.25))
            cap = max(512, ((raw + 127) // 128) * 128)
        if mem > cap:
            mem = cap
            capped_mem = True
        if cores_val > 2:
            cores_val = 2
            capped_cores = True
        if memory_mb is not None and cores is None:
            # explicit memory must still size cores from the capped guest RAM
            cores_val = min(2, suggest_emulator_cores(host_cpus, mem))
    return {
        "memory_mb": max(256, int(mem)),
        "cores": max(1, cores_val),
        "capped_memory": capped_mem,
        "capped_cores": capped_cores,
        "active": active,
        "profile": prof["profile"],
        "nice_prefix": nice_prefix(ctx),
    }


# ---- heavy-backend single-instance lock ------------------------------------

def _heavy_paths(ctx: Any):
    run_dir = Path(ctx.cfg.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir / "heavy.json", run_dir / "heavy.lock"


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


@contextmanager
def _heavy_guard(ctx: Any) -> Iterator[None]:
    _state, lock_path = _heavy_paths(ctx)
    with open(lock_path, "a+", encoding="utf-8") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        except OSError:
            pass
        try:
            yield
        finally:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _read_heavy(ctx: Any) -> Optional[Dict[str, Any]]:
    state_path, _ = _heavy_paths(ctx)
    try:
        raw = state_path.read_text(encoding="utf-8")
        rec = json.loads(raw)
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def _write_heavy(ctx: Any, rec: Optional[Dict[str, Any]]) -> None:
    state_path, _ = _heavy_paths(ctx)
    if rec is None:
        try:
            state_path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_path)


def _heavy_record_alive(rec: Optional[Dict[str, Any]]) -> bool:
    """A record is live if its spawned child is alive, or it is still starting."""
    if not rec:
        return False
    if rec.get("external"):
        # Externally running backend (e.g. waydroid session): held until the owner sandbox stops/deletes it.
        return True
    child = rec.get("child_pid")
    if child:
        return _pid_alive(child)
    owner = rec.get("owner_pid")
    started = float(rec.get("started_at") or 0)
    if owner and _pid_alive(owner) and (time.time() - started) < HEAVY_START_GRACE_S:
        return True
    return False


def heavy_status(ctx: Any) -> Optional[Dict[str, Any]]:
    rec = _read_heavy(ctx)
    if not rec:
        return None
    rec = dict(rec)
    rec["alive"] = _heavy_record_alive(rec)
    return rec


def acquire_heavy(ctx: Any, sandbox_id: str, runtime: str, backend: str, *, wait: bool = False, wait_timeout: float = 0.0, external: bool = False) -> Dict[str, Any]:
    """Reserve the single heavy-backend slot, raising ``E_BUSY`` when another one is live.

    A lock record whose child process is gone (or a crashed start older than
    the grace window) is stale and replaced automatically.
    """
    if not (budget_active(ctx) and _budget_cfg(ctx).get("single_heavy", True)):
        return {"acquired": False, "reason": "budget inactive"}
    if not is_heavy(runtime, backend):
        return {"acquired": False, "reason": "not a heavy backend"}
    deadline = time.time() + max(0.0, float(wait_timeout or 0.0)) if wait else 0.0
    while True:
        with _heavy_guard(ctx):
            cur = _read_heavy(ctx)
            if cur and cur.get("sandbox_id") != sandbox_id and _heavy_record_alive(cur):
                busy = Conflict(
                    f"another heavy backend is already running: {cur.get('runtime')}/{cur.get('backend')} "
                    f"(sandbox {cur.get('sandbox_id')})",
                    code="E_BUSY",
                    hint=(
                        "Only one heavy backend (Android Emulator/QEMU/Waydroid or Windows QEMU VM) may run at a time "
                        f"on this {resolve_profile(ctx)['profile']} host. Stop sandbox {cur.get('sandbox_id')} first "
                        "(sandbox.stop / sandbox.delete), or reuse the already running emulator/VM."
                    ),
                    details={"holder": cur, "requested": {"sandbox_id": sandbox_id, "runtime": runtime, "backend": backend}},
                )
                if wait and time.time() < deadline:
                    pass  # retry below
                else:
                    raise busy
            else:
                rec = {
                    "sandbox_id": sandbox_id,
                    "runtime": runtime,
                    "backend": backend,
                    "owner_pid": os.getpid(),
                    "child_pid": None,
                    "external": bool(external),
                    "started_at": time.time(),
                    "profile": resolve_profile(ctx)["profile"],
                }
                _write_heavy(ctx, rec)
                return {"acquired": True, "record": rec}
        time.sleep(0.2)


def update_heavy_child(ctx: Any, sandbox_id: str, child_pid: int) -> None:
    """Record the spawned emulator/QEMU process so liveness survives the CLI exit."""
    with _heavy_guard(ctx):
        cur = _read_heavy(ctx)
        if cur and cur.get("sandbox_id") == sandbox_id:
            cur["child_pid"] = int(child_pid)
            cur["updated_at"] = time.time()
            _write_heavy(ctx, cur)


def release_heavy(ctx: Any, sandbox_id: str) -> None:
    """Release the heavy-backend slot if it is held by ``sandbox_id`` (idempotent)."""
    try:
        with _heavy_guard(ctx):
            cur = _read_heavy(ctx)
            if cur and cur.get("sandbox_id") == sandbox_id:
                _write_heavy(ctx, None)
    except Exception:
        pass


def budget_summary(ctx: Any) -> Dict[str, Any]:
    """Compact budget snapshot for ``system.host`` and ``system.doctor``."""
    prof = resolve_profile(ctx)
    bcfg = _budget_cfg(ctx)
    active = budget_active(ctx, prof)
    emu = emulator_budget(ctx)
    np = nice_prefix(ctx)
    return {
        "active": active,
        "profile": prof,
        "single_heavy": bool(active and bcfg.get("single_heavy", True)),
        "heavy_backends": [f"{r}/{b}" for r, b in sorted(HEAVY_BACKENDS)],
        "heavy": heavy_status(ctx),
        "nice": {"enabled": bool(active and bcfg.get("nice", True)), "value": np[-1] if np else None},
        "thread_env": thread_env(ctx),
        "emulator": {k: emu[k] for k in ("memory_mb", "cores", "capped_memory", "capped_cores")},
        "wine": {"xvfb_screen": wine_xvfb_screen(ctx)},
    }
