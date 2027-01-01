"""Minimal AXML/APK writer used to build deterministic test fixtures and the
``aisb demo`` package without needing the Android SDK.

It is *not* a general-purpose APK builder: it writes one manifest shape
(package, uses-sdk, permissions, one launcher activity) plus a dummy
``classes.dex`` so the resulting file is a well-formed ZIP that our analyzer
and Android tooling can inspect.
"""
from __future__ import annotations

import io
import struct
import zipfile
from typing import Dict, List, Optional

ANDROID_NS = "http://schemas.android.com/apk/res/android"


class _Pool:
    def __init__(self) -> None:
        self.strings: List[str] = []
        self.index: Dict[str, int] = {}

    def add(self, s: Optional[str]) -> int:
        if s is None:
            return 0xFFFFFFFF
        if s not in self.index:
            self.index[s] = len(self.strings)
            self.strings.append(s)
        return self.index[s]

    def encode_utf8(self) -> bytes:
        chunks: List[bytes] = []
        offsets: List[int] = []
        cur = 0
        for s in self.strings:
            offsets.append(cur)
            raw = s.encode("utf-8")
            u16 = len(s)
            b = bytearray()
            for v in (u16, len(raw)):
                if v > 0x7F:
                    b += bytes([0x80 | ((v >> 8) & 0x7F), v & 0xFF])
                else:
                    b.append(v)
            b += raw + b"\x00"
            chunks.append(bytes(b))
            cur += len(b)
        data = b"".join(chunks)
        while len(data) % 4:
            data += b"\x00"
        header_size = 28
        size = header_size + len(offsets) * 4 + len(data)
        out = struct.pack("<HHIIIIII", 0x0001, header_size, size, len(self.strings), 0, 0x100, header_size + len(offsets) * 4, 0)
        if offsets:
            out += struct.pack("<%dI" % len(offsets), *offsets)
        return out + data


def _chunk(ctype: int, header_size: int, body: bytes) -> bytes:
    return struct.pack("<HHI", ctype, header_size, 8 + len(body)) + body


def build_manifest_axml(
    package: str = "com.example.demo",
    version_code: int = 1,
    version_name: str = "1.0.0",
    min_sdk: int = 24,
    target_sdk: int = 34,
    label: str = "AISB Demo",
    permissions: Optional[List[str]] = None,
    activity: str = ".MainActivity",
    debuggable: bool = False,
    label_ref: Optional[int] = None,
) -> bytes:
    """Return a binary AndroidManifest.xml encoding the given fields.

    If ``label_ref`` is given, android:label is written as a resource reference
    (typed value TYPE_REFERENCE) instead of a literal string.
    """
    permissions = permissions or []
    pool = _Pool()
    # Important: every string is added before the pool is serialised.
    s_ns = pool.add(ANDROID_NS)
    s_manifest = pool.add("manifest")
    s_uses_sdk = pool.add("uses-sdk")
    s_uses_perm = pool.add("uses-permission")
    s_app = pool.add("application")
    s_act = pool.add("activity")
    s_intent = pool.add("intent-filter")
    s_action = pool.add("action")
    s_category = pool.add("category")
    s_package = pool.add("package")
    s_version_code = pool.add("versionCode")
    s_version_name = pool.add("versionName")
    s_min_sdk = pool.add("minSdkVersion")
    s_target_sdk = pool.add("targetSdkVersion")
    s_label = pool.add("label")
    s_name = pool.add("name")
    s_debuggable = pool.add("debuggable")
    s_pkg_val = pool.add(package)
    s_vn_val = pool.add(version_name)
    s_label_val = pool.add(label)
    s_act_val = pool.add(activity)
    s_action_val = pool.add("android.intent.action.MAIN")
    s_cat_val = pool.add("android.intent.category.LAUNCHER")
    perm_indices = [pool.add(p) for p in permissions]

    buf = io.BytesIO()
    buf.write(struct.pack("<HHI", 0x0003, 8, 0))  # XML header, patched later
    buf.write(pool.encode_utf8())
    buf.write(_chunk(0x0180, 8, b""))  # empty resource map
    buf.write(_chunk(0x0100, 16, struct.pack("<II", 0, s_ns)))  # start namespace

    def attr(ns: Optional[int], name_i: int, raw: int, dtype: int, data: int) -> bytes:
        return struct.pack("<IIIHBBI", ns if ns is not None else 0xFFFFFFFF, name_i, raw, 8, 0, dtype, data)

    def start(name_i: int, attrs: List[bytes], line: int = 1) -> bytes:
        ext = struct.pack("<IIHHHHHH", 0xFFFFFFFF, name_i, 20, 20, len(attrs), 0, 0, 0)
        return _chunk(0x0102, 16, struct.pack("<II", line, 0xFFFFFFFF) + ext + b"".join(attrs))

    def end(name_i: int) -> bytes:
        return _chunk(0x0103, 16, struct.pack("<IIII", 1, 0xFFFFFFFF, 0xFFFFFFFF, name_i))

    buf.write(
        start(
            s_manifest,
            [
                attr(None, s_package, s_pkg_val, 0x03, s_pkg_val),
                attr(s_ns, s_version_code, 0xFFFFFFFF, 0x10, version_code),
                attr(s_ns, s_version_name, s_vn_val, 0x03, s_vn_val),
            ],
        )
    )
    buf.write(start(s_uses_sdk, [attr(s_ns, s_min_sdk, 0xFFFFFFFF, 0x10, min_sdk), attr(s_ns, s_target_sdk, 0xFFFFFFFF, 0x10, target_sdk)]))
    buf.write(end(s_uses_sdk))
    for pi in perm_indices:
        buf.write(start(s_uses_perm, [attr(s_ns, s_name, pi, 0x03, pi)]))
        buf.write(end(s_uses_perm))
    buf.write(
        start(
            s_app,
            [
                (attr(s_ns, s_label, 0xFFFFFFFF, 0x01, int(label_ref)) if label_ref is not None else attr(s_ns, s_label, s_label_val, 0x03, s_label_val)),
                attr(s_ns, s_debuggable, 0xFFFFFFFF, 0x12, 1 if debuggable else 0),
            ],
        )
    )
    buf.write(start(s_act, [attr(s_ns, s_name, s_act_val, 0x03, s_act_val)]))
    buf.write(start(s_intent, []))
    buf.write(start(s_action, [attr(s_ns, s_name, s_action_val, 0x03, s_action_val)]))
    buf.write(end(s_action))
    buf.write(start(s_category, [attr(s_ns, s_name, s_cat_val, 0x03, s_cat_val)]))
    buf.write(end(s_category))
    buf.write(end(s_intent))
    buf.write(end(s_act))
    buf.write(end(s_app))
    buf.write(end(s_manifest))
    buf.write(_chunk(0x0101, 16, struct.pack("<II", 0, s_ns)))  # end namespace

    raw = bytearray(buf.getvalue())
    struct.pack_into("<I", raw, 4, len(raw))
    return bytes(raw)


# A structurally valid (but empty) DEX header: magic + version + header_size + endian tag.
MINIMAL_DEX = b"dex\n035\x00" + b"\x00" * 24 + struct.pack("<I", 0x70) + struct.pack("<I", 0x12345678) + b"\x00" * 84


def build_demo_apk(
    package: str = "com.example.aisb.demo",
    version_code: int = 1,
    version_name: str = "1.0.0",
    label: str = "AISB Demo",
    permissions: Optional[List[str]] = None,
    abis: Optional[List[str]] = None,
    label_ref: Optional[int] = None,
    arsc: Optional[bytes] = None,
) -> bytes:
    """Build a small, structurally valid APK for demos/tests."""
    manifest = build_manifest_axml(
        package=package,
        version_code=version_code,
        version_name=version_name,
        label=label,
        permissions=permissions or ["android.permission.INTERNET"],
        label_ref=label_ref,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("AndroidManifest.xml", manifest)
        z.writestr("classes.dex", MINIMAL_DEX)
        if arsc is not None:
            z.writestr("resources.arsc", arsc)
        for abi in abis or []:
            z.writestr("lib/%s/libdemo.so" % abi, b"\x7fELF" + b"\x00" * 60)
    return buf.getvalue()
