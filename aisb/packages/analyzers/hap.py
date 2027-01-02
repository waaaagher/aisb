"""Pure-Python HarmonyOS (纯血鸿蒙 / HarmonyOS NEXT) HAP analyzer.

A ``.hap`` (Harmony Ability Package) is a ZIP archive in the Stage model:

    module.json          # plain-text JSON: app + module description
    pack.info            # app pack summary (bundleName, versions, modules)
    ets/modules.abc      # compiled ArkTS bytecode
    libs/<abi>/*.so      # native libraries (arm64-v8a, x86_64 for emulator builds)
    resources/...        # rawfile / media / string resources

The analyzer reads the JSON manifests directly (no hdc / DevEco tooling
required) and returns the same normalized shape as the APK analyzer so the
package manager, database and MCP/HTTP layer do not need a special case.
"""
from __future__ import annotations

import json
import os
import re
import zipfile
from typing import Any, Dict, List, Optional

# Guard against decompression bombs: only parse manifests smaller than this.
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def _read_json(zf: zipfile.ZipFile, name: str) -> Optional[Dict[str, Any]]:
    try:
        info = zf.getinfo(name)
        if info.file_size > _MAX_MANIFEST_BYTES:
            return None
        raw = zf.read(name)
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    for enc in ("utf-8-sig", "utf-8", "utf-16"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def _resolve_string(zf: zipfile.ZipFile, ref: str) -> str:
    """Resolve a ``$string:name`` reference through resources/**/element/string.json."""
    if not isinstance(ref, str) or not ref.startswith("$string:"):
        return ref
    key = ref.split(":", 1)[1]
    names = zf.namelist()
    cands = [n for n in names if n == "resources/base/element/string.json" or n.endswith("/element/string.json")]
    cands.sort(key=lambda n: (0 if n.startswith("resources/base/") else 1, n))
    for cand in cands:
        try:
            if zf.getinfo(cand).file_size > _MAX_MANIFEST_BYTES:
                continue
            doc = json.loads(zf.read(cand).decode("utf-8-sig"))
        except Exception:
            continue
        items = doc.get("string") if isinstance(doc, dict) else None
        for it in items or []:
            if isinstance(it, dict) and it.get("name") == key and isinstance(it.get("value"), str):
                return it["value"]
    return ref


def _perm_name(p: Any) -> str:
    if isinstance(p, dict):
        return str(p.get("name") or "")
    if isinstance(p, str):
        return p
    return ""


def parse_hap(path: str, filename: Optional[str] = None) -> Dict[str, Any]:
    """Parse a Stage-model HAP and return normalized metadata."""
    name = filename or os.path.basename(path)
    out: Dict[str, Any] = {
        "format": "hap",
        "filename": name,
        "package": os.path.splitext(name)[0],
        "label": None,
        "version_name": "0",
        "version_code": 0,
        "min_api": None,
        "target_api": None,
        "compile_sdk": None,
        "module_name": None,
        "main_ability": None,
        "launch_activity": None,
        "abilities": [],
        "permissions": [],
        "device_types": [],
        "abis": [],
        "native_libs": [],
        "has_abc": False,
        "file_count": 0,
        "files_sample": [],
        "is_app_pack": False,
        "app_pack_modules": [],
        "icon": None,
        "manifest_source": None,
    }
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        out["parse_error"] = "not a zip archive"
        return out
    with zf:
        names = zf.namelist()
        out["file_count"] = len(names)
        out["files_sample"] = [{"path": n, "size": zf.getinfo(n).file_size} for n in names[:400]]

        # 1) App pack (.app): a zip of .hap files
        haps = [n for n in names if n.endswith(".hap")]
        if haps and "module.json" not in names:
            out["is_app_pack"] = True
            out["app_pack_modules"] = haps
            pack = _read_json(zf, "pack.info") or {}
            summary = ((pack.get("summary") or {}).get("app")) or {}
            if summary:
                out["package"] = summary.get("bundleName") or out["package"]
                out["version_name"] = str(summary.get("versionName") or "0")
                out["version_code"] = int(summary.get("versionCode") or 0)
                out["min_api"] = summary.get("minAPIVersion")
                out["target_api"] = summary.get("targetAPIVersion")
                out["label"] = summary.get("label")
            out["manifest_source"] = "pack.info" if pack else None
            return out

        # 2) Native libs & ArkTS bytecode
        abis = set()
        libs: List[str] = []
        for n in names:
            if n.startswith("libs/") and n.endswith(".so") and n.count("/") >= 2:
                abis.add(n.split("/")[1])
                libs.append(n)
        out["abis"] = sorted(abis)
        out["native_libs"] = libs[:200]
        out["has_abc"] = any(n.endswith(".abc") for n in names)

        # 3) module.json (Stage model) — may also be binary-encoded in very old toolchains.
        module_doc = _read_json(zf, "module.json")
        source = "module.json"
        if module_doc is None:
            cfg = _read_json(zf, "config.json")  # FA model (HarmonyOS 2/3, legacy)
            if cfg is not None:
                module_doc = cfg
                source = "config.json"
        if module_doc is not None:
            out["manifest_source"] = source
            app = module_doc.get("app") if isinstance(module_doc.get("app"), dict) else {}
            mod = module_doc.get("module") if isinstance(module_doc.get("module"), dict) else {}
            out["package"] = str(app.get("bundleName") or mod.get("bundleName") or out["package"])
            out["label"] = app.get("label")
            out["version_name"] = str(app.get("versionName") or (app.get("version") or {}).get("name") or "0")
            vc = app.get("versionCode") or (app.get("version") or {}).get("code") or 0
            try:
                out["version_code"] = int(vc)
            except (TypeError, ValueError):
                out["version_code"] = 0
            out["min_api"] = app.get("minAPIVersion") or app.get("compatible")
            out["target_api"] = app.get("targetAPIVersion") or app.get("targetApiVersion")
            out["compile_sdk"] = app.get("compileSdkVersion") or app.get("compileSdkType")
            out["module_name"] = mod.get("name")
            out["device_types"] = [str(d) for d in (mod.get("deviceTypes") or [])]
            perms = []
            for p in (mod.get("requestPermissions") or []):
                pn = _perm_name(p)
                if pn and pn not in perms:
                    perms.append(pn)
            out["permissions"] = perms
            abilities = []
            for ab in (mod.get("abilities") or []):
                if not isinstance(ab, dict):
                    continue
                abilities.append(
                    {
                        "name": ab.get("name"),
                        "srcEntry": ab.get("srcEntry"),
                        "exported": bool(ab.get("exported", False)),
                        "icon": ab.get("icon"),
                        "skills": ab.get("skills"),
                    }
                )
            out["abilities"] = abilities
            main = mod.get("mainElement")
            if not main and abilities:
                exported = [a for a in abilities if a.get("exported")]
                main = (exported or abilities)[0].get("name")
            out["main_ability"] = main
            if main:
                out["launch_activity"] = f"{out['package']}/{main}"
            icon = app.get("icon")
            if not isinstance(icon, str):
                # Stage model: icon is a media resource reference like $media:icon / $media:app_icon
                icon = mod.get("icon") or "$media:icon"
            out["icon"] = icon
        else:
            pack = _read_json(zf, "pack.info") or {}
            if pack:
                out["manifest_source"] = "pack.info"
                summary = ((pack.get("summary") or {}).get("app")) or {}
                modules = ((pack.get("summary") or {}).get("modules")) or []
                if summary:
                    out["package"] = summary.get("bundleName") or out["package"]
                    out["version_name"] = str(summary.get("versionName") or "0")
                    out["version_code"] = int(summary.get("versionCode") or 0)
                    out["min_api"] = summary.get("minAPIVersion")
                    out["target_api"] = summary.get("targetAPIVersion")
                if modules and isinstance(modules[0], dict):
                    out["module_name"] = modules[0].get("distName") or modules[0].get("name")
        label = out.get("label")
        if isinstance(label, str) and label.startswith("$string:"):
            out["label"] = _resolve_string(zf, label)
    return out


_ICON_RE = re.compile(r"^\$media:(.+)$")


def extract_hap_icon(hap_path: str, icon_ref: Optional[str], out_dir: str) -> Optional[str]:
    """Best-effort extraction of the launcher icon referenced by ``$media:name``.

    HarmonyOS resource tables live in ``resources.index`` (binary); we look for
    the most likely media file names directly (png/jpg/webp) that match the
    reference, then fall back to any ``icon.png`` under ``resources/``.
    """
    if not icon_ref:
        return None
    m = _ICON_RE.match(str(icon_ref))
    stem = m.group(1) if m else os.path.splitext(os.path.basename(str(icon_ref)))[0]
    try:
        zf = zipfile.ZipFile(hap_path)
    except zipfile.BadZipFile:
        return None
    with zf:
        exts = (".png", ".webp", ".jpg", ".jpeg")
        cands = [n for n in zf.namelist() if n.startswith("resources/") and n.lower().endswith(exts)]
        pick = None
        for c in cands:
            base = os.path.splitext(os.path.basename(c))[0].lower()
            if base == stem.lower():
                pick = c
                break
        if pick is None:
            for c in cands:
                if "icon" in os.path.basename(c).lower() or "/media/" in c:
                    pick = c
                    break
        if pick is None:
            return None
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, "hap_icon" + os.path.splitext(pick)[1])
        with open(out, "wb") as f:
            f.write(zf.read(pick))
        return out
