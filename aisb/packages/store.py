"""Content-addressed blob store (SHA-256) shared by packages, icons and snapshots."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional, Set, Tuple

from ..core.errors import InvalidInput, NotFound
from ..core.util import sha256_bytes


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir(exist_ok=True)

    def path(self, digest: str) -> Path:
        digest = digest.lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise InvalidInput(f"invalid blob digest: {digest!r}")
        return self.root / digest[:2] / digest

    def exists(self, digest: str) -> bool:
        return self.path(digest).exists()

    def size(self, digest: str) -> int:
        p = self.path(digest)
        return p.stat().st_size if p.exists() else 0

    def put_bytes(self, data: bytes) -> Tuple[str, int]:
        digest = sha256_bytes(data)
        p = self.path(digest)
        if p.exists():
            return digest, len(data)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.tmp), prefix="blob-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return digest, len(data)

    def put_file(self, src: str, move: bool = False) -> Tuple[str, int]:
        """Stream a file into the store.  Returns (digest, size)."""
        h = hashlib.sha256()
        size = 0
        with open(src, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                size += len(chunk)
        digest = h.hexdigest()
        p = self.path(digest)
        if p.exists():
            if move:
                try:
                    os.unlink(src)
                except OSError:
                    pass
            return digest, size
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.tmp), prefix="blob-")
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o644)
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        if move:
            try:
                os.unlink(src)
            except OSError:
                pass
        return digest, size

    def open(self, digest: str):
        p = self.path(digest)
        if not p.exists():
            raise NotFound(f"blob not found: {digest[:12]}…")
        return open(p, "rb")

    def read_bytes(self, digest: str, max_bytes: Optional[int] = None) -> bytes:
        p = self.path(digest)
        if not p.exists():
            raise NotFound(f"blob not found: {digest[:12]}…")
        if max_bytes is not None:
            with open(p, "rb") as f:
                return f.read(max_bytes)
        return p.read_bytes()

    def gc(self, referenced: Optional[Iterable[str]] = None) -> int:
        """Delete blobs not in ``referenced``; returns count removed."""
        keep: Set[str] = set(referenced or [])
        removed = 0
        for p in self.root.glob("*/*"):
            if p.is_file() and p.name not in keep:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
