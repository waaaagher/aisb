"""Runtime adapter contract.

Every runtime (linux / android / windows) implements the same small surface so
the tool layer never branches on OS names: ``probe`` reports backends,
``install/launch/uninstall`` manage packages, and optional ``start/stop``
handle machine state.  When a backend is missing the adapters degrade to a
``lite`` backend that still stages and analyzes packages, and every refusal
carries an actionable hint instead of pretending to run.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


class BaseRuntime:
    name = "base"
    formats: set = set()
    description = ""

    def backends(self, ctx: Any) -> List[Dict[str, Any]]:
        """Return ``[{name, available, version, detail, hint}]`` ordered by preference."""
        raise NotImplementedError

    def default_backend(self, ctx: Any) -> str:
        for b in self.backends(ctx):
            if b.get("available"):
                return b["name"]
        return "lite"

    def describe(self, ctx: Any) -> Dict[str, Any]:
        return {"runtime": self.name, "description": self.description, "formats": sorted(self.formats), "backends": self.backends(ctx)}

    def prepare(self, ctx: Any, sb: Dict[str, Any]) -> None:
        """Called once when a sandbox of this runtime is created."""

    def cleanup(self, ctx: Any, sb: Dict[str, Any]) -> None:
        """Called before a sandbox directory is deleted."""

    def install(self, ctx: Any, sb: Dict[str, Any], pkg: Dict[str, Any], blob_path: str, filename: str) -> Dict[str, Any]:
        """Install a package; return {install_path, entry, entry_type, runnable, meta}."""
        raise NotImplementedError

    def launch(self, ctx: Any, sb: Dict[str, Any], pkg: Dict[str, Any], args: Optional[List[str]] = None, *, wait: bool = True, timeout: Optional[float] = None, new_session: bool = False) -> Dict[str, Any]:
        raise NotImplementedError

    def uninstall(self, ctx: Any, sb: Dict[str, Any], pkg: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def start(self, ctx: Any, sb: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "running"}

    def stop(self, ctx: Any, sb: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "stopped"}

    def exec_command(self, ctx: Any, sb: Dict[str, Any], cmd: str, *, shell: bool = True, cwd: Optional[str] = None,
                     env: Optional[Dict[str, str]] = None, timeout: Optional[float] = None,
                     stdin: Optional[bytes] = None, network: Optional[bool] = None) -> Dict[str, Any]:
        raise NotImplementedError(f"exec is not supported by runtime {self.name}")
