"""Host networking gateway for sandboxes.

A Linux cloud host usually has working outbound networking while sandboxes
(Android Emulator guest, Wine, unprivileged processes) may not, or may need a
controlled path to the internet.  This module adds a zero-dependency networking
component built on the standard library:

* :class:`NetProxy` — local HTTP proxy (absolute-URI ``GET/POST/...`` and
  ``CONNECT`` tunnels) bound to ``127.0.0.1`` by default.  Supports a host
  allow-list and blocks private/loopback destinations unless explicitly allowed.
* :class:`NetManager` — owns the proxy, exposes ``net.proxy_start/stop/status``,
  host-side ``net.fetch`` (SSRF-guarded) and per-runtime endpoint hints so a
  sandbox knows how to reach services on the Linux cloud host.
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .core.errors import BackendError, InvalidInput

_ALLOWED_SCHEMES = ("http", "https")


def is_private_address(ip: str) -> bool:
    """True for loopback/private/link-local/multicast/reserved addresses."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def resolve_host(host: str, port: int = 0) -> List[str]:
    """Resolve a hostname to unique IP strings; raises OSError on failure."""
    infos = socket.getaddrinfo(host, port or None, type=socket.SOCK_STREAM)
    out: List[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in out:
            out.append(ip)
    return out


def host_allowed(
    host: str,
    *,
    allow_hosts: Iterable[str] = (),
    block_private: bool = True,
    port: int = 0,
) -> bool:
    """Apply the allow-list and the private-address policy to a target host."""
    host = (host or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return False
    patterns = [str(p).strip().lower().rstrip(".") for p in allow_hosts if str(p).strip()]
    if patterns and "*" not in patterns:
        matched = False
        for pat in patterns:
            bare = pat.lstrip("*.")
            if host == bare or host.endswith("." + bare):
                matched = True
                break
        if not matched:
            return False
    if block_private:
        if host in ("localhost", "localhost.localdomain"):
            return False
        try:
            ips = resolve_host(host, port)
        except OSError:
            return False
        if not ips or any(is_private_address(ip) for ip in ips):
            return False
    return True


class NetProxy:
    """Small threaded HTTP proxy (HTTP + HTTPS CONNECT) with host filtering."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        allow_hosts: Optional[Iterable[str]] = None,
        block_private: bool = True,
        max_body_bytes: int = 8 * 1024 * 1024,
        timeout: float = 20.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.allow_hosts = list(allow_hosts or [])
        self.block_private = bool(block_private)
        self.max_body_bytes = int(max_body_bytes)
        self.timeout = float(timeout)
        self.stats: Dict[str, int] = {"requests": 0, "tunnels": 0, "denied": 0, "errors": 0, "bytes_out": 0, "bytes_in": 0}
        self._srv: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._started_at: Optional[float] = None

    # ---- lifecycle -------------------------------------------------------
    def start(self, *, host: Optional[str] = None, port: Optional[int] = None, allow_hosts: Optional[Iterable[str]] = None, block_private: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            if host is not None:
                self.host = host
            if allow_hosts is not None:
                self.allow_hosts = list(allow_hosts)
            if block_private is not None:
                self.block_private = bool(block_private)
            if self._srv is not None:
                return self.status()
            bind_port = int(self.port if port is None else port)
            proxy = self

            class Handler(_ProxyHandler):
                proxy_ref = proxy

            srv = ThreadingHTTPServer((self.host, bind_port), Handler)
            srv.daemon_threads = True
            self.port = int(srv.server_address[1])
            self._srv = srv
            self._started_at = time.time()
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, name="aisb-net-proxy", daemon=True)
            t.start()
            self._thread = t
            return self.status()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            srv, self._srv = self._srv, None
            t, self._thread = self._thread, None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if t is not None and t.is_alive():
            t.join(timeout=2)
        return self.status()

    @property
    def running(self) -> bool:
        return self._srv is not None

    @property
    def url(self) -> Optional[str]:
        if not self.running:
            return None
        h = self.host
        if h in ("0.0.0.0", "::", ""):
            h = "127.0.0.1"
        return f"http://{h}:{self.port}"

    def env(self) -> Dict[str, str]:
        url = self.url
        if not url:
            return {}
        no_proxy = "localhost,127.0.0.1,::1,10.0.2.2"
        return {
            "HTTP_PROXY": url,
            "HTTPS_PROXY": url,
            "ALL_PROXY": url,
            "http_proxy": url,
            "https_proxy": url,
            "all_proxy": url,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        }

    def status(self) -> Dict[str, Any]:
        return {
            "running": self.running,
            "host": self.host,
            "port": self.port if self.running else None,
            "url": self.url,
            "allow_hosts": list(self.allow_hosts),
            "block_private": self.block_private,
            "stats": dict(self.stats),
            "started_at": self._started_at,
        }


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aisb-net-proxy/1.0"
    proxy_ref: Optional[NetProxy] = None

    # keep proxy logs quiet (the audit log lives in AISB events)
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        return

    def _proxy(self) -> NetProxy:
        return self.proxy_ref  # type: ignore[return-value]

    def _deny(self, target: str) -> None:
        self._proxy().stats["denied"] += 1
        body = json.dumps({"ok": False, "error": "target host is not allowed by proxy policy", "target": target}).encode()
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(body)

    # ---- CONNECT tunnels -------------------------------------------------
    def do_CONNECT(self) -> None:  # noqa: N802
        proxy = self._proxy()
        target = self.path
        if ":" in target:
            host, _, port_s = target.rpartition(":")
            try:
                port = int(port_s)
            except ValueError:
                port = 443
        else:
            host, port = target, 443
        host = host.strip("[]")
        if not host_allowed(host, allow_hosts=proxy.allow_hosts, block_private=proxy.block_private, port=port):
            self._deny(target)
            return
        try:
            upstream = socket.create_connection((host, port), timeout=proxy.timeout)
        except OSError as exc:
            proxy.stats["errors"] += 1
            self.send_error(502, f"tunnel failed: {exc}")
            return
        proxy.stats["tunnels"] += 1
        self.send_response(200, "Connection Established")
        self.send_header("Proxy-Agent", self.server_version)
        self.end_headers()
        client = self.connection
        try:
            sockets = [client, upstream]
            last = time.time()
            while True:
                r, _, _ = select.select(sockets, [], [], 1.0)
                if not r:
                    if time.time() - last > 120:
                        break
                    continue
                last = time.time()
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    other = upstream if s is client else client
                    other.sendall(data)
                    if s is client:
                        proxy.stats["bytes_in"] += len(data)
                    else:
                        proxy.stats["bytes_out"] += len(data)
        except OSError:
            pass
        finally:
            try:
                upstream.close()
            except OSError:
                pass
            self.close_connection = True

    # ---- plain HTTP proxy requests --------------------------------------
    def _proxy_http(self) -> None:
        proxy = self._proxy()
        proxy.stats["requests"] += 1
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.scheme and parsed.scheme not in _ALLOWED_SCHEMES:
            self.send_error(400, "only http/https URLs are supported")
            return
        if not parsed.scheme:
            host_hdr = self.headers.get("Host", "")
            if not host_hdr:
                self.send_error(400, "missing absolute URL")
                return
            parsed = urllib.parse.urlsplit(f"http://{host_hdr}{self.path}")
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host_allowed(host, allow_hosts=proxy.allow_hosts, block_private=proxy.block_private, port=port):
            self._deny(host)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None
        if body and len(body) > proxy.max_body_bytes:
            self.send_error(413, "request body too large")
            return
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        skip = {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "transfer-encoding", "upgrade"}
        headers = {k: v for k, v in self.headers.items() if k.lower() not in skip and not k.lower().startswith("proxy-")}
        conn: Optional[http.client.HTTPConnection] = None
        try:
            if parsed.scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=proxy.timeout, context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, port, timeout=proxy.timeout)
            conn.request(self.command, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(proxy.max_body_bytes + 1)
            truncated = len(data) > proxy.max_body_bytes
            if truncated:
                data = data[: proxy.max_body_bytes]
            proxy.stats["bytes_out"] += len(data)
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Aisb-Proxy-Truncated", "1" if truncated else "0")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except Exception as exc:  # noqa: BLE001
            proxy.stats["errors"] += 1
            try:
                self.send_error(502, f"upstream request failed: {exc}")
            except Exception:
                pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            self.close_connection = True

    do_GET = _proxy_http  # type: ignore[assignment]
    do_POST = _proxy_http  # type: ignore[assignment]
    do_PUT = _proxy_http  # type: ignore[assignment]
    do_PATCH = _proxy_http  # type: ignore[assignment]
    do_DELETE = _proxy_http  # type: ignore[assignment]
    do_HEAD = _proxy_http  # type: ignore[assignment]
    do_OPTIONS = _proxy_http  # type: ignore[assignment]


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, validator) -> None:
        super().__init__()
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._validator(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class NetManager:
    """Networking services exposed as ``net.*`` tools."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        ncfg = ctx.cfg.get("network") or {}
        self.proxy = NetProxy(
            host=str(ncfg.get("proxy_bind") or "127.0.0.1"),
            port=int(ncfg.get("proxy_port") or 0),
            allow_hosts=ncfg.get("proxy_allow_hosts") or [],
            block_private=bool(ncfg.get("proxy_block_private", True)),
        )

    @property
    def proxy_running(self) -> bool:
        return self.proxy.running

    def proxy_start(self, *, host: Optional[str] = None, port: Optional[int] = None, allow_hosts: Optional[Iterable[str]] = None, block_private: Optional[bool] = None) -> Dict[str, Any]:
        ncfg = self.ctx.cfg.get("network") or {}
        st = self.proxy.start(
            host=host or str(ncfg.get("proxy_bind") or "127.0.0.1"),
            port=(int(ncfg.get("proxy_port") or 0) if port is None else int(port)),
            allow_hosts=allow_hosts if allow_hosts is not None else (ncfg.get("proxy_allow_hosts") or []),
            block_private=block_private if block_private is not None else bool(ncfg.get("proxy_block_private", True)),
        )
        st["env"] = self.proxy.env()
        return st

    def proxy_stop(self) -> Dict[str, Any]:
        return self.proxy.stop()

    # ---- host-side fetch -------------------------------------------------
    def _validate_url(self, url: str, *, allow_private: bool) -> urllib.parse.SplitResult:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in _ALLOWED_SCHEMES or not parts.hostname:
            raise InvalidInput("net.fetch supports only absolute http:// or https:// URLs")
        if not allow_private:
            if not host_allowed(parts.hostname, block_private=True, port=parts.port or 0):
                raise InvalidInput(
                    f"refusing to fetch private/loopback address: {parts.hostname}",
                    code="E_POLICY_DENIED",
                    hint="Pass allow_private=true to reach hosts on the local network (e.g. services on this Linux cloud host).",
                )
        return parts

    def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        body: Optional[str] = None,
        body_b64: Optional[str] = None,
        timeout: float = 20.0,
        max_bytes: Optional[int] = None,
        allow_private: Optional[bool] = None,
    ) -> Dict[str, Any]:
        ncfg = self.ctx.cfg.get("network") or {}
        if allow_private is None:
            allow_private = bool(ncfg.get("fetch_allow_private", False))
        limit = int(max_bytes if max_bytes is not None else (ncfg.get("fetch_max_bytes") or 1048576))
        limit = max(256, min(limit, 8 * 1024 * 1024))
        method = (method or "GET").upper()
        self._validate_url(url, allow_private=allow_private)
        data: Optional[bytes] = None
        if body_b64:
            try:
                data = base64.b64decode(body_b64)
            except Exception as exc:  # noqa: BLE001
                raise InvalidInput(f"body_b64 is not valid base64: {exc}") from exc
        elif body is not None:
            data = body.encode("utf-8")
        req_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        req_headers.setdefault("User-Agent", "aisb-net-fetch/1.0")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)

        def validator(candidate: str) -> None:
            self._validate_url(candidate, allow_private=allow_private)

        opener = urllib.request.build_opener(_GuardedRedirect(validator))
        started = time.time()
        try:
            with opener.open(req, timeout=float(timeout)) as resp:
                raw = resp.read(limit + 1)
                status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                resp_headers = {k: v for k, v in resp.headers.items()}
                final_url = resp.geturl()
        except urllib.error.HTTPError as exc:
            raw = exc.read(limit + 1) if hasattr(exc, "read") else b""
            status = int(exc.code)
            resp_headers = {k: v for k, v in (exc.headers or {}).items()}
            final_url = getattr(exc, "url", url)
            err_body = raw[:limit]
            return {
                "ok": False,
                "url": url,
                "final_url": final_url,
                "status": status,
                "headers": resp_headers,
                "bytes": len(err_body),
                "truncated": len(raw) > limit,
                "elapsed_ms": int((time.time() - started) * 1000),
                "text": err_body.decode("utf-8", "replace")[:limit],
                "error": f"HTTP {status}",
            }
        except urllib.error.URLError as exc:
            raise BackendError(
                f"fetch failed: {exc.reason}",
                hint="Check outbound connectivity of this Linux cloud host (DNS, proxy env vars) or pass allow_private=true for local services.",
            ) from exc
        except socket.timeout as exc:
            raise BackendError(f"fetch timed out after {timeout}s", hint="Increase timeout or check connectivity.") from exc
        elapsed = int((time.time() - started) * 1000)
        truncated = len(raw) > limit
        if truncated:
            raw = raw[:limit]
        ctype = resp_headers.get("Content-Type") or resp_headers.get("content-type") or ""
        is_text = any(t in ctype.lower() for t in ("text/", "json", "xml", "javascript", "x-www-form-urlencoded")) or not ctype
        out: Dict[str, Any] = {
            "ok": 200 <= status < 400,
            "url": url,
            "final_url": final_url,
            "status": status,
            "headers": resp_headers,
            "content_type": ctype,
            "bytes": len(raw),
            "truncated": truncated,
            "elapsed_ms": elapsed,
        }
        if is_text:
            out["text"] = raw.decode("utf-8", "replace")
        else:
            out["body_b64"] = base64.b64encode(raw).decode("ascii")
        return out

    # ---- status / endpoint hints ----------------------------------------
    def status(self) -> Dict[str, Any]:
        from .core.hostinfo import host_info

        info = host_info()
        return {
            "host": info,
            "proxy": self.proxy.status(),
            "proxy_env": self.proxy.env(),
            "endpoints": {
                "linux_native": "127.0.0.1 — shares the host network namespace",
                "windows_wine": "127.0.0.1 — Wine uses the host network stack directly",
                "android_emulator": "10.0.2.2 — Android Emulator alias for host loopback; 10.0.2.3 = host DNS",
                "android_adb": "run `adb reverse tcp:<port> tcp:<port>` or use the host LAN IP",
                "containers": "host LAN IP or host.docker.internal",
                "hostname": info.get("hostname"),
            },
        }
