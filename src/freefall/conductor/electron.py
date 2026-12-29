"""Electron apps (VS Code, Slack) over the DevTools protocol.

VS Code: an agent instance with its own profile (~/.freefall/agent-vscode)
and no extensions, so your own VS Code window (and the Claude Code inside
it) is never relaunched or touched.

Slack: your Slack, quit and reopened with a debug port (the start question
says so), and reopened normally when the run ends. Every send to people goes
through the approvals queue; nothing about Slack is written to disk.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .cdp import http_json

# Slack's sidebar as counts only: no channel names or message text are read.
SLACK_COUNTS_JS = r"""(() => {
  const all = s => [...document.querySelectorAll(s)];
  const badges = all('[data-qa="mention_badge"], .p-channel_sidebar__badge');
  return {
    ready: !!document.querySelector('[data-qa="channel_sidebar"], .p-channel_sidebar'),
    unread: all('.p-channel_sidebar__channel--unread').length,
    mentions: badges.reduce((n, e) => n + (parseInt(e.textContent) || 0), 0),
  };
})()"""

VSCODE = "/Applications/Visual Studio Code.app/Contents/MacOS/Code"
# The agent instance's own settings (never yours): the editor gets the whole
# tile, no chat panel, no welcome page or popups competing with it.
AGENT_VSCODE_SETTINGS = {
    "chat.disableAIFeatures": True,
    "workbench.secondarySideBar.defaultVisibility": "hidden",
    "workbench.startupEditor": "none",
    "workbench.tips.enabled": False,
    "extensions.ignoreRecommendations": True,
    "update.mode": "none",
    "telemetry.telemetryLevel": "off",
    "window.restoreWindows": "none",
    "editor.minimap.enabled": False,
    # Its own empty extensions folder means no extensions without --disable-extensions'
    # popup; the soak's scratch folders are the agent's own, so no Restricted Mode banner.
    "security.workspace.trust.enabled": False,
    "workbench.auxiliaryBar.visible": False,
    "workbench.activityBar.location": "hidden",
    "workbench.statusBar.visible": False,
    "window.commandCenter": False,
    "workbench.layoutControl.enabled": False,
    "breadcrumbs.enabled": False,
    "workbench.editor.showTabs": "single",
}
AGENT_VSCODE = Path.home() / ".freefall" / "agent-vscode"


@dataclass
class ElectronSpec:
    kind: str
    port: int
    page_hint: str  # a page target whose URL contains this is the app's window


SPECS = {
    "vscode": ElectronSpec("vscode", 9450, "workbench"),
    "slack": ElectronSpec("slack", 9451, "app.slack.com"),
}


def port_up(port: int) -> bool:
    try:
        http_json(port, "/json/version", timeout=1.0)
        return True
    except Exception:
        return False


def pids(pattern: str) -> list[int]:
    out = subprocess.run(["pgrep", "-f", "--", pattern], capture_output=True, text=True).stdout
    return sorted(int(p) for p in out.split())


class ElectronApp:
    def __init__(self, kind: str, folder: str | None = None):
        self.spec = SPECS[kind]
        self.kind = kind
        self.folder = folder
        self.proc: subprocess.Popen | None = None
        self.relaunched_slack = False

    @property
    def port(self) -> int:
        return self.spec.port

    def launch(self, wait_s: float = 45.0) -> None:
        if port_up(self.port):
            # Left running by an earlier fleet that did not end cleanly (soak run 3 crashed):
            # take it over so this fleet puts it back when it ends.
            self.adopted = self.main_pid()
            if self.kind == "slack":
                self.relaunched_slack = True
            return
        if self.kind == "vscode":
            AGENT_VSCODE.mkdir(parents=True, exist_ok=True)
            settings = AGENT_VSCODE / "User" / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            import json

            current = {}
            if settings.exists():
                try:
                    current = json.loads(settings.read_text())
                except ValueError:
                    current = {}
            settings.write_text(json.dumps({**current, **AGENT_VSCODE_SETTINGS}, indent=2))
            # Panels restored from the last session (a chat panel squeezing the editor) live in
            # workspace storage: start each fleet from the defaults above. Moved aside, not deleted.
            ws = AGENT_VSCODE / "User" / "workspaceStorage"
            if ws.exists():
                import time as _t

                ws.rename(AGENT_VSCODE / f"workspaceStorage.old-{int(_t.time())}")
            args = [
                VSCODE,
                f"--user-data-dir={AGENT_VSCODE}",
                f"--extensions-dir={AGENT_VSCODE}/ext",
                "--skip-welcome",
                "--skip-release-notes",
                "--new-window",
                f"--remote-debugging-port={self.port}",
            ]
            if self.folder:
                args.append(str(Path(self.folder).expanduser()))
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:  # slack: quit yours, reopen it with the port
            subprocess.run(["osascript", "-e", 'tell application "Slack" to quit'], capture_output=True, timeout=20)
            for _ in range(100):
                if subprocess.run(["pgrep", "-x", "Slack"], capture_output=True).returncode:
                    break
                time.sleep(0.2)
            subprocess.run(["open", "-g", "-a", "Slack", "--args", f"--remote-debugging-port={self.port}"])
            self.relaunched_slack = True
        end = time.time() + wait_s
        while time.time() < end:
            if port_up(self.port):
                return
            time.sleep(0.2)
        raise RuntimeError(f"{self.kind} did not open its debug port {self.port}")

    async def page_target(self, wait_s: float = 45.0) -> dict:
        end = time.time() + wait_s
        while time.time() < end:
            for t in http_json(self.port, "/json/list"):
                if t.get("type") == "page" and self.spec.page_hint in t.get("url", ""):
                    return t
            await asyncio.sleep(0.3)
        raise RuntimeError(f"{self.kind}: no window page found")

    def main_pid(self) -> int | None:
        if self.proc is not None:
            return self.proc.pid
        if self.kind == "vscode":  # the agent's own instance only: matched by its profile folder
            found = pids(f"{VSCODE} --user-data-dir={AGENT_VSCODE}")
        else:
            found = pids("/Applications/Slack.app/Contents/MacOS/Slack")
        return found[0] if found else None

    def tile(self, bounds: tuple[int, int, int, int]) -> None:
        """Move the app's front window onto its grid tile (needs the
        Accessibility permission the spike already uses)."""
        pid = self.main_pid()
        if pid is None:
            return
        x, y, w, h = bounds
        script = (
            f'tell application "System Events" to tell (first process whose unix id is {pid})\n'
            f"set position of window 1 to {{{x}, {y}}}\nset size of window 1 to {{{w}, {h}}}\nend tell"
        )
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=15)

    def quit(self) -> None:
        if self.proc is None and self.kind == "vscode" and getattr(self, "adopted", None):
            try:
                os.kill(self.adopted, signal.SIGTERM)  # only the agent's own VS Code (its profile)
            except ProcessLookupError:
                pass
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.relaunched_slack:
            # Back to your normal Slack, without the debug port.
            subprocess.run(["osascript", "-e", 'tell application "Slack" to quit'], capture_output=True, timeout=20)
            for _ in range(100):
                if subprocess.run(["pgrep", "-x", "Slack"], capture_output=True).returncode:
                    break
                time.sleep(0.2)
            subprocess.run(["open", "-g", "-a", "Slack"])
            self.relaunched_slack = False
