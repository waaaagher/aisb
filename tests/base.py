"""Shared base class: every test gets an isolated AISB_HOME."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

from aisb.api.tools import TOOLS, call_tool
from aisb.app import AppContext


class TempHomeCase(unittest.TestCase):
    home: str
    ctx: AppContext

    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="aisb-test-")
        self.ctx = AppContext(self.home)

    def tearDown(self) -> None:
        try:
            self.ctx.close()
        finally:
            shutil.rmtree(self.home, ignore_errors=True)

    # ---- helpers ---------------------------------------------------------
    def call(self, tool: str, args: Dict[str, Any], expect: bool = True) -> Dict[str, Any]:
        env = call_tool(self.ctx, tool, args, transport="test")
        if expect and not env.get("ok"):
            self.fail(f"{tool} failed: {env.get('error')}")
        if expect:
            return env["data"]
        return env

    def err(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        env = self.call(tool, args, expect=False)
        self.assertFalse(env.get("ok"), f"expected {tool} to fail, got {env}")
        return env["error"]

    def new_linux(self, name: str = "t-linux", **kw: Any) -> Dict[str, Any]:
        args: Dict[str, Any] = {"runtime": "linux", "name": name}
        args.update(kw)
        return self.call("sandbox.create", args)

    def has_tool(self, name: str) -> bool:
        return name in TOOLS
