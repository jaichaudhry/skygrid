"""A Conductor task: a goal, the surface it lives on, and how it ends."""

from __future__ import annotations

import re
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

# Lifecycle. `waiting` = no model calls: the task watches its surface for a
# result (research finishing). `needs-approval` = parked on the approvals
# queue; every other task keeps going.
PENDING, BLOCKED, STARTING, RUNNING, WAITING, NEEDS_APPROVAL, DONE, FAILED, STOPPED = (
    "pending",
    "blocked",
    "starting",
    "running",
    "waiting",
    "needs-approval",
    "done",
    "failed",
    "stopped",
)
LOG_DIR = Path.home() / ".freefall" / "conductor-logs"  # one file per task per day
FINAL = {DONE, FAILED, STOPPED, BLOCKED}

MAX_OUTPUT_CHARS = 6000  # what one task hands to the next


@dataclass
class TaskSpec:
    id: str
    goal: str
    surface: dict[str, Any]  # {"kind": "chrome", "url": "..."}
    after: list[str] = field(default_factory=list)
    # After the goal's run: "settle" waits (no model calls) until the page
    # stops changing, for answers that stream in (research, long replies).
    wait: str | None = None
    wait_max_s: float = 1800.0
    settle_s: float = 8.0
    # What the task hands to tasks that come `after` it: "page-text" = the
    # text that appeared on the page during the task; "summary" = the
    # planner's own done summary.
    output: str = "summary"
    max_turns: int | None = None
    max_seconds: float | None = None  # this task's time limit (default: the fleet's): long jobs like video generation
    # Your goal already says to type and send here (a chat with an AI, a
    # search box): typing, clicking and Return/Tab go through without asking
    # and are logged. Every other line still asks when the gate says so.
    trusted: bool = False
    # Trust the Conductor gave by itself (a window your voice opened), not you: only plain typing,
    # moving around and searching go unasked. `may` names what your own words also asked for:
    # "send" (ask ChatGPT ...), "delete" ("delete the last clip"). See approvals.limited_line.
    limited: bool = False
    may: list[str] = field(default_factory=list)
    within: str = ""  # a later turn in that task's window, after it (and after its earlier turns)
    files: str = ""  # a folder its work lands in (an export): done once the files it asks for are there
    model: str = ""  # this task's planner, "vendor:model" (default: the fleet's): a cheaper one for easy tasks
    alone: bool = False  # with `in`: runs even when a step before it in that window failed (five separate searches)
    # Runs after these end, however they end (a follow-up in the same
    # window); `after` instead needs them to succeed.
    follows: list[str] = field(default_factory=list)
    # Your own message, from `conduct say` (typed or spoken): {"to": "robin", "text": "..."}.
    # A Slack send of exactly these words to that person goes without asking (sendpolicy.py).
    dictated: dict | None = None
    spoken: bool = False  # said out loud: its result shows on screen when it ends
    live: bool = False  # heard by live mode's always-open mic: every send asks first

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "TaskSpec":
        known = {
            "id",
            "goal",
            "surface",
            "after",
            "wait",
            "wait_max_s",
            "settle_s",
            "output",
            "max_turns",
            "max_seconds",
            "trusted",
            "model",
            "in",
            "files",
            "alone",
        }
        extra = set(d) - known
        if extra:
            raise ValueError(f"task {d.get('id')!r}: unknown keys {sorted(extra)}")
        for k in ("id", "goal") if d.get("in") else ("id", "goal", "surface"):
            if not d.get(k):
                raise ValueError(f"task needs {k!r}: {d}")
        surface = d.get("surface") or {}
        if isinstance(surface, str):
            surface = {"kind": "chrome", "url": surface}
        return TaskSpec(
            id=str(d["id"]),
            goal=str(d["goal"]),
            alone=bool(d.get("alone")),
            surface=dict(surface),
            after=list(d.get("after") or []),
            wait=d.get("wait"),
            wait_max_s=float(d.get("wait_max_s", 1800.0)),
            settle_s=float(d.get("settle_s", 8.0)),
            output=d.get("output", "summary"),
            max_turns=d.get("max_turns"),
            max_seconds=float(d["max_seconds"]) if d.get("max_seconds") else None,
            trusted=bool(d.get("trusted", False)),
            model=str(d.get("model") or ""),
            within=str(d.get("in") or ""),
            files=str(d.get("files") or ""),
        )


@dataclass
class Task:
    spec: TaskSpec
    status: str = PENDING
    summary: str = ""
    output: str = ""
    files: list[str] = field(default_factory=list)  # the files it made, where its work ends in files
    error: str | None = None
    started: float | None = None
    ended: float | None = None
    model_turns: int = 0
    log: list[str] = field(default_factory=list)
    compacted: bool = False  # an old finished task: output and log trimmed (Conductor._compact)
    surface: Any = None

    @property
    def id(self) -> str:
        return self.spec.id

    def note(self, msg: str) -> None:
        if self.log and self.log[-1].endswith(" " + msg):
            return  # the planner prints some lines twice (console + events)
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.log.append(line)
        del self.log[:-200]
        # Kept on disk too: stopping a run lost the log of what a task typed and where (2026-12-18).
        try:
            from . import runlog

            if runlog.CURRENT is not None:
                path = runlog.CURRENT.task_log(self.id)  # this run's folder: runs never mix
            else:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                path = LOG_DIR / f"{time.strftime('%Y%m%d')}-{self.id}.log"
            from ..typed_text import scrub

            with open(path, "a") as f:
                f.write(scrub(line) + "\n")  # what was typed shows as its length on disk; self.log keeps it
        except OSError:
            pass

    def public(self) -> dict[str, Any]:
        s = self.surface
        return {
            "id": self.id,
            "goal": self.spec.goal,
            "status": self.status,
            "summary": self.summary,
            "error": self.error,
            "after": self.spec.after,
            "turns": self.model_turns,
            "output_chars": len(self.output),
            "surface": self.spec.surface.get("kind"),
            "started": self.started,
            "ended": self.ended,
            "log": self.log[-8:],
            "frames": getattr(s, "frames", 0),
        }


def fill_goal(goal: str, outputs: dict[str, str], files: dict[str, list[str]] | None = None) -> str:
    """`{research.output}` in a goal becomes that task's output, `{video.files}` the files it made."""
    for tid, made in (files or {}).items():
        goal = goal.replace("{" + tid + ".files}", ", ".join(made))
    for tid, text in outputs.items():
        goal = goal.replace("{" + tid + ".output}", text[:MAX_OUTPUT_CHARS])
    return goal


def new_text(before: str, after: str) -> str:
    """Lines on the page now that were not there before (order kept)."""
    seen = set(before.splitlines())
    lines = [ln for ln in after.splitlines() if ln.strip() and ln not in seen]
    # Once each: an app's Accessibility text names most things twice ("Copy\nCopy").
    return "\n".join(dict.fromkeys(lines))


def _echoes(lines: list[str], asked: list[str]) -> list[int]:
    """Which lines give a question back."""
    questions = [q for q in (" ".join(a.split()) for a in asked) if len(q) >= 12]
    flat = [" ".join(ln.split()) for ln in lines]
    return [
        i for i, ln in enumerate(flat) if any(q[:40] in ln or (len(ln) >= 20 and q.startswith(ln)) for q in questions)
    ]


def reply_text(before: str, page: str, asked: list[str], buttons: set[str] = frozenset()) -> str:
    """The answer to a question just sent, from the page as it is now. Lines after the question
    count even if the page had the same ones before: the Claude app still showed an earlier chat
    of the same request, and a caption that came out word for word the same was dropped, so
    CapCut never got it (2026-12-24). What follows the last new line is the window's own."""
    lines = [ln for ln in page.splitlines() if ln.strip()]
    seen, echoes = set(before.splitlines()), _echoes(lines, asked)
    new = [i for i, ln in enumerate(lines) if ln not in seen]
    if echoes and new and new[-1] > echoes[-1]:
        got = "\n".join(dict.fromkeys(lines[echoes[-1] : new[-1] + 1]))
    else:
        got = new_text(before, page)
    return answer_only(got, asked, buttons)


def answer_only(text: str, asked: list[str], buttons: set[str] = frozenset()) -> str:
    """What came after the question: the next step takes each line of it as something to use. The
    Claude app's text gave the question back and "Message 1 of 4" labels, and Reminders got them
    as craft supplies (2026-12-24). Nothing left: the text as it came."""

    def flat(s: str) -> str:
        return " ".join(s.split())

    questions = [q for q in map(flat, asked) if len(q) >= 12]
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if echoes := _echoes(lines, asked):
        lines = lines[echoes[-1] + 1 :]
        while lines and any(flat(lines[0]) in q for q in questions):  # a question of several lines
            lines.pop(0)
    kept = []
    for i, ln in enumerate(lines):
        said = flat(ln).partition(": ")[2]
        if (
            flat(ln) in buttons
            or not re.search(r"\w", ln)
            or re.fullmatch(r"\w+ \d+ of \d+|\d?\d:\d\d( [AP]M)?", flat(ln))
        ):
            continue  # a button's name, a bullet alone, a screen reader's place label, the time
        if said and said in map(flat, lines[i + 1 : i + 4]):
            continue  # "Somebody responded: X", and then X itself
        kept.append(ln)
    return "\n".join(kept) or text
