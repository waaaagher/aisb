"""Pure-Python Android binary XML (AXML) reader.

Reads ``AndroidManifest.xml`` found inside an APK without aapt2: string pool,
resource map, namespaces, start/end elements and typed attributes.  It is
deliberately forgiving: unknown chunk types are skipped, malformed pools fall
back to empty strings, and every public helper returns plain Python objects.
"""
from __future__ import annotations

import struct
from typing import Any, Dict, List, Optional, Tuple

RES_STRING_POOL_TYPE = 0x0001
RES_TABLE_TYPE = 0x0002
RES_XML_TYPE = 0x0003
RES_XML_START_NAMESPACE_TYPE = 0x0100
RES_XML_END_NAMESPACE_TYPE = 0x0101
RES_XML_START_ELEMENT_TYPE = 0x0102
RES_XML_END_ELEMENT_TYPE = 0x0103
RES_XML_CDATA_TYPE = 0x0104
RES_XML_RESOURCE_MAP_TYPE = 0x0180

# Res_value data types
TYPE_NULL = 0x00
TYPE_REFERENCE = 0x01
TYPE_ATTRIBUTE = 0x02
TYPE_STRING = 0x03
TYPE_FLOAT = 0x04
TYPE_INT_DEC = 0x10
TYPE_INT_HEX = 0x11
TYPE_INT_BOOLEAN = 0x12


class StringPool:
    def __init__(self, data: bytes, offset: int = 0) -> None:
        self.data = data
        self.offset = offset
        self.strings: List[str] = []
        self._parse()

    def _parse(self) -> None:
        data = self.data
        off = self.offset
        if off + 28 > len(data):
            return
        (_type, _hs, size, count, style_count, flags, strings_start, styles_start) = struct.unpack_from("<HHIIIIII", data, off)
        self.size = size
        self.count = count
        self.flags = flags
        self.strings_start = strings_start
        self.styles_start = styles_start
        if count < 0 or count > 2_000_000:
            return
        offsets_end = off + 28 + count * 4
        if offsets_end > len(data):
            count = max(0, (len(data) - off - 28) // 4)
        offsets = struct.unpack_from("<%dI" % count, data, off + 28) if count else ()
        utf8 = bool(flags & 0x100)
        base = off + strings_start
        out: List[str] = []
        for rel in offsets:
            p = base + rel
            if p >= len(data):
                out.append("")
                continue
            try:
                if utf8:
                    # u16 length (variable), u8 byte length (variable)
                    _u16, p2 = _read_len8(data, p)
                    blen, p3 = _read_len8(data, p2)
                    raw = data[p3 : p3 + blen]
                    out.append(raw.decode("utf-8", "replace"))
                else:
                    u16len, p2 = _read_len16(data, p)
                    raw = data[p2 : p2 + u16len * 2]
                    out.append(raw.decode("utf-16-le", "replace"))
            except Exception:
                out.append("")
        self.strings = out

    def get(self, idx: int) -> Optional[str]:
        if 0 <= idx < len(self.strings):
            return self.strings[idx]
        return None


def _read_len8(data: bytes, p: int) -> Tuple[int, int]:
    v = data[p]
    p += 1
    if v & 0x80:
        v = ((v & 0x7F) << 8) | data[p]
        p += 1
    return v, p


def _read_len16(data: bytes, p: int) -> Tuple[int, int]:
    v = struct.unpack_from("<H", data, p)[0]
    p += 2
    if v & 0x8000:
        v = ((v & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]
        p += 2
    return v, p


def parse_string_pool(data: bytes, offset: int = 0) -> StringPool:
    return StringPool(data, offset)


class XmlElement:
    __slots__ = ("name", "attrs", "children", "ns", "line")

    def __init__(self, name: str, attrs: Dict[str, Any], ns: Optional[str] = None, line: int = 0) -> None:
        self.name = name
        self.attrs = attrs
        self.children: List["XmlElement"] = []
        self.ns = ns
        self.line = line

    def find(self, name: str) -> Optional["XmlElement"]:
        for c in self.children:
            if c.name == name:
                return c
        return None

    def findall(self, name: str) -> List["XmlElement"]:
        return [c for c in self.children if c.name == name]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "attrs": self.attrs,
            "children": [c.to_dict() for c in self.children],
        }


def _typed_value(data: bytes, p: int, pool: StringPool, res_map: List[int]) -> Tuple[Any, str]:
    """Parse a Res_value at p; return (python value, type tag)."""
    _size, _res0, dtype, val = struct.unpack_from("<HBBI", data, p)
    if dtype == TYPE_STRING:
        return pool.get(val), "string"
    if dtype == TYPE_INT_DEC:
        return _to_signed32(val), "int"
    if dtype == TYPE_INT_HEX:
        return val, "hex"
    if dtype == TYPE_INT_BOOLEAN:
        return bool(val), "bool"
    if dtype == TYPE_REFERENCE:
        return {"@ref": val}, "ref"
    if dtype == TYPE_ATTRIBUTE:
        return {"@attr": val}, "attr"
    if dtype == TYPE_FLOAT:
        return struct.unpack("<f", struct.pack("<I", val))[0], "float"
    if dtype == TYPE_NULL:
        return None, "null"
    return val, "raw:0x%02x" % dtype


def _to_signed32(v: int) -> int:
    return v - 0x100000000 if v & 0x80000000 else v


def parse_xml(data: bytes) -> Optional[XmlElement]:
    """Parse a binary AndroidManifest.xml; returns the root element or None."""
    if len(data) < 8:
        return None
    ctype, hs, total = struct.unpack_from("<HHI", data, 0)
    if ctype != RES_XML_TYPE:
        return None
    end = min(len(data), total or len(data))
    off = hs
    pool: Optional[StringPool] = None
    res_map: List[int] = []
    root: Optional[XmlElement] = None
    stack: List[XmlElement] = []

    while off + 8 <= end:
        ctype, chs, csize = struct.unpack_from("<HHI", data, off)
        if csize < 8 or off + csize > len(data):
            break
        try:
            if ctype == RES_STRING_POOL_TYPE:
                pool = StringPool(data, off)
            elif ctype == RES_XML_RESOURCE_MAP_TYPE:
                n = (csize - chs) // 4
                res_map = list(struct.unpack_from("<%dI" % n, data, off + chs)) if n > 0 else []
            elif ctype == RES_XML_START_ELEMENT_TYPE and pool is not None:
                el = _parse_start_element(data, off, pool, res_map)
                if root is None:
                    root = el
                if stack:
                    stack[-1].children.append(el)
                stack.append(el)
            elif ctype == RES_XML_END_ELEMENT_TYPE:
                if stack:
                    stack.pop()
            elif ctype == RES_XML_CDATA_TYPE and stack and pool is not None:
                # capture text for convenience
                txt_idx = struct.unpack_from("<I", data, off + chs)[0]
                t = pool.get(txt_idx) or ""
                stack[-1].attrs.setdefault("#text", "")
                stack[-1].attrs["#text"] += t
        except (struct.error, IndexError, ValueError):
            pass
        off += csize
    return root


def _parse_start_element(data: bytes, off: int, pool: StringPool, res_map: List[int]) -> XmlElement:
    _ctype, chs, _csize = struct.unpack_from("<HHI", data, off)
    line = struct.unpack_from("<I", data, off + 8)[0] if chs >= 16 else 0
    p = off + chs
    ns_idx, name_idx, attr_start, attr_size, attr_count = struct.unpack_from("<IIHHH", data, p)
    name = pool.get(name_idx) or ""
    ns = pool.get(ns_idx) if ns_idx != 0xFFFFFFFF else None
    attrs: Dict[str, Any] = {}
    a = p + attr_start
    if attr_size < 20:
        attr_size = 20
    for _ in range(attr_count):
        if a + 20 > len(data):
            break
        ans, aname, raw_value, _vsize, _res0, dtype, vdata = struct.unpack_from("<IIIHBBI", data, a)
        key = pool.get(aname) or ("attr_%d" % aname)
        if raw_value != 0xFFFFFFFF:
            val: Any = pool.get(raw_value)
        else:
            val = _typed_value(data, a + 12, pool, res_map)[0]
        attrs[key] = val
        a += attr_size
    return XmlElement(name, attrs, ns=ns, line=line)
