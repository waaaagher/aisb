"""``aisb demo`` — a self-contained end-to-end proof on the current host.

It exercises: Linux namespace execution, workspace files, a full package
lifecycle (install → launch → upgrade → rollback → uninstall), snapshot and
restore, APK ingestion/analysis in Android lite mode, real Windows execution
under Wine when available, and the AI memory store (Chinese + English recall).
"""
from __future__ import annotations

import base64
import io
import json
import os
import tarfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .api.tools import call_tool
from .core.errors import AisbError
from .packages.analyzers.axml_writer import build_demo_apk

REPO_ROOT = Path(__file__).resolve().parent.parent


class DemoFailure(Exception):
    pass


def _call(ctx: Any, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
    env = call_tool(ctx, tool, args, transport="demo")
    if not env.get("ok"):
        err = env.get("error") or {}
        raise DemoFailure(f"{tool} failed: {err.get('code')} {err.get('message')} {err.get('hint') or ''}".strip())
    return env["data"]


def _tgz(version: str) -> Tuple[str, bytes]:
    script = f"#!/bin/sh\necho \"aisb-demo v{version} running on $(uname -s)\"\n".encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo("bin/aisb-demo")
        ti.size = len(script)
        ti.mode = 0o755
        ti.mtime = int(time.time())
        tf.addfile(ti, io.BytesIO(script))
    raw = buf.getvalue()
    return base64.b64encode(raw).decode("ascii"), raw


def run_demo(ctx: Any, keep: bool = False, no_wine: bool = False) -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = []
    created: List[str] = []
    state: Dict[str, Any] = {}

    def step(name: str, fn) -> Any:
        try:
            detail = fn()
            steps.append({"step": name, "ok": True, "detail": detail})
            return detail
        except DemoFailure as exc:
            steps.append({"step": name, "ok": False, "detail": str(exc)})
        except AisbError as exc:
            steps.append({"step": name, "ok": False, "detail": exc.to_dict()})
        except Exception as exc:  # pragma: no cover - demo diagnostics
            steps.append({"step": name, "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
        return None

    # ---- 0. capability probe -------------------------------------------
    doc = ctx.doctor()

    def s_linux_exec() -> Dict[str, Any]:
        sb = _call(ctx, "sandbox.create", {"runtime": "linux", "name": "demo-linux"})
        created.append(sb["id"])
        state["linux"] = sb["id"]
        r = _call(ctx, "sandbox.exec", {"sandbox_id": sb["id"], "cmd": "echo aisb-ok; uname -s; pwd"})
        if "aisb-ok" not in r.get("stdout", ""):
            raise DemoFailure(f"unexpected exec output: {r}")
        return {"sandbox_id": sb["id"], "backend": sb["backend"], "isolation": r.get("isolation"), "stdout": r.get("stdout", "").strip().splitlines()}

    def s_linux_files() -> Dict[str, Any]:
        sid = state["linux"]
        _call(ctx, "sandbox.fs_write", {"sandbox_id": sid, "path": "notes/hello.txt", "content": "你好，aisb\n"})
        rd = _call(ctx, "sandbox.fs_read", {"sandbox_id": sid, "path": "notes/hello.txt"})
        if "你好" not in rd.get("content", ""):
            raise DemoFailure("fs round-trip mismatch")
        ls = _call(ctx, "sandbox.fs_list", {"sandbox_id": sid, "recursive": True})
        return {"bytes": rd["size"], "entries": [e["path"] for e in ls["entries"]], "sha256": rd["sha256"][:12]}

    def s_linux_pkg() -> Dict[str, Any]:
        sid = state["linux"]
        b64_v1, raw_v1 = _tgz("1.0")
        inst = _call(ctx, "pkg.install_b64", {"sandbox_id": sid, "data_b64": b64_v1, "filename": "aisb-demo-1.0.tar.gz", "name": "aisb-demo", "version": "1.0"})
        if not inst["runnable"]:
            raise DemoFailure(f"linux package not runnable: {inst}")
        out1 = _call(ctx, "pkg.launch", {"sandbox_id": sid, "name": "aisb-demo"})
        if "v1.0" not in out1.get("stdout", ""):
            raise DemoFailure(f"v1 launch output wrong: {out1}")
        b64_v2, raw_v2 = _tgz("2.0")
        up = _call(ctx, "pkg.upgrade", {"sandbox_id": sid, "name": "aisb-demo", "data_b64": b64_v2, "filename": "aisb-demo-2.0.tar.gz", "version": "2.0"})
        if up["action"] != "upgrade":
            raise DemoFailure(f"expected upgrade action, got {up['action']}")
        out2 = _call(ctx, "pkg.launch", {"sandbox_id": sid, "name": "aisb-demo"})
        if "v2.0" not in out2.get("stdout", ""):
            raise DemoFailure(f"v2 launch output wrong: {out2}")
        rb = _call(ctx, "pkg.rollback", {"sandbox_id": sid, "name": "aisb-demo"})
        out3 = _call(ctx, "pkg.launch", {"sandbox_id": sid, "name": "aisb-demo"})
        if "v1.0" not in out3.get("stdout", ""):
            raise DemoFailure(f"rollback launch output wrong: {out3}")
        un = _call(ctx, "pkg.uninstall", {"sandbox_id": sid, "name": "aisb-demo"})
        return {"install": inst["action"], "upgrade": up["action"], "rollback": f"{rb['from_version']}->{rb['to_version']}", "uninstall": un["uninstalled"], "outputs": [out1["stdout"].strip(), out2["stdout"].strip(), out3["stdout"].strip()]}

    def s_snapshot() -> Dict[str, Any]:
        sid = state["linux"]
        snap = _call(ctx, "sandbox.snapshot_create", {"sandbox_id": sid, "label": "demo"})
        _call(ctx, "sandbox.fs_write", {"sandbox_id": sid, "path": "after-snapshot.txt", "content": "should disappear after restore\n"})
        _call(ctx, "sandbox.snapshot_restore", {"snapshot_id": snap["id"]})
        entries = {e["path"] for e in _call(ctx, "sandbox.fs_list", {"sandbox_id": sid, "recursive": True})["entries"]}
        if "after-snapshot.txt" in entries or "notes/hello.txt" not in entries:
            raise DemoFailure(f"restore mismatch: {sorted(entries)}")
        return {"snapshot_id": snap["id"], "size": snap["size"], "entries_after_restore": sorted(entries)}

    def s_android() -> Dict[str, Any]:
        sb = _call(ctx, "sandbox.create", {"runtime": "android", "backend": "lite", "name": "demo-android"})
        created.append(sb["id"])
        apk1 = build_demo_apk(version_code=1, version_name="1.0.0", label="AISB Demo APK")
        inst = _call(ctx, "pkg.install_b64", {"sandbox_id": sb["id"], "data_b64": base64.b64encode(apk1).decode(), "filename": "aisb-demo-1.0.0.apk"})
        pkg = inst["package"]
        meta = pkg["meta"]
        if inst["runnable"] is not False:
            raise DemoFailure("lite backend must not report runnable=true")
        if meta.get("label") != "AISB Demo APK" or "android.permission.INTERNET" not in (meta.get("permissions") or []):
            raise DemoFailure(f"APK manifest parse wrong: {meta}")
        apk2 = build_demo_apk(version_code=2, version_name="2.0.0", label="AISB Demo APK")
        up = _call(ctx, "pkg.upgrade", {"sandbox_id": sb["id"], "name": pkg["name"], "data_b64": base64.b64encode(apk2).decode(), "filename": "aisb-demo-2.0.0.apk", "version": "2.0.0"})
        rb = _call(ctx, "pkg.rollback", {"sandbox_id": sb["id"], "name": pkg["name"]})
        _call(ctx, "pkg.launch", {"sandbox_id": sb["id"], "name": pkg["name"]}) if False else None
        _call(ctx, "pkg.uninstall", {"sandbox_id": sb["id"], "name": pkg["name"]})
        return {"sandbox_id": sb["id"], "package": pkg["name"], "label": meta.get("label"), "version": meta.get("version"), "min_sdk": meta.get("min_sdk"), "target_sdk": meta.get("target_sdk"), "permissions": meta.get("permissions"), "launch_activity": meta.get("launch_activity"), "runnable": inst["runnable"], "hint": inst.get("hint"), "upgrade": up["action"], "rollback": f"{rb['from_version']}->{rb['to_version']}"}

    def s_windows() -> Dict[str, Any]:
        exe_path = REPO_ROOT / "examples" / "hello-windows.exe"
        if not exe_path.exists():
            raise DemoFailure("examples/hello-windows.exe is missing from the repository")
        exe_b64 = base64.b64encode(exe_path.read_bytes()).decode()
        wine_ready = any(b["name"] == "wine" and b["available"] for b in doc["runtimes"]["windows"]["backends"])
        if no_wine:
            sb = _call(ctx, "sandbox.create", {"runtime": "windows", "backend": "lite", "name": "demo-windows-lite"})
            created.append(sb["id"])
            inst = _call(ctx, "pkg.install_b64", {"sandbox_id": sb["id"], "data_b64": exe_b64, "filename": "hello-windows.exe"})
            return {"mode": "lite (--no-wine)", "runnable": inst["runnable"], "hint": inst.get("hint")}
        sb = _call(ctx, "sandbox.create", {"runtime": "windows", "name": "demo-windows"})
        created.append(sb["id"])
        state["windows"] = sb["id"]
        inst = _call(ctx, "pkg.install_b64", {"sandbox_id": sb["id"], "data_b64": exe_b64, "filename": "hello-windows.exe"})
        if not inst["runnable"]:
            raise DemoFailure(f"windows package not runnable: {inst.get('hint')}")
        out = _call(ctx, "pkg.launch", {"sandbox_id": sb["id"], "name": inst["package"]["name"], "wait": True, "timeout": 60})
        if "hello from windows" not in out.get("stdout", "").lower():
            raise DemoFailure(f"wine output wrong: {out}")
        _call(ctx, "pkg.uninstall", {"sandbox_id": sb["id"], "name": inst["package"]["name"]})
        return {"sandbox_id": sb["id"], "backend": sb["backend"], "package": inst["package"]["name"], "machine": inst["package"]["meta"].get("machine"), "subsystem": inst["package"]["meta"].get("subsystem"), "stdout": out.get("stdout", "").strip()}

    def s_memory() -> Dict[str, Any]:
        _call(ctx, "memory.put", {"content": "用户偏好：回答使用简体中文，代码注释保持英文。", "namespace": "demo", "tags": ["preference", "language"], "importance": 0.9, "source": "demo"})
        _call(ctx, "memory.put", {"content": "Deployment runbook: install packages with pkg.install, verify with pkg.list, roll back with pkg.rollback.", "namespace": "demo", "tags": ["procedure"], "importance": 0.7})
        _call(ctx, "memory.put", {"content": "沙箱快照保存在 AISB_HOME/snapshots 下，可用 sandbox.snapshot_restore 恢复。", "namespace": "demo", "tags": ["fact", "snapshot"], "importance": 0.6})
        res = _call(ctx, "memory.search", {"query": "中文偏好", "namespace": "demo", "limit": 5})
        if not res["items"] or "中文" not in res["items"][0]["content"]:
            raise DemoFailure(f"memory search failed: {res}")
        pack = _call(ctx, "memory.context", {"query": "沙箱 快照 恢复", "namespace": "demo", "budget_tokens": 300})
        return {"search_top": res["items"][0]["content"], "search_score": res["items"][0]["score"], "matched_by": res["items"][0]["matched_by"], "context_tokens": pack["tokens_estimate"], "context_items": len(pack["items"])}

    step("linux.exec", s_linux_exec)
    if state.get("linux"):
        step("linux.files", s_linux_files)
        step("linux.package_lifecycle", s_linux_pkg)
        step("snapshot.restore", s_snapshot)
    step("android.apk_lite", s_android)
    step("windows.exe", s_windows)
    step("memory.recall", s_memory)

    deleted = []
    if not keep:
        for sid in created:
            try:
                call_tool(ctx, "sandbox.delete", {"sandbox_id": sid, "force": True}, transport="demo")
                deleted.append(sid)
            except Exception:
                pass

    ok = all(s["ok"] for s in steps)
    return {
        "ok": ok,
        "steps": steps,
        "host": {"version": doc["version"], "home": doc["home"], "kvm": doc["host"]["kvm"]},
        "sandboxes_deleted": deleted if not keep else [],
        "memories_kept_namespace": "demo",
        "note": ("All demo steps passed. Run `aisb serve` or `aisb mcp` to let an AI drive the same tools." if ok else "Some steps failed; see the failed step details above (a missing backend is reported honestly, it is not a crash)."),
    }
