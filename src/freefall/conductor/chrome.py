"""The agent's own Chrome: a dedicated profile you sign into once, with a
DevTools port. Your everyday Chrome profile is never touched (Chrome refuses
remote debugging on the default profile anyway)."""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

from .cdp import CdpSession, http_json

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_PROFILE = Path.home() / ".freefall" / "agent-chrome"
DEFAULT_PORT = 9444
# Keep hidden and covered windows running at full speed (timers, painting).
NO_THROTTLE = [
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
]


class AgentChrome:
    def __init__(self, profile: Path = DEFAULT_PROFILE, port: int = DEFAULT_PORT, chrome: str = CHROME):
        self.profile = Path(profile)
        self.port = port
        self.chrome = chrome
        self.proc: subprocess.Popen | None = None

    def up(self) -> bool:
        try:
            http_json(self.port, "/json/version", timeout=1.0)
            return True
        except Exception:
            return False

    def launch(self, wait_s: float = 15.0) -> None:
        if self.up():
            return
        self.profile.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [
                self.chrome,
                f"--user-data-dir={self.profile}",
                f"--remote-debugging-port={self.port}",
                "--remote-allow-origins=http://127.0.0.1",
                "--no-first-run",
                "--no-default-browser-check",
                *NO_THROTTLE,
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        end = time.time() + wait_s
        while time.time() < end:
            if self.up():
                return
            time.sleep(0.1)
        raise RuntimeError(f"agent Chrome did not open its DevTools port {self.port}")

    def pid(self) -> int | None:
        """The agent's Chrome, by its DevTools port: your own has the same name and id."""
        try:
            out = subprocess.run(
                ["/usr/sbin/lsof", "-t", f"-iTCP:{self.port}", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.split()
        except (OSError, subprocess.SubprocessError):
            return None
        return int(out[0]) if out else None

    def quit(self) -> None:
        """Quit only the agent Chrome this object launched."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    async def _browser(self) -> CdpSession:
        ws = http_json(self.port, "/json/version")["webSocketDebuggerUrl"]
        return await CdpSession(ws).open()

    async def new_window(self, url: str, bounds: tuple[int, int, int, int] | None = None) -> dict:
        """A new window on `url`; returns its page target (id + ws url)."""
        b = await self._browser()
        try:
            kw = dict(url=url or "about:blank", newWindow=True)
            if bounds:
                kw.update(left=bounds[0], top=bounds[1], width=bounds[2], height=bounds[3])
            r = await b.call("Target.createTarget", **kw)
        finally:
            await b.close()
        for _ in range(50):
            for t in http_json(self.port, "/json/list"):
                if t.get("id") == r["targetId"]:
                    return t
            await asyncio.sleep(0.1)
        raise RuntimeError("new window did not appear")

    async def set_bounds(self, target_id: str, bounds: tuple[int, int, int, int]) -> None:
        b = await self._browser()
        try:
            w = await b.call("Browser.getWindowForTarget", targetId=target_id)
            await b.call("Browser.setWindowBounds", windowId=w["windowId"], bounds={"windowState": "normal"})
            await b.call(
                "Browser.setWindowBounds",
                windowId=w["windowId"],
                bounds={"left": bounds[0], "top": bounds[1], "width": bounds[2], "height": bounds[3]},
            )
        finally:
            await b.close()

    def close_target(self, target_id: str) -> None:
        try:
            http_json(self.port, f"/json/close/{target_id}")
        except Exception:
            pass
