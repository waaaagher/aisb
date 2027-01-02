"""Pure-Python RPM reader (header + cpio payload), no rpm2cpio/rpm required.

Used by the ``kylin`` runtime (银河麒麟 / openKylin ships RPM packages) so that
an RPM can be analyzed and unpacked into a chroot / payload directory on hosts
that only have dpkg (e.g. Ubuntu cloud images).
"""
from __future__ import annotations

import gzip
import io
import lzma
import os
import shutil
import struct
import subprocess
from typing import Any, Dict, Iterator, List, Optional, Tuple

_SIG_MAGIC = b"\x8e\xad\xe8\x01\x00\x00\x00\x00"
_LEAD_MAGIC = b"\xed\xab\xee\xdb"

_TYPE_INT8, _TYPE_INT16, _TYPE_INT32, _TYPE_INT64, _TYPE_STRING = 2, 3, 4, 5, 6
_TYPE_BIN, _TYPE_STRING_ARRAY, _TYPE_I18NSTRING = 7, 8, 9

TAG_NAME = 1000
TAG_VERSION = 1001
TAG_RELEASE = 1002
TAG_EPOCH = 1003
TAG_SUMMARY = 1004
TAG_SIZE = 1009
TAG_LICENSE = 1014
TAG_ARCH = 1022
TAG_FILEMODES = 1030
TAG_FILEFLAGS = 1037
TAG_SOURCERPM = 1044
TAG_PROVIDENAME = 1047
TAG_REQUIRENAME = 1049
TAG_DIRINDEXES = 1116
TAG_BASENAMES = 1117
TAG_DIRNAMES = 1118
TAG_PAYLOADFORMAT = 1124
TAG_PAYLOADCOMPRESSOR = 1125

FILE_EXEC = 0o111


class RpmError(ValueError):
    pass


def _read_header(data: bytes, off: int) -> Tuple[Dict[int, Any], int]:
    """Parse an RPM header starting at ``off``; return (tags, end_offset)."""
    if data[off : off + 8] != _SIG_MAGIC:
        raise RpmError("bad header magic")
    nindex, hsize = struct.unpack(">II", data[off + 8 : off + 16])
    if nindex > 100000 or hsize > 512 * 1024 * 1024:
        raise RpmError("implausible header size")
    index_off = off + 16
    store_off = index_off + nindex * 16
    store = data[store_off : store_off + hsize]
    tags: Dict[int, Any] = {}
    for i in range(nindex):
        tag, typ, offset, count = struct.unpack(">iiii", data[index_off + i * 16 : index_off + i * 16 + 16])
        if offset < 0 or offset > hsize:
            continue
        if typ == _TYPE_STRING:
            end = store.find(b"\x00", offset)
            tags[tag] = store[offset:end if end >= 0 else hsize].decode("utf-8", "replace")
        elif typ == _TYPE_STRING_ARRAY or typ == _TYPE_I18NSTRING:
            vals: List[str] = []
            p = offset
            for _ in range(count):
                if p >= hsize:
                    break
                end = store.find(b"\x00", p)
                if end < 0:
                    break
                vals.append(store[p:end].decode("utf-8", "replace"))
                p = end + 1
            tags[tag] = vals
        elif typ == _TYPE_INT32:
            tags[tag] = list(struct.unpack(">%dI" % count, store[offset : offset + 4 * count]))
        elif typ == _TYPE_INT16:
            tags[tag] = list(struct.unpack(">%dH" % count, store[offset : offset + 2 * count]))
        elif typ == _TYPE_INT64:
            tags[tag] = list(struct.unpack(">%dQ" % count, store[offset : offset + 8 * count]))
        elif typ == _TYPE_INT8 or typ == _TYPE_BIN:
            tags[tag] = store[offset : offset + count]
    end = store_off + hsize
    end = (end + 7) & ~7  # headers are 8-byte aligned
    return tags, end


def _decompress(payload: bytes, compressor: str) -> bytes:
    c = (compressor or "gzip").lower()
    if c in ("gzip", "gz"):
        return gzip.decompress(payload)
    if c in ("xz", "lzma"):
        return lzma.decompress(payload)
    if c in ("zstd", "zst"):
        try:
            import zstandard  # type: ignore

            dctx = zstandard.ZstdDecompressor()
            with dctx.stream_reader(io.BytesIO(payload)) as r:
                return r.read()
        except ImportError:
            pass
        exe = shutil.which("zstd") or shutil.which("unzstd")
        if not exe:
            raise RpmError("zstd payload: install zstd or the python zstandard module")
        p = subprocess.run([exe, "-d", "-c"], input=payload, capture_output=True, timeout=180)
        if p.returncode != 0:
            raise RpmError("zstd decompress failed: " + p.stderr.decode("utf-8", "replace")[:200])
        return p.stdout
    if c in ("none", ""):
        return payload
    raise RpmError(f"unsupported rpm payload compressor: {c}")


def _cpio_iter(buf: bytes) -> Iterator[Tuple[str, int, bytes]]:
    """Iterate newc cpio entries: (path, mode, data)."""
    pos = 0
    n = len(buf)
    while pos + 110 <= n:
        magic = buf[pos : pos + 6]
        if magic not in (b"070701", b"070702"):
            break
        hdr = buf[pos : pos + 110]
        try:
            mode = int(hdr[14:22], 16)
            filesize = int(hdr[54:62], 16)
            namesize = int(hdr[94:102], 16)
        except ValueError:
            break
        name_start = pos + 110
        name = buf[name_start : name_start + namesize - 1].decode("utf-8", "replace")
        data_start = (name_start + namesize + 3) & ~3
        data = buf[data_start : data_start + filesize]
        yield name, mode, data
        pos = (data_start + filesize + 3) & ~3
        if name == "TRAILER!!!":
            break


def parse_rpm(path: str, filename: Optional[str] = None) -> Dict[str, Any]:
    """Return normalized metadata for an RPM package."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != _LEAD_MAGIC:
        raise RpmError("not an RPM file (bad lead magic)")
    # skip 96-byte lead, then signature header, then main header
    _, after_sig = _read_header(data, 96)
    tags, payload_off = _read_header(data, after_sig)
    compressor = tags.get(TAG_PAYLOADCOMPRESSOR) or "gzip"
    name = tags.get(TAG_NAME) or os.path.splitext(filename or os.path.basename(path))[0]
    version = str(tags.get(TAG_VERSION) or "0")
    release = str(tags.get(TAG_RELEASE) or "")
    arch = str(tags.get(TAG_ARCH) or "noarch")

    files: List[Dict[str, Any]] = []
    entry: Optional[str] = None
    basenames = tags.get(TAG_BASENAMES) or []
    dirnames = tags.get(TAG_DIRNAMES) or []
    dirindexes = tags.get(TAG_DIRINDEXES) or []
    modes = tags.get(TAG_FILEMODES) or []
    for i, base in enumerate(basenames[:5000]):
        try:
            d = dirnames[dirindexes[i]] if i < len(dirindexes) and dirindexes[i] < len(dirnames) else ""
        except (IndexError, TypeError):
            d = ""
        p = (d + base).replace("//", "/")
        mode = int(modes[i]) if i < len(modes) else 0
        files.append({"path": p, "size": 0, "mode": oct(mode & 0o7777)})
        if entry is None and (mode & FILE_EXEC) and (p.startswith("/usr/bin/") or p.startswith("/bin/") or p.startswith("/usr/sbin/") or p.startswith("/usr/local/bin/")):
            entry = p
    if entry is None:
        for f in files:
            mode = int(str(f.get("mode", "0")), 8) if isinstance(f.get("mode"), str) else 0
            p = f["path"]
            if (mode & FILE_EXEC) and "/bin/" in p and not p.endswith(".so"):
                entry = p
                break
    return {
        "format": "rpm",
        "name": str(name),
        "version": f"{version}-{release}" if release else version,
        "arch": arch,
        "entry": entry,
        "files": files,
        "meta": {
            "format": "rpm",
            "summary": tags.get(TAG_SUMMARY),
            "license": tags.get(TAG_LICENSE),
            "size": (tags.get(TAG_SIZE) or [os.path.getsize(path)])[0],
            "epoch": (tags.get(TAG_EPOCH) or [None])[0],
            "payload_compressor": compressor,
            "payload_format": tags.get(TAG_PAYLOADFORMAT),
            "sourcerpm": tags.get(TAG_SOURCERPM),
            "provides": (tags.get(TAG_PROVIDENAME) or [])[:200],
            "requires": (tags.get(TAG_REQUIRENAME) or [])[:200],
            "payload_offset": payload_off,
            "filename": filename or os.path.basename(path),
        },
    }


def extract_rpm(path: str, dest: str, max_total_bytes: int = 2 * 1024 * 1024 * 1024) -> List[str]:
    """Unpack the cpio payload of an RPM into ``dest`` (refuses path traversal)."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != _LEAD_MAGIC:
        raise RpmError("not an RPM file")
    _, after_sig = _read_header(data, 96)
    tags, payload_off = _read_header(data, after_sig)
    buf = _decompress(data[payload_off:], str(tags.get(TAG_PAYLOADCOMPRESSOR) or "gzip"))
    root = os.path.realpath(dest)
    os.makedirs(root, exist_ok=True)
    extracted: List[str] = []
    total = 0
    for name, mode, payload in _cpio_iter(buf):
        rel = name.lstrip("./").lstrip("/")
        if not rel or rel == "TRAILER!!!" or ".." in rel.split("/"):
            continue
        target = os.path.realpath(os.path.join(root, rel))
        if not (target == root or target.startswith(root + os.sep)):
            continue
        if mode & 0o170000 == 0o120000:  # symlink
            link = payload.decode("utf-8", "replace")
            if os.path.lexists(target):
                os.unlink(target)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.symlink(link, target)
        elif mode & 0o170000 == 0o040000:  # directory
            os.makedirs(target, exist_ok=True)
        else:
            total += len(payload)
            if total > max_total_bytes:
                raise RpmError("rpm payload exceeds extraction limit")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target):
                os.unlink(target)
            with open(target, "wb") as out:
                out.write(payload)
            os.chmod(target, (mode & 0o777) or 0o644)
        extracted.append(rel)
    return extracted
