"""Test fixtures: deterministic packages built in memory (no network, no SDK)."""
from __future__ import annotations

import base64
import io
import struct
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from aisb.packages.analyzers.axml_writer import _Pool, build_demo_apk

REPO = Path(__file__).resolve().parent.parent


def build_arsc(label: str = "AISB ARSC Label", pkg_id: int = 0x7F, type_id: int = 1, entry_idx: int = 0) -> bytes:
    """Minimal resources.arsc with a single string entry at 0xPPTTEEEE."""
    gp = _Pool()
    gp.add(label)
    gp_bytes = gp.encode_utf8()
    tp = _Pool()
    tp.add("string")
    tp_bytes = tp.encode_utf8()
    kp = _Pool()
    kp.add("app_name")
    kp_bytes = kp.encode_utf8()

    config = struct.pack("<I", 48) + b"\x00" * 44
    header_size = 20 + 48
    entry_count = entry_idx + 1
    offsets = [0xFFFFFFFF] * entry_count
    offsets[entry_idx] = 0
    offsets_bytes = struct.pack("<%dI" % entry_count, *offsets)
    entries_start = header_size + len(offsets_bytes)
    entry = struct.pack("<HHI", 8, 0, 0) + struct.pack("<HBBI", 8, 0, 0x03, 0)
    type_body = struct.pack("<BBHII", type_id, 0, 0, entry_count, entries_start) + config + offsets_bytes + entry
    type_chunk = struct.pack("<HHI", 0x0201, header_size, 8 + len(type_body)) + type_body

    spec_body = struct.pack("<BBHI", type_id, 0, 0, entry_count) + struct.pack("<%dI" % entry_count, *([0] * entry_count))
    spec_chunk = struct.pack("<HHI", 0x0202, 16, 8 + len(spec_body)) + spec_body

    name = b"com.example".decode("ascii").encode("utf-16-le").ljust(256, b"\x00")
    pkg_hs = 288
    type_strings_rel = pkg_hs
    key_strings_rel = pkg_hs + len(tp_bytes)
    children = tp_bytes + kp_bytes + spec_chunk + type_chunk
    pkg_body = struct.pack("<I", pkg_id) + name + struct.pack("<IIII", type_strings_rel, 0, key_strings_rel, 0) + b"\x00" * 4
    assert len(pkg_body) == 280
    pkg_size = 8 + len(pkg_body) + len(children)
    pkg_chunk = struct.pack("<HHI", 0x0200, pkg_hs, pkg_size) + pkg_body + children
    total = 12 + len(gp_bytes) + len(pkg_chunk)
    return struct.pack("<HHII", 0x0002, 12, total, 1) + gp_bytes + pkg_chunk


def build_apk_with_label_ref(label: str = "AISB ARSC Label") -> bytes:
    arsc = build_arsc(label)
    return build_demo_apk(
        package="com.example.labelref",
        version_code=3,
        version_name="3.0.0",
        label="unused",
        label_ref=0x7F010000,
        arsc=arsc,
        abis=["arm64-v8a"],
    )


def make_tgz(version: str, bin_name: str = "aisb-demo", extra_files: Optional[Dict[str, str]] = None) -> bytes:
    script = f'#!/bin/sh\necho "{bin_name} v{version} running on $(uname -s)"\n'.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(f"bin/{bin_name}")
        ti.size = len(script)
        ti.mode = 0o755
        ti.mtime = int(time.time())
        tf.addfile(ti, io.BytesIO(script))
        for name, content in (extra_files or {}).items():
            raw = content.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(raw)
            ti.mode = 0o644
            ti.mtime = int(time.time())
            tf.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


def make_zip(files: Dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    return buf.getvalue()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


HELLO_EXE = REPO / "examples" / "hello-windows.exe"
HELLO_GUI_EXE = REPO / "examples" / "hello-windows-gui.exe"
