"""MCP (Model Context Protocol) server over stdio, implemented with the standard library.

Supports initialize, ping, tools/list, tools/call, resources/list,
resources/templates/list, resources/read, prompts/list, prompts/get and
logging/setLevel.  Messages are newline-delimited JSON-RPC 2.0 as required by
the MCP stdio transport.  Image-producing tools return real MCP image content
so vision models can look at GUI screenshots directly.
"""
from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Dict, List, Optional

from .. import __version__
from ..core.errors import AisbError
from .manifest import build_manifest, read_source, source_tree
from .tools import TOOLS, call_tool

SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_INFO = {"name": "aisb", "title": "aisb — AI-native multi-OS sandbox", "version": __version__}

INSTRUCTIONS = """aisb gives you Linux, Windows (Wine/QEMU) and Android (adb/waydroid/redroid/QEMU) sandboxes on a Linux host, plus a persistent memory store.

Operating rules:
1. Discover first when unsure: system.tools / system.manifest / system.doctor. Every tool is listed with a JSON Schema; on failure read error.code, error.message and error.hint — hints are actionable.
2. Pick the sandbox runtime that matches the package: APK -> android, EXE/MSI -> windows, DEB/ELF/AppImage -> linux. `pkg.install` rejects mismatches with suggested_runtime in error.details.
3. Copy-paste installs: use pkg.install_b64 {sandbox_id, data_b64, filename} with base64 the user pasted. Paths and URLs also work via pkg.install {source}.
4. Non-runnable installs are normal on hosts without Wine/Android backends: data.runnable=false, data.hint explains what is missing, and the package is still stored, parsed and inspectable. Do not claim the app ran.
5. GUI loop: display.screenshot -> look at the image (returned as MCP image content) -> display.click/type/key -> screenshot again. Use pkg.launch; GUI apps detach automatically.
6. Memory: call memory.context {query} and paste data.text into your prompt; call memory.put for durable user facts/preferences. Memories survive sandbox deletion. Never store secrets unless the user explicitly asks.
7. Outputs are capped; inspect data.truncated and read data.output_ref when you need the full log. Prefer sandbox.exec_batch over many single exec calls.
8. To understand or extend aisb, use system.source_tree and system.read_source — the whole implementation is open to you.

Envelope: success {ok:true, tool, data, duration_ms}; failure {ok:false, tool, error:{code,message,hint,retryable,details}, duration_ms}."""


def _ok(msg_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    e: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": e}


def _resources(ctx: Any, protocol: str) -> List[Dict[str, Any]]:
    return [
        {"uri": "aisb://manifest", "name": "AISB Manifest", "description": "Full machine-readable manifest: runtimes, all tool schemas, workflows, limits, source map.", "mimeType": "application/json"},
        {"uri": "aisb://source/tree", "name": "Source tree", "description": "Every source/doc/test file with hash and symbol outline.", "mimeType": "application/json"},
        {"uri": "aisb://readme", "name": "README", "description": "Project README (Chinese).", "mimeType": "text/markdown"},
        {"uri": "aisb://prompts/quickstart", "name": "Quickstart prompt", "description": "Recommended first message for an agent with a task.", "mimeType": "text/markdown"},
    ]


def _read_resource(ctx: Any, uri: str) -> Dict[str, Any]:
    if uri == "aisb://manifest":
        return {"uri": uri, "mimeType": "application/json", "text": json.dumps(build_manifest(ctx, include_source_map=True), ensure_ascii=False)}
    if uri == "aisb://source/tree":
        return {"uri": uri, "mimeType": "application/json", "text": json.dumps({"count": len(source_tree()), "files": source_tree()}, ensure_ascii=False)}
    if uri == "aisb://readme":
        try:
            r = read_source("README.md", max_lines=2000)
            return {"uri": uri, "mimeType": "text/markdown", "text": r["content"]}
        except AisbError:
            return {"uri": uri, "mimeType": "text/markdown", "text": "# aisb\nSee `system.manifest`."}
    if uri == "aisb://prompts/quickstart":
        return {"uri": uri, "mimeType": "text/markdown", "text": quickstart_text(TOOLS and "inspect")}
    if uri.startswith("aisb://source/"):
        rel = uri[len("aisb://source/") :]
        r = read_source(rel, max_lines=2000)
        return {"uri": uri, "mimeType": "text/plain", "text": r["content"]}
    raise KeyError(f"unknown resource uri: {uri}")


def quickstart_text(goal: str = "") -> str:
    g = goal or "<describe the task>"
    return (
        "You have access to aisb, an AI-native sandbox on this Linux host.\n"
        f"Task: {g}\n\n"
        "1. Call system.doctor {brief:true} to see which runtimes/backends are ready.\n"
        "2. Call memory.context {query: task} and use data.text as background.\n"
        "3. Create/reuse a sandbox (sandbox.list, sandbox.create {runtime}).\n"
        "4. Install the package (pkg.install / pkg.install_b64), then pkg.launch.\n"
        "5. For GUI apps: display.screenshot -> display.click/type/key -> display.screenshot.\n"
        "6. Store durable findings with memory.put; summarise what actually ran vs. what is staged-only."
    )


def handle_message(ctx: Any, msg: Any) -> Optional[Dict[str, Any]]:
    """Handle one JSON-RPC message. Returns None for notifications."""
    if isinstance(msg, list):
        out = []
        for m in msg:
            r = handle_message(ctx, m)
            if r is not None:
                out.append(r)
        return out or None
    if not isinstance(msg, dict):
        return _err(None, -32600, "Invalid Request")
    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    is_notification = "id" not in msg
    if not isinstance(method, str):
        return None if is_notification else _err(msg_id, -32600, "Invalid Request: missing method")
    try:
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            result = {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                    "logging": {},
                },
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            }
            return None if is_notification else _ok(msg_id, result)
        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None
        if method == "ping":
            return _ok(msg_id, {})
        if method == "logging/setLevel":
            return _ok(msg_id, {})
        if method == "tools/list":
            tools = []
            for spec in TOOLS.values():
                tools.append(
                    {
                        "name": spec.name,
                        "description": f"[{spec.group}] {spec.title}: {spec.description}",
                        "inputSchema": spec.input_schema,
                        "annotations": {"title": spec.title, "readOnlyHint": not spec.mutating, "destructiveHint": spec.mutating, "openWorldHint": spec.group in ("package", "display", "android")},
                    }
                )
            return _ok(msg_id, {"tools": tools})
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not name:
                return _err(msg_id, -32602, "tools/call requires params.name")
            result = call_tool(ctx, name, arguments, mcp=True, transport="mcp")
            return _ok(msg_id, result)
        if method == "resources/list":
            return _ok(msg_id, {"resources": _resources(ctx, "" )})
        if method == "resources/templates/list":
            return _ok(msg_id, {"resourceTemplates": [{"uriTemplate": "aisb://source/{path}", "name": "Source file", "description": "Read any repository source/doc file (see aisb://source/tree).", "mimeType": "text/plain"}]})
        if method == "resources/read":
            uri = params.get("uri")
            if not uri:
                return _err(msg_id, -32602, "resources/read requires params.uri")
            try:
                res = _read_resource(ctx, uri)
                return _ok(msg_id, {"contents": [res]})
            except KeyError as exc:
                return _err(msg_id, -32002, str(exc))
            except AisbError as exc:
                return _err(msg_id, -32002, f"{exc.code}: {exc.message}", exc.to_dict())
        if method == "prompts/list":
            return _ok(
                msg_id,
                {
                    "prompts": [
                        {"name": "aisb-quickstart", "title": "aisb quickstart", "description": "Kick off an agent task with the recommended discovery → sandbox → install → verify loop.", "arguments": [{"name": "goal", "description": "What the user wants to achieve", "required": False}]},
                        {"name": "aisb-install-pasted-package", "title": "Install a pasted package", "description": "Procedure for installing a base64/file/URL package and reporting honest runnable status.", "arguments": [{"name": "runtime", "description": "android | windows | linux", "required": False}]},
                    ]
                },
            )
        if method == "prompts/get":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "aisb-quickstart":
                text = quickstart_text(args.get("goal", ""))
            elif name == "aisb-install-pasted-package":
                rt = args.get("runtime", "auto-detect from extension/magic")
                text = (
                    f"Install a package into an aisb sandbox (runtime hint: {rt}).\n"
                    "1) system.doctor {brief:true} → confirm the target runtime's backend.\n"
                    "2) sandbox.list → find a sandbox of that runtime, else sandbox.create {runtime}.\n"
                    "3) If the package is base64: pkg.install_b64 {sandbox_id, data_b64, filename}. If it is a path/URL: pkg.install {sandbox_id, source}.\n"
                    "4) Read data.runnable and data.package.meta. If runnable: pkg.launch {sandbox_id, name}. If not: quote data.hint verbatim and do not claim it ran.\n"
                    "5) Optionally memory.put a short note about what was installed and where."
                )
            else:
                return _err(msg_id, -32602, f"unknown prompt: {name}")
            return _ok(msg_id, {"description": name, "messages": [{"role": "user", "content": {"type": "text", "text": text}}]})
        return _err(msg_id, -32601, f"Method not found: {method}")
    except AisbError as exc:
        return None if is_notification else _err(msg_id, -32603, f"{exc.code}: {exc.message}", exc.to_dict())
    except Exception as exc:  # pragma: no cover - defensive
        if is_notification:
            return None
        return _err(msg_id, -32603, f"Internal error: {type(exc).__name__}: {exc}", {"trace": traceback.format_exc()[-1500:]})


def serve_stdio(ctx: Any, stdin: Any = None, stdout: Any = None) -> None:
    """Run the blocking stdio loop.  Only JSON-RPC goes to stdout; logs go to stderr."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            out = _err(None, -32700, f"Parse error: {exc}")
        else:
            out = handle_message(ctx, msg)
        if out is not None:
            stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
            stdout.flush()
