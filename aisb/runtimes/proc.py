"""Subprocess execution helper with hard timeouts, output caps and full logs."""
from __future__ import annotations

import errno
import os
import resource
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from ..core.util import gen_id, now_iso, truncate_middle

try:  # POSIX only
    import pwd
except ImportError:  # pragma: no cover
    pwd = None  # type: ignore

# util-linux prlimit lets us apply rlimits as an exec prefix instead of a
# preexec_fn.  preexec_fn disables subprocess's posix_spawn fast path and
# forces a fork + Python callback in the child; prlimit keeps spawn cheap and
# avoids the Python 3.12 "preexec_fn in a multi-threaded process" hazard.
_PRLIMIT = shutil.which("prlimit")


def _limits(fsize_mb: int = 2048, nofile: int = 4096):
    def _apply() -> None:
        os.setsid()
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_mb * 1024 * 1024, fsize_mb * 1024 * 1024))
        except Exception:
            pass
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (nofile, nofile))
        except Exception:
            pass

    return _apply


def run_process(
    argv: List[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[str] = None,
    timeout: float = 60.0,
    stdin: Optional[bytes] = None,
    max_output: int = 262144,
    log_dir: Optional[str] = None,
    log_prefix: str = "exec",
) -> Dict[str, Any]:
    """Run ``argv`` and return a structured result (never raises on non-zero exit).

    Raises ``FileNotFoundError`` when the executable is missing and lets the
    caller decide how to present that.  Timeouts kill the whole process group.
    """
    start = time.time()
    timed_out = False
    full_out = b""
    full_err = b""
    exit_code: Optional[int] = None
    env_dict = dict(env) if env is not None else None
    spawn_argv = argv
    spawn_kwargs: Dict[str, Any] = {}
    if _PRLIMIT and argv:
        exe = str(argv[0])
        if os.path.sep in exe:
            found = os.path.exists(exe)
        else:
            found = shutil.which(exe, path=(env_dict or os.environ).get("PATH")) is not None
        if not found:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", exe)
        spawn_argv = [
            _PRLIMIT,
            "--core=0",
            f"--fsize={2048 * 1024 * 1024}",
            "--nofile=4096",
            "--",
            *[str(x) for x in argv],
        ]
        spawn_kwargs["start_new_session"] = True
    else:
        spawn_kwargs["preexec_fn"] = _limits()
    try:
        proc = subprocess.Popen(
            spawn_argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            cwd=cwd,
            env=env_dict,
            close_fds=True,
            **spawn_kwargs,
        )
    except FileNotFoundError:
        raise
    try:
        full_out, full_err = proc.communicate(input=stdin, timeout=timeout)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            full_out, full_err = proc.communicate(timeout=5)
        except Exception:
            pass
        exit_code = proc.returncode if proc.returncode is not None else -9
    duration_ms = int((time.time() - start) * 1000)
    stdout = full_out.decode("utf-8", "replace") if full_out else ""
    stderr = full_err.decode("utf-8", "replace") if full_err else ""
    half = max(1024, max_output // 2)
    out_text, out_trunc, _ = truncate_middle(stdout, half)
    err_text, err_trunc, _ = truncate_middle(stderr, half)
    truncated = out_trunc or err_trunc
    output_ref = None
    if log_dir:
        try:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            fname = f"{log_prefix}_{gen_id('e', 4)}_{int(start)}.log"
            p = Path(log_dir) / fname
            with open(p, "wb") as f:
                f.write(f"# argv: {argv}\n# started: {now_iso(start)}\n# exit: {exit_code} timed_out={timed_out}\n# --- stdout ---\n".encode())
                f.write(full_out)
                f.write(b"\n# --- stderr ---\n")
                f.write(full_err)
            output_ref = str(p)
        except Exception:
            output_ref = None
    return {
        "exit_code": exit_code,
        "stdout": out_text,
        "stderr": err_text,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "truncated": truncated,
        "stdout_bytes": len(full_out),
        "stderr_bytes": len(full_err),
        "output_ref": output_ref,
    }


def default_env(home: str, tmp: str, sandbox_id: str, runtime: str, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": home,
        "TMPDIR": tmp,
        "TMP": tmp,
        "TEMP": tmp,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "AISB_SANDBOX": sandbox_id,
        "AISB_RUNTIME": runtime,
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if extra:
        for k, v in extra.items():
            if not isinstance(k, str) or not str(k).replace("_", "").isalnum():
                continue
            if k in ("LD_PRELOAD", "LD_LIBRARY_PATH", "BASH_ENV", "ENV", "PYTHONSTARTUP"):
                continue
            env[k] = str(v)
    return env
