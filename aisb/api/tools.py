"""The single source of truth for every AI-facing capability.

One registry drives MCP tools, the HTTP API, OpenAPI, the CLI and the
self-description manifest.  Each tool carries a JSON Schema, examples, a
source pointer and a handler; nothing else in the codebase defines a
user-visible operation.  Adding a tool here makes it visible to every AI
transport at once.
"""
from __future__ import annotations

import difflib
import inspect
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..core.errors import AisbError, InvalidInput
from ..core.util import gen_id, jsonable, now_iso


def S(type_: str, **kw: Any) -> Dict[str, Any]:
    d = {"type": type_}
    d.update(kw)
    return d


def obj(props: Dict[str, Any], required: Any = (), **kw: Any) -> Dict[str, Any]:
    d: Dict[str, Any] = {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}
    d.update(kw)
    return d


@dataclass
class ToolSpec:
    name: str
    title: str
    group: str
    description: str
    input_schema: Dict[str, Any]
    handler: Callable[[Any, Dict[str, Any]], Any]
    examples: List[Dict[str, Any]] = field(default_factory=list)
    mutating: bool = False
    returns: str = ""
    tags: List[str] = field(default_factory=list)

    def source(self) -> Dict[str, Any]:
        try:
            fn = self.handler
            f = inspect.getsourcefile(fn) or ""
            _lines, start = inspect.getsourcelines(fn)
            return {"file": os.path.relpath(f, REPO_ROOT).replace(os.sep, "/"), "line": start, "end_line": start + len(_lines) - 1}
        except Exception:
            return {"file": "", "line": 0, "end_line": 0}

    def to_public(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "name": self.name,
            "title": self.title,
            "group": self.group,
            "description": self.description,
            "input_schema": self.input_schema,
            "mutating": self.mutating,
            "returns": self.returns,
            "source": self.source(),
        }
        if self.examples:
            d["examples"] = self.examples
        return d


TOOLS: Dict[str, ToolSpec] = {}

try:
    REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
except Exception:  # pragma: no cover
    REPO_ROOT = os.getcwd()


def tool(name: str, *, title: str, group: str, description: str, schema: Dict[str, Any], examples: Optional[List[Dict[str, Any]]] = None, mutating: bool = False, returns: str = "") -> Callable:
    def deco(fn: Callable[[Any, Dict[str, Any]], Any]) -> Callable:
        if name in TOOLS:
            raise RuntimeError(f"duplicate tool name: {name}")
        TOOLS[name] = ToolSpec(name=name, title=title, group=group, description=description, input_schema=schema, handler=fn, examples=examples or [], mutating=mutating, returns=returns)
        return fn

    return deco


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool, "null": type(None)}


def validate(value: Any, schema: Dict[str, Any], path: str = "$") -> None:
    t = schema.get("type")
    if t == "integer" and isinstance(value, bool):
        raise InvalidInput(f"{path}: expected integer, got boolean")
    if t == "number" and isinstance(value, bool):
        raise InvalidInput(f"{path}: expected number, got boolean")
    if "oneOf" in schema:
        ok_any = False
        for sub in schema["oneOf"]:
            try:
                validate(value, sub, path)
                ok_any = True
                break
            except InvalidInput:
                continue
        if not ok_any:
            kinds = [s.get("type", "?") for s in schema["oneOf"]]
            raise InvalidInput(f"{path}: value does not match any allowed shape ({' | '.join(kinds)})")
    if t and t in _TYPES and not isinstance(value, _TYPES[t]):
        raise InvalidInput(f"{path}: expected {t}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidInput(f"{path}: must be one of {schema['enum']}", hint=f"Got {value!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidInput(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidInput(f"{path}: must be <= {schema['maximum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise InvalidInput(f"{path}: must have length >= {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise InvalidInput(f"{path}: must have length <= {schema['maxLength']}")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for req in schema.get("required") or []:
            if req not in value:
                raise InvalidInput(f"{path}: missing required field {req!r}", hint=f"Required: {schema.get('required')}; provided: {sorted(value.keys())}")
        if schema.get("additionalProperties") is False:
            extra = [k for k in value if k not in props]
            if extra:
                raise InvalidInput(f"{path}: unknown field(s) {extra}", hint=f"Allowed fields: {sorted(props.keys())}")
        for k, v in value.items():
            if k in props:
                validate(v, props[k], f"{path}.{k}")
    if isinstance(value, list):
        item_schema = schema.get("items")
        if item_schema:
            for i, v in enumerate(value):
                validate(v, item_schema, f"{path}[{i}]")
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise InvalidInput(f"{path}: needs at least {schema['minItems']} item(s)")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise InvalidInput(f"{path}: allows at most {schema['maxItems']} item(s)")


# ---------------------------------------------------------------------------
# Envelope + audit
# ---------------------------------------------------------------------------
_ERROR_STATUS = {
    "E_INVALID_INPUT": 400, "E_NOT_FOUND": 404, "E_CONFLICT": 409, "E_NOT_EMPTY": 409, "E_IS_DIR": 409,
    "E_POLICY_DENIED": 403, "E_RUNTIME_UNAVAILABLE": 409, "E_VERSION": 409, "E_VERSION_DOWNGRADE": 409,
    "E_NO_ROLLBACK": 409, "E_FORMAT_MISMATCH": 400, "E_BACKEND": 502, "E_TIMEOUT": 504, "E_LIMIT": 413,
}


def call_tool(ctx: Any, name: str, arguments: Optional[Dict[str, Any]] = None, *, mcp: bool = False, transport: str = "api") -> Dict[str, Any]:
    """Invoke a tool, always returning a structured envelope (never raises)."""
    args = arguments or {}
    start = time.time()
    if not isinstance(args, dict):
        args = {}
    spec = TOOLS.get(name)
    if not spec:
        close = difflib.get_close_matches(name, list(TOOLS), n=3, cutoff=0.4)
        env = {
            "ok": False, "tool": name,
            "error": {"code": "E_UNKNOWN_TOOL", "message": f"unknown tool: {name}", "retryable": False, "hint": ("Did you mean: " + ", ".join(close) + "? ") + "Call system.tools or GET /ai/tools for the full list."},
            "duration_ms": int((time.time() - start) * 1000),
        }
        return env
    tool_name = name
    try:
        validate(args, spec.input_schema)
        result = spec.handler(ctx, args)
        if not isinstance(result, dict):
            result = {"result": result}
        extra = result.pop("_mcp_content", None)
        env = {"ok": True, "tool": tool_name, "data": result, "duration_ms": int((time.time() - start) * 1000)}
        if mcp:
            content: List[Dict[str, Any]] = []
            if extra:
                content.extend(extra)
            content.append({"type": "text", "text": json.dumps(env, ensure_ascii=False, default=str)})
            return {"content": content, "isError": False}
    except AisbError as exc:
        err = exc.to_dict()
        env = {"ok": False, "tool": tool_name, "error": err, "duration_ms": int((time.time() - start) * 1000)}
        try:
            ctx.events.emit("tool.error", tool=tool_name, sandbox_id=str(args.get("sandbox_id") or "") or None, summary=f"{name}: {exc.code} {exc.message[:120]}", data={"code": exc.code})
        except Exception:
            pass
        if mcp:
            return {"content": [{"type": "text", "text": json.dumps(env, ensure_ascii=False)}], "isError": True}
    except Exception as exc:  # unexpected bugs must still be machine-readable
        env = {
            "ok": False, "tool": tool_name,
            "error": {"code": "E_INTERNAL", "message": f"{type(exc).__name__}: {exc}", "retryable": False, "hint": "This is a bug in aisb. Call system.read_source on the tool's source pointer, or file an issue with this envelope."},
            "duration_ms": int((time.time() - start) * 1000),
        }
        try:
            ctx.events.emit("tool.error", tool=tool_name, summary=f"{name}: E_INTERNAL {type(exc).__name__}", data={"code": "E_INTERNAL"})
        except Exception:
            pass
        if mcp:
            return {"content": [{"type": "text", "text": json.dumps(env, ensure_ascii=False)}], "isError": True}
    try:
        ctx.events.emit("tool.call", tool=tool_name, sandbox_id=str(args.get("sandbox_id") or "") or None, summary=f"{name} {'ok' if env['ok'] else 'error'}", data={"ok": env["ok"], "ms": env["duration_ms"], "transport": transport, "keys": sorted(args.keys())})
    except Exception:
        pass
    return env


# ---------------------------------------------------------------------------
# Id / common schemas
# ---------------------------------------------------------------------------
SANDBOX_ID = {"type": "string", "description": "Sandbox id returned by sandbox.create (e.g. sb_Ab12Cd3).", "minLength": 3}
PKG_NAME = {"type": "string", "description": "Installed package name (as returned by pkg.install/pkg.list).", "minLength": 1}
TAGS = {"type": "array", "items": {"type": "string"}, "description": "Tag list; tags are lowercased, trimmed and deduplicated."}
TIMEOUT = {"type": "number", "minimum": 0.1, "maximum": 1800, "description": "Seconds before the process group is killed."}


# ===========================================================================
# SYSTEM TOOLS (self-description)
# ===========================================================================
@tool(
    "system.info", title="System info", group="system", mutating=False,
    description="Return aisb version, home directory, host kernel, and a one-line summary of available runtimes. Start here when you are unsure what this machine can do.",
    schema=obj({}),
    returns="version, home, host{kernel,machine,python,cpus,kvm}, runtimes{brief}",
)
def _system_info(ctx, a):
    from .. import __version__

    runtimes = {}
    for rt in __import__("aisb.runtimes", fromlist=["all_runtimes"]).all_runtimes():
        bs = rt.backends(ctx)
        runtimes[rt.name] = {"ready": rt.default_backend(ctx), "backends": [{"name": b["name"], "available": b["available"]} for b in bs]}
    return {"name": "aisb", "version": __version__, "home": str(ctx.cfg.home), "host": {"kernel": os.uname().release, "machine": os.uname().machine, "python": __import__("sys").version.split()[0], "cpus": os.cpu_count(), "kvm": os.path.exists("/dev/kvm")}, "runtimes": runtimes}


@tool(
    "system.host", title="Host resources", group="system", mutating=False,
    description="Return cgroup-aware host resources usable by aisb (effective CPU/quota, effective memory, container, cloud hints, KVM/binder) plus the derived small/standard host profile and resource budget: active policy, heavy-backend lock holder, thread caps, nice value, emulator RAM/cores and Wine Xvfb screen.",
    schema=obj({}),
    returns="host snapshot + budget (see aisb/core/hostinfo.py, aisb/core/budget.py)",
)
def _system_host(ctx, a):
    from ..core.budget import budget_summary
    from ..core.hostinfo import host_info

    return {"host": host_info(), "budget": budget_summary(ctx)}


@tool(
    "system.doctor", title="Capability doctor", group="system", mutating=False,
    description="Full capability probe: host tools, storage stats, every backend of every runtime with availability, version, detail and an actionable setup hint when unavailable. Use this before concluding a runtime cannot run.",
    schema=obj({"brief": S("boolean", description="If true, return only runtimes and notes.")}),
    returns="complete environment report (see doctor in app.py)",
)
def _system_doctor(ctx, a):
    rep = ctx.doctor()
    if a.get("brief"):
        return {"version": rep["version"], "home": rep["home"], "runtimes": {k: {"default": next((b["name"] for b in v["backends"] if b["available"]), "lite"), "backends": v["backends"]} for k, v in rep["runtimes"].items()}, "notes": rep["notes"]}
    return rep


@tool(
    "system.tools", title="List AI tools", group="system", mutating=False,
    description="List every callable tool with group, title, mutating flag and a one-line description. Pass full=true to include JSON Schemas. This list is the complete public API of aisb.",
    schema=obj({"group": S("string", description="Optional group filter: system|sandbox|package|memory|display|android|network|events."), "full": S("boolean", description="Include full input schemas and source pointers.")}),
    returns="tools[]",
)
def _system_tools(ctx, a):
    group = a.get("group")
    out = []
    for spec in TOOLS.values():
        if group and spec.group != group:
            continue
        if a.get("full"):
            out.append(spec.to_public())
        else:
            out.append({"name": spec.name, "group": spec.group, "title": spec.title, "mutating": spec.mutating, "description": spec.description.split("\n")[0][:240]})
    return {"count": len(out), "groups": sorted({s.group for s in TOOLS.values()}), "tools": out}


@tool(
    "system.manifest", title="Full self-description manifest", group="system", mutating=False,
    description="Return the machine-readable manifest an AI needs to operate aisb without prior knowledge: entrypoints, runtime capability matrix, all tool schemas with source pointers, recommended workflows, limits and (optionally) the source map of the whole repository.",
    schema=obj({"include_source_map": S("boolean", description="Include per-file hashes and symbol outlines (default true).")}),
    returns="manifest object",
)
def _system_manifest(ctx, a):
    from .manifest import build_manifest

    return build_manifest(ctx, include_source_map=a.get("include_source_map", True))


@tool(
    "system.source_tree", title="Source tree", group="system", mutating=False,
    description="List every source/doc/test file of aisb with size, sha256, line count and (for Python) classes/functions, so an AI can navigate the implementation and verify what code actually runs.",
    schema=obj({"prefix": S("string", description="Only files whose repo-relative path starts with this prefix, e.g. 'aisb/runtimes/'.")}),
    returns="files[] with path,size,sha256,lines,summary,symbols",
)
def _system_source_tree(ctx, a):
    from .manifest import source_tree

    tree = source_tree(prefix=a.get("prefix"))
    return {"count": len(tree), "root": REPO_ROOT, "files": tree}


@tool(
    "system.read_source", title="Read source code", group="system", mutating=False,
    description="Read any aisb source, doc, example, script or test file with line numbers, bounded by start/end (1-based, inclusive). The entire implementation is open to the AI on purpose: inspect handler code when a tool's behaviour is unclear.",
    schema=obj(
        {
            "path": S("string", minLength=1, description="Repo-relative path, e.g. 'aisb/runtimes/windows.py' (see system.source_tree)."),
            "start": S("integer", minimum=1, description="First line (1-based, inclusive). Default 1."),
            "end": S("integer", minimum=1, description="Last line (inclusive). Default start+399."),
            "max_lines": S("integer", minimum=1, maximum=2000, description="Hard cap on returned lines (default 400)."),
        },
        required=["path"],
    ),
    examples=[{"arguments": {"path": "aisb/runtimes/android.py", "start": 1, "end": 80}}],
    returns="path,start,end,total_lines,sha256,language,content",
)
def _system_read_source(ctx, a):
    from .manifest import read_source

    return read_source(a["path"], start=a.get("start"), end=a.get("end"), max_lines=a.get("max_lines", 400))


@tool(
    "system.config", title="Show config", group="system", mutating=False,
    description="Show the effective configuration (secrets masked) and storage paths.",
    schema=obj({}),
    returns="config, paths",
)
def _system_config(ctx, a):
    return {"config": ctx.cfg.to_public_dict(), "paths": {"home": str(ctx.cfg.home), "db": str(ctx.cfg.db_path), "sandboxes": str(ctx.cfg.sandboxes_dir), "snapshots": str(ctx.cfg.snapshots_dir), "blobs": str(ctx.cfg.blob_dir), "logs": str(ctx.cfg.logs_dir)}}


# ===========================================================================
# SANDBOX TOOLS
# ===========================================================================
@tool(
    "sandbox.create", title="Create sandbox", group="sandbox", mutating=True,
    description="Create a sandbox for runtime 'linux' (native, rootfs, docker), 'windows' (wine, qemu, lite), 'android' (adb, emulator, waydroid, redroid, qemu, lite), 'kylin' (银河麒麟/openKylin: rootfs, native, lite) or 'harmony' (纯血鸿蒙 HarmonyOS NEXT: hdc, lite). Backend defaults to the best available; 'lite' always works and stages packages without executing them. Returns the sandbox object with id.",
    schema=obj(
        {
            "runtime": S("string", enum=["linux", "windows", "android", "kylin", "harmony"], description="Guest OS to run: linux | windows | android | kylin (银河麒麟) | harmony (纯血鸿蒙)."),
            "name": S("string", maxLength=64, description="Human-friendly unique-ish name."),
            "backend": S("string", description="Backend name, or 'auto' (default) for the best available."),
            "rootfs": S("string", description="linux/rootfs only: host path to a rootfs directory containing /bin/sh."),
            "network": S("boolean", description="Allow outbound network (default from config, true)."),
            "description": S("string", maxLength=500),
            "tags": TAGS,
            "config": S("object", description="Extra sandbox config merged as-is (e.g. adb_serial, redroid_port)."),
        },
        required=["runtime"],
    ),
    examples=[{"arguments": {"runtime": "linux", "name": "work"}}, {"arguments": {"runtime": "windows", "backend": "wine"}}, {"arguments": {"runtime": "android", "backend": "lite"}}],
    returns="sandbox{id,name,runtime,backend,status,config,created_at}",
)
def _sandbox_create(ctx, a):
    return ctx.sandboxes.create(a["runtime"], name=a.get("name"), backend=a.get("backend"), rootfs=a.get("rootfs"), network=a.get("network"), description=a.get("description"), tags=a.get("tags"), config=a.get("config"))


@tool(
    "sandbox.list", title="List sandboxes", group="sandbox", mutating=False,
    description="List all sandboxes with runtime, backend, status and package count.",
    schema=obj({}),
    returns="count, sandboxes[]",
)
def _sandbox_list(ctx, a):
    sbs = ctx.sandboxes.list()
    return {"count": len(sbs), "sandboxes": sbs}


@tool(
    "sandbox.inspect", title="Inspect sandbox", group="sandbox", mutating=False,
    description="Detailed view of one sandbox: config, storage paths, disk usage, installed packages, snapshots and display state.",
    schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]),
    returns="sandbox, paths, disk{workspace_bytes}, packages[], snapshots[], display{}",
)
def _sandbox_inspect(ctx, a):
    sb = ctx.sandboxes.get(a["sandbox_id"])
    paths = ctx.sandboxes.paths(sb["id"])
    ws_bytes = sum(f.stat().st_size for f in paths["workspace"].rglob("*") if f.is_file()) if paths["workspace"].exists() else 0
    snaps = ctx.sandboxes.snapshot_list(sb["id"])
    return {
        "sandbox": sb, "paths": {k: str(v) for k, v in paths.items()},
        "disk": {"workspace_bytes": ws_bytes, "base_bytes": sum(f.stat().st_size for f in paths["base"].rglob("*") if f.is_file()) if paths["base"].exists() else 0},
        "packages": ctx.packages.list(sb["id"]), "snapshots": [{"id": s["id"], "label": s["label"], "size": s["size"], "created_at": s["created_at"]} for s in snaps],
        "display": ctx.display.status(sb),
    }


@tool("sandbox.start", title="Start sandbox", group="sandbox", mutating=True, description="Start a stopped sandbox (boots a VM/container if the backend needs it).", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]))
def _sandbox_start(ctx, a):
    return ctx.sandboxes.start(a["sandbox_id"])


@tool("sandbox.stop", title="Stop sandbox", group="sandbox", mutating=True, description="Stop a sandbox and its virtual display/VM; installed files and memory are kept.", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]))
def _sandbox_stop(ctx, a):
    return ctx.sandboxes.stop(a["sandbox_id"])


@tool("sandbox.delete", title="Delete sandbox", group="sandbox", mutating=True, description="Permanently delete a sandbox, its files, packages and snapshots. Refuses if packages are installed unless force=true.", schema=obj({"sandbox_id": SANDBOX_ID, "force": S("boolean")}, required=["sandbox_id"]))
def _sandbox_delete(ctx, a):
    return ctx.sandboxes.delete(a["sandbox_id"], force=bool(a.get("force")))


@tool(
    "sandbox.exec", title="Execute command", group="sandbox", mutating=True,
    description="Run a command inside a sandbox and return structured output: exit_code, stdout, stderr, timed_out, duration_ms, truncated, output_ref, isolation. Use cmd as a string (shell) or an argv array (no shell). Output is capped (default 256 KiB, head+tail kept; full log path in output_ref). On Windows/wine this runs through cmd /c; on android/adb through adb shell. Use sandbox.exec_batch to amortise round-trips.",
    schema=obj(
        {
            "sandbox_id": SANDBOX_ID,
            "cmd": {"oneOf": [S("string", minLength=1), S("array", items=S("string"), minItems=1)], "description": "Shell string or argv array."},
            "shell": S("boolean", description="Force shell interpretation (true) or argv exec (false). Default: auto."),
            "cwd": S("string", description="Working directory relative to the sandbox workspace."),
            "env": S("object", additionalProperties=S("string"), description="Extra environment variables (LD_PRELOAD/BASH_ENV are ignored)."),
            "timeout": TIMEOUT,
            "stdin": S("string", description="Text piped to stdin."),
            "network": S("boolean", description="Override network access for this call (linux native/rootfs)."),
            "proxy": S("boolean", description="Route this command's HTTP(S) through the aisb host proxy (starts it on demand if needed)."),
        },
        required=["sandbox_id", "cmd"],
    ),
    examples=[{"arguments": {"sandbox_id": "sb_xxxxxxx", "cmd": "python3 -c 'print(1+1)'"}}, {"arguments": {"sandbox_id": "sb_xxxxxxx", "cmd": ["ls", "-la"]}}],
    returns="ok,exit_code,stdout,stderr,timed_out,duration_ms,truncated,output_ref,isolation,runtime,backend",
)
def _sandbox_exec(ctx, a):
    env = dict(a.get("env") or {}) if a.get("env") else None
    if a.get("proxy"):
        if not ctx.net.proxy_running:
            ctx.net.proxy_start()
        merged = ctx.net.proxy.env()
        merged.update(env or {})
        env = merged
    return ctx.sandboxes.exec(a["sandbox_id"], a["cmd"], shell=a.get("shell"), cwd=a.get("cwd"), env=env, timeout=a.get("timeout"), stdin=a.get("stdin"), network=a.get("network"))


@tool(
    "sandbox.exec_batch", title="Execute command batch", group="sandbox", mutating=True,
    description="Run several shell steps sequentially in one call (saves round-trips). Each item is a string or {cmd,cwd,timeout}. Stops at the first failure unless stop_on_error=false.",
    schema=obj({"sandbox_id": SANDBOX_ID, "commands": S("array", minItems=1, items={"oneOf": [S("string"), {"type": "object", "properties": {"cmd": {"oneOf": [S("string"), S("array", items=S("string"))]}, "cwd": S("string"), "timeout": S("number")}, "required": ["cmd"]}]}), "stop_on_error": S("boolean"), "timeout": TIMEOUT}, required=["sandbox_id", "commands"]),
    returns="sandbox_id, steps, failed, results[]",
)
def _sandbox_exec_batch(ctx, a):
    return ctx.sandboxes.exec_batch(a["sandbox_id"], a["commands"], timeout=a.get("timeout"), stop_on_error=a.get("stop_on_error", True))


@tool(
    "sandbox.fs_write", title="Write file", group="sandbox", mutating=True,
    description="Write a file inside the sandbox workspace (default) or home. Creates parent directories. Provide text via content or raw bytes via data_b64. Use sandbox.fs_write_many to write several files in one call.",
    schema=obj({"sandbox_id": SANDBOX_ID, "path": S("string", minLength=1), "content": S("string"), "data_b64": S("string"), "root": S("string", enum=["workspace", "home"]), "append": S("boolean")}, required=["sandbox_id", "path"]),
    returns="path,size,written,sha256",
)
def _sandbox_fs_write(ctx, a):
    return ctx.sandboxes.fs_write(a["sandbox_id"], a["path"], content=a.get("content"), data_b64=a.get("data_b64"), root=a.get("root", "workspace"), append=bool(a.get("append")))


@tool(
    "sandbox.fs_write_many", title="Write many files", group="sandbox", mutating=True,
    description="Write multiple files into the sandbox workspace in one call. Each file: {path, content? , data_b64?}.",
    schema=obj({"sandbox_id": SANDBOX_ID, "files": S("array", minItems=1, maxItems=200, items=obj({"path": S("string"), "content": S("string"), "data_b64": S("string")}, required=["path"])), "root": S("string", enum=["workspace", "home"])}, required=["sandbox_id", "files"]),
    returns="written[]",
)
def _sandbox_fs_write_many(ctx, a):
    out = []
    for f in a["files"]:
        try:
            r = ctx.sandboxes.fs_write(a["sandbox_id"], f["path"], content=f.get("content"), data_b64=f.get("data_b64"), root=a.get("root", "workspace"))
            out.append({"ok": True, **r})
        except AisbError as exc:
            out.append({"ok": False, "path": f.get("path"), "error": exc.to_dict()})
    return {"count": len(out), "ok_count": sum(1 for x in out if x["ok"]), "written": out}


@tool(
    "sandbox.fs_read", title="Read file", group="sandbox", mutating=False,
    description="Read a file from the sandbox workspace/home. Text is returned in content (up to 1 MiB, truncated flag set); use encoding='base64' for binary.",
    schema=obj({"sandbox_id": SANDBOX_ID, "path": S("string", minLength=1), "root": S("string", enum=["workspace", "home"]), "encoding": S("string", enum=["utf-8", "base64", "latin-1"]), "max_bytes": S("integer", minimum=1, maximum=1048576)}, required=["sandbox_id", "path"]),
    returns="path,size,content,truncated,sha256",
)
def _sandbox_fs_read(ctx, a):
    return ctx.sandboxes.fs_read(a["sandbox_id"], a["path"], root=a.get("root", "workspace"), encoding=a.get("encoding", "utf-8"), max_bytes=a.get("max_bytes"))


@tool(
    "sandbox.fs_list", title="List workspace", group="sandbox", mutating=False,
    description="List files and directories in the sandbox workspace/home. recursive=true walks the tree (bounded by limit).",
    schema=obj({"sandbox_id": SANDBOX_ID, "path": S("string"), "root": S("string", enum=["workspace", "home"]), "recursive": S("boolean"), "limit": S("integer", minimum=1, maximum=2000)}, required=["sandbox_id"]),
    returns="entries[{path,name,type,size,mtime,mode}],count,truncated",
)
def _sandbox_fs_list(ctx, a):
    return ctx.sandboxes.fs_list(a["sandbox_id"], a.get("path", ""), root=a.get("root", "workspace"), recursive=bool(a.get("recursive")), limit=int(a.get("limit", 200)))


@tool("sandbox.fs_stat", title="Stat path", group="sandbox", mutating=False, description="Return type, size, mtime and mode for a path inside the sandbox.", schema=obj({"sandbox_id": SANDBOX_ID, "path": S("string", minLength=1), "root": S("string", enum=["workspace", "home"])}, required=["sandbox_id", "path"]))
def _sandbox_fs_stat(ctx, a):
    return ctx.sandboxes.fs_stat(a["sandbox_id"], a["path"], root=a.get("root", "workspace"))


@tool("sandbox.fs_delete", title="Delete path", group="sandbox", mutating=True, description="Delete a file or directory (recursive=true) inside the sandbox workspace/home. Paths outside the workspace are rejected.", schema=obj({"sandbox_id": SANDBOX_ID, "path": S("string", minLength=1), "root": S("string", enum=["workspace", "home"]), "recursive": S("boolean")}, required=["sandbox_id", "path"]))
def _sandbox_fs_delete(ctx, a):
    return ctx.sandboxes.fs_delete(a["sandbox_id"], a["path"], root=a.get("root", "workspace"), recursive=bool(a.get("recursive")))


@tool(
    "sandbox.snapshot_create", title="Create snapshot", group="sandbox", mutating=True,
    description="Create a compressed snapshot (workspace, home, rootfs payloads, Wine prefix, package DB rows) that can be restored later. Optionally embeds exported memories.",
    schema=obj({"sandbox_id": SANDBOX_ID, "label": S("string", maxLength=120), "include_memory": S("boolean", description="Include exported memories in the snapshot (default false).")}, required=["sandbox_id"]),
    returns="id,sandbox_id,size,sha256,path",
)
def _sandbox_snapshot_create(ctx, a):
    return ctx.sandboxes.snapshot_create(a["sandbox_id"], label=a.get("label"), include_memory=bool(a.get("include_memory")))


@tool("sandbox.snapshot_list", title="List snapshots", group="sandbox", mutating=False, description="List snapshots, optionally filtered by sandbox.", schema=obj({"sandbox_id": SANDBOX_ID}))
def _sandbox_snapshot_list(ctx, a):
    snaps = ctx.sandboxes.snapshot_list(a.get("sandbox_id"))
    return {"count": len(snaps), "snapshots": snaps}


@tool("sandbox.snapshot_restore", title="Restore snapshot", group="sandbox", mutating=True, description="Restore a sandbox to a snapshot: replaces runtime files and the package table, clears sessions and the virtual display.", schema=obj({"snapshot_id": S("string", minLength=3)}, required=["snapshot_id"]))
def _sandbox_snapshot_restore(ctx, a):
    return ctx.sandboxes.snapshot_restore(a["snapshot_id"])


@tool("sandbox.snapshot_delete", title="Delete snapshot", group="sandbox", mutating=True, description="Delete a snapshot and its file.", schema=obj({"snapshot_id": S("string", minLength=3)}, required=["snapshot_id"]))
def _sandbox_snapshot_delete(ctx, a):
    return ctx.sandboxes.snapshot_delete(a["snapshot_id"])


# ===========================================================================
# PACKAGE TOOLS
# ===========================================================================
_PKG_INSTALL_ARGS = {
    "sandbox_id": SANDBOX_ID,
    "source": S("string", description="Local path, http(s) URL, data: URI, or base64 text of the package."),
    "data_b64": S("string", description="Base64 payload (whitespace/newlines tolerated). Use this for copy-pasted packages."),
    "filename": S("string", description="Original filename hint (helps installer/format detection)."),
    "name": S("string", description="Override detected package name."),
    "version": S("string", description="Override detected version."),
    "force": S("boolean", description="Allow downgrade / same-version replacement."),
    "run": S("boolean", description="Launch immediately after install/upgrade."),
    "args": S("array", items=S("string"), description="Arguments passed to the app when run=true."),
    "wait": S("boolean", description="Wait for app exit (default: auto — console waits, GUI detaches)."),
    "timeout": TIMEOUT,
}


@tool(
    "pkg.install", title="Install package", group="package", mutating=True,
    description=(
        "Install any supported package into a sandbox and return full metadata. Accepts a local path, URL, base64 text, or data_b64 (copy-paste install). "
        "Formats: APK (android), EXE/MSI/zip/bat/cmd (windows), DEB/ELF/AppImage/tar.gz/tar.xz/zip/sh (linux). "
        "If the package name is already installed: newer version → upgrade (previous version kept for rollback), older version → refused unless force, same version different bytes → refused unless force, identical bytes → already_installed. "
        "When the runtime has no execution backend the package is still stored and statically analyzed and runnable=false with a hint."
    ),
    schema=obj(_PKG_INSTALL_ARGS, required=["sandbox_id"]),
    examples=[{"arguments": {"sandbox_id": "sb_xxxxxxx", "source": "/tmp/app.apk"}}, {"arguments": {"sandbox_id": "sb_xxxxxxx", "data_b64": "TVqQAA…", "filename": "tool.exe", "run": True}}],
    returns="action,package{name,version,format,runnable,meta,entry,prev_version...},runnable,hint?,launch?",
)
def _pkg_install(ctx, a):
    return ctx.packages.install(
        a["sandbox_id"], source=a.get("source"), data_b64=a.get("data_b64"), filename=a.get("filename"),
        name=a.get("name"), version=a.get("version"), force=bool(a.get("force")), run=bool(a.get("run")),
        args=a.get("args"), wait=a.get("wait"), timeout=a.get("timeout"),
    )


@tool(
    "pkg.install_b64", title="Install pasted package (base64)", group="package", mutating=True,
    description="Dedicated copy-paste entrypoint: pass the base64 text a user pasted to you (data: URIs and line-wrapped base64 are fine) plus filename, and aisb decodes, detects the format, installs, upgrades or stages it. Same semantics as pkg.install with data_b64.",
    schema=obj({**_PKG_INSTALL_ARGS, "data_b64": S("string", minLength=8, description="Base64 payload of the package.")}, required=["sandbox_id", "data_b64"]),
    returns="same envelope as pkg.install",
)
def _pkg_install_b64(ctx, a):
    return ctx.packages.install(
        a["sandbox_id"], data_b64=a["data_b64"], filename=a.get("filename"), name=a.get("name"), version=a.get("version"),
        force=bool(a.get("force")), run=bool(a.get("run")), args=a.get("args"), wait=a.get("wait"), timeout=a.get("timeout"),
    )


@tool(
    "pkg.upgrade", title="Upgrade package", group="package", mutating=True,
    description="Upgrade an installed package from a newer payload (path/URL/base64). Keeps the previous version so pkg.rollback can undo it. Refuses non-newer versions unless force=true.",
    schema=obj({**_PKG_INSTALL_ARGS, "name": PKG_NAME}, required=["sandbox_id", "name"]),
    returns="action=upgrade,package (prev_version/prev_sha256 set),runnable,launch?",
)
def _pkg_upgrade(ctx, a):
    return ctx.packages.upgrade(
        a["sandbox_id"], a["name"], source=a.get("source"), data_b64=a.get("data_b64"), filename=a.get("filename"),
        version=a.get("version"), force=bool(a.get("force")), run=bool(a.get("run")), args=a.get("args"), wait=a.get("wait"), timeout=a.get("timeout"),
    )


@tool(
    "pkg.rollback", title="Rollback package", group="package", mutating=True,
    description="Restore the previously installed version of a package (recorded by the last upgrade/forced install). The rolled-back version becomes the new rollback target, so calling it again toggles.",
    schema=obj({"sandbox_id": SANDBOX_ID, "name": PKG_NAME}, required=["sandbox_id", "name"]),
    returns="action=rollback,from_version,to_version,package",
)
def _pkg_rollback(ctx, a):
    return ctx.packages.rollback(a["sandbox_id"], a["name"])


@tool(
    "pkg.uninstall", title="Uninstall package", group="package", mutating=True,
    description="Uninstall a package and delete its files/entry (deb files, app directory, Android package via adb/waydroid, Wine app dir or staged blob).",
    schema=obj({"sandbox_id": SANDBOX_ID, "name": PKG_NAME}, required=["sandbox_id", "name"]),
    returns="uninstalled,version,removed[]",
)
def _pkg_uninstall(ctx, a):
    return ctx.packages.uninstall(a["sandbox_id"], a["name"])


@tool(
    "pkg.launch", title="Launch package", group="package", mutating=True,
    description="Launch an installed package. Console apps wait and return stdout/stderr/exit_code; GUI apps (Wine GUI, Android activities) start detached and return a pid/display plus a hint to use display.screenshot. Android lite packages return E_RUNTIME_UNAVAILABLE with setup instructions.",
    schema=obj({"sandbox_id": SANDBOX_ID, "name": PKG_NAME, "args": S("array", items=S("string")), "wait": S("boolean", description="Wait for exit. Default auto (GUI detaches, console waits)."), "timeout": TIMEOUT}, required=["sandbox_id", "name"]),
    returns="launch result (exit_code/stdout/stderr or pid/display)",
)
def _pkg_launch(ctx, a):
    return ctx.packages.launch(a["sandbox_id"], a["name"], args=a.get("args"), wait=a.get("wait"), timeout=a.get("timeout"))


@tool("pkg.list", title="List installed packages", group="package", mutating=False, description="List packages installed in a sandbox with version, format, runnable flag and whether a rollback target exists.", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]))
def _pkg_list(ctx, a):
    pkgs = ctx.packages.list(a["sandbox_id"])
    return {"count": len(pkgs), "packages": pkgs}


@tool("pkg.inspect", title="Inspect package", group="package", mutating=False, description="Full package record: metadata, analysis (permissions, ABIs, PE subsystem, deb controls, files), rollback availability and hints.", schema=obj({"sandbox_id": SANDBOX_ID, "name": PKG_NAME}, required=["sandbox_id", "name"]))
def _pkg_inspect(ctx, a):
    return ctx.packages.inspect(a["sandbox_id"], a["name"])


# ===========================================================================
# MEMORY TOOLS
# ===========================================================================
_NS = S("string", description="Memory namespace (default 'default'). Use one namespace per project/user/persona.", maxLength=64)


@tool(
    "memory.put", title="Remember", group="memory", mutating=True,
    description="Store or update a long-term memory. Without key: deduplicated by content hash inside the namespace. With key: upsert by (namespace,key). Supports tags, importance 0..1 and TTL. Memories survive sandbox deletion and are searchable in Chinese/English/code.",
    schema=obj(
        {
            "content": S("string", minLength=1, description="The fact/preference/procedure to remember (plain text or markdown)."),
            "namespace": _NS,
            "key": S("string", maxLength=160, description="Optional stable key for upserts (e.g. 'user.name')."),
            "kind": S("string", enum=["fact", "preference", "episodic", "procedure", "artifact", "note", "entity", "task"]),
            "tags": S("array", items=S("string")),
            "importance": S("number", minimum=0, maximum=1),
            "ttl_seconds": S("number", minimum=1, description="Expire after this many seconds (omit for permanent)."),
            "source": S("string", description="Where this memory came from (conversation id, url, sandbox id...)."),
            "summary": S("string", maxLength=300),
            "meta": S("object"),
            "dedupe": S("boolean", description="When key is absent, update an identical existing memory instead of inserting a duplicate (default true)."),
        },
        required=["content"],
    ),
    examples=[{"arguments": {"content": "用户偏好：回答用简体中文，代码注释用英文", "tags": ["preference", "language"], "importance": 0.9}}],
    returns="memory{id,namespace,key,kind,content,tags,created_at,updated_at,expires_at},action",
)
def _memory_put(ctx, a):
    row = ctx.memory.put(
        a["content"], namespace=a.get("namespace", "default"), key=a.get("key"), kind=a.get("kind", "fact"), tags=a.get("tags"),
        importance=float(a.get("importance", 0.5)), ttl_seconds=a.get("ttl_seconds"), source=a.get("source"), summary=a.get("summary"),
        meta=a.get("meta"), dedupe=a.get("dedupe", True),
    )
    action = row.pop("action", "created")
    return {"memory": row, "action": action}


@tool("memory.get", title="Read memory", group="memory", mutating=False, description="Fetch one memory by id, or by (namespace,key).", schema=obj({"id": S("string"), "namespace": _NS, "key": S("string"), "touch": S("boolean", description="Count as an access (default true).")}), returns="memory record")
def _memory_get(ctx, a):
    return ctx.memory.get(a.get("id"), namespace=a.get("namespace", "default"), key=a.get("key"), touch=a.get("touch", True))


@tool(
    "memory.search", title="Search memories", group="memory", mutating=False,
    description="Hybrid recall over memories: SQLite FTS5 (trigram, CJK-friendly) fused with a local hashing-embedding vector rank via reciprocal rank fusion. Modes: hybrid (default), fts, vector, recent. Returns ranked items with score and matched_by.",
    schema=obj({"query": S("string", minLength=1), "namespace": _NS, "tags": S("array", items=S("string")), "kind": S("string"), "limit": S("integer", minimum=1, maximum=100), "mode": S("string", enum=["hybrid", "fts", "vector", "recent"]), "include_expired": S("boolean")}, required=["query"]),
    examples=[{"arguments": {"query": "回答语言偏好", "limit": 5}}],
    returns="query,mode,count,items[{id,content,score,tags,kind,importance,matched_by,created_at,namespace,key}]",
)
def _memory_search(ctx, a):
    return ctx.memory.search(a["query"], namespace=a.get("namespace"), tags=a.get("tags"), kind=a.get("kind"), limit=int(a.get("limit", 10)), mode=a.get("mode", "hybrid"), include_expired=bool(a.get("include_expired")))


@tool(
    "memory.context", title="Build memory context pack", group="memory", mutating=False,
    description="One-call recall for prompting: searches memories and packs the best ones into a compact text block that fits a token budget. Paste `text` straight into your system/user prompt; ids in brackets allow later memory.forget.",
    schema=obj({"query": S("string", minLength=1), "budget_tokens": S("integer", minimum=100, maximum=32000, description="Token budget for the returned block (default 1600)."), "namespace": _NS, "limit": S("integer", minimum=1, maximum=50), "include_expired": S("boolean")}, required=["query"]),
    returns="text,tokens_estimate,budget_tokens,used,items[]",
)
def _memory_context(ctx, a):
    return ctx.memory.context(a["query"], budget_tokens=int(a.get("budget_tokens", ctx.cfg.get("memory.default_budget_tokens", 1600))), namespace=a.get("namespace"), limit=int(a.get("limit", 20)), include_expired=bool(a.get("include_expired")))


@tool("memory.list", title="List memories", group="memory", mutating=False, description="Page through memories, newest first, optionally filtered by namespace, kind or tag.", schema=obj({"namespace": _NS, "kind": S("string"), "tag": S("string"), "limit": S("integer", minimum=1, maximum=500), "offset": S("integer", minimum=0)}), returns="count,total,offset,items[]")
def _memory_list(ctx, a):
    return ctx.memory.list(namespace=a.get("namespace"), kind=a.get("kind"), tag=a.get("tag"), limit=int(a.get("limit", 50)), offset=int(a.get("offset", 0)))


@tool("memory.forget", title="Forget memories", group="memory", mutating=True, description="Delete specific memories by id(s) or by (namespace,key). Bulk namespace deletion is intentionally not provided.", schema=obj({"id": S("string"), "ids": S("array", items=S("string")), "namespace": _NS, "key": S("string")}), returns="deleted,requested")
def _memory_forget(ctx, a):
    return ctx.memory.forget(id=a.get("id"), ids=a.get("ids"), namespace=a.get("namespace", "default"), key=a.get("key"))


@tool("memory.link", title="Link memories", group="memory", mutating=True, description="Create a directed relation (e.g. 'caused_by', 'part_of', 'contradicts') between two memories for graph-like recall.", schema=obj({"src": S("string"), "dst": S("string"), "relation": S("string", maxLength=40)}, required=["src", "dst"]), returns="src,dst,relation")
def _memory_link(ctx, a):
    return ctx.memory.link(a["src"], a["dst"], a.get("relation", "related"))


@tool("memory.related", title="Related memories", group="memory", mutating=False, description="List memories linked to the given memory id (incoming and outgoing).", schema=obj({"id": S("string")}, required=["id"]), returns="related[]")
def _memory_related(ctx, a):
    return {"id": a["id"], "related": ctx.memory.related(a["id"])}


@tool("memory.stats", title="Memory stats", group="memory", mutating=False, description="Counts by namespace/kind, expired entries, DB size, FTS tokenizer and embedding dimension.", schema=obj({}), returns="stats object")
def _memory_stats(ctx, a):
    return ctx.memory.stats()


@tool("memory.export", title="Export memories", group="memory", mutating=False, description="Export memories as portable JSON or JSONL (embeddings dropped, rebuilt on import).", schema=obj({"namespace": _NS, "format": S("string", enum=["json", "jsonl"])}), returns="format,count,data")
def _memory_export(ctx, a):
    return ctx.memory.export(namespace=a.get("namespace"), fmt=a.get("format", "json"))


@tool("memory.import", title="Import memories", group="memory", mutating=True, description="Import memories from JSON/JSONL text produced by memory.export (or minimal {content,...} objects). on_conflict=skip avoids duplicates by content hash; overwrite replaces them.", schema=obj({"data": {"oneOf": [S("string"), S("array", items=S("object")), S("object")]}, "namespace": _NS, "on_conflict": S("string", enum=["skip", "overwrite"])}, required=["data"]), returns="imported,skipped,total")
def _memory_import(ctx, a):
    return ctx.memory.import_data(a["data"], namespace=a.get("namespace"), on_conflict=a.get("on_conflict", "skip"))


@tool("memory.consolidate", title="Consolidate memories", group="memory", mutating=True, description="Housekeeping: drop expired memories, remove exact duplicates, optimize the FTS index and vacuum free pages.", schema=obj({}), returns="expired_removed,duplicates_removed")
def _memory_consolidate(ctx, a):
    return ctx.memory.consolidate()


@tool("memory.journal", title="Memory journal", group="memory", mutating=False, description="Recent memory-related events (put/update/forget/import) as a chronological narrative.", schema=obj({"limit": S("integer", minimum=1, maximum=200)}), returns="events[]")
def _memory_journal(ctx, a):
    return {"events": ctx.events.tail(limit=int(a.get("limit", 30)), kind="memory.")}


# ===========================================================================
# DISPLAY TOOLS (virtual X desktop for GUI apps)
# ===========================================================================
@tool("display.start", title="Start virtual display", group="display", mutating=True, description="Start an Xvfb virtual display for the sandbox (1280x800 default). Required before launching GUI apps if not auto-started; Wine GUI launches start it automatically.", schema=obj({"sandbox_id": SANDBOX_ID, "width": S("integer", minimum=320, maximum=3840), "height": S("integer", minimum=240, maximum=2160)}, required=["sandbox_id"]), returns="display,pid,width,height")
def _display_start(ctx, a):
    sb = ctx.sandboxes.get(a["sandbox_id"])
    return ctx.display.start(sb, a.get("width"), a.get("height"))


@tool("display.stop", title="Stop virtual display", group="display", mutating=True, description="Stop the sandbox's virtual display.", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]))
def _display_stop(ctx, a):
    return ctx.display.stop(ctx.sandboxes.get(a["sandbox_id"]))


@tool("display.status", title="Display status", group="display", mutating=False, description="Show whether a virtual display is running for the sandbox.", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]))
def _display_status(ctx, a):
    return ctx.display.status(ctx.sandboxes.get(a["sandbox_id"]))


@tool("display.screenshot", title="Screenshot", group="display", mutating=True, description="Capture the whole virtual display as PNG into workspace/screenshots/ and return its path plus image content (MCP image + base64). Then inspect it visually and decide the next click/type.", schema=obj({"sandbox_id": SANDBOX_ID, "name": S("string", description="Optional file name ending in .png")}, required=["sandbox_id"]), returns="path,rel_path,size,width,height,sha256 (+ image content in MCP)")
def _display_screenshot(ctx, a):
    sb = ctx.sandboxes.get(a["sandbox_id"])
    res = ctx.display.screenshot(sb, a.get("name"))
    try:
        import base64

        with open(res["path"], "rb") as fh:
            data = fh.read()
        res["_mcp_content"] = [{"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"}]
    except Exception:
        pass
    return res


@tool("display.click", title="Mouse click", group="display", mutating=True, description="Move the mouse to (x,y) in virtual-display pixels and click (button 1=left, 3=right, 2=middle).", schema=obj({"sandbox_id": SANDBOX_ID, "x": S("integer", minimum=0), "y": S("integer", minimum=0), "button": S("integer", minimum=1, maximum=5), "clicks": S("integer", minimum=1, maximum=5)}, required=["sandbox_id", "x", "y"]))
def _display_click(ctx, a):
    return ctx.display.click(ctx.sandboxes.get(a["sandbox_id"]), a["x"], a["y"], int(a.get("button", 1)), int(a.get("clicks", 1)))


@tool("display.move", title="Mouse move", group="display", mutating=True, description="Move the pointer to (x,y).", schema=obj({"sandbox_id": SANDBOX_ID, "x": S("integer", minimum=0), "y": S("integer", minimum=0)}, required=["sandbox_id", "x", "y"]))
def _display_move(ctx, a):
    return ctx.display.move(ctx.sandboxes.get(a["sandbox_id"]), a["x"], a["y"])


@tool("display.type", title="Type text", group="display", mutating=True, description="Type text into the focused window via xdotool (ASCII and most layout characters).", schema=obj({"sandbox_id": SANDBOX_ID, "text": S("string"), "delay_ms": S("integer", minimum=0, maximum=500)}, required=["sandbox_id", "text"]))
def _display_type(ctx, a):
    return ctx.display.type_text(ctx.sandboxes.get(a["sandbox_id"]), a["text"], int(a.get("delay_ms", 12)))


@tool("display.key", title="Press keys", group="display", mutating=True, description="Press a key combination using xdotool syntax, e.g. 'Return', 'ctrl+s', 'alt+F4', 'Tab'.", schema=obj({"sandbox_id": SANDBOX_ID, "keys": S("string", minLength=1)}, required=["sandbox_id", "keys"]))
def _display_key(ctx, a):
    return ctx.display.key(ctx.sandboxes.get(a["sandbox_id"]), a["keys"])


@tool("display.scroll", title="Scroll", group="display", mutating=True, description="Scroll the wheel at (x,y) up or down.", schema=obj({"sandbox_id": SANDBOX_ID, "x": S("integer", minimum=0), "y": S("integer", minimum=0), "direction": S("string", enum=["up", "down"]), "amount": S("integer", minimum=1, maximum=20)}, required=["sandbox_id", "x", "y"]))
def _display_scroll(ctx, a):
    return ctx.display.scroll(ctx.sandboxes.get(a["sandbox_id"]), a["x"], a["y"], a.get("direction", "down"), int(a.get("amount", 3)))


@tool("display.windows", title="List windows", group="display", mutating=False, description="List visible top-level windows on the virtual display (title, class, geometry) to find what to click.", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]))
def _display_windows(ctx, a):
    wins = ctx.display.windows(ctx.sandboxes.get(a["sandbox_id"]))
    return {"count": len(wins), "windows": wins}


# ===========================================================================
# ANDROID DEVICE TOOLS
# ===========================================================================
@tool("android.screenshot", title="Android screenshot", group="android", mutating=False, description="Capture the screen of the sandbox's Android device/emulator/waydroid session as PNG (adb screencap / waydroid screenshot). Requires a real Android backend, not lite.", schema=obj({"sandbox_id": SANDBOX_ID}, required=["sandbox_id"]), returns="path,rel_path,size,sha256 (+ image content in MCP)")
def _android_screenshot(ctx, a):
    from ..runtimes import get_runtime

    sb = ctx.sandboxes.get(a["sandbox_id"])
    res = get_runtime(sb["runtime"]).screenshot(ctx, sb)
    try:
        import base64

        res["_mcp_content"] = [{"type": "image", "data": base64.b64encode(open(res["path"], "rb").read()).decode("ascii"), "mimeType": "image/png"}]
    except Exception:
        pass
    return res


@tool("android.input", title="Android input event", group="android", mutating=True, description="Send an input event to the Android device: tap(x,y), swipe(x1,y1,x2,y2,duration_ms), text(text), key(keycode like KEYCODE_HOME/KEYCODE_BACK). Requires a real Android backend.", schema=obj({"sandbox_id": SANDBOX_ID, "action": S("string", enum=["tap", "swipe", "text", "key"]), "x": S("integer"), "y": S("integer"), "x1": S("integer"), "y1": S("integer"), "x2": S("integer"), "y2": S("integer"), "duration_ms": S("integer"), "text": S("string"), "keycode": S("string")}, required=["sandbox_id", "action"]))
def _android_input(ctx, a):
    from ..runtimes import get_runtime

    sb = ctx.sandboxes.get(a["sandbox_id"])
    kw = {k: v for k, v in a.items() if k not in ("sandbox_id", "action")}
    return get_runtime(sb["runtime"]).input(ctx, sb, a["action"], **kw)


# ===========================================================================
# NETWORK (host gateway)
# ===========================================================================
@tool(
    "net.status", title="Network gateway status", group="network", mutating=False,
    description="Report the host networking gateway: cgroup-aware host resources, local HTTP proxy state (url/env/stats) and endpoint hints telling each runtime how to reach services on this Linux cloud host (linux/wine: 127.0.0.1; Android Emulator guest: 10.0.2.2).",
    schema=obj({}),
    returns="host, proxy{running,url,stats}, proxy_env, endpoints{}",
)
def _net_status(ctx, a):
    return ctx.net.status()


@tool(
    "net.fetch", title="Fetch URL from host", group="network", mutating=False,
    description="Perform an HTTP/HTTPS request from the Linux host itself (uses the cloud host's outbound network / proxy env) and return status, headers, text or base64 body, elapsed_ms and truncated flag. Private/loopback targets are refused unless allow_private=true (e.g. to call a local service on this cloud host). Redirects are re-validated.",
    schema=obj(
        {
            "url": S("string", description="Absolute http:// or https:// URL."),
            "method": S("string", description="HTTP method, default GET."),
            "headers": S("object", additionalProperties=S("string")),
            "body": S("string", description="UTF-8 request body."),
            "body_b64": S("string", description="Base64 request body (binary)."),
            "timeout": S("number", minimum=0.1, maximum=120),
            "max_bytes": S("integer", minimum=256, maximum=8388608),
            "allow_private": S("boolean", description="Allow private/loopback/LAN destinations."),
        },
        required=["url"],
    ),
    returns="ok,url,final_url,status,headers,content_type,bytes,truncated,elapsed_ms,text|body_b64",
)
def _net_fetch(ctx, a):
    return ctx.net.fetch(
        a["url"],
        method=a.get("method", "GET"),
        headers=a.get("headers"),
        body=a.get("body"),
        body_b64=a.get("body_b64"),
        timeout=float(a.get("timeout", 20)),
        max_bytes=a.get("max_bytes"),
        allow_private=a.get("allow_private"),
    )


@tool(
    "net.proxy_start", title="Start host proxy", group="network", mutating=True,
    description="Start the local HTTP/CONNECT proxy (default 127.0.0.1, ephemeral port) that gives sandboxes a controlled path to the host's network. Restricts destinations by allow_hosts (suffix match, empty = any public host) and blocks private/loopback targets unless block_private=false. Returns url and proxy env vars; sandbox.exec(proxy=true) injects them, and a running proxy is passed to the Android Emulator as -http-proxy.",
    schema=obj({"host": S("string", description="Bind address, default config network.proxy_bind (127.0.0.1)."), "port": S("integer", minimum=0, maximum=65535), "allow_hosts": S("array", items=S("string")), "block_private": S("boolean")}),
    returns="running,host,port,url,allow_hosts,block_private,stats,env",
)
def _net_proxy_start(ctx, a):
    return ctx.net.proxy_start(host=a.get("host"), port=a.get("port"), allow_hosts=a.get("allow_hosts"), block_private=a.get("block_private"))


@tool(
    "net.proxy_stop", title="Stop host proxy", group="network", mutating=True,
    description="Stop the local host proxy if it is running.",
    schema=obj({}),
    returns="proxy status",
)
def _net_proxy_stop(ctx, a):
    return ctx.net.proxy_stop()


# ===========================================================================
# EVENTS
# ===========================================================================
@tool("events.tail", title="Tail event log", group="events", mutating=False, description="Return recent audit events (tool calls, package installs, execs, memory writes) in chronological order. Use since_id to poll incrementally.", schema=obj({"limit": S("integer", minimum=1, maximum=500), "kind": S("string", description="Prefix filter, e.g. 'pkg.' or 'memory'."), "sandbox_id": SANDBOX_ID, "since_id": S("integer", minimum=0)}), returns="events[]")
def _events_tail(ctx, a):
    kind = a.get("kind")
    events = ctx.events.tail(limit=int(a.get("limit", 30)), kind=kind, sandbox_id=a.get("sandbox_id"), since_id=int(a.get("since_id", 0)))
    if kind and kind.endswith("."):
        # prefix filter post-pass for convenience
        events = [e for e in events if (e.get("kind") or "").startswith(kind)]
    return {"count": len(events), "events": events}


# Compact mapping used by system.tools / HTTP / docs
GROUP_TITLES = {"system": "Self-description & introspection", "sandbox": "Sandbox lifecycle, exec, files, snapshots", "package": "Package install / upgrade / rollback / launch", "memory": "Long-term AI memory", "display": "Virtual desktop control (GUI apps)", "android": "Android device control", "network": "Host networking gateway (proxy / fetch / endpoint hints)", "events": "Audit log"}
