"""A command-line agent (Claude Code, Codex, any CLI) in its own tmux session.

The task's text goes in as a bracketed paste and Return: a CLI needs no
model to be typed into. Reading is exact (`capture-pane`), not a
screenshot. A permission prompt the CLI shows ("Do you want to proceed?")
goes to the approvals queue; your answer becomes the CLI's approve or deny
keys. Every session lives on Freefall's own tmux socket (`tmux -L
freefall`), so your own tmux sessions are never listed or touched, and a
Terminal window attached to it lets you watch (and type) live.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field

from ...capture.ring import FrameRing
from ...clock import SessionClock
from ...types import Frame

SOCKET = "freefall"
COLS, ROWS = 160, 48
SCROLLBACK = 5000

# Lines that mean a CLI is waiting for a yes/no from you. Checked against
# the last lines of the pane only. Page text is not trusted for anything
# else: a match only ever asks you, it never answers by itself.
DEFAULT_PROMPTS = [
    r"Do you want to (proceed|make this edit|create|run|allow|overwrite|delete)",
    r"Do you trust the files in this folder",
    r"Is this a project you created or one you trust",
    r"\b(enter|Enter) to confirm\b.*\b(esc|Esc) to cancel",
    r"^\s*(❯|>)?\s*1\.\s*Yes\b",
    r"\((y/n|Y/n|y/N)\)\s*$",
    r"\bAllow (command|this|once)\b.*\?",
    r"\bApprove\b.*\?",
    r"Press (enter|Enter) to (continue|confirm)",
    r"\b(enter|Enter) (confirm|select)\b.*\b(esc|Esc) (skip|cancel|close|back)",
    r"Hooks need review",
]


# Lines that mean the CLI cannot do the task at all: the task fails with it.
FATAL = re.compile(
    r"(hit your usage limit|usage limit reached|rate limit exceeded|"
    r"not logged in|please log in|authentication (failed|required)|invalid api key)",
    re.I,
)


@dataclass
class CliProfile:
    """How to drive one kind of CLI."""

    approve: list[str] = field(default_factory=lambda: ["Enter"])  # tmux key names
    deny: list[str] = field(default_factory=lambda: ["Escape"])
    prompts: list[str] = field(default_factory=lambda: list(DEFAULT_PROMPTS))
    ready_s: float = 2.0  # quiet this long after launch = ready for input
    answer: str | None = None  # a line starting with this is the CLI's answer (the task summary)


PROFILES = {
    # Claude Code: Enter takes the highlighted "1. Yes"; Escape cancels.
    "claude": CliProfile(answer="⏺"),
    # Codex: the same keys in its approval menus.
    "codex": CliProfile(),
}


def tmux_path() -> str | None:
    return shutil.which("tmux") or next(
        (p for p in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux") if shutil.which(p)), None
    )


class TerminalSurface:
    kind = "terminal"

    def __init__(
        self,
        name: str,
        command: str,
        cwd: str | None,
        clock: SessionClock,
        *,
        label: str = "",
        profile: CliProfile | None = None,
        show: bool = True,
        tmux: str | None = None,
        bounds: tuple[int, int, int, int] | None = None,
    ):
        self.bounds = bounds
        self.window_id: int | None = None
        self.name = "ff-" + re.sub(r"[^A-Za-z0-9_-]", "-", name)
        self.command = command
        self.cwd = cwd
        self.clock = clock
        self.label = label or name
        self.profile = profile or PROFILES.get(shlex.split(command)[0].rsplit("/", 1)[-1], CliProfile())
        self.show = show
        self.tmux = tmux or tmux_path()
        if not self.tmux:
            raise RuntimeError("tmux is not installed (brew install tmux)")
        self.ring = FrameRing(4)
        self.frames = 0
        self.focused = None
        self._prompts = [re.compile(p, re.M) for p in self.profile.prompts]
        self._last_text = ""

    def _tmux(self, *args: str, input: bytes | None = None) -> str:
        r = subprocess.run([self.tmux, "-L", SOCKET, *args], input=input, capture_output=True, timeout=10)
        if r.returncode != 0:
            raise RuntimeError(f"tmux {args[0]}: {r.stderr.decode(errors='replace').strip()}")
        return r.stdout.decode("utf-8", errors="replace")

    async def t(self, *args: str, input: bytes | None = None) -> str:
        return await asyncio.to_thread(self._tmux, *args, input=input)

    async def screen_rect(self) -> dict | None:
        """The Terminal window's place, for the overlay's status strip."""
        if not self.bounds:
            return None
        x, y, w, h = self.bounds
        return {"x": x, "y": y, "w": w, "h": h, "shot_w": w, "shot_h": h}

    async def start(self) -> "TerminalSurface":
        try:
            await self.t("kill-session", "-t", self.name)  # a leftover of ours with the same name
        except RuntimeError:
            pass
        args = ["new-session", "-d", "-s", self.name, "-x", str(COLS), "-y", str(ROWS)]
        if self.cwd:
            args += ["-c", self.cwd]
        await self.t(*args, self.command)
        await self.t("set-option", "-t", self.name, "history-limit", str(SCROLLBACK))
        await self.t("set-option", "-t", self.name, "remain-on-exit", "on")
        if self.show:
            await asyncio.to_thread(self._open_window)
        await self.snapshot()
        return self

    def _open_window(self) -> None:
        """A Terminal window attached to the session (asks once for
        permission to control Terminal), placed on its grid tile."""
        attach = f"exec {shlex.quote(self.tmux)} -L {SOCKET} attach -t {shlex.quote(self.name)}"
        # The window holding the new tab, never "window 1": that is
        # whichever Terminal window is in front, maybe one of yours.
        lines = [
            'tell application "Terminal"',
            f'set t to do script "{attach}"',
            "set w to first window whose tabs contains t",
        ]
        if self.bounds:
            x, y, w, h = self.bounds
            lines.append(f"set bounds of w to {{{x}, {y}, {x + w}, {y + h}}}")
        lines += ["return id of w", "end tell"]
        try:
            r = subprocess.run(
                ["osascript", *sum((["-e", ln] for ln in lines), [])], capture_output=True, timeout=60
            )  # the first run waits on the Automation permission prompt
            self.window_id = int(r.stdout.strip())
        except (subprocess.TimeoutExpired, ValueError):
            self.window_id = None  # no permission to control Terminal: the session still runs

    async def stop(self) -> None:
        try:
            await self.t("kill-session", "-t", self.name)
        except RuntimeError:
            pass
        if self.window_id is not None:
            # Only the window this surface opened (the attach exec'd in its
            # shell, so the window has no process left to warn about).
            script = f'tell application "Terminal" to close (every window whose id is {self.window_id})'
            await asyncio.to_thread(subprocess.run, ["osascript", "-e", script], capture_output=True, timeout=15)
            self.window_id = None

    def set_rate(self, fps: float) -> None:  # text is read on demand
        pass

    async def page_text(self) -> str:
        out = await self.t("capture-pane", "-p", "-J", "-t", self.name, "-S", f"-{SCROLLBACK}")
        return out.rstrip("\n")

    async def screen_text(self) -> str:
        return (await self.t("capture-pane", "-p", "-t", self.name)).rstrip("\n")

    async def text_signature(self) -> str:
        return hashlib.sha1((await self.screen_text()).encode()).hexdigest()

    async def exited(self) -> bool:
        return (await self.t("display-message", "-p", "-t", self.name, "#{pane_dead}")).strip() == "1"

    async def paste(self, text: str, submit: bool = True) -> None:
        """Bracketed paste, so line breaks stay in the message instead of
        sending it early; then Return."""
        buf = f"{self.name}-in"
        await self.t("load-buffer", "-b", buf, "-", input=text.encode())
        await self.t("paste-buffer", "-p", "-d", "-b", buf, "-t", self.name)
        if submit:
            await asyncio.sleep(0.3)
            await self.keys("Enter")

    async def keys(self, *names: str) -> None:
        await self.t("send-keys", "-t", self.name, *names)

    def prompt_in(self, screen: str) -> str | None:
        """The permission question on screen, if any: the last lines around
        the first prompt pattern that matches."""
        tail = "\n".join(screen.splitlines()[-18:])
        for rx in self._prompts:
            m = rx.search(tail)
            if m:
                lines = tail.splitlines()
                at = tail[: m.start()].count("\n")
                return "\n".join(ln.rstrip() for ln in lines[max(0, at - 6) : at + 6] if ln.strip())
        return None

    def fatal_in(self, screen: str) -> str | None:
        """The line saying the CLI cannot work (usage limit, signed out)."""
        for ln in screen.splitlines()[-30:]:
            if FATAL.search(ln):
                return ln.strip(" ■•!*")[:240]
        return None

    def menu_options(self, screen: str) -> list[str]:
        """The numbered options of the menu on screen ("1. Review hooks",
        ...), in order; [] when there is none."""
        out = []
        for ln in screen.splitlines()[-18:]:
            m = re.match(r"^\s*(?:[❯>›]\s*)?(\d+)[.)]\s+(.+?)\s*$", ln)
            if m and int(m.group(1)) == len(out) + 1:
                out.append(m.group(2))
        return out

    def option_keys(self, screen: str, n: int) -> list[str]:
        """Keys that choose option n (1-based) of the menu on screen."""
        lines = screen.splitlines()[-18:]
        cur = next((i for i, ln in enumerate(lines) if re.match(r"^\s*[❯>›]\s*\d+[.)]", ln)), None)
        at = next((i for i, ln in enumerate(lines) if re.match(rf"^\s*(?:[❯>›]\s*)?{n}[.)]\s", ln)), None)
        if cur is None or at is None:
            raise ValueError(f"option {n} is not on screen")
        step = "Down" if at > cur else "Up"
        return [step] * abs(at - cur) + ["Enter"]

    def approve_keys(self, screen: str) -> list[str]:
        """Keys that choose yes in the menu on screen. A menu's highlighted
        line is not always yes (Claude Code's folder-trust menu starts on
        "No, exit"), so the cursor is moved to the first option that starts
        with Yes, then Return. With no such menu: the profile's keys."""
        lines = screen.splitlines()[-18:]
        cur = next((i for i, ln in enumerate(lines) if re.match(r"^\s*[❯>›]\s*\S", ln)), None)
        yes = next((i for i, ln in enumerate(lines) if re.match(r"^\s*([❯>›]\s*)?(\d+[.)]\s*)?Yes\b", ln)), None)
        if cur is None or yes is None:
            return list(self.profile.approve)
        step = "Down" if yes > cur else "Up"
        return [step] * abs(yes - cur) + ["Enter"]

    def summary_of(self, output: str) -> str:
        """The CLI's last answer line; else its last line of real text
        (not a border, an empty input box or a status bar)."""
        lines = [ln.strip() for ln in output.splitlines()]
        if self.profile.answer:
            ans = [ln[len(self.profile.answer) :].strip() for ln in lines if ln.startswith(self.profile.answer)]
            if ans:
                return ans[-1][:300]
        chrome = re.compile(r"^([─━═│┃╭╮╰╯\-_=\s]+|[❯>›]\s*|.*(shift\+tab|for shortcuts|auto mode|esc to).*)$")
        return next((ln for ln in reversed(lines) if len(ln) > 3 and not chrome.match(ln)), "")[:300]

    def prompt_count(self, text: str) -> int:
        """Prompt matches in the whole scrollback. A line-by-line CLI leaves
        an answered question on screen; only a higher count is a new one."""
        return sum(len(rx.findall(text)) for rx in self._prompts)

    async def snapshot(self) -> Frame:
        """The pane drawn as an image, for the status page."""
        from PIL import Image, ImageDraw, ImageFont

        text = await self.screen_text()
        img = Image.new("RGB", (COLS * 7 + 16, ROWS * 14 + 16), (24, 24, 22))
        d = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", 11)
        except OSError:
            font = ImageFont.load_default()
        for i, line in enumerate(text.splitlines()[-ROWS:]):
            d.text((8, 8 + i * 14), line[:COLS], fill=(225, 225, 215), font=font)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=70)
        changed = text != self._last_text
        self._last_text = text
        frame = self.ring.push(
            Frame(
                jpeg=buf.getvalue(),
                width=img.width,
                height=img.height,
                t=self.clock.now(),
                changed=changed,
                label=self.label,
            )
        )
        self.frames += 1
        return frame
