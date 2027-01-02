"""Runtime registry: the only place that maps an OS name to an adapter."""
from __future__ import annotations

from typing import Dict, List

from .android import AndroidRuntime
from .base import BaseRuntime
from .harmony import HarmonyRuntime
from .kylin import KylinRuntime
from .linux import LinuxRuntime
from .windows import WindowsRuntime

_RUNTIMES: Dict[str, BaseRuntime] = {
    "linux": LinuxRuntime(),
    "windows": WindowsRuntime(),
    "android": AndroidRuntime(),
    "kylin": KylinRuntime(),
    "harmony": HarmonyRuntime(),
}


def get_runtime(name: str) -> BaseRuntime:
    try:
        return _RUNTIMES[name]
    except KeyError:
        raise KeyError(f"unknown runtime: {name} (expected one of {', '.join(_RUNTIMES)})")


def all_runtimes() -> List[BaseRuntime]:
    return list(_RUNTIMES.values())
