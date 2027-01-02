"""GUI loop test: launch a real Win64 GUI app under Wine on Xvfb, screenshot it, click OK."""
from __future__ import annotations

import base64
import json
import os
import shutil
import time
import unittest

from aisb.api.mcp_server import handle_message

from . import fixtures
from .base import TempHomeCase

GUI_TOOLS = all(shutil.which(t) for t in ("Xvfb", "xdotool", "import"))
# Interactive Wine-over-Xvfb test is opt-in: GitHub-hosted ubuntu-24.04 runners keep the
# wine process alive but never map the MessageBox window on the virtual display.
RUN_WINE_GUI = os.environ.get("AISB_TEST_WINE_GUI") == "1"


def _wine_available() -> bool:
    return bool(shutil.which("wine") or os.path.exists("/usr/bin/wine") or os.path.exists("/usr/lib/wine/wine64"))


@unittest.skipUnless(GUI_TOOLS and _wine_available() and RUN_WINE_GUI, "opt-in interactive test: set AISB_TEST_WINE_GUI=1 (needs Wine + Xvfb + xdotool + ImageMagick and a host where Wine maps dialog windows)")
class TestWineGui(TempHomeCase):
    def test_launch_screenshot_click(self):
        sb = self.call("sandbox.create", {"runtime": "windows", "name": "gui"})
        sid = sb["id"]
        inst = self.call("pkg.install_b64", {"sandbox_id": sid, "data_b64": fixtures.b64(fixtures.HELLO_GUI_EXE.read_bytes()), "filename": "hello-gui.exe"})
        self.assertTrue(inst["runnable"], inst.get("hint"))
        pkg = inst["package"]
        self.assertTrue(pkg["meta"]["is_gui"])
        launch = self.call("pkg.launch", {"sandbox_id": sid, "name": pkg["name"]})
        self.assertTrue(launch.get("started"), launch)
        self.assertTrue(launch.get("detached"))
        self.assertEqual(launch.get("gui"), True)
        self.assertIsNotNone(launch.get("display"))

        win = None
        deadline = time.time() + 25
        while time.time() < deadline:
            wins = self.call("display.windows", {"sandbox_id": sid})["windows"]
            win = next((w for w in wins if w["title"] == "aisb demo"), None)
            if win:
                break
            time.sleep(0.5)
        self.assertIsNotNone(win, "Wine GUI window 'aisb demo' never appeared")

        shot = self.call("display.screenshot", {"sandbox_id": sid, "name": "gui.png"})
        self.assertGreater(shot["size"], 1000)
        # Standard hosts use 1280x800x24; small hosts use the 800x600x16 budget screen.
        self.assertIn((shot["width"], shot["height"]), ((800, 600), (1280, 800)))
        with open(shot["path"], "rb") as f:
            head = f.read(8)
        self.assertEqual(head, b"\x89PNG\r\n\x1a\n")
        self.assertEqual(shot["rel_path"], "screenshots/gui.png")
        self.assertEqual(self.call("sandbox.fs_stat", {"sandbox_id": sid, "path": "screenshots/gui.png"})["size"], shot["size"])

        # MCP image delivery: the vision model actually receives PNG bytes
        r = handle_message(self.ctx, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "display.screenshot", "arguments": {"sandbox_id": sid, "name": "gui2.png"}}})
        content = r["result"]["content"]
        images = [c for c in content if c.get("type") == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(images[0]["data"])[:8], b"\x89PNG\r\n\x1a\n")
        env = json.loads([c for c in content if c.get("type") == "text"][0]["text"])
        self.assertTrue(env["ok"])

        # Click the OK button at the bottom-centre of the dialog; fall back to Return if needed.
        self.call("display.click", {"sandbox_id": sid, "x": win["x"] + win["width"] // 2, "y": win["y"] + win["height"] - 16})
        closed = False
        for _ in range(12):
            wins = self.call("display.windows", {"sandbox_id": sid})["windows"]
            if not any(w["title"] == "aisb demo" for w in wins):
                closed = True
                break
            time.sleep(0.4)
        if not closed:
            self.call("display.click", {"sandbox_id": sid, "x": win["x"] + win["width"] // 2, "y": win["y"] + 12})
            self.call("display.key", {"sandbox_id": sid, "keys": "Return"})
            for _ in range(12):
                wins = self.call("display.windows", {"sandbox_id": sid})["windows"]
                if not any(w["title"] == "aisb demo" for w in wins):
                    closed = True
                    break
                time.sleep(0.4)
        self.assertTrue(closed, "GUI dialog did not close after click/Return")

        disp = self.call("display.status", {"sandbox_id": sid})
        self.assertTrue(disp["running"])
        self.call("display.stop", {"sandbox_id": sid})
        self.assertFalse(self.call("display.status", {"sandbox_id": sid})["running"])


if __name__ == "__main__":
    unittest.main()
