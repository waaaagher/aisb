"""APK analysis without aapt2.

Extracts package identity, SDK levels, permissions, launcher activity, native
ABIs and (best-effort) the application label straight from binary resources.
"""
from __future__ import annotations

import struct
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .axml import parse_xml, StringPool

ANDROID_NS = "http://schemas.android.com/apk/res/android"


def _resolve_label_from_arsc(data: bytes, resid: int) -> Optional[str]:
    """Resolve a string resource id (0xPPTTEEEE) from resources.arsc."""
    try:
        return _Arsc(data).resolve_string(resid)
    except Exception:
        return None


class _Arsc:
    def __init__(self, data: bytes) -> None:
        self.data = data
        ctype, hs, size, pkg_count = struct.unpack_from("<HHII", data, 0)
        if ctype != 0x0002:
            raise ValueError("not a resource table")
        self.global_pool = StringPool(data, hs)
        self.packages: Dict[int, Dict[int, Dict[int, int]]] = {}
        off = hs + self.global_pool.size
        end = min(len(data), size)
        while off + 8 <= end:
            ctype, chs, csize = struct.unpack_from("<HHI", data, off)
            if csize < 8:
                break
            if ctype == 0x0200:
                self._read_package(off, chs, csize)
            off += csize

    def _read_package(self, off: int, hs: int, size: int) -> None:
        data = self.data
        pkg_id = struct.unpack_from("<I", data, off + 8)[0]
        type_strings_rel = struct.unpack_from("<I", data, off + 268)[0]
        type_pool = StringPool(data, off + type_strings_rel)
        types: Dict[int, Dict[int, int]] = {}
        child = off + hs
        end = off + size
        while child + 8 <= end:
            ctype, chs, csize = struct.unpack_from("<HHI", data, child)
            if csize < 8:
                break
            if ctype == 0x0201:
                type_id = data[child + 8]
                entry_count = struct.unpack_from("<I", data, child + 12)[0]
                entries_start = struct.unpack_from("<I", data, child + 16)[0]
                offsets_at = child + chs
                entries = types.setdefault(type_id, {})
                for idx in range(min(entry_count, 100000)):
                    p = offsets_at + idx * 4
                    if p + 4 > end:
                        break
                    eoff = struct.unpack_from("<I", data, p)[0]
                    if eoff == 0xFFFFFFFF:
                        continue
                    e = child + entries_start + eoff
                    if e + 12 > end:
                        continue
                    esize, eflags, _key = struct.unpack_from("<HHI", data, e)
                    if eflags & 0x0001:  # complex/bag entry
                        continue
                    vsize, _res0, dtype, vdata = struct.unpack_from("<HBBI", data, e + 8)
                    if dtype == 0x03:
                        entries[idx] = vdata
            child += csize
        self.packages[pkg_id] = types

    def resolve_string(self, resid: int) -> Optional[str]:
        pkg = (resid >> 24) & 0xFF
        type_id = (resid >> 16) & 0xFF
        entry = resid & 0xFFFF
        types = self.packages.get(pkg)
        if not types:
            return None
        t = types.get(type_id)
        if not t or entry not in t:
            return None
        return self.global_pool.get(t[entry])


def _attr(el, name: str, default: Any = None) -> Any:
    if el is None:
        return default
    v = el.attrs.get(name, default)
    return v


def parse_apk(path: str, filename: Optional[str] = None) -> Dict[str, Any]:
    path = str(path)
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"not an APK/ZIP archive: {exc}") from exc
    with zf:
        names = zf.namelist()
        name_set = set(names)
        if "AndroidManifest.xml" not in name_set:
            raise ValueError("not an APK: AndroidManifest.xml missing")
        raw_manifest = zf.read("AndroidManifest.xml")
        root = parse_xml(raw_manifest)
        if root is None:
            raise ValueError("unreadable binary AndroidManifest.xml")

        package = str(_attr(root, "package", "") or "")
        version_code = _attr(root, "versionCode", 0)
        version_name = str(_attr(root, "versionName", "0") or "0")
        compile_sdk = _attr(root, "compileSdkVersion", None)

        uses_sdk = root.find("uses-sdk")
        min_sdk = _attr(uses_sdk, "minSdkVersion", None)
        target_sdk = _attr(uses_sdk, "targetSdkVersion", None)

        permissions: List[str] = []
        for child in root.children:
            if child.name in ("uses-permission", "uses-permission-sdk-23"):
                p = _attr(child, "name")
                if isinstance(p, str) and p and p not in permissions:
                    permissions.append(p)

        app = root.find("application")
        label = _attr(app, "label")
        label_text: Optional[str] = None
        label_ref: Optional[int] = None
        if isinstance(label, dict) and "@ref" in label:
            label_ref = int(label["@ref"])
        elif isinstance(label, str):
            label_text = label

        activities = app.findall("activity") if app is not None else []
        launch_activity: Optional[str] = None
        for act in activities:
            is_main = is_launcher = False
            for filt in act.findall("intent-filter"):
                for action in filt.findall("action"):
                    if _attr(action, "name") == "android.intent.action.MAIN":
                        is_main = True
                for cat in filt.findall("category"):
                    if _attr(cat, "name") == "android.intent.category.LAUNCHER":
                        is_launcher = True
            if is_main and is_launcher:
                launch_activity = _attr(act, "name")
                break

        abis = sorted({p.split("/")[1] for p in names if p.startswith("lib/") and p.count("/") >= 2 and p.endswith(".so")})
        dex_count = sum(1 for p in names if p.startswith("classes") and p.endswith(".dex"))

        # Assets and icon
        icon_path = None
        for p in names:
            low = p.lower()
            if low.endswith((".png", ".webp", ".jpg")) and ("ic_launcher" in low or "icon" in low or "mipmap" in low):
                icon_path = p
                break
        if icon_path is None:
            for p in names:
                if p.lower().endswith((".png", ".webp")):
                    icon_path = p
                    break

        arsc = None
        if label_ref is not None and "resources.arsc" in name_set:
            try:
                arsc = _Arsc(zf.read("resources.arsc"))
                label_text = arsc.resolve_string(label_ref)
            except Exception:
                label_text = None
        if not label_text and label_ref is None:
            label_text = _attr(app, "label") if isinstance(_attr(app, "label"), str) else None
        if not label_text:
            label_text = package.rsplit(".", 1)[-1] if package else (Path(filename).stem if filename else "unknown")

        total_uncompressed = sum(i.file_size for i in zf.infolist())
        compressed = Path(path).stat().st_size
        signature_schemes: List[str] = []
        if any(n.startswith("META-INF/") and n.endswith((".RSA", ".DSA", ".EC")) for n in names):
            signature_schemes.append("v1")

    info: Dict[str, Any] = {
        "package": package or "unknown",
        "name": package or (Path(filename).stem if filename else "unknown"),
        "version": version_name or str(version_code or "0"),
        "version_code": version_code,
        "version_name": version_name,
        "label": label_text,
        "label_resource": label_ref,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "compile_sdk": compile_sdk,
        "permissions": permissions,
        "launch_activity": f"{package}/{launch_activity}" if launch_activity else None,
        "activities": len(activities),
        "application_class": _attr(app, "name") if isinstance(_attr(app, "name"), str) else None,
        "debuggable": bool(_attr(app, "debuggable", False)),
        "abis": abis,
        "dex_count": dex_count,
        "icon": icon_path,
        "files": len(names),
        "uncompressed_size": total_uncompressed,
        "compressed_size": compressed,
        "signature_schemes": signature_schemes,
        "has_native_code": bool(abis),
    }
    return info
