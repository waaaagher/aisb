"""银河麒麟 (Kylin / openKylin) runtime adapter.

Kylin desktop/server is a Linux userland (glibc, systemd, dpkg on the Ubuntu
based desktop editions, RPM on the server editions and openKylin).  There is no
separate hypervisor to write: the honest way to "run Kylin" on a Linux cloud
host is either

``rootfs``  chroot into a Kylin/openKylin root filesystem (the faithful option:
            the guest userland is really Kylin, with its own glibc, libraries
            and ``/etc/os-release``); or
``native``  run Kylin-built ELF binaries directly on the host Linux userland
            (works when the binary only needs shared libraries the host also
            has; Ubuntu 22.04 glibc 2.35 runs most Kylin V10 SP1 binaries); or
``lite``    stage + static analysis only (RPM/DEB/ELF metadata, no execution).

RPM packages (Kylin server / openKylin) are unpacked with the pure-Python
reader in ``aisb/packages/analyzers/rpm.py`` — no ``rpm``/``rpm2cpio`` needed.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core.errors import BackendError, RuntimeUnavailable
from ..packages.analyzers import rpm as rpm_tool
from .linux import LinuxRuntime, _unshare_ok

KYLIN_MARKERS = ("kylin", "openkylin", "neokylin", "麒麟")


def detect_kylin_rootfs(rootfs: Optional[str]) -> Optional[str]:
    """Return the ``PRETTY_NAME`` if ``rootfs`` looks like Kylin/openKylin, else None."""
    if not rootfs:
        return None
    root = Path(rootfs)
    for rel in ("etc/os-release", "etc/kylin-release", "etc/openkylin-release", "etc/kylin-version"):
        p = root / rel
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        low = text.lower()
        if any(m in low for m in KYLIN_MARKERS) or rel != "etc/os-release":
            m = re.search(r'PRETTY_NAME="?([^"\n]+)', text)
            return m.group(1) if m else text.strip().splitlines()[0][:80]
    return None


def _host_is_kylin() -> Optional[str]:
    return detect_kylin_rootfs("/")


class KylinRuntime(LinuxRuntime):
    name = "kylin"
    formats = {"rpm", "deb", "elf", "appimage", "tar.gz", "tar.xz", "zip", "sh"}
    description = "银河麒麟 / openKylin (Linux userland) runtime: dedicated Kylin rootfs chroot, host-native Kylin ELF, or lite RPM analysis"

    # ---- probing ---------------------------------------------------------
    def backends(self, ctx: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        host_kylin = _host_is_kylin()
        out.append(
            {
                "name": "native",
                "available": os.name == "posix" and shutil.which("sh") is not None,
                "version": "kylin-host" if host_kylin else "linux-host",
                "detail": (f"running on Kylin host ({host_kylin})" if host_kylin else "Kylin-built ELF run directly on the host Linux userland (glibc compatibility, no Kylin-only kernel modules/UKUI desktop)"),
                "hint": None,
            }
        )
        rootfs_ok = _unshare_ok(("--mount", "--pid", "--fork")) and shutil.which("sh") is not None
        out.append(
            {
                "name": "rootfs",
                "available": rootfs_ok,
                "version": "chroot",
                "detail": "chroot into a Kylin/openKylin root filesystem (faithful Kylin userland, needs /bin/sh)",
                "hint": None if rootfs_ok else "Needs unprivileged user namespaces (unshare -Urmp) on the host.",
            }
        )
        out.append(
            {
                "name": "lite",
                "available": True,
                "version": "static",
                "detail": "stage + static analysis only (RPM/DEB/ELF metadata, no execution)",
                "hint": None,
            }
        )
        return out

    def default_backend(self, ctx: Any) -> str:
        return "native"

    def prepare(self, ctx: Any, sb: Dict[str, Any]) -> None:
        if sb["backend"] == "lite":
            return
        super().prepare(ctx, sb)
        rootfs = (sb.get("config") or {}).get("rootfs")
        if sb["backend"] == "rootfs" and rootfs:
            sb["config"]["rootfs_os"] = detect_kylin_rootfs(rootfs) or "not-kylin"

    # ---- install / uninstall ---------------------------------------------
    def install(self, ctx, sb, pkg, blob_path, filename) -> Dict[str, Any]:
        fmt = pkg["format"]
        if sb["backend"] == "lite":
            base = ctx.paths(sb["id"])
            staged = base["blobs_stage"]
            staged.mkdir(parents=True, exist_ok=True)
            dest = staged / (filename or f"{pkg['name']}.{fmt}")
            shutil.copy2(blob_path, dest)
            return {
                "install_path": f"staged:{dest.relative_to(base['base'])}",
                "entry": pkg.get("entry"),
                "entry_type": fmt,
                "runnable": False,
                "meta": {
                    **dict(pkg.get("meta") or {}),
                    "staged": True,
                    "reason": "lite backend only stages and analyzes packages",
                    "install_hint": "Use backend=rootfs with a Kylin/openKylin rootfs (rootfs=/path) or backend=native to execute on the host userland.",
                },
            }
        if fmt == "rpm":
            base = ctx.paths(sb["id"])
            root = self._install_root(sb, base)
            root.mkdir(parents=True, exist_ok=True)
            meta = pkg.get("meta") or {}
            target_root = str(root)
            try:
                files = rpm_tool.extract_rpm(blob_path, target_root)
            except Exception as exc:
                raise BackendError(f"rpm extract failed: {exc}", hint="The RPM payload may use zstd compression; install the `zstd` tool or the python `zstandard` module.")
            entry_rel = pkg.get("entry") or meta.get("entry")
            entry = None
            if entry_rel:
                cand = root / str(entry_rel).lstrip("/")
                if cand.exists():
                    entry = "/" + str(entry_rel).lstrip("/")
            return {
                "install_path": "root:" + str(entry_rel or ""),
                "entry": entry,
                "entry_type": "rpm",
                "runnable": bool(entry),
                "meta": {
                    "extracted_files": len(files),
                    "files_count": len(meta.get("files") or []),
                    "files": [{"path": "/" + str(f).lstrip("/")} for f in files[:5000]],
                },
            }
        return super().install(ctx, sb, pkg, blob_path, filename)

    def uninstall(self, ctx, sb, pkg) -> Dict[str, Any]:
        if sb["backend"] == "lite":
            base = ctx.paths(sb["id"])
            staged = base["base"] / str(pkg.get("install_path", "")).split(":", 1)[-1]
            if staged.exists():
                staged.unlink()
                return {"removed": [str(staged)]}
            return {"removed": []}
        if pkg.get("format") == "rpm":
            base = ctx.paths(sb["id"])
            root = self._install_root(sb, base)
            removed: List[str] = []
            for f in (pkg.get("meta") or {}).get("files") or []:
                rel = str((f or {}).get("path", "")).lstrip("/")
                if not rel or ".." in rel.split("/"):
                    continue
                p = root / rel
                try:
                    if p.is_symlink() or p.is_file():
                        p.unlink()
                        removed.append(str(p))
                except OSError:
                    pass
            return {"removed": removed}
        return super().uninstall(ctx, sb, pkg)

    def launch(self, ctx, sb, pkg, args=None, *, wait=True, timeout=None, new_session=False) -> Dict[str, Any]:
        if sb["backend"] == "lite":
            raise RuntimeUnavailable(f"package {pkg['name']} is staged only (lite backend)", hint="Create the sandbox with backend=rootfs (Kylin rootfs) or backend=native to execute.")
        return super().launch(ctx, sb, pkg, args=args, wait=wait, timeout=timeout, new_session=new_session)
