"""Debian package analysis: ar container + control.tar.* + data.tar.* members.

Uses the standard library only (``ar`` reader + ``tarfile``); zstd-compressed
data tarballs are listed as far as the tarfile module supports them.
"""
from __future__ import annotations

import io
import os
import tarfile
from typing import Any, Dict, List, Optional, Tuple


def read_ar(data: bytes) -> List[Tuple[str, bytes]]:
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("not an ar archive")
    pos = 8
    out: List[Tuple[str, bytes]] = []
    while pos + 60 <= len(data):
        hdr = data[pos : pos + 60]
        if hdr[58:60] != b"`\n":
            break
        name = hdr[:16].decode("ascii", "replace").strip().rstrip("/")
        try:
            size = int(hdr[48:58].decode("ascii").strip())
        except ValueError:
            break
        start = pos + 60
        end = start + size
        out.append((name, data[start:end]))
        pos = end + (size % 2)
    return out


def _zstd_decompress(raw: bytes) -> bytes:
    """Decompress a zstd frame using libzstd via ctypes (no python-zstandard needed).

    Modern dpkg (Ubuntu 24.04+) compresses control.tar/data.tar with zstd, so
    this keeps DEB analysis dependency-free on those systems.
    """
    import ctypes
    import ctypes.util

    lib_name = ctypes.util.find_library("zstd") or "libzstd.so.1"
    lib = ctypes.CDLL(lib_name)
    lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
    lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    lib.ZSTD_decompress.restype = ctypes.c_size_t
    lib.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint
    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    src = ctypes.create_string_buffer(raw, len(raw))
    size = int(lib.ZSTD_getFrameContentSize(src, len(raw)))
    unknown = (0xFFFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFE)
    if size not in unknown and size < (1 << 31):
        dst = ctypes.create_string_buffer(size)
        res = int(lib.ZSTD_decompress(dst, size, src, len(raw)))
        if lib.ZSTD_isError(res):
            raise ValueError("zstd decompression failed")
        return dst.raw[:res]
    # Streaming fallback for frames without a content size.
    class _Buf(ctypes.Structure):
        _fields_ = [("dst", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    lib.ZSTD_createDStream.restype = ctypes.c_void_p
    lib.ZSTD_freeDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_initDStream.restype = ctypes.c_size_t
    lib.ZSTD_initDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_decompressStream.restype = ctypes.c_size_t
    lib.ZSTD_decompressStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Buf), ctypes.POINTER(_Buf)]
    ds = lib.ZSTD_createDStream()
    try:
        lib.ZSTD_initDStream(ds)
        inbuf = ctypes.create_string_buffer(raw, len(raw))
        out_chunk = 1 << 20
        out = ctypes.create_string_buffer(out_chunk)
        src_buf = _Buf(ctypes.addressof(inbuf), len(raw), 0)
        parts = []
        while src_buf.pos < src_buf.size:
            dst_buf = _Buf(ctypes.addressof(out), out_chunk, 0)
            ret = int(lib.ZSTD_decompressStream(ds, ctypes.byref(dst_buf), ctypes.byref(src_buf)))
            if lib.ZSTD_isError(ret):
                raise ValueError("zstd streaming decompression failed")
            if dst_buf.pos:
                parts.append(out.raw[: dst_buf.pos])
        return b"".join(parts)
    finally:
        lib.ZSTD_freeDStream(ds)


def _decompress(name: str, raw: bytes) -> Optional[tarfile.TarFile]:
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        try:
            raw = _zstd_decompress(raw)
        except Exception:
            return None
    for mode in ("r:gz", "r:xz", "r:bz2", "r:"):
        try:
            return tarfile.open(fileobj=io.BytesIO(raw), mode=mode)
        except Exception:
            continue
    return None


def parse_deb(path: str, filename: Optional[str] = None) -> Dict[str, Any]:
    with open(path, "rb") as f:
        data = f.read()
    members = read_ar(data)
    by_name = {n: d for n, d in members}
    control_raw = None
    data_raw = None
    for key in by_name:
        if key.startswith("control.tar"):
            control_raw = by_name[key]
        elif key.startswith("data.tar"):
            data_raw = by_name[key]
    if control_raw is None:
        for key in ("control.tar.zst", "control.tar.xz", "control.tar.gz", "control.tar.bz2", "control.tar"):
            if key in by_name:
                control_raw = by_name[key]
                break
    control_text = ""
    if control_raw:
        tf = _decompress("control", control_raw)
        if tf:
            with tf:
                for m in tf.getmembers():
                    if m.name.lstrip("./") == "control":
                        f = tf.extractfile(m)
                        if f:
                            control_text = f.read().decode("utf-8", "replace")
                        break
    fields: Dict[str, str] = {}
    desc_lines: List[str] = []
    cur_key: Optional[str] = None
    for line in control_text.splitlines():
        if line.startswith(" ") and cur_key:
            if cur_key == "Description":
                desc_lines.append(line.strip())
            else:
                fields[cur_key] += " " + line.strip()
        elif ":" in line:
            k, v = line.split(":", 1)
            cur_key = k.strip()
            fields[cur_key] = v.strip()
    files: List[Dict[str, Any]] = []
    installed_size = 0
    if data_raw:
        tf = _decompress("data", data_raw)
        if tf:
            with tf:
                for m in tf.getmembers():
                    if m.isfile() or m.issym():
                        rel = m.name.lstrip("./")
                        files.append({"path": rel, "size": m.size, "mode": oct(m.mode & 0o7777)})
                        installed_size += m.size
                        if len(files) >= 5000:
                            break
    name = fields.get("Package") or (os.path.splitext(os.path.basename(filename or path))[0].split("_")[0])
    version = fields.get("Version", "0")
    entry = None
    for f in files:
        p = f["path"]
        if p.startswith("usr/bin/") or p.startswith("bin/") or p.startswith("usr/local/bin/"):
            entry = "/" + p
            break
    return {
        "name": name,
        "package": name,
        "version": version,
        "arch": fields.get("Architecture", "all"),
        "description": " ".join(desc_lines[:3]) or fields.get("Description", ""),
        "depends": fields.get("Depends", ""),
        "maintainer": fields.get("Maintainer", ""),
        "homepage": fields.get("Homepage", ""),
        "files": files,
        "installed_size": installed_size,
        "entry": entry,
        "controls": fields,
    }
