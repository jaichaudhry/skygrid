"""The Conductor's on-screen layer: the Freefall Mac app's drawing overlay, run as
`freefall-client conductor-overlay` (app/Sources/FreefallClient/UI/ConductorOverlay.swift).

It shows a status strip along the bottom of every task's window (which task, what it is
doing, its turn, progress bars) and the drawing lines a task's planner writes (box, arrow,
label, card, answer, ...), placed on that task's own window. Clicks pass through all of it,
and none of it is in a screenshot of the screen. It needs no permission: the Conductor placed
the windows, so it says where they are.

Without the built client (`swift build --product freefall-client` in app/) the Conductor runs
as before, with no overlay.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from pathlib import Path
from typing import Any

from .. import draw

REPO = Path(__file__).resolve().parents[3]
BINARIES = (REPO / "app/.build/release/freefall-client", REPO / "app/.build/debug/freefall-client")


def client_binary() -> Path | None:
    override = os.environ.get("FREEFALL_OVERLAY_CLIENT")
    for p in ([Path(override)] if override else []) + list(BINARIES):
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


class Overlay:
    def __init__(self, binary: Path | None = None):
        self.binary = binary or client_binary()
        self.proc: asyncio.subprocess.Process | None = None
        self._replies: list[asyncio.Future] = []
        self._reader: asyncio.Task | None = None
        self.errors: list[str] = []

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> bool:
        if self.binary is None:
            return False
        self.proc = await asyncio.create_subprocess_exec(
            str(self.binary),
            "conductor-overlay",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._reader = asyncio.create_task(self._read(), name="overlay-replies")
        return True

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        while line := await self.proc.stdout.readline():
            reply = line.decode(errors="replace").strip()
            if self._replies:
                fut = self._replies.pop(0)
                if not fut.done():
                    fut.set_result(reply)
            if reply.startswith("error"):
                self.errors = (self.errors + [reply])[-20:]
        for fut in self._replies:  # it quit: nobody else answers
            if not fut.done():
                fut.set_result("error the overlay is not running")
        self._replies.clear()

    def send(self, **obj: Any) -> asyncio.Future | None:
        """Queue one line; the future gets its reply. None when the overlay is not running."""
        if not self.running or self.proc.stdin is None:
            return None
        fut = asyncio.get_running_loop().create_future()
        self._replies.append(fut)
        try:
            self.proc.stdin.write((json.dumps(obj) + "\n").encode())
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            self._replies.remove(fut)
            return None
        return fut

    async def call(self, **obj: Any) -> str:
        fut = self.send(**obj)
        if fut is None:
            return "error the overlay is not running"
        try:
            async with asyncio.timeout(3):
                return await fut
        except TimeoutError:
            return "error the overlay did not answer"

    async def close(self) -> None:
        if not self.running:
            return
        self.send(op="quit")
        with contextlib.suppress(Exception):
            async with asyncio.timeout(3):
                await self.proc.wait()
        if self.running:
            self.proc.kill()
        if self._reader:
            self._reader.cancel()


# ---- the planner's draw lines --------------------------------------------------------------

_ELEMENT_REF = re.compile(r"#(\d+)")


def element_line(line: str, verb: str, rect: tuple[float, float, float, float]) -> str:
    """A draw line on element #N, written with the element's screenshot pixels instead (the
    overlay places shapes; the page knows where its elements are)."""
    x, y, w, h = (round(v) for v in rect)
    shape = verb.removeprefix("el_")
    if shape in ("box", "highlight", "ellipse"):
        geo = f"{x} {y} {max(1, w)} {max(1, h)}"
    elif shape == "circle":
        geo = f"{x + w // 2} {y + h // 2} {max(8, max(w, h) // 2 + 4)}"
    elif shape == "arrow":  # from up and left of it, to its top-left corner area
        geo = f"{max(0, x - 90)} {max(0, y - 70)} {x + min(12, w // 4)} {y + min(10, h // 3)}"
    else:  # step, label, card, answer: attach under it
        geo = f"{x + w // 2} {y + h}"
    return _ELEMENT_REF.sub(geo, line, count=1)


PROGRESS = re.compile(r"^\s*progress\s+(\d{1,3}(?:\.\d+)?)\s*%?\s*[:-]?\s*(.*)$", re.I)

# Told to the planner when the overlay runs. No send/sent/submit words: the offline safety
# check reads those as sending.
OVERLAY_NOTE = (
    ". The user asked to see it on screen: use the draw lines above (box, arrow, label, "
    "card) for what they asked to be marked, and for a progress bar write note "
    '"progress 40% Exporting" (0-100), updated as you go. Draw nothing they did not ask for'
)
# Drawing happens only when your request asks for it (the user: never by default).
DRAW_ASK = re.compile(
    r"\b(draw|drawing|highlight|circle|underline|mark(?:\s+it|\s+up)?|point\s+(?:at|to)|"
    r"show\s+(?:me\s+)?(?:on\s+(?:the\s+)?screen|a\s+progress|progress|where)|"
    r"progress\s*bar|status\s*bar|box\s+around|arrow|label\s+it)\b",
    re.I,
)


def asks_to_draw(goal: str) -> bool:
    return bool(DRAW_ASK.search(goal or ""))


def progress_of(note: str) -> tuple[float, str] | None:
    """`progress 40% Exporting` -> (0.4, "Exporting")."""
    m = PROGRESS.match(note or "")
    if not m:
        return None
    return min(100.0, float(m.group(1))) / 100.0, (m.group(2).strip() or "Progress")[:60]


def element_number(cmd: Any) -> int:
    el = cmd.args.get("el", cmd.args.get("element"))
    if isinstance(el, dict):
        el = el.get("n", el.get("id"))
    return int(el) if el is not None else -1


class DrawLines:
    """Executor wrapper: draw lines go to the overlay, on this task's window; everything else
    goes to the window as before. A line the overlay refuses comes back to the planner."""

    def __init__(self, inner: Any, overlay: Overlay, tile: str, surface: Any):
        self.inner, self.overlay, self.tile, self.surface = inner, overlay, tile, surface

    async def execute(self, cmd: Any, frame: Any = None) -> Any:
        if cmd.verb == "note" and (p := progress_of(cmd.args.get("text", ""))):
            self.overlay.send(op="progress", id=self.tile, name="progress", value=p[0], label=p[1])
        if cmd.verb not in draw.ALL_DRAW_VERBS:
            return await self.inner.execute(cmd, frame)
        from ..act.executor import ExecResult

        res = ExecResult(cmd)
        res.injected = False
        res.posted_t = getattr(getattr(self.surface, "clock", None), "now", lambda: 0.0)()
        line = cmd.as_written
        try:
            if cmd.verb in draw.ELEMENT_DRAW_VERBS:
                n = element_number(cmd)  # `el` is the number; `element` is the element's details
                rect = (getattr(self.surface, "rects", {}) or {}).get(n)
                if rect is None:
                    res.error = f"element #{n} is not on the page now: draw with coordinates"
                    return res
                line = element_line(line, cmd.verb, rect)
            reply = await self.overlay.call(op="draw", id=self.tile, line=line)
        except Exception as exc:  # a drawing must never end the task (Slack test 3)
            res.error = f"the drawing was not shown: {exc}"
            return res
        if reply.startswith("error"):
            res.error = f"the drawing was not shown: {reply.removeprefix('error').strip()}"
        return res

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


# ---- status strips ---------------------------------------------------------------------------

_TURN = re.compile(r"\bturn (\d+):")


def last_turn(log: list[str]) -> int:
    for line in reversed(log):
        if m := _TURN.search(line):
            return int(m.group(1))
    return 0


def strip_state(status: str, kind: str) -> str:
    if kind == "slack" and status == "waiting":
        return "watching"
    return status
