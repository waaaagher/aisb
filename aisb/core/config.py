"""Runtime configuration and filesystem layout.

Everything lives under ``AISB_HOME`` (default ``~/.aisb``) so a sandbox host is
portable: copy that directory and the AI keeps its machines, packages and
memories.
"""
from __future__ import annotations

import copy

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .util import atomic_write

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "default_runtime": "linux",
    "default_timeout": 60,
    "max_timeout": 1800,
    "max_output_bytes": 262144,
    "max_package_bytes": 2 * 1024 * 1024 * 1024,
    "network_enabled_default": True,
    "http_host": "127.0.0.1",
    "http_port": 8787,
    "http_token": None,
    "isolate": True,
    "wine": {
        "binary": None,
        "use_xvfb": True,
        "winetricks": None,
        "xvfb_screen": None,  # None: 800x600x16 on small hosts, 1280x800x24 otherwise
    },
    "budget": {
        "enabled": True,
        "only_small": True,  # apply automatically only on small hosts (<=2 vCPU or <=4.5 GB RAM)
        "profile_override": None,  # "small" | "standard" | None (force profile for tests/ops)
        "single_heavy": True,  # one heavy backend (emulator/QEMU/Waydroid/Windows VM) at a time
        "nice": True,  # run sandbox/heavy commands with nice -n nice_value
        "nice_value": 10,
        "thread_cap": True,  # inject OMP/OpenBLAS/MKL/NUMEXPR thread caps into sandbox commands
        "thread_env": {
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
        },
        "wine_xvfb_screen": None,  # None: follow profile (800x600x16 small / 1280x800x24 standard)
    },
    "android": {
        "backend": "auto",
        "adb": None,
        "adb_serial": None,
        "waydroid": None,
        "redroid_image": "redroid/redroid:13.0.0_64only-latest",
        "avd_image": None,
        "qemu_bin": None,
        "accel": "auto",
        "boot_timeout": 600,
        "install_timeout": 900,
        # Android Emulator backend: works without /dev/kvm via TCG software emulation
        "emulator": None,
        "emulator_avd": None,
        "emulator_avd_home": None,
        "emulator_sdk_root": None,
        "emulator_memory_mb": None,  # auto: 2048 (>=7 GB host) / 1536 (>=5 GB) / 1024
        "emulator_cores": None,  # auto: 1-4 vCPUs sized from host CPU/memory
        "emulator_gpu": "swiftshader_indirect",
        "emulator_flags": [],
        "emulator_snapshot": None,
        "emulator_use_proxy": True,  # pass -http-proxy when the aisb host proxy is running
    },
    "harmony": {
        "hdc": None,
        "hdc_serial": None,
    },
    "kylin": {
        "rootfs": None,
    },
    "windows": {
        "backend": "auto",
        "qemu_binary": None,
        "qcow2": None,
        "qemu_memory_mb": 4096,
        "qemu_ssh_port": 2222,
    },
    "display": {"width": 1280, "height": 800, "depth": 24},
    "memory": {"embedding_dim": 256, "default_budget_tokens": 1600},
    "network": {
        "proxy_bind": "127.0.0.1",
        "proxy_port": 0,
        "proxy_allow_hosts": [],
        "proxy_block_private": True,
        "fetch_allow_private": False,
        "fetch_max_bytes": 1048576,
    },
    "policy": {
        "allowed_runtimes": ["linux", "windows", "android", "kylin", "harmony"],
        "allowed_package_formats": ["deb", "rpm", "elf", "appimage", "tar.gz", "tar.xz", "sh", "apk", "hap", "exe", "msi", "bat", "cmd", "zip"],
        "deny_paths": ["/etc/shadow", "/etc/gshadow", "/root/.ssh", "~/.aisb/config.json"],
        "max_snapshots_per_sandbox": 10,
    },
}


def _deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, home: Optional[str] = None) -> None:
        env_home = os.environ.get("AISB_HOME")
        self.home = Path(home or env_home or (Path.home() / ".aisb")).expanduser().resolve()
        self.ensure_dirs()
        self.data = self._load()

    # ---- layout ---------------------------------------------------------
    def ensure_dirs(self) -> None:
        for sub in ("blobs", "sandboxes", "snapshots", "logs", "run"):
            (self.home / sub).mkdir(parents=True, exist_ok=True)

    @property
    def db_path(self) -> Path:
        return self.home / "aisb.db"

    @property
    def config_path(self) -> Path:
        return self.home / "config.json"

    @property
    def blob_dir(self) -> Path:
        return self.home / "blobs"

    @property
    def sandboxes_dir(self) -> Path:
        return self.home / "sandboxes"

    @property
    def snapshots_dir(self) -> Path:
        return self.home / "snapshots"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def run_dir(self) -> Path:
        return self.home / "run"

    # ---- config ---------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        # Deep-copy: nested default sections must never be mutated in place by Config.set
        # (a shallow copy leaked changes like budget.profile_override across instances).
        data = copy.deepcopy(DEFAULT_CONFIG)
        if self.config_path.exists():
            try:
                user = json.loads(self.config_path.read_text(encoding="utf-8"))
                data = _deep_merge(copy.deepcopy(DEFAULT_CONFIG), user if isinstance(user, dict) else {})
            except Exception:
                data = copy.deepcopy(DEFAULT_CONFIG)
        # environment overrides
        if os.environ.get("AISB_HTTP_TOKEN"):
            data["http_token"] = os.environ["AISB_HTTP_TOKEN"]
        if os.environ.get("AISB_HTTP_PORT"):
            try:
                data["http_port"] = int(os.environ["AISB_HTTP_PORT"])
            except ValueError:
                pass
        return data

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        cur = self.data
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = value
        self.save()

    def save(self) -> None:
        atomic_write(self.config_path, json.dumps(self.data, ensure_ascii=False, indent=2).encode("utf-8"), 0o600)

    def to_public_dict(self) -> Dict[str, Any]:
        """Config safe to show to an AI (no secrets)."""
        out = json.loads(json.dumps(self.data))
        if out.get("http_token"):
            out["http_token"] = "***"
        return out
