"""Command line interface — a thin shell over the same tool registry the MCP/HTTP APIs use."""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .app import AppContext
from .core.errors import AisbError


def _emit(obj: Any, compact: bool = False) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=None if compact else 2, default=str) + "\n")
    sys.stdout.flush()


def _run_tool(ctx: AppContext, name: str, args: Dict[str, Any], compact: bool = False, quiet: bool = False) -> int:
    from .api.tools import call_tool

    env = call_tool(ctx, name, args, transport="cli")
    if not quiet:
        _emit(env, compact)
    return 0 if env.get("ok") else 1


def _read_stdin_text() -> str:
    return sys.stdin.read()


def _read_stdin_bytes() -> bytes:
    return sys.stdin.buffer.read()


def _apply_source_args(args: argparse.Namespace, invoke: argparse.Namespace) -> Tuple[Dict[str, Any], Optional[int]]:
    """Shared source resolution for pkg install/upgrade; returns (tool_args, error_code)."""
    source = getattr(invoke, "source", None)
    b64 = ""
    if getattr(invoke, "b64", False):
        if not source or source == "-":
            source = None
            b64 = _read_stdin_text()
        else:
            b64 = source
    elif getattr(invoke, "stdin", False) or source == "-":
        source = None
        raw = _read_stdin_bytes()
        if not raw:
            sys.stderr.write("error: empty stdin\n")
            return {}, 2
        b64 = base64.b64encode(raw).decode("ascii")
    out: Dict[str, Any] = {"sandbox_id": invoke.sandbox_id}
    if b64:
        out["data_b64"] = b64
    elif source:
        out["source"] = source
    else:
        sys.stderr.write("error: no package source (pass path/URL/base64, --stdin, --b64, or '-')\n")
        return {}, 2
    for k in ("filename", "new_name", "version", "force", "run", "wait", "timeout", "args"):
        v = getattr(invoke, k, None)
        if v in (None, [], False):
            continue
        out["name" if k == "new_name" else k] = v
    return out, None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aisb",
        description="aisb — AI-native multi-OS sandbox (Linux host → Linux / Windows / Android guests + AI memory). JSON on stdout; see `aisb manifest`.",
        epilog="Examples:\n  aisb doctor\n  aisb sb create --runtime windows\n  aisb pkg install sb_xxx ./setup.exe\n  aisb exec sb_xxx -c 'uname -a'\n  aisb mem put '用户喜欢简体中文' --tags preference\n  aisb serve --port 8787\n  aisb mcp",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("version", help="print version")
    sub.add_parser("init", help="initialise AISB_HOME and print paths")

    d = sub.add_parser("doctor", help="probe every backend and show setup hints")
    d.add_argument("--brief", action="store_true")
    d.add_argument("--text", action="store_true", help="human readable summary instead of JSON")

    m = sub.add_parser("manifest", help="full self-description for AI")
    m.add_argument("--no-source", action="store_true", help="omit the source map")

    t = sub.add_parser("tools", help="list tools")
    t.add_argument("--group")
    t.add_argument("--full", action="store_true")

    s = sub.add_parser("source", help="read aisb source code")
    s.add_argument("path")
    s.add_argument("--start", type=int)
    s.add_argument("--end", type=int)
    s.add_argument("--max-lines", type=int, default=400)

    r = sub.add_parser("runtimes", help="runtime capability matrix")
    r.add_argument("--brief", action="store_true")

    # ---- sandbox ---------------------------------------------------------
    sb = sub.add_parser("sb", help="sandbox lifecycle")
    sbs = sb.add_subparsers(dest="sb_cmd", required=True)
    c = sbs.add_parser("create", help="create a sandbox")
    c.add_argument("--runtime", "-r", required=True, choices=["linux", "windows", "android", "kylin", "harmony"])
    c.add_argument("--name")
    c.add_argument("--backend", help="native|rootfs|docker|wine|qemu|adb|waydroid|redroid|qemu|lite|auto")
    c.add_argument("--rootfs", help="linux/rootfs: path to rootfs directory")
    c.add_argument("--no-network", action="store_true")
    c.add_argument("--description")
    c.add_argument("--tag", action="append", default=[])
    c.add_argument("--config", help="JSON object merged into sandbox config")
    sbs.add_parser("list", help="list sandboxes")
    i = sbs.add_parser("inspect", help="inspect a sandbox")
    i.add_argument("sandbox_id")
    for name in ("start", "stop"):
        x = sbs.add_parser(name, help=f"{name} a sandbox")
        x.add_argument("sandbox_id")
    rm = sbs.add_parser("rm", help="delete a sandbox")
    rm.add_argument("sandbox_id")
    rm.add_argument("--force", action="store_true")

    e = sub.add_parser("exec", help="execute a command inside a sandbox")
    e.add_argument("sandbox_id")
    e.add_argument("-c", "--command", help="shell command string")
    e.add_argument("--cwd")
    e.add_argument("--env", action="append", default=[], metavar="K=V")
    e.add_argument("--timeout", type=float)
    e.add_argument("--stdin")
    e.add_argument("--no-network", action="store_true")

    # ---- package ---------------------------------------------------------
    pk = sub.add_parser("pkg", help="install / upgrade / rollback / launch packages")
    pks = pk.add_subparsers(dest="pkg_cmd", required=True)

    def add_source_opts(x: argparse.ArgumentParser) -> None:
        x.add_argument("--b64", action="store_true", help="source is base64 text (or '-' = read base64 from stdin)")
        x.add_argument("--stdin", action="store_true", help="read raw package bytes from stdin")
        x.add_argument("--filename", help="original filename hint")
        x.add_argument("--name", dest="new_name", help="override package name")
        x.add_argument("--version", help="override version")
        x.add_argument("--force", action="store_true")
        x.add_argument("--run", action="store_true", help="launch after install")
        x.add_argument("--arg", dest="args", action="append", default=[], help="argument for the launched app")
        x.add_argument("--no-wait", dest="wait", action="store_false", default=None)
        x.add_argument("--timeout", type=float)

    pi = pks.add_parser("install", help="install a package (path / URL / base64 / stdin)")
    pi.add_argument("sandbox_id")
    pi.add_argument("source", nargs="?")
    add_source_opts(pi)

    pib = pks.add_parser("install-b64", help="install a base64 package (or '-' for stdin)")
    pib.add_argument("sandbox_id")
    pib.add_argument("b64", nargs="?")
    add_source_opts(pib)

    pu = pks.add_parser("upgrade", help="upgrade an installed package")
    pu.add_argument("sandbox_id")
    pu.add_argument("name")
    pu.add_argument("source", nargs="?")
    add_source_opts(pu)

    for name in ("uninstall", "rollback", "inspect"):
        x = pks.add_parser(name)
        x.add_argument("sandbox_id")
        x.add_argument("name")
    x = pks.add_parser("list")
    x.add_argument("sandbox_id")
    x = pks.add_parser("launch", help="launch an installed package")
    x.add_argument("sandbox_id")
    x.add_argument("name")
    x.add_argument("--no-wait", dest="wait", action="store_false", default=None)
    x.add_argument("--wait", dest="wait", action="store_true")
    x.add_argument("--timeout", type=float)

    # ---- memory ----------------------------------------------------------
    mem = sub.add_parser("mem", help="AI memory store")
    ms = mem.add_subparsers(dest="mem_cmd", required=True)
    mp = ms.add_parser("put")
    mp.add_argument("content", help="memory text, or '-' to read stdin")
    mp.add_argument("--ns", "--namespace", dest="namespace", default="default")
    mp.add_argument("--key")
    mp.add_argument("--kind", default="fact")
    mp.add_argument("--tags", help="comma separated")
    mp.add_argument("--importance", type=float, default=0.5)
    mp.add_argument("--ttl", type=float, help="seconds")
    mp.add_argument("--source")
    mp.add_argument("--summary")
    mg = ms.add_parser("get")
    mg.add_argument("id")
    mg.add_argument("--touch", action="store_true")
    mq = ms.add_parser("search")
    mq.add_argument("query")
    mq.add_argument("--ns", "--namespace", dest="namespace")
    mq.add_argument("--tags")
    mq.add_argument("--kind")
    mq.add_argument("--limit", type=int, default=10)
    mq.add_argument("--mode", default="hybrid", choices=["hybrid", "fts", "vector", "recent"])
    mc = ms.add_parser("context")
    mc.add_argument("query")
    mc.add_argument("--budget", type=int, default=1600)
    mc.add_argument("--ns", "--namespace", dest="namespace")
    mc.add_argument("--limit", type=int, default=20)
    ml = ms.add_parser("list")
    ml.add_argument("--ns", "--namespace", dest="namespace")
    ml.add_argument("--kind")
    ml.add_argument("--tag")
    ml.add_argument("--limit", type=int, default=50)
    ml.add_argument("--offset", type=int, default=0)
    mf = ms.add_parser("forget")
    mf.add_argument("id", nargs="?")
    mf.add_argument("--ids", help="comma separated ids")
    mf.add_argument("--ns", "--namespace", dest="namespace", default="default")
    mf.add_argument("--key")
    ms.add_parser("stats")
    mex = ms.add_parser("export")
    mex.add_argument("--ns", "--namespace", dest="namespace")
    mex.add_argument("--jsonl", action="store_true")
    mex.add_argument("--out", help="write to file instead of stdout")
    mim = ms.add_parser("import")
    mim.add_argument("file", help="JSON/JSONL file or '-' for stdin")
    mim.add_argument("--ns", "--namespace", dest="namespace")
    mim.add_argument("--on-conflict", default="skip", choices=["skip", "overwrite"])
    ms.add_parser("consolidate")
    mk = ms.add_parser("link")
    mk.add_argument("src")
    mk.add_argument("dst")
    mk.add_argument("--relation", default="related")
    mr = ms.add_parser("related")
    mr.add_argument("id")
    mj = ms.add_parser("journal")
    mj.add_argument("--limit", type=int, default=30)

    # ---- snapshots ------------------------------------------------------
    sn = sub.add_parser("snapshot", help="sandbox snapshots")
    sns = sn.add_subparsers(dest="snap_cmd", required=True)
    x = sns.add_parser("create")
    x.add_argument("sandbox_id")
    x.add_argument("--label")
    x.add_argument("--include-memory", action="store_true")
    x = sns.add_parser("list")
    x.add_argument("sandbox_id", nargs="?")
    x = sns.add_parser("restore")
    x.add_argument("snapshot_id")
    x = sns.add_parser("rm")
    x.add_argument("snapshot_id")

    # ---- display / android ----------------------------------------------
    dp = sub.add_parser("display", help="virtual display control (GUI apps)")
    dps = dp.add_subparsers(dest="display_cmd", required=True)
    x = dps.add_parser("start")
    x.add_argument("sandbox_id")
    x = dps.add_parser("stop")
    x.add_argument("sandbox_id")
    x = dps.add_parser("status")
    x.add_argument("sandbox_id")
    x = dps.add_parser("screenshot")
    x.add_argument("sandbox_id")
    x.add_argument("--name")
    x = dps.add_parser("click")
    x.add_argument("sandbox_id")
    x.add_argument("x", type=int)
    x.add_argument("y", type=int)
    x.add_argument("--button", type=int, default=1)
    x = dps.add_parser("type")
    x.add_argument("sandbox_id")
    x.add_argument("text")
    x = dps.add_parser("key")
    x.add_argument("sandbox_id")
    x.add_argument("keys")
    x = dps.add_parser("windows")
    x.add_argument("sandbox_id")

    an = sub.add_parser("android", help="Android device control")
    ans = an.add_subparsers(dest="android_cmd", required=True)
    x = ans.add_parser("screenshot")
    x.add_argument("sandbox_id")
    x = ans.add_parser("input")
    x.add_argument("sandbox_id")
    x.add_argument("action", choices=["tap", "swipe", "text", "key"])
    x.add_argument("params", nargs="*", help="tap: x y | swipe: x1 y1 x2 y2 | text: text | key: KEYCODE")

    ev = sub.add_parser("events", help="tail the audit log")
    ev.add_argument("--limit", type=int, default=30)
    ev.add_argument("--kind")
    ev.add_argument("--sandbox")
    ev.add_argument("--since-id", type=int, default=0)

    sv = sub.add_parser("serve", help="run the HTTP API")
    sv.add_argument("--host")
    sv.add_argument("--port", type=int)

    sub.add_parser("mcp", help="run the MCP stdio server")

    dm = sub.add_parser("demo", help="end-to-end demo (Linux exec, package lifecycle, APK analysis, Wine, memory, snapshot)")
    dm.add_argument("--keep", action="store_true", help="keep demo sandboxes")
    dm.add_argument("--no-wine", action="store_true", help="skip the Windows part")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    home: Optional[str] = None
    compact = False
    cleaned: List[str] = []
    tail: List[str] = []
    i = 0
    while i < len(raw):
        a = raw[i]
        if a == "--home" and i + 1 < len(raw):
            home = raw[i + 1]
            i += 2
            continue
        if a.startswith("--home="):
            home = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--compact" and (not cleaned or cleaned[0] != "exec"):
            compact = True
            i += 1
            continue
        if a == "--":
            tail = raw[i + 1 :]
            break
        cleaned.append(a)
        i += 1

    parser = build_parser()
    ns = parser.parse_args(cleaned)
    cmd = ns.cmd

    if cmd == "version":
        _emit({"name": "aisb", "version": __version__}, compact)
        return 0

    ctx = AppContext(home)

    if cmd == "mcp":
        from .api.mcp_server import serve_stdio

        serve_stdio(ctx)
        return 0
    if cmd == "serve":
        from .api.http_server import serve_http

        serve_http(ctx, ns.host, ns.port)
        return 0
    if cmd == "demo":
        from .demo import run_demo

        res = run_demo(ctx, keep=ns.keep, no_wine=ns.no_wine)
        _emit(res, compact)
        return 0 if res.get("ok") else 1

    try:
        if cmd == "init":
            _emit({"home": str(ctx.cfg.home), "db": str(ctx.cfg.db_path), "config": str(ctx.cfg.config_path), "created": True, "next": "aisb doctor"}, compact)
            return 0

        if cmd == "doctor":
            env = None
            from .api.tools import call_tool

            env = call_tool(ctx, "system.doctor", {"brief": bool(ns.brief)}, transport="cli")
            if ns.text and env.get("ok"):
                d = env["data"]
                print(f"aisb {d['version']}  home={d['home']}")
                print(f"host: {d['host']['platform']} {d['host']['release']} {d['host']['machine']}  python {d['host']['python']}  sqlite {d['host']['sqlite']}  kvm={d['host']['kvm']}")
                for rname, r in d["runtimes"].items():
                    print(f"\n[{rname}] {r['description']}")
                    for b in r["backends"]:
                        mark = "✓" if b["available"] else "✗"
                        print(f"  {mark} {b['name']:<9} {b.get('version') or ''}  {b.get('detail') or ''}")
                        if not b["available"] and b.get("hint"):
                            print(f"      hint: {b['hint']}")
                print("\nnotes:")
                for n in d.get("notes", []):
                    print("  - " + n)
                return 0
            _emit(env, compact)
            return 0 if env.get("ok") else 1

        if cmd == "manifest":
            return _run_tool(ctx, "system.manifest", {"include_source_map": not ns.no_source}, compact)
        if cmd == "tools":
            return _run_tool(ctx, "system.tools", {k: v for k, v in (("group", ns.group), ("full", ns.full)) if v}, compact)
        if cmd == "source":
            return _run_tool(ctx, "system.read_source", {k: v for k, v in (("path", ns.path), ("start", ns.start), ("end", ns.end), ("max_lines", ns.max_lines)) if v is not None}, compact)
        if cmd == "runtimes":
            from .runtimes import all_runtimes

            if ns.brief:
                from .api.tools import call_tool

                env = call_tool(ctx, "system.info", {}, transport="cli")
                _emit(env, compact)
                return 0 if env.get("ok") else 1
            _emit({"ok": True, "runtimes": {rt.name: rt.describe(ctx) for rt in all_runtimes()}}, compact)
            return 0

        if cmd == "sb":
            if ns.sb_cmd == "create":
                args: Dict[str, Any] = {"runtime": ns.runtime}
                if ns.name:
                    args["name"] = ns.name
                if ns.backend:
                    args["backend"] = ns.backend
                if ns.rootfs:
                    args["rootfs"] = ns.rootfs
                if ns.no_network:
                    args["network"] = False
                if ns.description:
                    args["description"] = ns.description
                if ns.tag:
                    args["tags"] = ns.tag
                if ns.config:
                    try:
                        args["config"] = json.loads(ns.config)
                    except json.JSONDecodeError as exc:
                        _emit({"ok": False, "error": {"code": "E_INVALID_INPUT", "message": f"--config is not valid JSON: {exc}"}}, compact)
                        return 2
                return _run_tool(ctx, "sandbox.create", args, compact)
            if ns.sb_cmd == "list":
                return _run_tool(ctx, "sandbox.list", {}, compact)
            if ns.sb_cmd == "inspect":
                return _run_tool(ctx, "sandbox.inspect", {"sandbox_id": ns.sandbox_id}, compact)
            if ns.sb_cmd in ("start", "stop"):
                return _run_tool(ctx, f"sandbox.{ns.sb_cmd}", {"sandbox_id": ns.sandbox_id}, compact)
            if ns.sb_cmd == "rm":
                return _run_tool(ctx, "sandbox.delete", {"sandbox_id": ns.sandbox_id, "force": ns.force}, compact)

        if cmd == "exec":
            env_map: Dict[str, str] = {}
            for kv in ns.env:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    env_map[k] = v
            if ns.command is not None:
                if tail:
                    _emit({"ok": False, "error": {"code": "E_INVALID_INPUT", "message": "use either -c 'command' or -- argv..., not both"}}, compact)
                    return 2
                command: Any = ns.command
            elif tail:
                command = tail
            else:
                _emit({"ok": False, "error": {"code": "E_INVALID_INPUT", "message": "provide -c 'shell string' or -- argv..."}}, compact)
                return 2
            a = {"sandbox_id": ns.sandbox_id, "cmd": command}
            if ns.cwd:
                a["cwd"] = ns.cwd
            if env_map:
                a["env"] = env_map
            if ns.timeout is not None:
                a["timeout"] = ns.timeout
            if ns.stdin is not None:
                a["stdin"] = ns.stdin
            if ns.no_network:
                a["network"] = False
            return _run_tool(ctx, "sandbox.exec", a, compact)

        if cmd == "pkg":
            if ns.pkg_cmd in ("install", "upgrade"):
                ta, err = _apply_source_args(ns, ns)
                if err:
                    return err
                if ns.pkg_cmd == "upgrade":
                    ta["name"] = ns.name
                    return _run_tool(ctx, "pkg.upgrade", ta, compact)
                return _run_tool(ctx, "pkg.install", ta, compact)
            if ns.pkg_cmd == "install-b64":
                data_b64 = ns.b64
                if not data_b64 or data_b64 == "-":
                    data_b64 = _read_stdin_text()
                if not data_b64.strip():
                    _emit({"ok": False, "error": {"code": "E_INVALID_INPUT", "message": "no base64 data provided"}}, compact)
                    return 2
                a: Dict[str, Any] = {"sandbox_id": ns.sandbox_id, "data_b64": data_b64}
                for k in ("filename", "new_name", "version", "force", "run", "wait", "timeout", "args"):
                    v = getattr(ns, k, None)
                    if v in (None, [], False):
                        continue
                    a["name" if k == "new_name" else k] = v
                return _run_tool(ctx, "pkg.install_b64", a, compact)
            if ns.pkg_cmd == "uninstall":
                return _run_tool(ctx, "pkg.uninstall", {"sandbox_id": ns.sandbox_id, "name": ns.name}, compact)
            if ns.pkg_cmd == "rollback":
                return _run_tool(ctx, "pkg.rollback", {"sandbox_id": ns.sandbox_id, "name": ns.name}, compact)
            if ns.pkg_cmd == "inspect":
                return _run_tool(ctx, "pkg.inspect", {"sandbox_id": ns.sandbox_id, "name": ns.name}, compact)
            if ns.pkg_cmd == "list":
                return _run_tool(ctx, "pkg.list", {"sandbox_id": ns.sandbox_id}, compact)
            if ns.pkg_cmd == "launch":
                a = {"sandbox_id": ns.sandbox_id, "name": ns.name}
                if tail:
                    a["args"] = tail
                if ns.wait is not None:
                    a["wait"] = ns.wait
                if ns.timeout is not None:
                    a["timeout"] = ns.timeout
                return _run_tool(ctx, "pkg.launch", a, compact)

        if cmd == "mem":
            mc = ns.mem_cmd
            if mc == "put":
                content = ns.content
                if content == "-":
                    content = _read_stdin_text()
                a = {"content": content}
                if ns.namespace and ns.namespace != "default":
                    a["namespace"] = ns.namespace
                for k in ("key", "kind", "importance", "ttl_seconds" if False else "ttl", "source", "summary"):
                    v = getattr(ns, k, None)
                    if v is not None and not (k == "importance" and v == 0.5):
                        a["ttl_seconds" if k == "ttl" else k] = v
                if ns.tags:
                    a["tags"] = [t for t in ns.tags.replace("，", ",").split(",") if t.strip()]
                return _run_tool(ctx, "memory.put", a, compact)
            if mc == "get":
                return _run_tool(ctx, "memory.get", {"id": ns.id, "touch": bool(ns.touch)}, compact)
            if mc == "search":
                a = {"query": ns.query, "limit": ns.limit, "mode": ns.mode}
                if ns.namespace:
                    a["namespace"] = ns.namespace
                if ns.kind:
                    a["kind"] = ns.kind
                if ns.tags:
                    a["tags"] = [t for t in ns.tags.split(",") if t.strip()]
                return _run_tool(ctx, "memory.search", a, compact)
            if mc == "context":
                a = {"query": ns.query, "budget_tokens": ns.budget, "limit": ns.limit}
                if ns.namespace:
                    a["namespace"] = ns.namespace
                return _run_tool(ctx, "memory.context", a, compact)
            if mc == "list":
                a = {"limit": ns.limit, "offset": ns.offset}
                for k in ("namespace", "kind", "tag"):
                    v = getattr(ns, k)
                    if v:
                        a[k] = v
                return _run_tool(ctx, "memory.list", a, compact)
            if mc == "forget":
                a = {}
                if ns.id:
                    a["id"] = ns.id
                if ns.ids:
                    a["ids"] = [x.strip() for x in ns.ids.split(",") if x.strip()]
                if ns.key:
                    a["namespace"] = ns.namespace
                    a["key"] = ns.key
                return _run_tool(ctx, "memory.forget", a, compact)
            if mc == "stats":
                return _run_tool(ctx, "memory.stats", {}, compact)
            if mc == "export":
                a = {"format": "jsonl" if ns.jsonl else "json"}
                if ns.namespace:
                    a["namespace"] = ns.namespace
                from .api.tools import call_tool

                env = call_tool(ctx, "memory.export", a, transport="cli")
                if ns.out and env.get("ok"):
                    with open(ns.out, "w", encoding="utf-8") as f:
                        f.write(env["data"]["data"])
                    _emit({"ok": True, "tool": "memory.export", "data": {"format": a["format"], "count": env["data"]["count"], "written_to": ns.out}}, compact)
                    return 0
                _emit(env, compact)
                return 0 if env.get("ok") else 1
            if mc == "import":
                if ns.file == "-":
                    text = _read_stdin_text()
                else:
                    if not os.path.exists(ns.file):
                        _emit({"ok": False, "error": {"code": "E_NOT_FOUND", "message": f"file not found: {ns.file}"}}, compact)
                        return 1
                    with open(ns.file, "r", encoding="utf-8") as f:
                        text = f.read()
                a = {"data": text, "on_conflict": ns.on_conflict}
                if ns.namespace:
                    a["namespace"] = ns.namespace
                return _run_tool(ctx, "memory.import", a, compact)
            if mc == "consolidate":
                return _run_tool(ctx, "memory.consolidate", {}, compact)
            if mc == "link":
                return _run_tool(ctx, "memory.link", {"src": ns.src, "dst": ns.dst, "relation": ns.relation}, compact)
            if mc == "related":
                return _run_tool(ctx, "memory.related", {"id": ns.id}, compact)
            if mc == "journal":
                return _run_tool(ctx, "memory.journal", {"limit": ns.limit}, compact)

        if cmd == "snapshot":
            sc = ns.snap_cmd
            if sc == "create":
                a = {"sandbox_id": ns.sandbox_id, "include_memory": bool(ns.include_memory)}
                if ns.label:
                    a["label"] = ns.label
                return _run_tool(ctx, "sandbox.snapshot_create", a, compact)
            if sc == "list":
                a = {"sandbox_id": ns.sandbox_id} if ns.sandbox_id else {}
                return _run_tool(ctx, "sandbox.snapshot_list", a, compact)
            if sc == "restore":
                return _run_tool(ctx, "sandbox.snapshot_restore", {"snapshot_id": ns.snapshot_id}, compact)
            if sc == "rm":
                return _run_tool(ctx, "sandbox.snapshot_delete", {"snapshot_id": ns.snapshot_id}, compact)

        if cmd == "display":
            dc = ns.display_cmd
            if dc == "start":
                return _run_tool(ctx, "display.start", {"sandbox_id": ns.sandbox_id}, compact)
            if dc == "stop":
                return _run_tool(ctx, "display.stop", {"sandbox_id": ns.sandbox_id}, compact)
            if dc == "status":
                return _run_tool(ctx, "display.status", {"sandbox_id": ns.sandbox_id}, compact)
            if dc == "screenshot":
                a = {"sandbox_id": ns.sandbox_id}
                if ns.name:
                    a["name"] = ns.name
                return _run_tool(ctx, "display.screenshot", a, compact)
            if dc == "click":
                return _run_tool(ctx, "display.click", {"sandbox_id": ns.sandbox_id, "x": ns.x, "y": ns.y, "button": ns.button}, compact)
            if dc == "type":
                return _run_tool(ctx, "display.type", {"sandbox_id": ns.sandbox_id, "text": ns.text}, compact)
            if dc == "key":
                return _run_tool(ctx, "display.key", {"sandbox_id": ns.sandbox_id, "keys": ns.keys}, compact)
            if dc == "windows":
                return _run_tool(ctx, "display.windows", {"sandbox_id": ns.sandbox_id}, compact)

        if cmd == "android":
            if ns.android_cmd == "screenshot":
                return _run_tool(ctx, "android.screenshot", {"sandbox_id": ns.sandbox_id}, compact)
            if ns.android_cmd == "input":
                a = {"sandbox_id": ns.sandbox_id, "action": ns.action}
                p = list(ns.params)
                if ns.action == "tap" and len(p) >= 2:
                    a["x"], a["y"] = int(p[0]), int(p[1])
                elif ns.action == "swipe" and len(p) >= 4:
                    a["x1"], a["y1"], a["x2"], a["y2"] = int(p[0]), int(p[1]), int(p[2]), int(p[3])
                    if len(p) >= 5:
                        a["duration_ms"] = int(p[4])
                elif ns.action == "text" and p:
                    a["text"] = " ".join(p)
                elif ns.action == "key" and p:
                    a["keycode"] = p[0]
                return _run_tool(ctx, "android.input", a, compact)

        if cmd == "events":
            a = {"limit": ns.limit, "since_id": ns.since_id}
            if ns.kind:
                a["kind"] = ns.kind
            if ns.sandbox:
                a["sandbox_id"] = ns.sandbox
            return _run_tool(ctx, "events.tail", a, compact)

        _emit({"ok": False, "error": {"code": "E_INVALID_INPUT", "message": f"unknown command: {cmd}"}}, compact)
        return 2
    except AisbError as exc:
        _emit({"ok": False, "error": exc.to_dict()}, compact)
        return 1
    except BrokenPipeError:
        return 0
    finally:
        ctx.close()


if __name__ == "__main__":
    sys.exit(main())


