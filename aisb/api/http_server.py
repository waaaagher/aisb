"""HTTP/JSON API for aisb built on the standard library.

Endpoints
---------
GET  /health
GET  /ai/manifest            full self-description (tools + schemas + source map)
GET  /ai/tools               compact tool list (?full=1 for schemas)
POST /ai/call                {"tool": name, "arguments": {...}} → envelope
GET  /openapi.json           OpenAPI 3.1 document with x-aisb-tools
GET  /source/tree            source map (?prefix=)
GET  /source/<path>          source reader (?start=&end=&max_lines=)
GET  /                       human-friendly HTML overview + tool browser
"""
from __future__ import annotations

import html
import hmac
import json
import os
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .. import __version__
from ..core.errors import AisbError
from .manifest import build_manifest, read_source, source_tree
from .tools import GROUP_TITLES, TOOLS, call_tool

MAX_BODY = 160 * 1024 * 1024


def _error_envelope(tool: str, code: str, message: str, hint: str = "") -> Dict[str, Any]:
    e = {"code": code, "message": message, "retryable": False}
    if hint:
        e["hint"] = hint
    return {"ok": False, "tool": tool, "error": e}


def make_handler(ctx: Any):
    class Handler(BaseHTTPRequestHandler):
        server_version = "aisb/" + __version__
        protocol_version = "HTTP/1.1"

        # ---- plumbing ----------------------------------------------------
        def log_message(self, fmt: str, *args: Any) -> None:  # keep stderr quiet unless debug
            if os.environ.get("AISB_HTTP_DEBUG"):
                sys.stderr.write("[aisb-http] " + (fmt % args) + "\n")

        def _authorized(self) -> bool:
            token = ctx.cfg.get("http_token")
            if not token:
                return True
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
            else:
                supplied = self.headers.get("X-AISB-Token") or ""
            return hmac.compare_digest(str(supplied), str(token))

        def _base_headers(self) -> None:
            # No wildcard CORS: a page on the web must not be able to drive a
            # local, unauthenticated aisb server (DNS rebinding / CSRF style).
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            allowed = ctx.cfg.get("http_cors_origin")
            if allowed:
                self.send_header("Access-Control-Allow-Origin", str(allowed))
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-AISB-Token")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _json(self, status: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._base_headers()
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _html(self, status: int, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._base_headers()
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Any:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                raise ValueError("empty request body")
            if length > MAX_BODY:
                raise OverflowError("request body too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        # ---- verbs -------------------------------------------------------
        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._base_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            try:
                self._handle_get()
            except Exception as exc:  # pragma: no cover - defensive
                self._json(500, _error_envelope("", "E_INTERNAL", f"{type(exc).__name__}: {exc}", traceback.format_exc()[-500:]))

        def do_POST(self) -> None:
            try:
                self._handle_post()
            except Exception as exc:  # pragma: no cover
                self._json(500, _error_envelope("", "E_INTERNAL", f"{type(exc).__name__}: {exc}", traceback.format_exc()[-500:]))

        # ---- GET ---------------------------------------------------------
        def _handle_get(self) -> None:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            if path == "/health":
                self._json(200, {"ok": True, "name": "aisb", "version": __version__, "home": str(ctx.cfg.home), "tools": len(TOOLS)})
                return
            if not self._authorized():
                self._json(401, _error_envelope("", "E_UNAUTHORIZED", "missing or invalid http token", "Send Authorization: Bearer <token> (configured via AISB_HTTP_TOKEN or config.http_token)."))
                return
            if path in ("/", "/docs"):
                self._html(200, _docs_html(ctx))
                return
            if path == "/ai/manifest":
                include = (qs.get("source_map", ["1"])[0] not in ("0", "false", "no"))
                self._json(200, build_manifest(ctx, include_source_map=include))
                return
            if path == "/ai/tools":
                full = qs.get("full", ["0"])[0] in ("1", "true", "yes")
                group = qs.get("group", [None])[0]
                tools = []
                for spec in TOOLS.values():
                    if group and spec.group != group:
                        continue
                    if full:
                        tools.append(spec.to_public())
                    else:
                        tools.append({"name": spec.name, "group": spec.group, "title": spec.title, "mutating": spec.mutating, "description": spec.description.split("\n")[0][:200]})
                self._json(200, {"ok": True, "count": len(tools), "tools": tools})
                return
            if path == "/openapi.json":
                self._json(200, _openapi(ctx))
                return
            if path == "/source/tree":
                prefix = qs.get("prefix", [None])[0]
                files = source_tree(prefix=prefix)
                self._json(200, {"ok": True, "count": len(files), "files": files})
                return
            if path.startswith("/source/"):
                rel = path[len("/source/") :]
                try:
                    res = read_source(rel, start=_int(qs.get("start")), end=_int(qs.get("end")), max_lines=_int(qs.get("max_lines")) or 400)
                    self._json(200, {"ok": True, "data": res})
                except AisbError as exc:
                    self._json(exc.http_status, {"ok": False, "error": exc.to_dict()})
                return
            if path == "/ai/events":
                limit = _int(qs.get("limit")) or 30
                self._json(200, {"ok": True, "data": {"events": ctx.events.tail(limit=limit, kind=qs.get("kind", [None])[0], sandbox_id=qs.get("sandbox_id", [None])[0])}})
                return
            self._json(404, _error_envelope("", "E_NOT_FOUND", f"no such endpoint: {path}", "See GET / or /ai/manifest for available endpoints."))

        # ---- POST --------------------------------------------------------
        def _handle_post(self) -> None:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if not self._authorized():
                self._json(401, _error_envelope("", "E_UNAUTHORIZED", "missing or invalid http token", "Send Authorization: Bearer <token>."))
                return
            if path not in ("/ai/call", "/tools/call", "/v1/call"):
                self._json(404, _error_envelope("", "E_NOT_FOUND", f"no such endpoint: {path}", "Use POST /ai/call."))
                return
            try:
                body = self._read_json()
            except OverflowError as exc:
                self._json(413, _error_envelope("", "E_LIMIT", str(exc)))
                return
            except Exception as exc:
                self._json(400, _error_envelope("", "E_INVALID_JSON", f"invalid JSON body: {exc}", 'Send {"tool": "system.info", "arguments": {}}'))
                return
            if not isinstance(body, dict):
                self._json(400, _error_envelope("", "E_INVALID_INPUT", "body must be a JSON object"))
                return
            tool_name = body.get("tool") or body.get("name")
            arguments = body.get("arguments", body.get("args", body.get("params", {}))) or {}
            if not tool_name or not isinstance(tool_name, str):
                self._json(422, _error_envelope("", "E_INVALID_INPUT", "missing 'tool' field", 'Example: {"tool":"system.info","arguments":{}}'))
                return
            env = call_tool(ctx, tool_name, arguments, transport="http")
            # Tool-level failures keep HTTP 200 so clients can rely on the envelope;
            # malformed arguments are still 200 + ok:false (machine readable).
            self._json(200, env)

    return Handler


def _int(v: Any) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, list):
        v = v[0] if v else None
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _openapi(ctx: Any) -> Dict[str, Any]:
    tool_names = list(TOOLS.keys())
    return {
        "openapi": "3.1.0",
        "info": {"title": "aisb API", "version": __version__, "description": "AI-native multi-OS sandbox. Every tool is invoked through POST /ai/call; see GET /ai/manifest for full JSON Schemas and source pointers.", "license": {"name": "MIT"}},
        "servers": [{"url": f"http://{ctx.cfg.get('http_host', '127.0.0.1')}:{ctx.cfg.get('http_port', 8787)}"}],
        "paths": {
            "/health": {"get": {"summary": "Health check", "responses": {"200": {"description": "OK"}}}},
            "/ai/manifest": {"get": {"summary": "Full manifest", "parameters": [{"name": "source_map", "in": "query", "schema": {"type": "string", "enum": ["0", "1"]}}], "responses": {"200": {"description": "Manifest JSON"}}}},
            "/ai/tools": {"get": {"summary": "Tool list", "parameters": [{"name": "full", "in": "query", "schema": {"type": "string", "enum": ["0", "1"]}}, {"name": "group", "in": "query", "schema": {"type": "string"}}], "responses": {"200": {"description": "Tools"}}}},
            "/ai/call": {
                "post": {
                    "summary": "Invoke a tool",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["tool"],
                                    "properties": {"tool": {"type": "string", "enum": tool_names}, "arguments": {"type": "object"}},
                                    "additionalProperties": False,
                                },
                                "example": {"tool": "system.info", "arguments": {}},
                            }
                        },
                    },
                    "responses": {"200": {"description": "Envelope {ok, tool, data | error, duration_ms}"}, "400": {"description": "Malformed body"}, "401": {"description": "Unauthorized"}, "422": {"description": "Missing tool field"}},
                }
            },
            "/source/tree": {"get": {"summary": "Source tree", "responses": {"200": {"description": "Files with hashes and symbols"}}}},
            "/source/{path}": {"get": {"summary": "Read source file", "parameters": [{"name": "path", "in": "path", "required": True, "schema": {"type": "string"}}, {"name": "start", "in": "query", "schema": {"type": "integer"}}, {"name": "end", "in": "query", "schema": {"type": "integer"}}, {"name": "max_lines", "in": "query", "schema": {"type": "integer"}}], "responses": {"200": {"description": "File content"}}}},
        },
        "x-aisb-tools": {spec.name: {"group": spec.group, "title": spec.title, "mutating": spec.mutating, "description": spec.description, "inputSchema": spec.input_schema} for spec in TOOLS.values()},
    }


def _docs_html(ctx: Any) -> str:
    groups: Dict[str, list] = {}
    for spec in TOOLS.values():
        groups.setdefault(spec.group, []).append(spec)
    sections = []
    for g in sorted(groups, key=lambda k: list(GROUP_TITLES).index(k) if k in GROUP_TITLES else 99):
        cards = []
        for spec in groups[g]:
            ex = html.escape(json.dumps(spec.examples[0], ensure_ascii=False)) if spec.examples else ""
            cards.append(
                f'<details class="tool"><summary><code>{html.escape(spec.name)}</code> <span class="t">{html.escape(spec.title)}</span>'
                f'{"<span class=mut>mutating</span>" if spec.mutating else ""}</summary>'
                f'<p>{html.escape(spec.description)}</p>'
                + (f"<p class=\"ex\">Example: <code>{ex}</code></p>" if ex else "")
                + f"<pre>{html.escape(json.dumps(spec.input_schema, ensure_ascii=False, indent=2))}</pre>"
                + f'<p class="src">{html.escape(json.dumps(spec.source()))}</p></details>'
            )
        sections.append(f"<h2>{html.escape(GROUP_TITLES.get(g, g))} <small>{len(groups[g])} tools</small></h2>" + "".join(cards))
    curl = html.escape('curl -s http://127.0.0.1:8787/ai/call -H "Content-Type: application/json" -d \'{"tool":"system.info","arguments":{}}\'')
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>aisb · AI 原生多系统沙箱</title><style>
:root{{--bg:#f6f7f5;--panel:#fff;--ink:#1d2a24;--mute:#5f6f68;--line:#dce3de;--acc:#137a4b;--code:#eef3ef}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0d1210;--panel:#141b18;--ink:#dce8e2;--mute:#8fa39a;--line:#26332d;--acc:#5fd39a;--code:#0f1613}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.65 ui-sans-serif,system-ui,"PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:1080px;margin:0 auto;padding:28px 20px 80px}}h1{{margin:0 0 4px;font-size:26px}}h2{{margin:30px 0 10px;font-size:16px;color:var(--acc)}}h2 small{{color:var(--mute);font-weight:400}}
.sub{{color:var(--mute);margin:0 0 18px}}code,pre{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}}
pre{{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:10px 12px;overflow:auto;font-size:12px;max-height:320px}}
details.tool{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:9px 12px;margin:7px 0}}summary{{cursor:pointer;font-weight:600}}summary .t{{font-weight:400;color:var(--mute);margin-left:6px}}
.mut{{font-size:11px;color:#b45309;border:1px solid currentColor;border-radius:4px;padding:0 5px;margin-left:6px;vertical-align:1px}}
.tool p{{margin:8px 0;color:var(--mute)}}.ex{{color:var(--ink)}}.src{{font-size:11px;color:var(--mute)}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:10px 0}}
.hero{{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0}}.badge{{background:var(--code);border:1px solid var(--line);border-radius:999px;padding:3px 10px;font-size:12px}}
</style></head><body><main>
<h1>aisb <small style="font-size:13px;color:var(--mute)">v{html.escape(__version__)}</small></h1>
<p class="sub">AI 原生多系统沙箱：Linux 云主机上运行 Linux / Windows / Android 应用，所有能力以带 JSON Schema 的工具暴露给 AI，源码与接口全部可查。</p>
<div class="hero"><span class="badge">MCP: <code>aisb mcp</code></span><span class="badge">HTTP: <code>POST /ai/call</code></span><span class="badge">Manifest: <code>GET /ai/manifest</code></span><span class="badge">Source: <code>GET /source/&lt;path&gt;</code></span><span class="badge">{len(TOOLS)} tools</span></div>
<div class="card"><b>调用示例</b><pre>{curl}</pre><p style="margin:6px 0 0;color:var(--mute)">返回统一信封：成功 <code>{{"ok":true,"tool":"…","data":{{…}},"duration_ms":…}}</code>；失败 <code>{{"ok":false,"tool":"…","error":{{"code":"E_*","message":"…","hint":"…"}}}}</code>。</p></div>
{"".join(sections)}
</main></body></html>"""


class AisbHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(ctx: Any, host: Optional[str] = None, port: Optional[int] = None) -> AisbHTTPServer:
    host = host or ctx.cfg.get("http_host", "127.0.0.1")
    port = int(port if port is not None else ctx.cfg.get("http_port", 8787))
    return AisbHTTPServer((host, port), make_handler(ctx))


def serve_http(ctx: Any, host: Optional[str] = None, port: Optional[int] = None) -> None:
    srv = make_server(ctx, host, port)
    h, p = srv.server_address[0], srv.server_address[1]
    sys.stderr.write(f"[aisb] HTTP API listening on http://{h}:{p}  (POST /ai/call, GET /ai/manifest, GET /)\n")
    sys.stderr.flush()
    try:
        srv.serve_forever(poll_interval=0.25)
    finally:
        srv.server_close()
