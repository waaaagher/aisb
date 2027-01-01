"""Small dependency-free helpers used across the code base."""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def now_ts() -> float:
    return time.time()


def now_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def gen_id(prefix: str, nbytes: int = 5) -> str:
    raw = secrets.token_bytes(nbytes)
    num = int.from_bytes(raw, "big")
    out = ""
    while num:
        num, rem = divmod(num, 58)
        out = B58[rem] + out
    return f"{prefix}_{out.rjust(7, '1')[:7]}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Union[str, Path], chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def human_size(n: Union[int, float]) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def truncate_middle(text: str, limit: int, marker: str = "\n…[truncated {n} chars]…\n") -> Tuple[str, bool, int]:
    """Keep head and tail of a long string; returns (text, truncated, dropped)."""
    if len(text) <= limit:
        return text, False, 0
    drop = len(text) - limit
    half = limit // 2
    head = text[:half]
    tail = text[-(limit - half):]
    return head + marker.format(n=drop) + tail, True, drop


def token_estimate(text: str) -> int:
    """Cheap, deterministic token estimate that behaves for CJK and Latin text."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u2e80" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef")
    rest = len(text) - cjk
    return max(1, int(cjk * 1.0 + rest / 3.6) + 1)


def natural_key(s: str) -> List[Any]:
    """Sort key so that 1.10 > 1.9 and 2.0-beta < 2.0."""
    parts = re.split(r"(\d+)", str(s or "0"))
    out: List[Any] = []
    for p in parts:
        if p.isdigit():
            out.append((0, int(p)))
        else:
            out.append((1, p.lower()))
    return out


def compare_versions(a: str, b: str) -> int:
    """Return -1 / 0 / 1 comparing version strings naturally."""
    ka, kb = natural_key(a), natural_key(b)
    if ka < kb:
        return -1
    if ka > kb:
        return 1
    return 0


def normalize_tags(tags: Any) -> List[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = re.split(r"[,，\s]+", tags)
    seen, out = set(), []
    for t in tags:
        t = str(t).strip().lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t[:64])
    return out


def decode_b64_loose(data: Union[str, bytes]) -> bytes:
    """Decode base64 that may contain whitespace, newlines or a data: prefix."""
    if isinstance(data, bytes):
        data = data.decode("ascii", "ignore")
    s = data.strip()
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    s = re.sub(r"\s+", "", s)
    s = s.replace("-", "+").replace("_", "/")
    pad = (-len(s)) % 4
    try:
        return base64.b64decode(s + "=" * pad, validate=False)
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - defensive
        raise ValueError(f"invalid base64 payload: {exc}") from exc


def looks_like_base64(text: str) -> bool:
    if not isinstance(text, str):
        return False
    s = re.sub(r"\s+", "", text.strip())
    if s.startswith("data:") and ";base64," in s:
        return True
    if len(s) < 64:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9+/=_-]+", s))


def is_within(base: Union[str, Path], target: Union[str, Path]) -> bool:
    base_r = os.path.realpath(str(base))
    target_r = os.path.realpath(str(target))
    return target_r == base_r or target_r.startswith(base_r + os.sep)


def safe_join(base: Union[str, Path], rel: str) -> Path:
    """Join ``rel`` to ``base`` refusing absolute paths and traversal."""
    if rel is None:
        rel = ""
    rel = str(rel).replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise ValueError("absolute paths are not allowed")
    p = (Path(base) / rel).resolve()
    if not is_within(base, p):
        raise ValueError(f"path escapes base directory: {rel!r}")
    return p


def atomic_write(path: Union[str, Path], data: bytes, mode: Optional[int] = None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def jsonable(value: Any) -> Any:
    """Coerce common non-JSON values recursively."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return str(value)


def clip(text: str, limit: int = 160) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def chunks(items: Iterable[Any], size: int) -> Iterable[List[Any]]:
    buf: List[Any] = []
    for it in items:
        buf.append(it)
        if len(buf) >= size:
            yield buf
            buf = []
    if buf:
        yield buf
