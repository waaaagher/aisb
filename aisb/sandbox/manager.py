"""Sandbox lifecycle, command execution, workspace file operations and snapshots."""
from __future__ import annotations

import base64
import gzip
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import Conflict, InvalidInput, LimitExceeded, NotFound, RuntimeUnavailable
from ..core.util import atomic_write, gen_id, is_within, now_iso, safe_join, sha256_bytes, sha256_file, truncate_middle
from ..runtimes import all_runtimes, get_runtime

SNAPSHOT_META = "__aisb_snapshot__.json"
SNAPSHOT_EXCLUDE = {"tmp", "cache", "data", "config", "import", "wine.lock"}
MAX_FS_READ = 1 << 20  # 1 MiB text read cap


class SandboxManager:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    # ---- persistence helpers --------------------------------------------
    @staticmethod
    def _row(row: Any) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["config"] = json.loads(d.get("config") or "{}")
        except Exception:
            d["config"] = {}
        return d

    def paths(self, sid: str) -> Dict[str, Path]:
        base = self.ctx.cfg.sandboxes_dir / sid
        return {
            "base": base,
            "workspace": base / "workspace",
            "home": base / "home",
            "tmp": base / "tmp",
            "root": base / "root",
            "rootfs": base / "rootfs",
            "blobs_stage": base / "blobs_stage",
            "wineprefix": base / "wineprefix",
        }

    def exists(self, sid: str) -> bool:
        return self.ctx.db.one("SELECT 1 FROM sandboxes WHERE id=?", (sid,)) is not None

    def get(self, sandbox_id: str) -> Dict[str, Any]:
        row = self.ctx.db.one("SELECT * FROM sandboxes WHERE id=?", (sandbox_id,))
        if not row:
            raise NotFound(f"sandbox not found: {sandbox_id}", hint="Call sandbox.list to see available sandboxes.")
        return self._row(row)

    def list(self) -> List[Dict[str, Any]]:
        rows = self.ctx.db.query("SELECT * FROM sandboxes ORDER BY created_at ASC")
        out = []
        for r in rows:
            d = self._row(r)
            d["package_count"] = self.ctx.db.scalar("SELECT count(*) FROM packages WHERE sandbox_id=?", (d["id"],), 0)
            out.append(d)
        return out

    def find_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        row = self.ctx.db.one("SELECT * FROM sandboxes WHERE name=? ORDER BY created_at DESC LIMIT 1", (name,))
        return self._row(row) if row else None

    def update_config(self, sandbox_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        sb = self.get(sandbox_id)
        cfg = dict(sb.get("config") or {})
        cfg.update(patch or {})
        self.ctx.db.execute("UPDATE sandboxes SET config=?, updated_at=? WHERE id=?", (json.dumps(cfg, ensure_ascii=False), now_iso(), sandbox_id))
        return self.get(sandbox_id)

    def _set_status(self, sandbox_id: str, status: str) -> None:
        self.ctx.db.execute("UPDATE sandboxes SET status=?, updated_at=? WHERE id=?", (status, now_iso(), sandbox_id))

    # ---- create / delete -------------------------------------------------
    def create(
        self,
        runtime: Optional[str] = None,
        *,
        name: Optional[str] = None,
        backend: Optional[str] = None,
        rootfs: Optional[str] = None,
        network: Optional[bool] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        runtime = (runtime or self.ctx.cfg.get("default_runtime", "linux")).lower()
        allowed = self.ctx.cfg.get("policy.allowed_runtimes") or ["linux", "windows", "android", "kylin", "harmony"]
        if runtime not in allowed:
            raise InvalidInput(f"runtime {runtime!r} is not allowed by policy", code="E_POLICY_DENIED", hint=f"Allowed: {', '.join(allowed)}")
        try:
            rt = get_runtime(runtime)
        except KeyError as exc:
            raise InvalidInput(str(exc), hint="Available runtimes: linux, windows, android, kylin, harmony")
        backends = rt.backends(self.ctx)
        available = {b["name"]: b for b in backends}
        chosen = backend or rt.default_backend(self.ctx)
        if chosen not in available:
            raise InvalidInput(f"unknown backend {chosen!r} for {runtime}", hint=f"Available: {', '.join(available)}", details={"backends": backends})
        if chosen != "lite" and not available[chosen].get("available"):
            raise RuntimeUnavailable(
                f"runtime {runtime} backend {chosen} is unavailable: {available[chosen].get('detail')}",
                hint=available[chosen].get("hint") or "Run `aisb doctor --json` for setup hints.",
            )
        if backend == "auto":
            chosen = rt.default_backend(self.ctx)
        sid = gen_id("sb")
        cfg: Dict[str, Any] = {
            "network": self.ctx.cfg.get("network_enabled_default", True) if network is None else bool(network),
            "description": description or "",
            "tags": tags or [],
            "display": None,
        }
        if rootfs:
            rp = Path(rootfs).expanduser().resolve()
            if not rp.is_dir():
                raise InvalidInput(f"rootfs directory does not exist: {rootfs}")
            cfg["rootfs"] = str(rp)
        if runtime == "linux" and chosen == "rootfs" and not cfg.get("rootfs"):
            default_rf = self.paths(sid)["rootfs"]
            if not default_rf.is_dir():
                raise InvalidInput("no rootfs provided", hint="Pass rootfs=/path/to/rootfs (scripts/make_rootfs.sh builds one) or omit backend=rootfs to use native.")
            cfg["rootfs"] = str(default_rf)
        if config:
            cfg.update(config)
        now = now_iso()
        base = self.paths(sid)["base"]
        try:
            for p in self.paths(sid).values():
                p.mkdir(parents=True, exist_ok=True)
            self.ctx.db.execute(
                "INSERT INTO sandboxes(id, name, runtime, backend, status, config, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (sid, name or f"{runtime}-{sid[-4:]}", runtime, chosen, "stopped", json.dumps(cfg, ensure_ascii=False), now, now),
            )
            sb = self.get(sid)
            rt.prepare(self.ctx, sb)
            self._set_status(sid, "running")
            sb = self.get(sid)
        except Exception:
            self.ctx.db.execute("DELETE FROM sandboxes WHERE id=?", (sid,))
            shutil.rmtree(base, ignore_errors=True)
            raise
        self.ctx.events.emit("sandbox.create", tool="sandbox.create", sandbox_id=sid, summary=f"created {runtime}/{chosen} sandbox {sb['name']}", data={"runtime": runtime, "backend": chosen})
        return sb

    def delete(self, sandbox_id: str, force: bool = False) -> Dict[str, Any]:
        sb = self.get(sandbox_id)
        pkgs = self.ctx.db.query("SELECT name FROM packages WHERE sandbox_id=?", (sandbox_id,))
        if pkgs and not force:
            raise Conflict(
                f"sandbox {sandbox_id} still has {len(pkgs)} installed package(s)",
                code="E_NOT_EMPTY",
                hint="Pass force=true to delete the sandbox and its packages, or uninstall packages first.",
                details={"packages": [r["name"] for r in pkgs]},
            )
        rt = get_runtime(sb["runtime"])
        try:
            if ((sb.get("config") or {}).get("display") or {}).get("pid"):
                self.ctx.display.stop(sb)
        except Exception:
            pass
        try:
            rt.cleanup(self.ctx, sb)
        except Exception:
            pass
        base = self.paths(sandbox_id)["base"]
        if base.exists() and is_within(self.ctx.cfg.sandboxes_dir, base):
            shutil.rmtree(base, ignore_errors=True)
        self.ctx.db.execute("DELETE FROM package_files WHERE pkg_id IN (SELECT id FROM packages WHERE sandbox_id=?)", (sandbox_id,))
        self.ctx.db.execute("DELETE FROM packages WHERE sandbox_id=?", (sandbox_id,))
        self.ctx.db.execute("DELETE FROM sessions WHERE sandbox_id=?", (sandbox_id,))
        snaps = self.ctx.db.query("SELECT path FROM snapshots WHERE sandbox_id=?", (sandbox_id,))
        for s in snaps:
            try:
                if s["path"] and os.path.exists(s["path"]):
                    os.unlink(s["path"])
            except OSError:
                pass
        self.ctx.db.execute("DELETE FROM snapshots WHERE sandbox_id=?", (sandbox_id,))
        self.ctx.db.execute("DELETE FROM sandboxes WHERE id=?", (sandbox_id,))
        self.ctx.events.emit("sandbox.delete", tool="sandbox.delete", sandbox_id=sandbox_id, summary=f"deleted sandbox {sandbox_id}")
        return {"deleted": sandbox_id}

    def start(self, sandbox_id: str) -> Dict[str, Any]:
        sb = self.get(sandbox_id)
        rt = get_runtime(sb["runtime"])
        res = rt.start(self.ctx, sb)
        self._set_status(sandbox_id, "running")
        self.ctx.events.emit("sandbox.start", tool="sandbox.start", sandbox_id=sandbox_id, summary=f"start {sandbox_id}")
        return {"sandbox_id": sandbox_id, "status": "running", **res}

    def stop(self, sandbox_id: str) -> Dict[str, Any]:
        sb = self.get(sandbox_id)
        rt = get_runtime(sb["runtime"])
        try:
            if ((sb.get("config") or {}).get("display") or {}).get("pid"):
                self.ctx.display.stop(sb)
        except Exception:
            pass
        res = rt.stop(self.ctx, sb)
        self._set_status(sandbox_id, "stopped")
        self.ctx.events.emit("sandbox.stop", tool="sandbox.stop", sandbox_id=sandbox_id, summary=f"stop {sandbox_id}")
        return {"sandbox_id": sandbox_id, "status": "stopped", **res}

    # ---- exec ------------------------------------------------------------
    def exec(
        self,
        sandbox_id: str,
        cmd: Any,
        *,
        shell: Optional[bool] = None,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        stdin: Optional[str] = None,
        network: Optional[bool] = None,
    ) -> Dict[str, Any]:
        sb = self.get(sandbox_id)
        if sb["status"] != "running":
            raise Conflict(f"sandbox {sandbox_id} is stopped", code="E_SANDBOX_STOPPED", hint="Call sandbox.start first.")
        if not cmd:
            raise InvalidInput("exec requires a command")
        if isinstance(cmd, str) and shell is False:
            import shlex

            cmd = shlex.split(cmd)
            is_shell = False
        elif isinstance(cmd, (list, tuple)):
            is_shell = False if shell is None else shell
        else:
            is_shell = True if shell is None else shell
        rt = get_runtime(sb["runtime"])
        stdin_bytes = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
        res = rt.exec_command(self.ctx, sb, cmd, shell=is_shell, cwd=cwd, env=env, timeout=timeout, stdin=stdin_bytes, network=network)
        desc = cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)
        self.ctx.events.emit(
            "sandbox.exec", tool="sandbox.exec", sandbox_id=sandbox_id,
            summary=f"exec exit={res.get('exit_code')} {desc[:120]}",
            data={"exit_code": res.get("exit_code"), "timed_out": res.get("timed_out"), "duration_ms": res.get("duration_ms"), "command": desc[:500]},
        )
        return res

    def exec_batch(self, sandbox_id: str, commands: List[Any], *, timeout: Optional[float] = None, stop_on_error: bool = True) -> Dict[str, Any]:
        if not isinstance(commands, list) or not commands:
            raise InvalidInput("commands must be a non-empty list")
        results: List[Dict[str, Any]] = []
        failed = False
        for i, c in enumerate(commands):
            if isinstance(c, dict):
                cmd = c.get("cmd") or c.get("command")
                step_timeout = c.get("timeout", timeout)
                cwd = c.get("cwd")
            else:
                cmd, step_timeout, cwd = c, timeout, None
            if cmd is None:
                results.append({"step": i, "ok": False, "error": "missing cmd"})
                failed = True
                if stop_on_error:
                    break
                continue
            r = self.exec(sandbox_id, cmd, cwd=cwd, timeout=step_timeout)
            r["step"] = i
            results.append(r)
            if not r.get("ok"):
                failed = True
                if stop_on_error:
                    break
        return {"sandbox_id": sandbox_id, "steps": len(results), "failed": failed, "results": results}

    # ---- workspace filesystem -------------------------------------------
    def _ws(self, sandbox_id: str, root: str = "workspace") -> Path:
        self.get(sandbox_id)
        p = self.paths(sandbox_id)
        if root not in ("workspace", "home"):
            raise InvalidInput("root must be 'workspace' or 'home'")
        path = p[root]
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _join(base: Path, path: str) -> Path:
        try:
            return safe_join(base, path or "")
        except ValueError as exc:
            raise InvalidInput(str(exc), hint="Use a path relative to the sandbox workspace/home; absolute paths and '..' traversal are rejected.") from exc

    def fs_list(self, sandbox_id: str, path: str = "", *, root: str = "workspace", recursive: bool = False, limit: int = 200) -> Dict[str, Any]:
        base = self._ws(sandbox_id, root)
        target = self._join(base, path or "")
        if not target.exists():
            raise NotFound(f"path not found: {path}")
        entries: List[Dict[str, Any]] = []

        def add(p: Path) -> None:
            try:
                st = p.stat()
                entries.append({"path": str(p.relative_to(base)), "name": p.name, "type": "dir" if p.is_dir() else "file", "size": st.st_size, "mtime": st.st_mtime, "mode": oct(st.st_mode & 0o777)})
            except OSError:
                pass

        if target.is_file():
            add(target)
        elif recursive:
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = [d for d in dirnames if not d.startswith(".git")][:limit]
                for d in dirnames:
                    add(Path(dirpath) / d)
                for f in filenames:
                    add(Path(dirpath) / f)
                if len(entries) >= limit:
                    break
        else:
            for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name)):
                add(p)
        return {"root": root, "path": path, "count": len(entries[:limit]), "truncated": len(entries) > limit, "entries": entries[:limit]}

    def fs_read(self, sandbox_id: str, path: str, *, root: str = "workspace", encoding: str = "utf-8", max_bytes: Optional[int] = None) -> Dict[str, Any]:
        base = self._ws(sandbox_id, root)
        target = self._join(base, path)
        if not target.is_file():
            raise NotFound(f"file not found: {path}")
        size = target.stat().st_size
        limit = int(max_bytes or MAX_FS_READ)
        limit = max(1, min(limit, MAX_FS_READ))
        with open(target, "rb") as f:
            data = f.read(limit + 1)
        truncated = len(data) > limit
        data = data[:limit]
        out: Dict[str, Any] = {
            "path": str(target.relative_to(base)), "size": size, "read_bytes": len(data), "truncated": truncated,
            "sha256": sha256_bytes(data), "encoding": encoding,
        }
        if encoding == "base64":
            out["content"] = base64.b64encode(data).decode("ascii")
        else:
            try:
                out["content"] = data.decode(encoding)
            except UnicodeDecodeError:
                out["content"] = data.decode(encoding, "replace")
                out["warning"] = "content is not valid UTF-8; decoded with replacement characters (use encoding=base64 for raw bytes)"
        return out

    def fs_write(self, sandbox_id: str, path: str, *, content: Optional[str] = None, data_b64: Optional[str] = None, root: str = "workspace", append: bool = False, encoding: str = "utf-8") -> Dict[str, Any]:
        base = self._ws(sandbox_id, root)
        target = self._join(base, path)
        if data_b64 is not None:
            raw = base64.b64decode(re.sub(r"\s+", "", data_b64))
        elif content is not None:
            raw = content.encode(encoding)
        else:
            raise InvalidInput("fs_write requires content or data_b64")
        target.parent.mkdir(parents=True, exist_ok=True)
        if append and target.exists():
            with open(target, "ab") as f:
                f.write(raw)
        else:
            atomic_write(target, raw)
        self.ctx.events.emit("sandbox.fs_write", tool="sandbox.fs_write", sandbox_id=sandbox_id, summary=f"write {path} ({len(raw)} bytes)")
        return {"path": str(target.relative_to(base)), "size": target.stat().st_size, "written": len(raw), "sha256": sha256_bytes(raw)}

    def fs_stat(self, sandbox_id: str, path: str, *, root: str = "workspace") -> Dict[str, Any]:
        base = self._ws(sandbox_id, root)
        target = self._join(base, path)
        if not target.exists():
            raise NotFound(f"path not found: {path}")
        st = target.stat()
        return {"path": str(target.relative_to(base)) if target != base else "", "type": "dir" if target.is_dir() else "file", "size": st.st_size, "mtime": st.st_mtime, "mode": oct(st.st_mode & 0o777)}

    def fs_delete(self, sandbox_id: str, path: str, *, root: str = "workspace", recursive: bool = False) -> Dict[str, Any]:
        base = self._ws(sandbox_id, root)
        target = self._join(base, path)
        if target == base.resolve():
            raise InvalidInput("refusing to delete the workspace root")
        if not target.exists():
            raise NotFound(f"path not found: {path}")
        if target.is_dir():
            if not recursive:
                raise Conflict("target is a directory", code="E_IS_DIR", hint="Pass recursive=true to delete a directory tree.")
            shutil.rmtree(target)
        else:
            target.unlink()
        return {"deleted": path, "recursive": recursive}

    # ---- snapshots -------------------------------------------------------
    def snapshot_create(self, sandbox_id: str, label: Optional[str] = None, include_memory: bool = False) -> Dict[str, Any]:
        sb = self.get(sandbox_id)
        base = self.paths(sandbox_id)["base"]
        snap_id = gen_id("snap")
        sdir = self.ctx.cfg.snapshots_dir / sandbox_id
        sdir.mkdir(parents=True, exist_ok=True)
        out = sdir / f"{snap_id}.tar.gz"
        meta = {
            "id": snap_id, "sandbox_id": sandbox_id, "label": label or "", "created_at": now_iso(),
            "runtime": sb["runtime"], "backend": sb["backend"],
            "config": {k: v for k, v in (sb.get("config") or {}).items() if k not in ("display", "qemu_pid")},
            "packages": [dict(r) for r in self.ctx.db.query("SELECT * FROM packages WHERE sandbox_id=?", (sandbox_id,))],
        }
        if include_memory:
            meta["memory"] = self.ctx.memory.export(fmt="json")["data"]
        meta_bytes = json.dumps(meta, ensure_ascii=False, default=str).encode("utf-8")
        with tarfile.open(out, "w:gz", compresslevel=1) as tf:
            ti = tarfile.TarInfo(SNAPSHOT_META)
            ti.size = len(meta_bytes)
            ti.mtime = int(time.time())
            tf.addfile(ti, io.BytesIO(meta_bytes))
            if base.exists():
                for child in sorted(base.iterdir()):
                    if child.name in SNAPSHOT_EXCLUDE or child.name.endswith(".lock"):
                        continue
                    tf.add(str(child), arcname=child.name, recursive=True)
        digest = sha256_file(out)
        size = out.stat().st_size
        self.ctx.db.execute(
            "INSERT INTO snapshots(id, sandbox_id, label, path, size, sha256, meta, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (snap_id, sandbox_id, label or "", str(out), size, digest, json.dumps({"include_memory": include_memory}), now_iso()),
        )
        self._prune_snapshots(sandbox_id)
        self.ctx.events.emit("sandbox.snapshot", tool="sandbox.snapshot_create", sandbox_id=sandbox_id, summary=f"snapshot {snap_id} ({size} bytes)")
        return {"id": snap_id, "sandbox_id": sandbox_id, "label": label or "", "path": str(out), "size": size, "sha256": digest, "include_memory": include_memory}

    def _prune_snapshots(self, sandbox_id: str) -> None:
        keep = int(self.ctx.cfg.get("policy.max_snapshots_per_sandbox", 10))
        rows = self.ctx.db.query("SELECT id, path FROM snapshots WHERE sandbox_id=? ORDER BY created_at DESC", (sandbox_id,))
        for r in rows[keep:]:
            try:
                if r["path"] and os.path.exists(r["path"]):
                    os.unlink(r["path"])
            except OSError:
                pass
            self.ctx.db.execute("DELETE FROM snapshots WHERE id=?", (r["id"],))

    def snapshot_list(self, sandbox_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if sandbox_id:
            rows = self.ctx.db.query("SELECT * FROM snapshots WHERE sandbox_id=? ORDER BY created_at DESC", (sandbox_id,))
        else:
            rows = self.ctx.db.query("SELECT * FROM snapshots ORDER BY created_at DESC")
        return [dict(r) for r in rows]

    def snapshot_restore(self, snapshot_id: str) -> Dict[str, Any]:
        row = self.ctx.db.one("SELECT * FROM snapshots WHERE id=?", (snapshot_id,))
        if not row:
            raise NotFound(f"snapshot not found: {snapshot_id}")
        path = Path(row["path"])
        if not path.exists():
            raise NotFound(f"snapshot file missing: {path}")
        if row["sha256"] and sha256_file(str(path)) != row["sha256"]:
            raise Conflict("snapshot checksum mismatch", code="E_CHECKSUM", hint="The snapshot file is corrupted; create a new snapshot.")
        sb = self.get(row["sandbox_id"])
        base = self.paths(sb["id"])["base"]
        staging = base.parent / (base.name + ".restore-" + gen_id("r", 3))
        staging.mkdir(parents=True, exist_ok=True)
        meta: Dict[str, Any] = {}
        try:
            with tarfile.open(path, "r:gz") as tf:
                for m in tf.getmembers():
                    name = m.name
                    if name.startswith("/") or ".." in Path(name).parts:
                        continue
                    if m.issym() or m.islnk():
                        link_target = os.path.realpath(os.path.join(str(staging), os.path.dirname(name), m.linkname))
                        if not is_within(staging, link_target):
                            continue
                    if not (m.isfile() or m.isdir() or m.issym()):
                        continue
                    dest = staging / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if m.isdir():
                        dest.mkdir(parents=True, exist_ok=True)
                    elif m.issym():
                        if dest.exists() or dest.is_symlink():
                            dest.unlink()
                        os.symlink(m.linkname, dest)
                    elif m.isfile():
                        src = tf.extractfile(m)
                        if src is None:
                            continue
                        with open(dest, "wb") as f:
                            shutil.copyfileobj(src, f)
                        os.chmod(dest, m.mode & 0o777)
            meta_path = staging / SNAPSHOT_META
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta_path.unlink()
            # swap contents
            display_info = (sb.get("config") or {}).get("display") or {}
            if display_info.get("pid"):
                self.ctx.display.stop(sb)
            for child in list(base.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            for child in list(staging.iterdir()):
                shutil.move(str(child), str(base / child.name))
            # restore DB packages
            if "packages" in meta:
                self.ctx.db.execute("DELETE FROM package_files WHERE pkg_id IN (SELECT id FROM packages WHERE sandbox_id=?)", (sb["id"],))
                self.ctx.db.execute("DELETE FROM packages WHERE sandbox_id=?", (sb["id"],))
                for p in meta["packages"]:
                    cols = [c for c in p.keys() if c in ("id", "sandbox_id", "runtime", "name", "version", "arch", "format", "sha256", "size", "install_path", "entry", "entry_type", "status", "runnable", "meta", "prev_version", "prev_sha256", "prev_meta", "installed_at", "updated_at")]
                    self.ctx.db.execute("INSERT OR REPLACE INTO packages(%s) VALUES(%s)" % (",".join(cols), ",".join("?" for _ in cols)), [p[c] for c in cols])
            if "config" in meta:
                cfg = dict(meta["config"])
                cfg["display"] = None
                self.ctx.db.execute("UPDATE sandboxes SET config=?, updated_at=? WHERE id=?", (json.dumps(cfg, ensure_ascii=False), now_iso(), sb["id"]))
            if meta.get("memory"):
                try:
                    self.ctx.memory.import_data(meta["memory"], on_conflict="skip")
                except Exception:
                    pass
            self.ctx.db.execute("DELETE FROM sessions WHERE sandbox_id=?", (sb["id"],))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self.ctx.events.emit("sandbox.restore", tool="sandbox.snapshot_restore", sandbox_id=sb["id"], summary=f"restored snapshot {snapshot_id}")
        return {"restored": snapshot_id, "sandbox_id": sb["id"], "packages": len(meta.get("packages", [])), "memory_imported": bool(meta.get("memory"))}

    def snapshot_delete(self, snapshot_id: str) -> Dict[str, Any]:
        row = self.ctx.db.one("SELECT * FROM snapshots WHERE id=?", (snapshot_id,))
        if not row:
            raise NotFound(f"snapshot not found: {snapshot_id}")
        try:
            if row["path"] and os.path.exists(row["path"]):
                os.unlink(row["path"])
        except OSError:
            pass
        self.ctx.db.execute("DELETE FROM snapshots WHERE id=?", (snapshot_id,))
        return {"deleted": snapshot_id}
