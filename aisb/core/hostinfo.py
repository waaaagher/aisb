"""Linux host / cloud-host resource detection (cgroup-aware).

AISB usually runs inside a Linux cloud host or container.  ``/proc/meminfo`` and
``os.cpu_count()`` report the *physical* machine, not the slice the container is
actually allowed to use, so sizing decisions (Android emulator guest RAM,
emulator cores, worker counts) were wrong on small cloud instances.  This module
reads the cgroup limits and exposes one consistent snapshot via :func:`host_info`.
"""
from __future__ import annotations

import functools
import os
import platform
import socket
from pathlib import Path
from typing import Any, Dict, Optional

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_DMI_ROOT = Path("/sys/class/dmi/id")

# Values >= 2**60 are cgroup v1's "unlimited" sentinel.
_UNLIMITED = 1 << 60


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _meminfo_mb() -> Optional[int]:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _cgroup_dir(*, root: Optional[Path] = None) -> Path:
    """Resolve the cgroup directory of this process (v2, then v1 memory controller)."""
    base = root or _CGROUP_ROOT
    # cgroup v2: /proc/self/cgroup -> "0::/path"
    rel = ""
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
                rel = parts[2].strip()
                break
    except OSError:
        rel = ""
    if rel:
        cand = base / rel.lstrip("/")
        if cand.is_dir():
            return cand
    return base


def cgroup_memory_limit_mb(*, root: Optional[Path] = None) -> Optional[int]:
    """Container memory limit in MiB (cgroup v2 ``memory.max`` or v1 limit), None if unlimited/absent."""
    base = root or _CGROUP_ROOT
    candidates = [base / "memory.max", base / "memory/memory.limit_in_bytes"]
    cdir = _cgroup_dir(root=root) if root else None
    if cdir is not None and cdir != base:
        candidates = [cdir / "memory.max", cdir / "memory/memory.limit_in_bytes", *candidates]
    for p in candidates:
        raw = _read_text(p)
        if raw is None or raw == "max":
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        if 0 < val < _UNLIMITED:
            return max(1, val // (1024 * 1024))
    return None


def cgroup_cpu_quota(*, root: Optional[Path] = None) -> Optional[float]:
    """Effective CPU limit from cgroup v2 ``cpu.max`` (``quota period``) or v1 CFS quota."""
    base = root or _CGROUP_ROOT
    candidates = [base / "cpu.max", base / "cpu/cpu.cfs_quota_us"]
    for p in candidates:
        raw = _read_text(p)
        if raw is None:
            continue
        if p.name == "cpu.max":
            parts = raw.split()
            if len(parts) == 2 and parts[0] != "max":
                try:
                    return max(1.0, int(parts[0]) / int(parts[1]))
                except (ValueError, ZeroDivisionError):
                    pass
        else:
            try:
                quota = int(raw)
                period = int(_read_text(p.parent / "cpu.cfs_period_us") or "0")
            except ValueError:
                continue
            if quota > 0 and period > 0 and quota < _UNLIMITED:
                return max(1.0, quota / period)
    return None


def effective_memory_mb() -> Optional[int]:
    """Usable memory in MiB: min(physical MemTotal, cgroup limit)."""
    phys = _meminfo_mb()
    lim = cgroup_memory_limit_mb()
    vals = [v for v in (phys, lim) if v]
    return min(vals) if vals else None


def effective_cpu_count() -> int:
    """CPU count this process can actually use: affinity ∩ cgroup quota."""
    try:
        aff = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        aff = os.cpu_count() or 1
    quota = cgroup_cpu_quota()
    if quota:
        return max(1, min(aff, int(quota + 0.999)))
    return max(1, aff)


def _dmi(field: str) -> Optional[str]:
    val = _read_text(_DMI_ROOT / field)
    if not val or val.lower() in ("none", "not specified", "to be filled by o.e.m.", "default string"):
        return None
    return val


@functools.lru_cache(maxsize=1)
def container_runtime() -> Optional[str]:
    """Best-effort detection of the container runtime, None for bare-metal/VM hosts."""
    if Path("/.dockerenv").exists():
        return "docker"
    if Path("/run/.containerenv").exists():
        return "podman"
    try:
        cg = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        cg = ""
    for name in ("kubepods", "containerd", "docker", "lxc", "libpod", "garden"):
        if name in cg:
            return name
    # cgroup v2 namespace: PID 1 with its own cgroup + tiny /proc/1/comm hints
    comm = _read_text(Path("/proc/1/comm")) or ""
    if comm in ("tini", "systemd", "init") and Path("/.dockerenv").exists():
        return "docker"
    return None


def host_info() -> Dict[str, Any]:
    """Snapshot of the host resources AISB can use."""
    phys = _meminfo_mb()
    cg_mem = cgroup_memory_limit_mb()
    cg_cpu = cgroup_cpu_quota()
    container = container_runtime()
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""
    return {
        "platform": platform.system().lower(),
        "arch": platform.machine(),
        "kernel": platform.release(),
        "hostname": hostname,
        "cpu_count": effective_cpu_count(),
        "cpu_affinity": len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1),
        "cpu_quota": round(cg_cpu, 2) if cg_cpu else None,
        "memory_mb": effective_memory_mb(),
        "memory_physical_mb": phys,
        "memory_cgroup_mb": cg_mem,
        "container": {"detected": container is not None, "runtime": container},
        "cloud": {"vendor": _dmi("sys_vendor"), "product": _dmi("product_name")},
        "kvm": os.path.exists("/dev/kvm"),
        "binder": any(os.path.exists(p) for p in ("/dev/binder", "/dev/hwbinder", "/dev/vndbinder")),
        "docker_socket": os.path.exists("/var/run/docker.sock"),
    }


_UNSET = object()


def suggest_emulator_memory(host_mem_mb: Any = _UNSET) -> int:
    """Guest RAM for the Android Emulator that leaves room for QEMU's own RSS.

    Under TCG the emulator's resident set reaches roughly guest RAM + 1.2-1.8 GB
    (JIT buffers, swiftshader, QEMU state).  On a 4 GB host a 2 GB guest pushes
    the whole session into OOM, so default down to 1024 MB there.
    """
    total = effective_memory_mb() if host_mem_mb is _UNSET else host_mem_mb
    if total is None:
        return 1536
    if total >= 7168:
        return 2048
    if total >= 5120:
        return 1536
    return 1024


def suggest_emulator_cores(host_cpu: Optional[int] = None, guest_mem_mb: Optional[int] = None) -> int:
    """vCPUs for the Android Emulator (TCG benefits from 2-4 vCPUs, capped by host size)."""
    cpus = host_cpu if host_cpu is not None else effective_cpu_count()
    mem = guest_mem_mb
    if mem is not None and mem <= 1024:
        return 2 if cpus >= 2 else 1
    if cpus <= 2:
        return max(1, cpus)
    return min(4, max(2, cpus - 1))
