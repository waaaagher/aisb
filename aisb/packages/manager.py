"""Package lifecycle: ingest → detect → analyze → install/upgrade/rollback/uninstall/launch.

The same method serves every OS: format sniffing decides whether the payload is
an APK, PE, MSI, DEB, ELF, AppImage, tar/zip or script, and the sandbox's
runtime adapter decides what "installed" and "launched" mean.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import BackendError, Conflict, InvalidInput, NotFound, RuntimeUnavailable, VersionError
from ..core.util import (
    compare_versions,
    decode_b64_loose,
    gen_id,
    looks_like_base64,
    now_iso,
    sha256_bytes,
)
from . import analyzers
from .analyzers import RUNTIME_FORMATS
from ..runtimes import get_runtime

RUNTIME_SUGGESTION = {"apk": "android", "hap": "harmony", "rpm": "kylin", "exe": "windows", "msi": "windows", "bat": "windows", "cmd": "windows", "deb": "linux", "elf": "linux", "appimage": "linux", "tar.gz": "linux", "tar.xz": "linux", "sh": "linux"}


def _clean_name(name: str) -> str:
    n = re.sub(r"[/\\\x00-\x1f]+", "_", str(name or "").strip())
    n = re.sub(r"\s+", "-", n)
    return (n or "package")[:128]


class PackageManager:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    # ---- source ingestion ------------------------------------------------
    def ingest(
        self,
        *,
        source: Optional[str] = None,
        data_b64: Optional[str] = None,
        raw: Optional[bytes] = None,
        filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Bring a package (path / URL / base64 / raw bytes) into the blob store."""
        cfg = self.ctx.cfg
        max_bytes = int(cfg.get("max_package_bytes", 2 * 1024 ** 3))
        tmp_path: Optional[str] = None

        def finish(blob_path: str, fname: str, sha: str, size: int) -> Dict[str, Any]:
            return {"path": blob_path, "filename": fname, "sha256": sha, "size": size}

        if data_b64 is not None:
            try:
                data = decode_b64_loose(data_b64)
            except ValueError as exc:
                raise InvalidInput(str(exc), hint="Pass standard base64 (whitespace and data: prefixes are tolerated).") from exc
            if len(data) > max_bytes:
                raise InvalidInput("package exceeds max_package_bytes")
            digest, size = self.ctx.blobs.put_bytes(data)
            fname = filename or self._guess_name_from_bytes(data)
            return finish(str(self.ctx.blobs.path(digest)), fname, digest, size)

        if raw is not None:
            if len(raw) > max_bytes:
                raise InvalidInput("package exceeds max_package_bytes")
            digest, size = self.ctx.blobs.put_bytes(raw)
            return finish(str(self.ctx.blobs.path(digest)), filename or self._guess_name_from_bytes(raw), digest, size)

        if not source:
            raise InvalidInput("no package source given", hint="Pass path, http(s) URL, data: URI, base64 string, or data_b64.")

        s = str(source).strip()

        # URL
        if s.startswith(("http://", "https://")):
            try:
                req = urllib.request.Request(s, headers={"User-Agent": "aisb/0.1"})
                with urllib.request.urlopen(req, timeout=30) as resp, tempfile.NamedTemporaryFile(dir=str(self.ctx.blobs.tmp), delete=False) as tf:
                    tmp_path = tf.name
                    total = 0
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise InvalidInput("remote package exceeds max_package_bytes")
                        tf.write(chunk)
                    cd = resp.headers.get("Content-Disposition") or ""
                    url_name = os.path.basename(urllib.parse.urlparse(s).path)
                    m = re.search(r"filename\*?=(?:UTF-8''|\")?([^\";]+)", cd)
                    fname = filename or (urllib.parse.unquote(m.group(1)) if m else url_name) or "download.bin"
            except InvalidInput:
                raise
            except Exception as exc:
                raise BackendError(f"download failed: {exc}", hint="Check connectivity and the URL; you can also download the file and pass its local path or base64.")
            digest, size = self.ctx.blobs.put_file(tmp_path, move=True)
            return finish(str(self.ctx.blobs.path(digest)), fname, digest, size)

        # data: URI or raw base64 pasted by a user/AI
        if s.startswith("data:") and ";base64," in s:
            payload = s.split(",", 1)[1]
            return self.ingest(data_b64=payload, filename=filename)

        if s.startswith("file://"):
            s = urllib.parse.unquote(urllib.parse.urlparse(s).path)

        p = Path(os.path.expanduser(s))
        if p.exists() and p.is_file():
            if p.stat().st_size > max_bytes:
                raise InvalidInput("package exceeds max_package_bytes")
            digest, size = self.ctx.blobs.put_file(str(p))
            return finish(str(self.ctx.blobs.path(digest)), filename or p.name, digest, size)

        if looks_like_base64(s):
            try:
                data = decode_b64_loose(s)
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
            digest, size = self.ctx.blobs.put_bytes(data)
            return finish(str(self.ctx.blobs.path(digest)), filename or self._guess_name_from_bytes(data), digest, size)

        raise NotFound(f"package source not found: {s[:80]}", hint="Use an existing file path, an http(s) URL, base64 text, or data_b64/bytes via the API.")

    @staticmethod
    def _guess_name_from_bytes(data: bytes) -> str:
        if data[:2] == b"MZ":
            return "package.exe"
        if data[:4] == b"PK\x03\x04":
            return "package.zip"
        if data[:8] == b"!<arch>\n":
            return "package.deb"
        if data[:4] == b"\x7fELF":
            return "package.elf"
        return "package.bin"

    # ---- row helpers -----------------------------------------------------
    @staticmethod
    def _row(row: Any) -> Dict[str, Any]:
        d = dict(row)
        d["meta"] = _json_or(d.get("meta"), {})
        d["prev_meta"] = _json_or(d.get("prev_meta"), None)
        d["runnable"] = bool(d.get("runnable"))
        return d

    def get(self, sandbox_id: str, name: str) -> Dict[str, Any]:
        row = self.ctx.db.one("SELECT * FROM packages WHERE sandbox_id=? AND name=?", (sandbox_id, name))
        if not row:
            raise NotFound(f"package not installed in sandbox {sandbox_id}: {name}", hint="Use pkg.list to see installed packages.")
        return self._row(row)

    def list(self, sandbox_id: str) -> List[Dict[str, Any]]:
        rows = self.ctx.db.query("SELECT * FROM packages WHERE sandbox_id=? ORDER BY installed_at ASC", (sandbox_id,))
        return [self._row(r) for r in rows]

    # ---- install ---------------------------------------------------------
    def install(
        self,
        sandbox_id: str,
        *,
        source: Optional[str] = None,
        data_b64: Optional[str] = None,
        raw: Optional[bytes] = None,
        filename: Optional[str] = None,
        name: Optional[str] = None,
        version: Optional[str] = None,
        force: bool = False,
        run: bool = False,
        args: Optional[List[str]] = None,
        wait: Optional[bool] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        sb = self.ctx.sandboxes.get(sandbox_id)
        ing = self.ingest(source=source, data_b64=data_b64, raw=raw, filename=filename)
        fmt = analyzers.sniff_format(ing["path"], ing["filename"])
        rt = get_runtime(sb["runtime"])
        if fmt not in rt.formats:
            suggestion = RUNTIME_SUGGESTION.get(fmt)
            raise InvalidInput(
                f"format {fmt!r} cannot be installed in a {sb['runtime']} sandbox",
                code="E_FORMAT_MISMATCH",
                hint=(f"This looks like a {fmt} package. Create/use a {suggestion} sandbox for it." if suggestion else f"{sb['runtime']} accepts: {', '.join(sorted(rt.formats))}."),
                details={"format": fmt, "runtime": sb["runtime"], "accepted": sorted(rt.formats), "suggested_runtime": suggestion},
            )
        policy_formats = self.ctx.cfg.get("policy.allowed_package_formats") or []
        if policy_formats and fmt not in policy_formats:
            raise InvalidInput(f"format {fmt} is disabled by policy", code="E_POLICY_DENIED", hint="Update policy.allowed_package_formats in config.json.")

        analysis = analyzers.analyze_package(ing["path"], fmt, ing["filename"], ing["size"])
        pkg_name = _clean_name(name or analysis["name"])
        pkg_version = str(version or analysis["version"] or "0")
        existing = self.ctx.db.one("SELECT * FROM packages WHERE sandbox_id=? AND name=?", (sandbox_id, pkg_name))
        existing = self._row(existing) if existing else None

        action = "install"
        prev_meta: Optional[Dict[str, Any]] = None
        if existing:
            if existing["sha256"] == ing["sha256"] and existing["status"] == "installed":
                out: Dict[str, Any] = {"action": "already_installed", "package": existing, "sandbox_id": sandbox_id}
                if run:
                    out["launch"] = self.launch(sandbox_id, pkg_name, args=args, wait=wait, timeout=timeout)
                return out
            cmp = compare_versions(pkg_version, existing["version"])
            if cmp < 0 and not force:
                raise VersionError(
                    f"refusing to downgrade {pkg_name}: installed {existing['version']} > offered {pkg_version}",
                    code="E_VERSION_DOWNGRADE",
                    hint="Pass force=true to downgrade, or use pkg.rollback to return to the previously installed version.",
                    details={"installed": existing["version"], "offered": pkg_version},
                )
            if cmp == 0 and not force:
                raise Conflict(
                    f"{pkg_name} {pkg_version} is already installed with a different payload",
                    code="E_SAME_VERSION_DIFFERENT_PAYLOAD",
                    hint="Pass force=true to replace the installed copy.",
                    details={"installed_sha256": existing["sha256"], "new_sha256": ing["sha256"]},
                )
            if cmp > 0:
                action = "upgrade"
            else:
                action = "reinstall"
            prev_meta = {
                "name": existing["name"], "version": existing["version"], "sha256": existing["sha256"],
                "format": existing["format"], "meta": existing["meta"], "entry": existing["entry"],
                "entry_type": existing["entry_type"], "install_path": existing["install_path"],
            }

        pkg_for_runtime = {
            "name": pkg_name, "version": pkg_version, "format": fmt, "arch": analysis["arch"],
            "sha256": ing["sha256"], "size": ing["size"], "meta": analysis["meta"],
            "entry": analysis.get("entry"),
        }

        install_res: Dict[str, Any]
        try:
            if existing:
                # Remove previous payload first; restore on failure.
                try:
                    rt.uninstall(self.ctx, sb, existing)
                except Exception:
                    pass
            install_res = rt.install(self.ctx, sb, pkg_for_runtime, ing["path"], ing["filename"])
        except Exception as exc:
            if existing:
                # Attempt to restore previous version from CAS.
                try:
                    prev_blob = self.ctx.blobs.path(existing["sha256"])
                    if prev_blob.exists():
                        old_for_runtime = {
                            "name": existing["name"], "version": existing["version"], "format": existing["format"],
                            "arch": existing["arch"], "sha256": existing["sha256"], "size": existing["size"],
                            "meta": existing["meta"], "entry": existing["entry"],
                        }
                        restore = rt.install(self.ctx, sb, old_for_runtime, str(prev_blob), f"{existing['name']}.{existing['format']}")
                        self._update_row(sandbox_id, existing["name"], entry=restore.get("entry"), runnable=restore.get("runnable"), install_path=restore.get("install_path"))
                        self.ctx.events.emit("pkg.rollback_auto", tool="pkg.install", sandbox_id=sandbox_id, summary=f"restored {pkg_name} {existing['version']} after failed {action}")
                except Exception:
                    pass
            raise

        merged_meta = dict(analysis["meta"] or {})
        merged_meta.update(install_res.get("meta") or {})
        merged_meta["analysis"] = analysis["meta"]
        merged_meta["format"] = fmt
        runnable = bool(install_res.get("runnable"))
        entry = install_res.get("entry")
        entry_type = install_res.get("entry_type")

        now = now_iso()
        if existing:
            self.ctx.db.execute(
                """UPDATE packages SET version=?, arch=?, format=?, sha256=?, size=?, install_path=?, entry=?, entry_type=?,
                   status='installed', runnable=?, meta=?, prev_version=?, prev_sha256=?, prev_meta=?, updated_at=?,
                   installed_at=CASE WHEN ?='reinstall' THEN installed_at ELSE installed_at END
                   WHERE sandbox_id=? AND name=?""",
                (
                    pkg_version, analysis["arch"], fmt, ing["sha256"], ing["size"], install_res.get("install_path"), entry, entry_type,
                    1 if runnable else 0, json.dumps(merged_meta, ensure_ascii=False),
                    (prev_meta or {}).get("version"), (prev_meta or {}).get("sha256"), json.dumps(prev_meta, ensure_ascii=False) if prev_meta else None, now,
                    action, sandbox_id, pkg_name,
                ),
            )
            row = self.ctx.db.one("SELECT * FROM packages WHERE sandbox_id=? AND name=?", (sandbox_id, pkg_name))
            pkg_id = row["id"]
            self.ctx.db.execute("DELETE FROM package_files WHERE pkg_id=?", (pkg_id,))
        else:
            pkg_id = gen_id("pkg")
            self.ctx.db.execute(
                """INSERT INTO packages(id, sandbox_id, runtime, name, version, arch, format, sha256, size, install_path, entry, entry_type,
                   status, runnable, meta, installed_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pkg_id, sandbox_id, sb["runtime"], pkg_name, pkg_version, analysis["arch"], fmt, ing["sha256"], ing["size"],
                    install_res.get("install_path"), entry, entry_type, "installed", 1 if runnable else 0,
                    json.dumps(merged_meta, ensure_ascii=False), now, now,
                ),
            )
        for f in (analysis.get("files") or [])[:5000]:
            if not isinstance(f, dict) or not f.get("path"):
                continue
            self.ctx.db.execute(
                "INSERT OR IGNORE INTO package_files(pkg_id, path, size, mode) VALUES(?,?,?,?)",
                (pkg_id, str(f.get("path"))[:1024], int(f.get("size") or 0), str(f.get("mode") or "")),
            )
        pkg = self.get(sandbox_id, pkg_name)
        self.ctx.events.emit(
            "pkg." + action,
            tool="pkg.install",
            sandbox_id=sandbox_id,
            summary=f"{action} {pkg_name} {pkg_version} ({fmt}, {ing['size']} bytes, runnable={runnable})",
            data={"package": pkg_name, "version": pkg_version, "format": fmt, "sha256": ing["sha256"], "runnable": runnable, "entry": entry},
        )
        out = {"action": action, "package": pkg, "sandbox_id": sandbox_id, "runnable": runnable}
        if not runnable:
            out["hint"] = merged_meta.get("install_hint") or "Package stored and analyzed but cannot be executed by the current backend. Run `aisb doctor --json` for backend setup."
        if run:
            out["launch"] = self.launch(sandbox_id, pkg_name, args=args, wait=wait, timeout=timeout)
        return out

    def _update_row(self, sandbox_id: str, name: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [now_iso(), sandbox_id, name]
        self.ctx.db.execute(f"UPDATE packages SET {cols}, updated_at=? WHERE sandbox_id=? AND name=?", vals)

    # ---- launch / uninstall / upgrade / rollback -------------------------
    def launch(self, sandbox_id: str, name: str, args: Optional[List[str]] = None, wait: Optional[bool] = None, timeout: Optional[float] = None) -> Dict[str, Any]:
        sb = self.ctx.sandboxes.get(sandbox_id)
        pkg = self.get(sandbox_id, name)
        rt = get_runtime(sb["runtime"])
        res = rt.launch(self.ctx, sb, pkg, args=list(args or []), wait=wait, timeout=timeout)
        self.ctx.events.emit("pkg.launch", tool="pkg.launch", sandbox_id=sandbox_id, summary=f"launch {name} {pkg['version']}", data={"name": name, "pid": res.get("pid"), "exit_code": res.get("exit_code")})
        return res

    def uninstall(self, sandbox_id: str, name: str) -> Dict[str, Any]:
        sb = self.ctx.sandboxes.get(sandbox_id)
        pkg = self.get(sandbox_id, name)
        rt = get_runtime(sb["runtime"])
        res = rt.uninstall(self.ctx, sb, pkg)
        self.ctx.db.execute("DELETE FROM package_files WHERE pkg_id=?", (pkg["id"],))
        self.ctx.db.execute("DELETE FROM packages WHERE sandbox_id=? AND name=?", (sandbox_id, name))
        self.ctx.events.emit("pkg.uninstall", tool="pkg.uninstall", sandbox_id=sandbox_id, summary=f"uninstall {name} {pkg['version']}", data={"removed": res.get("removed")})
        return {"uninstalled": name, "version": pkg["version"], "removed": res.get("removed", []), "sandbox_id": sandbox_id}

    def upgrade(
        self,
        sandbox_id: str,
        name: str,
        *,
        source: Optional[str] = None,
        data_b64: Optional[str] = None,
        raw: Optional[bytes] = None,
        filename: Optional[str] = None,
        version: Optional[str] = None,
        force: bool = False,
        run: bool = False,
        args: Optional[List[str]] = None,
        wait: Optional[bool] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        existing = self.get(sandbox_id, name)
        ing = self.ingest(source=source, data_b64=data_b64, raw=raw, filename=filename)
        fmt = analyzers.sniff_format(ing["path"], ing["filename"])
        analysis = analyzers.analyze_package(ing["path"], fmt, ing["filename"], ing["size"])
        offered = str(version or analysis["version"] or "0")
        if not force and compare_versions(offered, existing["version"]) <= 0 and existing["sha256"] != ing["sha256"]:
            raise VersionError(
                f"upgrade payload version {offered} is not newer than installed {existing['version']}",
                code="E_VERSION_DOWNGRADE",
                hint="Provide the newer package or pass force=true to replace anyway.",
                details={"installed": existing["version"], "offered": offered},
            )
        return self.install(sandbox_id, source=source, data_b64=data_b64, raw=raw, filename=filename, name=name, version=offered, force=force, run=run, args=args, wait=wait, timeout=timeout)

    def rollback(self, sandbox_id: str, name: str) -> Dict[str, Any]:
        sb = self.ctx.sandboxes.get(sandbox_id)
        pkg = self.get(sandbox_id, name)
        prev = pkg.get("prev_meta")
        if not prev or not prev.get("sha256"):
            raise Conflict(f"no previous version recorded for {name}", code="E_NO_ROLLBACK", hint="Rollback requires a prior upgrade of this package.")
        blob = self.ctx.blobs.path(prev["sha256"])
        if not blob.exists():
            raise NotFound(f"previous package blob is no longer in the store: {prev['sha256'][:12]}…", code="E_BLOB_MISSING", hint="Re-install the previous package file manually.")
        runtime = get_runtime(sb["runtime"])
        try:
            runtime.uninstall(self.ctx, sb, pkg)
        except Exception:
            pass
        old_for_runtime = {
            "name": name, "version": prev["version"], "format": prev["format"],
            "sha256": prev["sha256"], "size": self.ctx.blobs.size(prev["sha256"]), "meta": prev.get("meta") or {},
            "entry": prev.get("entry"),
        }
        res = runtime.install(self.ctx, sb, old_for_runtime, str(blob), f"{name}.{prev['format']}")
        new_prev = {
            "name": name, "version": pkg["version"], "sha256": pkg["sha256"], "format": pkg["format"],
            "meta": pkg["meta"], "entry": pkg["entry"], "entry_type": pkg["entry_type"], "install_path": pkg["install_path"],
        }
        merged_meta = dict(prev.get("meta") or {})
        merged_meta.update(res.get("meta") or {})
        self.ctx.db.execute(
            """UPDATE packages SET version=?, sha256=?, size=?, format=?, install_path=?, entry=?, entry_type=?, runnable=?, meta=?,
               prev_version=?, prev_sha256=?, prev_meta=?, updated_at=? WHERE sandbox_id=? AND name=?""",
            (
                prev["version"], prev["sha256"], self.ctx.blobs.size(prev["sha256"]), prev["format"], res.get("install_path"),
                res.get("entry"), res.get("entry_type"), 1 if res.get("runnable") else 0, json.dumps(merged_meta, ensure_ascii=False),
                new_prev["version"], new_prev["sha256"], json.dumps(new_prev, ensure_ascii=False), now_iso(), sandbox_id, name,
            ),
        )
        updated = self.get(sandbox_id, name)
        self.ctx.events.emit("pkg.rollback", tool="pkg.rollback", sandbox_id=sandbox_id, summary=f"rollback {name} {pkg['version']} → {prev['version']}")
        return {"action": "rollback", "package": updated, "from_version": pkg["version"], "to_version": prev["version"], "sandbox_id": sandbox_id}

    # ---- inspect ---------------------------------------------------------
    def inspect(self, sandbox_id: str, name: str) -> Dict[str, Any]:
        pkg = self.get(sandbox_id, name)
        files = self.ctx.db.query("SELECT path, size, mode FROM package_files WHERE pkg_id=? LIMIT 500", (pkg["id"],))
        out = dict(pkg)
        out["files"] = [dict(f) for f in files]
        out["blob_present"] = bool(pkg.get("sha256") and self.ctx.blobs.exists(pkg["sha256"]))
        out["can_rollback"] = bool((pkg.get("prev_meta") or {}).get("sha256"))
        out["hints"] = []
        if not pkg["runnable"]:
            out["hints"].append((pkg.get("meta") or {}).get("install_hint") or "Not runnable on current backend; run `aisb doctor --json`.")
        return out


def _json_or(v: Any, default: Any) -> Any:
    if v in (None, ""):
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return default
