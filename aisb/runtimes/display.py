"""Virtual X display for GUI apps (Wine, Android emulators) driven by AI.

Each sandbox can own one Xvfb display.  An AI can start an app, take a PNG
screenshot, click/type/key through ``xdotool``, and look at the screenshot with
a vision model — the same loop a human uses on a desktop.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core.errors import BackendError, RuntimeUnavailable
from ..core.util import now_ts, sha256_file


def _xvfb() -> Optional[str]:
    return shutil.which("Xvfb")


def _xdotool() -> Optional[str]:
    return shutil.which("xdotool")


def _import_bin() -> Optional[str]:
    return shutil.which("import")


class DisplayManager:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def _info(self, sb: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return sb.get("config", {}).get("display")

    def _alive(self, info: Optional[Dict[str, Any]]) -> bool:
        if not info:
            return False
        pid = info.get("pid")
        if pid:
            try:
                os.kill(int(pid), 0)
                return True
            except OSError:
                return False
        return False

    def start(self, sb: Dict[str, Any], width: Optional[int] = None, height: Optional[int] = None) -> Dict[str, Any]:
        info = self._info(sb)
        if info and self._alive(info):
            return info
        xvfb = _xvfb()
        if not xvfb:
            raise RuntimeUnavailable("Xvfb is not installed", hint="apt-get install -y xvfb (needed for GUI apps and screenshots).")
        cfg_disp = self.ctx.cfg.get("display", {}) or {}
        w = int(width or cfg_disp.get("width", 1280))
        h = int(height or cfg_disp.get("height", 800))
        depth = int(cfg_disp.get("depth", 24))
        if width is None and height is None:
            try:
                from ..core.budget import budget_active, wine_xvfb_screen

                if budget_active(self.ctx):
                    parts = wine_xvfb_screen(self.ctx).lower().split("x")
                    if len(parts) == 3:
                        w, h, depth = (int(x) for x in parts)
            except Exception:
                pass
        num = None
        for cand in range(90, 140):
            if not os.path.exists(f"/tmp/.X11-unix/X{cand}"):
                num = cand
                break
        if num is None:
            raise RuntimeUnavailable("no free X display number available")
        log_path = self.ctx.cfg.logs_dir / f"xvfb_{sb['id']}_{num}.log"
        with open(log_path, "wb") as logf:
            proc = subprocess.Popen(
                [xvfb, f":{num}", "-screen", "0", f"{w}x{h}x{depth}", "-nolisten", "tcp", "-ac"],
                stdout=logf, stderr=logf, start_new_session=True, close_fds=True,
            )
        sock = f"/tmp/.X11-unix/X{num}"
        for _ in range(50):
            if os.path.exists(sock):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if not os.path.exists(sock):
            raise BackendError(f"Xvfb failed to start (see {log_path})")
        info = {"num": num, "display": f":{num}", "pid": proc.pid, "width": w, "height": h, "started_at": now_ts()}
        self.ctx.sandboxes.update_config(sb["id"], {"display": info})
        sb.setdefault("config", {})["display"] = info
        return info

    def stop(self, sb: Dict[str, Any]) -> Dict[str, Any]:
        info = self._info(sb)
        if info and info.get("pid"):
            try:
                os.killpg(int(info["pid"]), 15)
            except Exception:
                try:
                    os.kill(int(info["pid"]), 15)
                except OSError:
                    pass
        self.ctx.sandboxes.update_config(sb["id"], {"display": None})
        sb.setdefault("config", {})["display"] = None
        return {"running": False}

    def status(self, sb: Dict[str, Any]) -> Dict[str, Any]:
        info = self._info(sb)
        alive = self._alive(info)
        return {"running": alive, **(info or {})}

    def _require(self, sb: Dict[str, Any]) -> Dict[str, Any]:
        info = self._info(sb)
        if not info or not self._alive(info):
            raise RuntimeUnavailable("no virtual display is running for this sandbox", hint="Call display.start (or launch a GUI app) first.")
        return info

    def _env(self, sb: Dict[str, Any]) -> Dict[str, str]:
        info = self._require(sb)
        env = dict(os.environ)
        env["DISPLAY"] = info["display"]
        env["XAUTHORITY"] = str(self.ctx.cfg.home / "run" / "xauth")
        return env

    def screenshot(self, sb: Dict[str, Any], name: Optional[str] = None) -> Dict[str, Any]:
        info = self._require(sb)
        imp = _import_bin()
        if not imp:
            raise RuntimeUnavailable("ImageMagick `import` is not installed", hint="apt-get install -y imagemagick (or x11-apps for xwd).")
        base = self.ctx.paths(sb["id"])
        out_dir = Path(base["workspace"]) / "screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = name or f"shot_{int(now_ts() * 1000)}.png"
        if not fname.endswith(".png"):
            fname += ".png"
        out = out_dir / os.path.basename(fname)
        r = subprocess.run([imp, "-display", info["display"], "-window", "root", str(out)], capture_output=True, text=True, timeout=20)
        if r.returncode != 0 or not out.exists():
            raise BackendError(f"screenshot failed: {r.stderr[-300:]}")
        return {
            "path": str(out),
            "rel_path": f"screenshots/{out.name}",
            "size": out.stat().st_size,
            "sha256": sha256_file(out),
            "width": info["width"],
            "height": info["height"],
            "display": info["display"],
            "mime": "image/png",
        }

    def _xdotool(self, sb: Dict[str, Any], *args: str) -> str:
        xdo = _xdotool()
        if not xdo:
            raise RuntimeUnavailable("xdotool is not installed", hint="apt-get install -y xdotool")
        r = subprocess.run([xdo, *args], env=self._env(sb), capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise BackendError(f"xdotool {' '.join(args[:3])} failed: {r.stderr[-200:]}")
        return r.stdout

    def click(self, sb: Dict[str, Any], x: int, y: int, button: int = 1, clicks: int = 1) -> Dict[str, Any]:
        self._xdotool(sb, "mousemove", "--sync", str(int(x)), str(int(y)))
        for _ in range(max(1, int(clicks))):
            self._xdotool(sb, "click", str(int(button)))
        return {"ok": True, "x": int(x), "y": int(y), "button": int(button), "clicks": int(clicks)}

    def move(self, sb: Dict[str, Any], x: int, y: int) -> Dict[str, Any]:
        self._xdotool(sb, "mousemove", "--sync", str(int(x)), str(int(y)))
        return {"ok": True, "x": int(x), "y": int(y)}

    def type_text(self, sb: Dict[str, Any], text: str, delay_ms: int = 12) -> Dict[str, Any]:
        self._xdotool(sb, "type", "--delay", str(int(delay_ms)), "--", text)
        return {"ok": True, "typed": len(text)}

    def key(self, sb: Dict[str, Any], keys: str) -> Dict[str, Any]:
        self._xdotool(sb, "key", "--clearmodifiers", keys)
        return {"ok": True, "keys": keys}

    def scroll(self, sb: Dict[str, Any], x: int, y: int, direction: str = "down", amount: int = 3) -> Dict[str, Any]:
        button = {"up": 4, "down": 5}.get(direction, 5)
        self._xdotool(sb, "mousemove", "--sync", str(int(x)), str(int(y)))
        for _ in range(max(1, int(amount))):
            self._xdotool(sb, "click", str(button))
        return {"ok": True, "direction": direction, "amount": int(amount)}

    def windows(self, sb: Dict[str, Any]) -> List[Dict[str, Any]]:
        info = self._require(sb)
        xwininfo = shutil.which("xwininfo")
        if not xwininfo:
            return []
        r = subprocess.run([xwininfo, "-display", info["display"], "-root", "-tree"], capture_output=True, text=True, timeout=10)
        out: List[Dict[str, Any]] = []
        import re

        for line in r.stdout.splitlines():
            m = re.match(r"\s*(0x[0-9a-f]+)\s+\"([^\"]*)\":\s+\(\"([^\"]*)\" \"([^\"]*)\"\)\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", line)
            if m:
                out.append(
                    {
                        "id": m.group(1), "title": m.group(2), "class": m.group(4),
                        "width": int(m.group(5)), "height": int(m.group(6)), "x": int(m.group(7)), "y": int(m.group(8)),
                    }
                )
        return out
