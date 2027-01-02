"""Self-description: source tree, source reader, and the full AI manifest.

aisb is deliberately transparent to agents: the manifest lists every tool with
its JSON Schema and the exact file/line range where its handler lives, plus a
hashed outline of the whole repository.  ``read_source`` lets an agent inspect
any implementation or doc file (within the repository) instead of guessing.
"""
from __future__ import annotations

import ast
import hashlib
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import __version__
from ..core.errors import InvalidInput, NotFound
from ..core.util import now_iso

PACKAGE_ROOT = Path(__file__).resolve().parent.parent  # .../aisb
REPO_ROOT_PATH = PACKAGE_ROOT.parent  # repository root (or site-packages parent)
ALLOWED_TOP_DIRS = ("aisb", "docs", "examples", "scripts", "tests", "skills", "docker", ".github")
ALLOWED_ROOT_FILES = {"README.md", "README_EN.md", "LICENSE", "ARCHITECTURE.md", "AI_PROTOCOL.md", "SECURITY.md", "CONTRIBUTING.md", "ROADMAP.md", "CHANGELOG.md", "Makefile", "pyproject.toml", "requirements.txt", ".gitignore"}
ALLOWED_SUFFIXES = {".py", ".md", ".txt", ".toml", ".yml", ".yaml", ".sh", ".json", ".c", ".html", ".css", ".js"}
_SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache", "node_modules", "dist", "build", ".venv", "venv"}
_CACHE: Dict[Tuple[str, float, int], Dict[str, Any]] = {}


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_allowed(rel: str) -> bool:
    rel = rel.replace("\\", "/").lstrip("./")
    if not rel or ".." in rel.split("/"):
        return False
    top = rel.split("/", 1)[0]
    if "/" not in rel:
        return rel in ALLOWED_ROOT_FILES
    if top not in ALLOWED_TOP_DIRS:
        return False
    return Path(rel).suffix in ALLOWED_SUFFIXES


def iter_allowed_files() -> List[Path]:
    out: List[Path] = []
    if not REPO_ROOT_PATH.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT_PATH):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not (d.startswith(".") and d != ".github")]
        rel_dir = os.path.relpath(dirpath, str(REPO_ROOT_PATH)).replace(os.sep, "/")
        if rel_dir == ".":
            for fn in sorted(filenames):
                if _is_allowed(fn):
                    out.append(Path(dirpath) / fn)
            continue
        top = rel_dir.split("/", 1)[0]
        if top not in ALLOWED_TOP_DIRS:
            continue
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            rel = str(p.relative_to(REPO_ROOT_PATH)).replace(os.sep, "/")
            if _is_allowed(rel):
                out.append(p)
    # also package installed outside repo (wheel install): walk package dir
    if not out or not any(str(p).startswith(str(PACKAGE_ROOT)) for p in out):
        for dirpath, dirnames, filenames in os.walk(PACKAGE_ROOT):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            for fn in sorted(filenames):
                if fn.endswith(".py"):
                    out.append(Path(dirpath) / fn)
    return sorted(set(out))


def summarize_source(path: Path) -> Dict[str, Any]:
    st = path.stat()
    key = (str(path), st.st_mtime, st.st_size)
    cached = _CACHE.get(key)
    if cached:
        return cached
    rel = str(path.relative_to(REPO_ROOT_PATH)).replace(os.sep, "/") if str(path).startswith(str(REPO_ROOT_PATH)) else path.name
    info: Dict[str, Any] = {"path": rel, "size": st.st_size, "sha256": _sha(path), "language": _lang(path), "lines": 0, "summary": "", "symbols": []}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        info["lines"] = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        if path.suffix == ".py":
            tree = ast.parse(text)
            info["summary"] = (ast.get_docstring(tree) or "").strip().splitlines()[0][:200] if ast.get_docstring(tree) else ""
            syms: List[Dict[str, Any]] = []
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    syms.append({"name": node.name, "kind": "function", "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno)})
                elif isinstance(node, ast.ClassDef):
                    methods = [n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
                    syms.append({"name": node.name, "kind": "class", "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno), "methods": methods[:30]})
            info["symbols"] = syms
        elif path.suffix in (".md", ".markdown"):
            for line in text.splitlines():
                if line.startswith("#"):
                    info["summary"] = line.lstrip("#").strip()[:200]
                    break
    except Exception as exc:
        info["summary"] = f"(unparsed: {exc})"
    _CACHE[key] = info
    return info


def _lang(path: Path) -> str:
    return {".py": "python", ".md": "markdown", ".sh": "bash", ".yml": "yaml", ".yaml": "yaml", ".json": "json", ".toml": "toml", ".c": "c", ".html": "html", ".css": "css", ".js": "javascript", ".txt": "text"}.get(path.suffix, "text")


def source_tree(prefix: Optional[str] = None) -> List[Dict[str, Any]]:
    files = []
    for p in iter_allowed_files():
        item = summarize_source(p)
        if prefix and not item["path"].startswith(prefix):
            continue
        files.append(item)
    return files


def _normalize_rel(path: str) -> str:
    p = str(path or "").strip()
    if not p:
        raise InvalidInput("path is required")
    if os.path.isabs(p):
        try:
            p = os.path.relpath(os.path.realpath(p), str(REPO_ROOT_PATH))
        except Exception:
            raise InvalidInput("path must be inside the aisb repository")
    p = p.replace("\\", "/").lstrip("./")
    if ".." in p.split("/"):
        raise InvalidInput("path traversal is not allowed")
    if not _is_allowed(p):
        raise InvalidInput(
            f"path is not part of the exposed source tree: {p}",
            hint="Only aisb source, docs, examples, scripts, tests, skills, docker and CI files are readable. Call system.source_tree for the list.",
        )
    return p


def read_source(path: str, start: Optional[int] = None, end: Optional[int] = None, max_lines: int = 400) -> Dict[str, Any]:
    rel = _normalize_rel(path)
    full = (REPO_ROOT_PATH / rel).resolve()
    if not str(full).startswith(str(REPO_ROOT_PATH.resolve())) or not full.is_file():
        # fall back to package root (installed wheel layout)
        alt = (PACKAGE_ROOT / rel).resolve()
        if str(alt).startswith(str(PACKAGE_ROOT.resolve())) and alt.is_file():
            full = alt
        else:
            raise NotFound(f"source file not found: {rel}", hint="Call system.source_tree for available files.")
    text = full.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    max_lines = max(1, min(int(max_lines or 400), 2000))
    s = max(1, int(start or 1))
    if s > total:
        raise InvalidInput(f"start line {s} is beyond end of file ({total} lines)")
    e = int(end) if end else min(total, s + max_lines - 1)
    e = min(e, total, s + max_lines - 1)
    if e < s:
        raise InvalidInput("end must be >= start")
    content = "\n".join(lines[s - 1 : e])
    return {
        "path": rel, "start": s, "end": e, "total_lines": total, "truncated": e < total,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "language": _lang(full), "content": content,
        "next": ({"start": e + 1, "end": min(total, e + max_lines)} if e < total else None),
    }


def _runtime_matrix(ctx: Any) -> Dict[str, Any]:
    from ..runtimes import all_runtimes

    out = {}
    for rt in all_runtimes():
        out[rt.name] = rt.describe(ctx)
    return out


def _workflows() -> List[Dict[str, Any]]:
    return [
        {
            "goal": "Install and run a package the user pasted (base64 / file / URL)",
            "steps": [
                "system.info or system.doctor (if you do not know the host's backends)",
                "sandbox.list → reuse a sandbox of the right runtime, else sandbox.create {runtime: android|windows|linux|kylin|harmony}",
                "pkg.install_b64 {sandbox_id, data_b64, filename} (or pkg.install {sandbox_id, source})",
                "read data.runnable / data.hint; if runnable, pkg.launch {sandbox_id, name}",
                "for GUI apps: display.screenshot → decide → display.click / display.type / display.key → display.screenshot again",
            ],
            "notes": "pkg.install handles fresh install, upgrade, and refuses unsafe downgrades. runnable=false means the payload is stored+analyzed but the runtime lacks an execution backend; the hint says what to install.",
        },
        {
            "goal": "Upgrade / rollback / uninstall an app",
            "steps": [
                "pkg.upgrade {sandbox_id, name, source|data_b64} — older version is recorded automatically",
                "pkg.rollback {sandbox_id, name} — toggles to the recorded previous version",
                "pkg.uninstall {sandbox_id, name} — removes files and the package record",
            ],
        },
        {
            "goal": "Run Android apps on this Linux cloud host",
            "steps": [
                "system.doctor → look at runtimes.android.backends for an available backend (adb, emulator, waydroid, redroid, qemu)",
                "If only lite is available: follow the backend's hint (docs/ANDROID.md), then sandbox.create {runtime:'android', backend:'<name>'}",
                "pkg.install {sandbox_id, source:'app.apk'} → pkg.launch → android.screenshot / android.input",
            ],
            "notes": "lite mode still parses AndroidManifest.xml (package, version, permissions, SDK levels, ABIs, launcher activity, icon) so the AI can reason about the APK without executing it.",
        },
        {
            "goal": "Run Windows apps on this Linux cloud host",
            "steps": [
                "system.doctor → runtimes.windows.backends; wine available → sandbox.create {runtime:'windows', backend:'wine'}",
                "pkg.install {sandbox_id, source:'setup.exe'|'app.exe'|'app.msi'|base64}",
                "pkg.launch {sandbox_id, name} (GUI apps auto-start a virtual display) → display.screenshot/click/type/key",
            ],
            "notes": "Without Wine, backend lite stores + analyzes PE headers (x86/x64/arm64, GUI/console, .NET, installer heuristics) and returns runnable=false with the exact apt command in the hint.",
        },
        {
            "goal": "Run 纯血鸿蒙 (HarmonyOS NEXT) HAP apps",
            "steps": [
                "system.doctor → runtimes.harmony.backends: hdc (a HarmonyOS NEXT device/DevEco emulator reachable via hdc) or lite",
                "sandbox.create {runtime:'harmony', backend:'hdc', config:{hdc_serial:'<hdc list targets id>'}} — no public x86 emulator exists, so without a device use lite (stage + analysis)",
                "pkg.install {sandbox_id, source:'entry.hap'} → pkg.launch (hdc: aa start) → android.screenshot / android.input on the same sandbox",
            ],
            "notes": "lite mode parses module.json/pack.info ($string: label resolution, abilities, permissions, ABIs, icon) and returns runnable=false with a hint; it never pretends to execute. See docs/HARMONY.md.",
        },
        {
            "goal": "Run 银河麒麟 / openKylin RPM or ELF apps",
            "steps": [
                "system.doctor → runtimes.kylin.backends (rootfs with a Kylin rootfs, native host Linux userland, lite)",
                "sandbox.create {runtime:'kylin', backend:'rootfs', rootfs:'/path/to/kylin-rootfs'} (faithful Kylin userland) or omit backend for native",
                "pkg.install {sandbox_id, source:'app.rpm'} → pkg.launch {sandbox_id, name} (RPM payload is unpacked by the pure-Python reader; %post scripts are not run)",
            ],
            "notes": "kylin is a Linux userland runtime (glibc/systemd), not a VM: no Kylin kernel patches or UKUI desktop. config.rootfs_os records the detected PRETTY_NAME. See docs/KYLIN.md.",
        },
        {
            "goal": "Remember and recall across sessions",
            "steps": [
                "memory.put {content, tags, importance} when the user states a durable fact/preference",
                "memory.context {query, budget_tokens} at the start of a task, paste data.text into the prompt",
                "memory.search for targeted recall; memory.forget with ids when the user asks to forget",
            ],
            "notes": "Memories live outside sandboxes; deleting a sandbox never deletes memories. FTS5 trigram handles Chinese; hashing embeddings add fuzzy recall; results are fused with RRF.",
        },
        {
            "goal": "Inspect or extend aisb itself",
            "steps": [
                "system.manifest → tools[] with source pointers + source_map",
                "system.read_source {path, start, end} → read the actual handler or docs",
                "events.tail {kind:'pkg.'} → audit what happened",
            ],
        },
    ]


def build_manifest(ctx: Any, include_source_map: bool = True) -> Dict[str, Any]:
    from .tools import GROUP_TITLES, TOOLS

    tools = []
    for spec in TOOLS.values():
        pub = spec.to_public()
        pub["returns"] = spec.returns
        tools.append(pub)
    docs = []
    if (REPO_ROOT_PATH / "docs").is_dir():
        for p in sorted((REPO_ROOT_PATH / "docs").glob("*.md")):
            docs.append({"path": f"docs/{p.name}", "title": summarize_source(p)["summary"]})
    manifest: Dict[str, Any] = {
        "name": "aisb",
        "version": __version__,
        "description": "AI-native multi-OS sandbox: Linux host runs Linux, Windows (Wine/QEMU), Android (adb/emulator/waydroid/redroid/QEMU), 银河麒麟 (rootfs/native) and 纯血鸿蒙 (hdc) guests; every capability is exposed as a self-described tool.",
        "generated_at": now_iso(),
        "license": "MIT",
        "entrypoints": {
            "cli": "aisb <group> <command> (run `aisb --help`); JSON on stdout",
            "mcp": {"command": "aisb mcp", "transport": "stdio", "protocol": "2025-06-18", "tools": len(tools)},
            "http": {"base_url": f"http://{ctx.cfg.get('http_host', '127.0.0.1')}:{ctx.cfg.get('http_port', 8787)}", "call": "POST /ai/call {\"tool\": name, \"arguments\": {...}}", "manifest": "GET /ai/manifest", "openapi": "GET /openapi.json", "source": "GET /source/<path>?start=&end="},
            "python": "from aisb.app import AppContext; from aisb.api.tools import call_tool; call_tool(AppContext(), 'system.info', {})",
        },
        "envelope": {
            "success": {"ok": True, "tool": "name", "data": {}, "duration_ms": 12},
            "failure": {"ok": False, "tool": "name", "error": {"code": "E_*", "message": "...", "hint": "...", "retryable": False, "details": {}}, "duration_ms": 3},
            "notes": "Errors always carry a stable code and an actionable hint. Read data.hint on success too: non-runnable installs explain how to become runnable.",
        },
        "transport_call": {
            "mcp": "tools/call {name, arguments} → content[0].text is the JSON envelope; image-producing tools add content[{type:'image',data,mimeType}].",
            "http": "POST /ai/call with JSON {tool, arguments}; HTTP 200 even for tool-level errors (inspect ok), 400/403/404 only for malformed/unauthorized requests.",
            "cli": "aisb ... prints the same envelope or the data object; `--compact` prints one JSON line.",
        },
        "runtimes": _runtime_matrix(ctx),
        "tools": tools,
        "tools_count": len(tools),
        "groups": [{"name": k, "title": v, "tools": [s.name for s in TOOLS.values() if s.group == k]} for k, v in GROUP_TITLES.items()],
        "workflows": _workflows(),
        "limits": {
            "max_output_bytes": ctx.cfg.get("max_output_bytes", 262144),
            "default_timeout_s": ctx.cfg.get("default_timeout", 60),
            "max_timeout_s": ctx.cfg.get("max_timeout", 1800),
            "max_fs_read_bytes": 1 << 20,
            "max_package_bytes": ctx.cfg.get("max_package_bytes", 2 << 30),
            "memory_context_default_tokens": ctx.cfg.get("memory.default_budget_tokens", 1600),
        },
        "docs": docs,
        "source_reader": {"tool": "system.read_source", "tree_tool": "system.source_tree", "root": str(REPO_ROOT_PATH)},
    }
    if include_source_map:
        manifest["source_map"] = source_tree()
    return manifest
