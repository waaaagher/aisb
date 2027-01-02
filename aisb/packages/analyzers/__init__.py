"""Install-package format detection and metadata analysis dispatcher."""
from __future__ import annotations

import io
import os
import tarfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import apk as apk_analyzer
from . import deb as deb_analyzer
from . import hap as hap_analyzer
from . import pe as pe_analyzer
from . import rpm as rpm_analyzer

FORMAT_EXTENSIONS = {
    "apk": ".apk",
    "hap": ".hap",
    "exe": ".exe",
    "msi": ".msi",
    "deb": ".deb",
    "rpm": ".rpm",
    "appimage": ".AppImage",
    "elf": "",
    "tar.gz": ".tar.gz",
    "tar.xz": ".tar.xz",
    "zip": ".zip",
    "sh": ".sh",
    "bat": ".bat",
    "cmd": ".cmd",
}

RUNTIME_FORMATS = {
    "linux": {"deb", "elf", "appimage", "tar.gz", "tar.xz", "zip", "sh"},
    "android": {"apk"},
    "windows": {"exe", "msi", "zip", "bat", "cmd"},
    "harmony": {"hap"},
    "kylin": {"rpm", "deb", "elf", "appimage", "tar.gz", "tar.xz", "zip", "sh"},
}

# Formats a runtime can actually execute (or stage for a real device).
FORMAT_HINTS = {
    "apk": "Install with pkg.install; needs an Android backend (waydroid/redroid/adb/qemu) to launch, otherwise it is staged and analyzed.",
    "exe": "Windows PE binary: runs under the Wine backend, or is staged+analyzed when Wine is absent.",
    "msi": "Windows installer: runs through wine msiexec when Wine is present.",
    "deb": "Debian package: extracted into the sandbox rootfs and its /usr/bin entry becomes launchable.",
    "rpm": "RPM package (Kylin/openKylin/Fedora): unpacked by the pure-Python RPM reader into the kylin sandbox payload.",
    "hap": "HarmonyOS NEXT app pack: installed through hdc on a HarmonyOS NEXT device, or staged+analyzed in lite mode (no public x86 emulator exists).",
}


def sniff_format(path: str, filename: Optional[str] = None) -> str:
    p = Path(path)
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
    except OSError:
        head = b""
    name = (filename or p.name or "").lower()
    ext = os.path.splitext(name)[1]

    if head[:4] == b"PK\x03\x04" or head[:4] == b"PK\x05\x06":
        try:
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
            if "AndroidManifest.xml" in names:
                return "apk"
            # HarmonyOS NEXT HAP (Stage model): module.json + ets/modules.abc or pack.info
            if "module.json" in names and ("pack.info" in names or any(n.endswith(".abc") for n in names) or ext == ".hap"):
                return "hap"
            if ext == ".hap" or (any(n.endswith(".hap") for n in names) and "pack.info" in names):
                return "hap"
        except Exception:
            pass
        return "zip"
    if head[:2] == b"MZ":
        return "exe"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "msi"
    if head[:8] == b"!<arch>\n":
        if b"debian-binary" in head[:1024] or name.endswith(".deb"):
            return "deb"
        return "ar"
    if head[:4] == b"PK\x03\x04":
        return "zip"
    if head[:4] == b"\x7fELF":
        if len(head) > 11 and head[8:11] == b"AI\x02":
            return "appimage"
        return "elf"
    if head[:4] == b"\xed\xab\xee\xdb":
        return "rpm"
    if head[:2] == b"\x1f\x8b":
        if name.endswith((".tar.gz", ".tgz")) or _is_tar_gz(path):
            return "tar.gz"
        return "gz"
    if head[:6] == b"\xfd7zXZ\x00":
        return "tar.xz"
    if head[:4] == b"\x28\xb5\x2f\xfd":
        return "zst"
    if head[:2] == b"#!":
        return "sh"
    if ext in (".bat", ".cmd") and head and b"\x00" not in head[:512]:
        return "bat" if ext == ".bat" else "cmd"
    if ext == ".sh":
        return "sh"
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    return "bin"


def _is_tar_gz(path: str) -> bool:
    try:
        with tarfile.open(path, "r:gz") as tf:
            tf.next()
        return True
    except Exception:
        return False


def _zip_info(path: str) -> Tuple[int, List[Dict[str, Any]]]:
    files: List[Dict[str, Any]] = []
    total = 0
    with zipfile.ZipFile(path) as zf:
        for i in zf.infolist():
            total += i.file_size
            if len(files) < 2000:
                files.append({"path": i.filename, "size": i.file_size, "compressed": i.compress_size})
    return total, files


def _tar_info(path: str) -> Tuple[int, List[Dict[str, Any]]]:
    files: List[Dict[str, Any]] = []
    total = 0
    mode = "r:*" if path.endswith((".tar.xz", ".txz")) else "r:gz"
    try:
        with tarfile.open(path, mode) as tf:
            for m in tf.getmembers():
                total += m.size
                if len(files) < 2000 and (m.isfile() or m.issym()):
                    files.append({"path": m.name.lstrip("./"), "size": m.size, "mode": oct(m.mode & 0o7777)})
    except Exception as exc:
        files.append({"path": "", "size": 0, "error": str(exc)})
    return total, files


def _stem(fname: str) -> str:
    low = fname.lower()
    for suffix in (".tar.gz", ".tar.xz", ".tar.bz2", ".appimage"):
        if low.endswith(suffix):
            return fname[: -len(suffix)]
    return os.path.splitext(fname)[0]


def analyze_package(path: str, fmt: str, filename: Optional[str] = None, size: int = 0) -> Dict[str, Any]:
    """Return normalized package metadata for any supported format."""
    fname = filename or os.path.basename(path)
    stem = _stem(fname)
    base = {
        "format": fmt,
        "name": stem,
        "version": "0",
        "arch": "any",
        "files": [],
        "entry": None,
        "entry_type": None,
        "meta": {},
        "size": size or os.path.getsize(path),
    }
    try:
        if fmt == "apk":
            info = apk_analyzer.parse_apk(path, fname)
            base.update(
                name=info["package"],
                version=info["version"],
                arch=",".join(info["abis"]) if info["abis"] else "dex",
                entry=info.get("launch_activity"),
                entry_type="android_activity",
                meta=info,
            )
        elif fmt == "hap":
            info = hap_analyzer.parse_hap(path, fname)
            base.update(
                name=info["package"],
                version=info["version_name"],
                arch=",".join(info["abis"]) if info["abis"] else "abc",
                entry=info.get("launch_activity"),
                entry_type="hap",
                files=info.get("files_sample") or [],
                meta=info,
            )
        elif fmt == "rpm":
            info = rpm_analyzer.parse_rpm(path, fname)
            base.update(
                name=info["name"],
                version=info["version"],
                arch=info["arch"],
                entry=info["entry"],
                entry_type="rpm",
                files=info["files"],
                meta=info["meta"],
            )
        elif fmt == "exe":
            info = pe_analyzer.parse_pe(path, fname)
            base.update(name=info["name"], version=info["version"], arch=info["machine"], entry_type="pe", meta=info)
        elif fmt == "msi":
            base.update(name=stem, arch="x86_64", entry_type="msi", meta={"installer_hint": True, "filename": fname})
        elif fmt == "deb":
            info = deb_analyzer.parse_deb(path, fname)
            base.update(
                name=info["name"],
                version=info["version"],
                arch=info["arch"],
                entry=info["entry"],
                entry_type="deb",
                files=info["files"],
                meta=info,
            )
        elif fmt == "elf":
            base.update(arch=_elf_arch(path), entry_type="elf", meta=_elf_meta(path))
        elif fmt == "appimage":
            base.update(arch=_elf_arch(path), entry=None, entry_type="appimage", meta={"appimage": True, "suggested_binary": stem})
        elif fmt == "tar.gz":
            total, files = _tar_info(path)
            base.update(files=files, entry_type="tar", meta={"uncompressed_size": total})
        elif fmt == "tar.xz":
            total, files = _tar_info(path)
            base.update(files=files, entry_type="tar", meta={"uncompressed_size": total})
        elif fmt == "zip":
            total, files = _zip_info(path)
            base.update(files=files, entry_type="zip", meta={"uncompressed_size": total})
        elif fmt == "sh":
            base.update(entry_type="script", meta={"script": True})
        elif fmt in ("bat", "cmd"):
            base.update(entry_type="batch", meta={"script": True})
        else:
            base.update(entry_type="blob", meta={"note": "unrecognized binary; stored as blob"})
    except Exception as exc:
        base["meta"] = {"analyze_error": str(exc)}
    return base


def _elf_arch(path: str) -> str:
    try:
        with open(path, "rb") as f:
            b = f.read(20)
        machine = int.from_bytes(b[18:20], "little")
        return {0x3E: "x86_64", 0x03: "x86", 0xB7: "arm64", 0x28: "arm"}.get(machine, f"elf_{machine}")
    except Exception:
        return "unknown"


def _elf_meta(path: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    try:
        with open(path, "rb") as f:
            head = f.read(64)
        out["class"] = "64-bit" if head[4] == 2 else "32-bit"
        out["endian"] = "little" if head[5] == 1 else "big"
        e_type = int.from_bytes(head[16:18], "little")
        out["type"] = {1: "relocatable", 2: "executable", 3: "shared", 4: "core"}.get(e_type, str(e_type))
        out["interpreter"] = "dynamic" if b"/lib" in head else "unknown"
    except Exception:
        pass
    return out
