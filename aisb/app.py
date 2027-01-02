"""Application context: wires config, database, events, blobs, sandboxes, packages, memory and display."""
from __future__ import annotations

import platform
import shutil
import sqlite3
import sys
from typing import Any, Dict, Optional

from . import __version__
from .core import Config, Database, EventLog
from .core.budget import budget_summary, resolve_profile
from .memory import MemoryStore
from .net import NetManager
from .packages.manager import PackageManager
from .packages.store import BlobStore
from .runtimes import all_runtimes
from .runtimes.display import DisplayManager
from .sandbox import SandboxManager


def _host_resources() -> Dict[str, Any]:
    try:
        from .core.hostinfo import host_info
        return host_info()
    except Exception:
        return {}


class AppContext:
    def __init__(self, home: Optional[str] = None) -> None:
        self.cfg = Config(home)
        self.db = Database(self.cfg.db_path)
        self.events = EventLog(self.db)
        self.blobs = BlobStore(self.cfg.blob_dir)
        self.sandboxes = SandboxManager(self)
        self.packages = PackageManager(self)
        self.memory = MemoryStore(self)
        self.display = DisplayManager(self)
        self.net = NetManager(self)

    def paths(self, sandbox_id: str):
        return self.sandboxes.paths(sandbox_id)

    def doctor(self) -> Dict[str, Any]:
        runtimes = {}
        for rt in all_runtimes():
            runtimes[rt.name] = rt.describe(self)
        try:
            budget = budget_summary(self)
        except Exception:
            budget = {}
        profile = resolve_profile(self)
        return {
            "name": "aisb",
            "version": __version__,
            "home": str(self.cfg.home),
            "host": {
                "platform": sys.platform,
                "release": platform.release(),
                "machine": platform.machine(),
                "python": sys.version.split()[0],
                "sqlite": sqlite3.sqlite_version,
                "cpus": __import__("os").cpu_count(),
                "kvm": __import__("os").path.exists("/dev/kvm"),
                "tools": {t: shutil.which(t) for t in ("unshare", "chroot", "wine", "wineboot", "xvfb-run", "Xvfb", "xdotool", "import", "adb", "waydroid", "docker", "qemu-system-x86_64", "dpkg-deb")},
                "resources": _host_resources(),
                "profile": profile,
            },
            "budget": budget,
            "storage": {
                "db_path": str(self.cfg.db_path),
                "db_size": self.cfg.db_path.stat().st_size if self.cfg.db_path.exists() else 0,
                "blob_count": sum(1 for _ in self.cfg.blob_dir.glob("*/*")),
                "fts_tokenizer": self.db.fts_tokenizer,
            },
            "runtimes": runtimes,
            "config": self.cfg.to_public_dict(),
            "notes": [
                "linux/native isolates pid/ipc/uts/net namespaces; filesystem is scoped to the workspace by cwd convention.",
                "linux/rootfs adds a full chroot jail (needs a rootfs directory).",
                "windows/wine runs PE + installers in a private WINEPREFIX; GUI apps use Xvfb + xdotool.",
                "android/lite stages and analyzes APKs; launch needs adb, waydroid, redroid or a QEMU image.",
                "host.resources is cgroup-aware (effective CPU/RAM); net.* provides a local host proxy and guarded host-side fetch for sandboxes.",
                "budget.profile is small on <=2 vCPU or <=4.5 GB RAM hosts: one heavy backend at a time (E_BUSY), nice + thread caps for sandbox commands, lighter Wine Xvfb and Android Emulator guest RAM/cores.",
            ],
        }

    def close(self) -> None:
        try:
            self.net.proxy.stop()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass
