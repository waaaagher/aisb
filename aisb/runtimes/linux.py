"""Linux runtime: real process/namespace isolation, chroot rootfs, or Docker.

Backends
--------
``native``  host root filesystem + unprivileged namespaces (pid/ipc/uts/net).
            Fast, always available on Linux; filesystem is scoped by
            convention (cwd is the sandbox workspace) rather than chroot.
``rootfs``  full chroot into a per-sandbox root filesystem with bind-mounted
            ``/workspace``, private ``/proc`` and tmpfs ``/tmp``.  Strongest
            filesystem jail; needs a rootfs directory (Alpine/busybox/Debian).
``docker``  persistent container with the workspace bind-mounted; requires a
            reachable Docker daemon and an image (pulled on first use).
"""
from __future__ import annotations

import functools
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..core.budget import nice_prefix, thread_env
from ..core.errors import BackendError, InvalidInput, NotFound, RuntimeUnavailable
from ..core.util import gen_id, safe_join
from .base import BaseRuntime
from .proc import default_env, run_process

DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _budget_env(ctx: Any, env: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Thread caps from the small-host budget; user-supplied env always wins."""
    merged: Dict[str, str] = {}
    for k, v in thread_env(ctx).items():
        merged[str(k)] = str(v)
    if env:
        merged.update(env)
    return merged


@functools.lru_cache(maxsize=16)
def _unshare_ok(flags: Tuple[str, ...]) -> bool:
    exe = shutil.which("unshare")
    if not exe:
        return False
    try:
        r = subprocess.run([exe, *flags, "--", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6)
        return r.returncode == 0
    except Exception:
        return False


@functools.lru_cache(maxsize=4)
def _docker_ok() -> Tuple[bool, str]:
    exe = shutil.which("docker")
    if not exe:
        return False, "docker CLI not installed"
    try:
        r = subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=5, text=True)
        if r.returncode == 0:
            return True, r.stdout.strip()
        return False, (r.stderr or "daemon unreachable").strip()[:160]
    except Exception as exc:
        return False, str(exc)[:160]


class LinuxRuntime(BaseRuntime):
    name = "linux"
    formats = {"deb", "elf", "appimage", "tar.gz", "tar.xz", "zip", "sh"}
    description = "Linux workspace sandbox with namespace isolation, optional chroot rootfs or Docker container"

    # ---- probing ---------------------------------------------------------
    def backends(self, ctx: Any) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        native_ok = shutil.which("sh") is not None and os.name == "posix"
        iso = []
        if native_ok and ctx.cfg.get("isolate", True):
            if _unshare_ok(("--pid", "--fork", "--ipc", "--uts")):
                iso.append("pid")
                if _unshare_ok(("--pid", "--fork", "--ipc", "--uts", "--net")):
                    iso.append("net")
        out.append(
            {
                "name": "native",
                "available": native_ok,
                "version": "unshare" if "pid" in iso else "plain",
                "isolation": iso,
                "detail": "namespaces: " + (",".join(iso) if iso else "none (fallback to plain subprocess)"),
                "hint": None if native_ok else "Linux host with /bin/sh is required",
            }
        )
        if native_ok and ctx.cfg.get("isolate", True) and "pid" not in iso and not out[-1]["hint"]:
            out[-1]["hint"] = (
                "unshare cannot create namespaces here (on Ubuntu 24.04 AppArmor restricts unprivileged user namespaces); "
                "plain-subprocess mode is used and network=false requests are refused. Allow user namespaces "
                "(e.g. `sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` as root) for pid/net isolation."
            )
        out.append(
            {
                "name": "rootfs",
                "available": native_ok and _unshare_ok(("--mount", "--pid", "--fork")),
                "version": "chroot",
                "detail": "chroot into <sandbox>/rootfs; provide a rootfs via sandbox config or `--rootfs`",
                "hint": "Build a rootfs (`scripts/make_rootfs.sh` installs busybox-static or Alpine) and create the sandbox with backend=rootfs.",
            }
        )
        dok, dver = _docker_ok()
        out.append(
            {
                "name": "docker",
                "available": dok,
                "version": dver,
                "detail": "persistent container per sandbox (experimental; needs a pullable image)",
                "hint": "Start a Docker daemon and make sure the configured image can be pulled.",
            }
        )
        return out

    def default_backend(self, ctx: Any) -> str:
        return "native"

    # ---- lifecycle -------------------------------------------------------
    def prepare(self, ctx: Any, sb: Dict[str, Any]) -> None:
        backend = sb["backend"]
        if backend == "rootfs":
            rootfs = sb["config"].get("rootfs")
            if not rootfs:
                raise InvalidInput("rootfs backend requires config.rootfs", hint="Pass --rootfs /path/to/rootfs (see scripts/make_rootfs.sh).")
            if not Path(rootfs, "bin", "sh").exists() and not Path(rootfs, "bin", "busybox").exists():
                raise InvalidInput(f"rootfs has no /bin/sh: {rootfs}", hint="The rootfs must contain /bin/sh (e.g. busybox-static or Alpine minirootfs).")
        elif backend == "docker":
            self._ensure_container(ctx, sb)

    def cleanup(self, ctx: Any, sb: Dict[str, Any]) -> None:
        if sb["backend"] == "docker":
            name = f"aisb_{sb['id']}"
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)

    # ---- exec ------------------------------------------------------------
    def exec_command(
        self,
        ctx: Any,
        sb: Dict[str, Any],
        cmd: Any,
        *,
        shell: bool = True,
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        stdin: Optional[bytes] = None,
        network: Optional[bool] = None,
    ) -> Dict[str, Any]:
        backend = sb["backend"]
        if backend == "native":
            return self._exec_native(ctx, sb, cmd, shell=shell, cwd=cwd, env=env, timeout=timeout, stdin=stdin, network=network)
        if backend == "rootfs":
            return self._exec_rootfs(ctx, sb, cmd, shell=shell, cwd=cwd, env=env, timeout=timeout, stdin=stdin, network=network)
        if backend == "docker":
            return self._exec_docker(ctx, sb, cmd, shell=shell, cwd=cwd, env=env, timeout=timeout, stdin=stdin, network=network)
        raise RuntimeUnavailable(f"unknown linux backend: {backend}")

    def _timeout(self, ctx: Any, timeout: Optional[float]) -> float:
        t = float(timeout if timeout is not None else ctx.cfg.get("default_timeout", 60))
        if t <= 0:
            raise InvalidInput("timeout must be > 0")
        return min(t, float(ctx.cfg.get("max_timeout", 1800)))

    def _exec_native(self, ctx, sb, cmd, *, shell, cwd, env, timeout, stdin, network) -> Dict[str, Any]:
        base = ctx.paths(sb["id"])
        ws = str(base["workspace"])
        workdir = safe_join(ws, cwd or "")
        if not workdir.exists():
            raise NotFound(f"cwd does not exist in sandbox: {cwd}")
        net = sb["config"].get("network", True) if network is None else network
        timeout = self._timeout(ctx, timeout)
        run_env = default_env(str(base["home"]), str(base["tmp"]), sb["id"], "linux", _budget_env(ctx, env))
        if isinstance(cmd, (list, tuple)):
            script_argv = ["sh", "-c", 'exec "$@"', "sh", *[str(c) for c in cmd]]
            inner_desc = shlex.join([str(c) for c in cmd])
        else:
            script_argv = ["sh", "-c", str(cmd)]
            inner_desc = str(cmd)
        isolation: List[str] = []
        prefix: List[str] = []
        if ctx.cfg.get("isolate", True):
            flags: List[str] = []
            if _unshare_ok(("--pid", "--fork", "--ipc", "--uts")):
                flags += ["--pid", "--fork", "--ipc", "--uts"]
                isolation += ["pid", "ipc", "uts"]
                if not net and _unshare_ok(("--pid", "--fork", "--ipc", "--uts", "--net")):
                    flags += ["--net"]
                    isolation.append("net")
            if flags:
                prefix = ["unshare", *flags, "--"]
        if not net and "net" not in isolation:
            raise BackendError(
                "network isolation was requested (network=false) but this host cannot create a network namespace (`unshare --net` failed)",
                hint="Unprivileged user namespaces are restricted on this host (Ubuntu 24.04 AppArmor blocks them by default). Allow them as root (`sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`), or run the command with network=true.",
            )
        argv = [*nice_prefix(ctx), *prefix, *script_argv]
        try:
            res = run_process(
                argv,
                env=run_env,
                cwd=str(workdir),
                timeout=timeout,
                stdin=stdin,
                max_output=int(ctx.cfg.get("max_output_bytes", 262144)),
                log_dir=str(ctx.cfg.logs_dir / "exec"),
                log_prefix=sb["id"],
            )
        except FileNotFoundError as exc:
            raise BackendError(f"failed to launch command: {exc}", hint="Check that /bin/sh and unshare exist on the host.") from exc
        return {
            "ok": res["exit_code"] == 0 and not res["timed_out"],
            **res,
            "sandbox_id": sb["id"],
            "runtime": "linux",
            "backend": "native",
            "isolation": isolation,
            "cwd": str(cwd or "."),
            "command": inner_desc,
        }

    def _exec_rootfs(self, ctx, sb, cmd, *, shell, cwd, env, timeout, stdin, network) -> Dict[str, Any]:
        base = ctx.paths(sb["id"])
        rootfs = str(sb["config"].get("rootfs") or base["rootfs"])
        if not Path(rootfs).is_dir():
            raise BackendError(f"rootfs directory missing: {rootfs}")
        ws = str(base["workspace"])
        rel_cwd = "/workspace" + (("/" + str(cwd).lstrip("/")) if cwd else "")
        net = sb["config"].get("network", True) if network is None else network
        timeout = self._timeout(ctx, timeout)
        extra = _budget_env(ctx, env)

        if isinstance(cmd, (list, tuple)):
            inner_script = "exec " + shlex.join([str(c) for c in cmd])
            inner_desc = shlex.join([str(c) for c in cmd])
        else:
            inner_script = str(cmd)
            inner_desc = str(cmd)

        env_parts = [
            "env",
            "-i",
            f"PATH={DEFAULT_PATH}",
            "HOME=/root",
            "TMPDIR=/tmp",
            "TMP=/tmp",
            "LANG=C.UTF-8",
            "LC_ALL=C.UTF-8",
            "TERM=dumb",
            f"AISB_SANDBOX={sb['id']}",
            "AISB_RUNTIME=linux",
            f"AISB_INNER={inner_script}",
            f"AISB_CWD={rel_cwd}",
        ]
        for k, v in extra.items():
            if isinstance(k, str) and k.replace("_", "").isalnum() and k not in ("AISB_INNER", "AISB_CWD", "LD_PRELOAD", "LD_LIBRARY_PATH"):
                env_parts.append(f"{k}={v}")

        mount_part = (
            "mount --make-rprivate / 2>/dev/null || true; "
            f"mkdir -p {shlex.quote(rootfs + '/proc')} {shlex.quote(rootfs + '/tmp')} {shlex.quote(rootfs + '/workspace')} {shlex.quote(rootfs + '/dev')}; "
            f"mount --bind {shlex.quote(rootfs)} {shlex.quote(rootfs)}; "
            f"mount -t proc proc {shlex.quote(rootfs + '/proc')}; "
            f"mount -t tmpfs tmpfs {shlex.quote(rootfs + '/tmp')}; "
            f"mount --bind {shlex.quote(ws)} {shlex.quote(rootfs + '/workspace')}; "
        )
        for dev in ("null", "zero", "random", "urandom"):
            host_dev = f"/dev/{dev}"
            target = f"{rootfs}/dev/{dev}"
            if os.path.exists(host_dev):
                mount_part += f"touch {shlex.quote(target)} 2>/dev/null || true; mount --bind {shlex.quote(host_dev)} {shlex.quote(target)} 2>/dev/null || true; "
        chroot_cmd = (
            "exec " + " ".join(shlex.quote(p) for p in env_parts)
            + f" chroot {shlex.quote(rootfs)} /bin/sh -c "
            + shlex.quote('cd "$AISB_CWD" 2>/dev/null || cd /workspace; exec /bin/sh -c "$AISB_INNER"')
        )
        outer = mount_part + chroot_cmd
        flags: List[str] = ["--mount", "--pid", "--fork", "--ipc", "--uts"]
        isolation = ["mount", "pid", "ipc", "uts", "chroot"]
        if not net:
            flags.append("--net")
            isolation.append("net")
        argv = [*nice_prefix(ctx), "unshare", *flags, "--", "sh", "-c", outer]
        res = run_process(
            argv,
            env={"PATH": os.environ.get("PATH", DEFAULT_PATH)},
            cwd=str(ws),
            timeout=timeout,
            stdin=stdin,
            max_output=int(ctx.cfg.get("max_output_bytes", 262144)),
            log_dir=str(ctx.cfg.logs_dir / "exec"),
            log_prefix=sb["id"],
        )
        return {
            "ok": res["exit_code"] == 0 and not res["timed_out"],
            **res,
            "sandbox_id": sb["id"],
            "runtime": "linux",
            "backend": "rootfs",
            "isolation": isolation,
            "rootfs": rootfs,
            "cwd": rel_cwd,
            "command": inner_desc,
        }

    # ---- docker ----------------------------------------------------------
    def _image(self, ctx: Any) -> str:
        return str(ctx.cfg.get("docker_image", "debian:bookworm-slim"))

    def _ensure_container(self, ctx: Any, sb: Dict[str, Any]) -> str:
        ok, detail = _docker_ok()
        if not ok:
            raise RuntimeUnavailable(f"Docker backend unavailable: {detail}", hint="Start the Docker daemon or use backend=native/rootfs.")
        name = f"aisb_{sb['id']}"
        r = subprocess.run(["docker", "inspect", "-f", "{{.Id}}", name], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            if subprocess.run(["docker", "start", name], capture_output=True, timeout=30).returncode != 0:
                raise BackendError("failed to start docker container")
            return name
        image = self._image(ctx)
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=15).returncode != 0:
            pull = subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=600)
            if pull.returncode != 0:
                raise BackendError(f"cannot pull image {image}: {pull.stderr[-300:]}", hint="Pre-pull the image or pick another docker_image in config.")
        base = ctx.paths(sb["id"])
        net = "bridge" if sb["config"].get("network", True) else "none"
        r = subprocess.run(
            [
                "docker", "create", "--name", name, "--network", net,
                "-v", f"{base['workspace']}:/workspace", "-v", f"{base['base']}:/aisb",
                "-w", "/workspace", image, "sleep", "infinity",
            ],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            raise BackendError(f"docker create failed: {r.stderr[-300:]}")
        subprocess.run(["docker", "start", name], capture_output=True, timeout=30)
        return name

    def _exec_docker(self, ctx, sb, cmd, *, shell, cwd, env, timeout, stdin, network) -> Dict[str, Any]:
        name = self._ensure_container(ctx, sb)
        timeout = self._timeout(ctx, timeout)
        if not network and sb["config"].get("network", True):
            ctx.events.emit("runtime.note", tool="sandbox.exec", sandbox_id=sb["id"], summary="docker network toggle requires container recreation; using container default network")
        docker_cmd: List[str] = [*nice_prefix(ctx), "docker", "exec", "-i"]
        for k, v in _budget_env(ctx, env).items():
            if isinstance(k, str) and k.replace("_", "").isalnum():
                docker_cmd += ["-e", f"{k}={v}"]
        workdir = "/workspace" + (("/" + str(cwd).lstrip("/")) if cwd else "")
        docker_cmd += ["-w", workdir, name, "sh", "-c", cmd if isinstance(cmd, str) else shlex.join([str(c) for c in cmd])]
        res = run_process(
            docker_cmd, env={"PATH": os.environ.get("PATH", DEFAULT_PATH)}, timeout=timeout, stdin=stdin,
            max_output=int(ctx.cfg.get("max_output_bytes", 262144)), log_dir=str(ctx.cfg.logs_dir / "exec"), log_prefix=sb["id"],
        )
        return {
            "ok": res["exit_code"] == 0 and not res["timed_out"],
            **res,
            "sandbox_id": sb["id"], "runtime": "linux", "backend": "docker",
            "isolation": ["container"], "cwd": workdir, "command": str(cmd) if isinstance(cmd, str) else shlex.join(cmd),
        }

    # ---- packages --------------------------------------------------------
    @staticmethod
    def _install_root(sb: Dict[str, Any], base: Dict[str, Path]) -> Path:
        """Where package payloads live: the chroot itself for rootfs, else <base>/root."""
        if sb["backend"] == "rootfs":
            return Path(sb["config"].get("rootfs") or base["rootfs"])
        return Path(base["root"])

    def install(self, ctx, sb, pkg, blob_path, filename) -> Dict[str, Any]:
        fmt = pkg["format"]
        base = ctx.paths(sb["id"])
        backend = sb["backend"]
        meta = pkg.get("meta") or {}
        if fmt == "deb":
            if backend == "docker":
                return self._install_deb_docker(ctx, sb, pkg, blob_path, filename)
            root = self._install_root(sb, base)
            root.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["dpkg-deb", "-x", blob_path, str(root)], capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                raise BackendError(f"dpkg-deb -x failed: {r.stderr[-400:]}")
            entry_rel = meta.get("entry")
            entry = None
            if entry_rel:
                cand = root / entry_rel.lstrip("/")
                if cand.exists():
                    entry = "/" + str(entry_rel).lstrip("/")
            return {"install_path": "root:" + str(entry_rel or ""), "entry": entry, "entry_type": "deb", "runnable": bool(entry), "meta": {"files_count": len(meta.get("files") or [])}}
        if fmt in ("elf", "appimage"):
            dest_dir = self._install_root(sb, base) / "opt" / "aisb" / pkg["name"]
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / (filename or pkg["name"])
            shutil.copy2(blob_path, dest)
            os.chmod(dest, 0o755)
            rel = "/opt/aisb/%s/%s" % (pkg["name"], dest.name)
            if backend == "docker":
                self._docker_cp(ctx, sb, dest_dir, "/opt/aisb/" + pkg["name"])
            return {"install_path": rel, "entry": rel, "entry_type": "elf", "runnable": True, "meta": {"blob": blob_path}}
        if fmt in ("tar.gz", "tar.xz", "zip"):
            dest_dir = self._install_root(sb, base) / "opt" / "aisb" / pkg["name"]
            dest_dir.mkdir(parents=True, exist_ok=True)
            _safe_extract(blob_path, fmt, str(dest_dir))
            entry_rel = _guess_entry(dest_dir, pkg.get("entry"))
            rel = ("/opt/aisb/%s/%s" % (pkg["name"], entry_rel)) if entry_rel else ("/opt/aisb/%s" % pkg["name"])
            if backend == "docker":
                self._docker_cp(ctx, sb, dest_dir, "/opt/aisb/" + pkg["name"])
            return {"install_path": rel, "entry": rel if entry_rel else None, "entry_type": "tar", "runnable": bool(entry_rel), "meta": {}}
        if fmt == "sh":
            dest_dir = self._install_root(sb, base) / "opt" / "aisb" / pkg["name"]
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / (filename or (pkg["name"] + ".sh"))
            shutil.copy2(blob_path, dest)
            os.chmod(dest, 0o755)
            rel = "/opt/aisb/%s/%s" % (pkg["name"], dest.name)
            if backend == "docker":
                self._docker_cp(ctx, sb, dest_dir, "/opt/aisb/" + pkg["name"])
            return {"install_path": rel, "entry": rel, "entry_type": "script", "runnable": True, "meta": {}}
        raise RuntimeUnavailable(f"format {fmt} is not installable on linux", hint="Supported: deb, elf, appimage, tar.gz, tar.xz, zip, sh")

    def _docker_cp(self, ctx, sb, src_dir: Path, dest_in_container: str) -> None:
        name = self._ensure_container(ctx, sb)
        subprocess.run(["docker", "exec", name, "mkdir", "-p", dest_in_container], capture_output=True, timeout=30)
        r = subprocess.run(["docker", "cp", str(src_dir) + "/.", f"{name}:{dest_in_container}"], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise BackendError(f"docker cp failed: {r.stderr[-300:]}")

    def _install_deb_docker(self, ctx, sb, pkg, blob_path, filename) -> Dict[str, Any]:
        name = self._ensure_container(ctx, sb)
        base = ctx.paths(sb["id"])
        imp = Path(base["base"]) / "import"
        imp.mkdir(exist_ok=True)
        dest = imp / (filename or "package.deb")
        shutil.copy2(blob_path, dest)
        r = subprocess.run(["docker", "exec", name, "sh", "-c", f"DEBIAN_FRONTEND=noninteractive dpkg -i /aisb/import/{shlex.quote(dest.name)} || (apt-get update -qq && apt-get install -f -y -qq)"], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise BackendError(f"dpkg -i in container failed: {r.stderr[-400:]}")
        entry = pkg.get("entry") or (pkg.get("meta") or {}).get("entry")
        return {"install_path": "docker:" + str(entry or ""), "entry": entry, "entry_type": "deb", "runnable": bool(entry), "meta": {"container": name}}

    def launch(self, ctx, sb, pkg, args=None, *, wait=True, timeout=None, new_session=False) -> Dict[str, Any]:
        entry = pkg.get("entry")
        if not entry:
            raise InvalidInput(f"package {pkg['name']} has no launch entry", hint="Install a package with a detectable binary or pass an explicit entry.")
        argv = [entry, *(args or [])]
        if sb["backend"] == "docker":
            name = self._ensure_container(ctx, sb)
            c = ["docker", "exec", "-i", name, *argv]
            if wait is False:
                proc = subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return {"ok": True, "pid": proc.pid, "detached": True, "sandbox_id": sb["id"], "backend": "docker"}
            res = run_process(c, env={"PATH": os.environ.get("PATH", DEFAULT_PATH)}, timeout=self._timeout(ctx, timeout), max_output=int(ctx.cfg.get("max_output_bytes", 262144)), log_dir=str(ctx.cfg.logs_dir / "exec"), log_prefix=sb["id"])
            return {"ok": res["exit_code"] == 0 and not res["timed_out"], **res, "sandbox_id": sb["id"], "runtime": "linux", "backend": "docker"}
        if sb["backend"] == "rootfs":
            # entry is already an in-chroot path such as /opt/aisb/x/bin/tool
            return self.exec_command(ctx, sb, argv, shell=False, timeout=timeout)
        # native: installed payload lives under <base>/root, so execute the host path
        base = ctx.paths(sb["id"])
        full = self._install_root(sb, base) / str(entry).lstrip("/")
        if not full.exists():
            raise BackendError(f"installed entry is missing: {entry}", hint="Reinstall the package; the sandbox payload directory may have been removed.")
        return self.exec_command(ctx, sb, [str(full), *(args or [])], shell=False, timeout=timeout)

    def uninstall(self, ctx, sb, pkg) -> Dict[str, Any]:
        base = ctx.paths(sb["id"])
        backend = sb["backend"]
        entry = pkg.get("entry") or ""
        removed: List[str] = []
        if backend == "docker":
            name = self._ensure_container(ctx, sb)
            pkg_meta = pkg.get("meta") or {}
            # best effort: dpkg -r for deb packages
            if pkg.get("format") == "deb":
                subprocess.run(["docker", "exec", name, "dpkg", "-r", pkg["name"]], capture_output=True, timeout=120)
                removed.append("docker:" + pkg["name"])
            return {"removed": removed}
        root = self._install_root(sb, base)
        if pkg.get("format") == "deb":
            target = root / entry.lstrip("/") if entry else None
            if target and target.exists():
                target.unlink()
                removed.append(str(target))
            meta_files = pkg.get("meta", {}).get("files")
            if not isinstance(meta_files, list):
                meta_files = []
            for f in meta_files:
                if not isinstance(f, dict):
                    continue
                p = root / str(f.get("path", "")).lstrip("/")
                try:
                    if p.is_file() or p.is_symlink():
                        p.unlink()
                        removed.append(str(p))
                except OSError:
                    pass
        else:
            app_dir = root / "opt" / "aisb" / pkg["name"]
            if app_dir.exists():
                shutil.rmtree(app_dir, ignore_errors=True)
                removed.append(str(app_dir))
        return {"removed": removed}

    def start(self, ctx, sb):
        if sb["backend"] == "docker":
            self._ensure_container(ctx, sb)
        return {"status": "running"}

    def stop(self, ctx, sb):
        if sb["backend"] == "docker":
            subprocess.run(["docker", "stop", "-t", "5", f"aisb_{sb['id']}"], capture_output=True, timeout=20)
        return {"status": "stopped"}


def _safe_extract(archive: str, fmt: str, dest: str) -> None:
    """Extract tar/zip refusing absolute paths, traversal and device nodes."""
    import tarfile
    import zipfile

    dest_abs = os.path.realpath(dest)
    if fmt == "zip":
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                target = os.path.realpath(os.path.join(dest_abs, info.filename))
                if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
                    continue
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                mode = (info.external_attr >> 16) & 0o777
                if mode:
                    os.chmod(target, mode)
        return
    mode = "r:xz" if fmt == "tar.xz" else "r:gz"
    with tarfile.open(archive, mode) as tf:
        for m in tf.getmembers():
            target = os.path.realpath(os.path.join(dest_abs, m.name.lstrip("/")))
            if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
                continue
            if m.issym():
                link_target = os.path.realpath(os.path.join(os.path.dirname(target), m.linkname))
                if not (link_target == dest_abs or link_target.startswith(dest_abs + os.sep)):
                    continue
            if m.isdir():
                os.makedirs(target, exist_ok=True)
            elif m.isfile():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                f = tf.extractfile(m)
                if f:
                    with open(target, "wb") as dst:
                        shutil.copyfileobj(f, dst)
                    os.chmod(target, m.mode & 0o777)
            elif m.issym():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if os.path.lexists(target):
                    os.unlink(target)
                os.symlink(m.linkname, target)


def _guess_entry(root: Path, hint: Optional[str]) -> Optional[str]:
    if hint:
        cand = root / str(hint).lstrip("/")
        if cand.exists():
            return str(cand.relative_to(root))
    # prefer bin/ or executables
    candidates: List[Path] = []
    for p in root.rglob("*"):
        if p.is_file() and os.access(p, os.X_OK):
            try:
                rel = p.relative_to(root)
            except ValueError:
                continue
            candidates.append(rel)
        if len(candidates) > 200:
            break
    if not candidates:
        return None
    candidates.sort(key=lambda r: (0 if r.parts[0] in ("bin", "usr") else 1, len(r.parts), str(r)))
    return str(candidates[0])
