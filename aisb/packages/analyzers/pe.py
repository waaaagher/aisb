"""Portable Executable (PE/COFF) header analysis for Windows binaries.

No pefile dependency: reads DOS/PE/optional headers, reports machine
architecture, subsystem, DLL flag, .NET/CLR presence, section names and the
link timestamp.  Enough for an AI to decide *how* to run a binary (console vs
GUI, x86 vs x64, installer heuristics) before spending time on Wine/QEMU.
"""
from __future__ import annotations

import os
import struct
from typing import Any, Dict, List, Optional

MACHINES = {
    0x014C: "x86",
    0x8664: "x86_64",
    0x01C0: "arm",
    0x01C4: "armv7",
    0xAA64: "arm64",
    0x0200: "ia64",
    0x5032: "riscv32",
    0x5064: "riscv64",
}
SUBSYSTEMS = {
    1: "native",
    2: "windows_gui",
    3: "windows_cui",
    5: "os2_cui",
    7: "posix_cui",
    9: "windows_ce_gui",
    10: "efi_application",
    11: "efi_boot_service_driver",
    12: "efi_runtime_driver",
    16: "xbox",
    17: "windows_boot_application",
}


def parse_pe(path: str, filename: Optional[str] = None) -> Dict[str, Any]:
    path = str(path)
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        data = f.read(min(size, 1 << 20))
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError("not a PE binary (missing MZ header)")
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if e_lfanew + 24 > len(data) or data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise ValueError("not a PE binary (missing PE signature)")
    coff = e_lfanew + 4
    machine, num_sections, timestamp, _symptr, _nsyms, opt_size, characteristics = struct.unpack_from("<HHIIIHH", data, coff)
    opt = coff + 20
    magic = struct.unpack_from("<H", data, opt)[0] if opt + 2 <= len(data) else 0
    is_pe32_plus = magic == 0x20B
    is_dotnet = False
    subsystem = 0
    subsystem_version = None
    entry_rva = None
    data_dirs: List[Dict[str, int]] = []
    if magic in (0x10B, 0x20B) and opt + (112 if is_pe32_plus else 96) <= len(data):
        entry_rva = struct.unpack_from("<I", data, opt + 16)[0]
        subsystem = struct.unpack_from("<H", data, opt + 68)[0]
        subsystem_version = struct.unpack_from("<HH", data, opt + 48)
        dd_off = opt + (112 if is_pe32_plus else 96)
        dd_count = struct.unpack_from("<I", data, opt + (108 if is_pe32_plus else 92))[0]
        dd_count = min(dd_count, 16)
        for i in range(dd_count):
            p = dd_off + i * 8
            if p + 8 > len(data):
                break
            rva, dsize = struct.unpack_from("<II", data, p)
            data_dirs.append({"rva": rva, "size": dsize})
            if i == 14 and (rva or dsize):
                is_dotnet = True
    sections: List[Dict[str, Any]] = []
    sec_off = opt + opt_size
    for i in range(min(num_sections, 96)):
        p = sec_off + i * 40
        if p + 40 > len(data):
            break
        raw_name = data[p : p + 8].rstrip(b"\x00")
        try:
            sname = raw_name.decode("ascii", "replace")
        except Exception:
            sname = ""
        vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, p + 8)
        sec_flags = struct.unpack_from("<I", data, p + 36)[0]
        sections.append(
            {
                "name": sname,
                "vsize": vsize,
                "vaddr": vaddr,
                "raw_size": rsize,
                "raw_ptr": rptr,
                "executable": bool(sec_flags & 0x20000000),
                "writable": bool(sec_flags & 0x80000000),
            }
        )
    name = os.path.basename(filename or path)
    stem = os.path.splitext(name)[0].lower()
    installer_hint = any(k in stem for k in ("setup", "install", "installer", "updater", "update", "unins"))
    arch = MACHINES.get(machine, f"unknown_0x{machine:04x}")
    is_dll = bool(characteristics & 0x2000)
    return {
        "name": stem or "app",
        "version": "0",  # PE version resources are not parsed; packages may override
        "machine": arch,
        "arch": arch,
        "pe_kind": "PE32+" if is_pe32_plus else "PE32",
        "subsystem": SUBSYSTEMS.get(subsystem, f"unknown_{subsystem}"),
        "is_gui": subsystem == 2,
        "is_console": subsystem == 3,
        "is_dll": is_dll,
        "is_dotnet": is_dotnet,
        "installer_hint": installer_hint,
        "entry_rva": entry_rva,
        "timestamp": timestamp,
        "sections": sections,
        "size": size,
        "filename": name,
        "needs_wow64": arch == "x86",
    }
