"""Run many tasks at once, each with its own planner and surface.

The Conductor holds Freefall's acting lock once for the whole fleet (so a
normal Freefall run cannot act at the same time) and gives every task its
own Brain: own frames, own element table, own executor, own safety gate
whose confirmations go to the shared approvals queue.
"""

from __future__ import annotations

import asyncio
import subprocess
import hashlib
import re
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..brain import Brain, BrainConfig
from ..clock import SessionClock
from ..elements import element_name, element_role, quote
from ..safety import SafetyGate
from ..safety.acting import acting
from ..tasks import TaskStore
from . import task as T
from . import runlog, sendpolicy
from .overlay import OVERLAY_NOTE, DrawLines, Overlay, asks_to_draw, last_turn, strip_state
from .stuck import SentGuard, StuckGuard, TypedSentGuard
from .approvals import ApprovalQueue
from ..decide import base as dq
from .chrome import AgentChrome
from .layout import CHROME_MIN, grid, side_by_side
from .surfaces.cdp import CdpSurface
from .surfaces.terminal import TerminalSurface

KINDS = {"chrome", "terminal", "vscode", "slack", "spotify", "app"}
APP_KINDS = {"vscode", "slack"}  # Electron apps, one window each, over CDP

SURFACE_NOTE = {
    "chrome": (
        "You are working inside ONE browser window, the screenshot. Other windows on this Mac belong to "
        'other tasks: never switch apps. To go to another site use open "https://...".'
    ),
    "vscode": (
        "You are working inside ONE VS Code window, the screenshot (its own instance, not the user's). Other "
        "windows belong to other tasks: never switch apps. VS Code shortcuts work (cmd+p opens a file, "
        "cmd+s saves)."
    ),
    "app": (
        "You are working inside ONE window of a Mac app, the screenshot (its own window only: other windows "
        "are left out of it). Other windows belong to other tasks: never switch apps. Listed controls can be "
        "pressed with press #N; otherwise click X Y, double, drag X1 Y1 X2 Y2, type and press. A wide item "
        "in the list shows its exact box (box LEFT,TOP-RIGHT,BOTTOM): aim at those numbers, not at pixels "
        "you guess. To trim a clip, drag from exactly its edge (its box's RIGHT or LEFT) at its middle "
        "height. Dragging works (clips, sliders, a playhead). If something you tried does nothing, try the "
        "app's own buttons or keyboard shortcuts instead (zoom with its + button or cmd+=). The Mac's menu bar "
        "is not in the screenshot and cannot be clicked: for a menu command press its shortcut (cmd+n new, "
        "cmd+z undo, cmd+s save). If a window or dialog looks the same a few seconds after you clicked its "
        "button, the click did not take: click it again, do not assume it worked. To replace what a text box holds: click in it, press cmd+a, then type. When the app "
        "opens a dialog or a file picker, it shows on top and you act on it directly. To pick files in a "
        "Mac file picker, in one turn: press cmd+shift+g, type the full path of ONE of the files (e.g. "
        "~/Movies/Clips/take-1.mp4) and press return, which selects that file inside its folder; then press "
        "cmd+a, which selects all the files in that folder; then press return to Open or Import them. Never "
        "select or import a folder itself. Then wait and look at the app: imported files take a moment to "
        "show, and they may show after the ones already there. If the picker takes only one file at a time "
        "(cmd+a selects nothing more), import them one by one, opening the picker again for each. Before done, "
        "check the numbers the task is about (a length, a value) really changed. After each action look for "
        "anything it changed that the task did not ask for (an item gone, cut or moved, a length that "
        "dropped): if so, undo at once with the app's Undo button or cmd+z, before anything else."
    ),
    "slack": (
        "You are working inside the user's Slack window, the screenshot. Other windows belong to other "
        "tasks: never switch apps. Never send a message unless the goal says to; a send may ask the user "
        "first. When the goal says to send, send it (Return): if the user must approve, they are asked "
        "for you, so never stop to ask them yourself with a say line."
    ),
}


class CliBlocked(RuntimeError):
    """The CLI says it cannot do any work (usage limit, signed out)."""


def asks_user(said: str, goal: str) -> bool:
    """Whether a planner's last words are a question for you. Text quoted in the goal (the
    question it was told to send to ChatGPT) does not count (soak run 5: 'Sent: ... what
    is bloom filters?')."""
    import re

    for q in re.findall(r"'([^']{4,})'|\"([^\"]{4,})\"", goal):
        said = said.replace(q[0] or q[1], "")
    return said.rstrip().rstrip("\"'").rstrip().endswith("?")


HOW_NOTE = (
    ". When you work out how to do something you will have to do again in this task (a control that "
    "was hard to find, a sequence of steps that worked), write it down right away as a note starting "
    "with HOW: and the exact steps, and follow that note the next time"
)
SETTLE_NOTE = (
    ". Your part is over as soon as your text shows in the conversation: that is done. The "
    "answer may still be loading; do not wait for it, it is collected for you"
)


_NUM = re.compile(r"\d[\d,.]*\d|\d")
_NAME = re.compile(r"\b[A-Z][A-Za-z\u00C0-\u024F'-]{3,}\b")


# Names of the sites and apps themselves: on every page of theirs, so never proof of an answer
# (soak run 8: "results are shown in DuckDuckGo" was accepted on the name alone).
_SITE_NAMES = {
    "google",
    "duckduckgo",
    "bing",
    "wikipedia",
    "chatgpt",
    "openai",
    "claude",
    "anthropic",
    "slack",
    "spotify",
    "youtube",
    "chrome",
    "safari",
    "code",
    "codex",
}


def toast_text(t: T.Task) -> str:
    """A finished spoken task, in a line: what it found, or why it stopped."""
    if t.status == T.DONE:
        text = t.summary or "done"
        text = re.sub(r"^verified complete by step_done.*$", "Done", text)
        return " ".join(text.split())[:200]
    return f"{t.status}: {' '.join((t.error or '').split())[:180]}"


def asked_text(goal: str) -> str:
    """The text a reply-waiting task types, from the goal's quotes: "ask: 'In one sentence,
    what is X?' and send it" -> "In one sentence, what is X?"."""
    quoted = re.findall(r"'(.+?)'(?=[\s.,;:!)]|$)", goal)
    return " ".join(max(quoted, key=len).split()) if quoted else ""


def answer_terms(summary: str, task: str) -> list[str]:
    """The facts a done line reports: its numbers and capitalised names, leaving out any
    the task itself contains (a repeated question proves nothing) and the first word."""
    lowtask = task.lower()
    terms = [n.replace(",", "").rstrip(".") for n in _NUM.findall(summary)]
    terms = [n for n in terms if n and n not in lowtask.replace(",", "")]
    words = summary.split()
    first = words[0] if words else ""
    terms += [
        w
        for w in _NAME.findall(summary)
        if w != first and w.lower() not in lowtask and w.lower().rstrip("'s") not in _SITE_NAMES
    ]
    return terms


def grounded(summary: str, task: str, page: str) -> bool:
    """Whether every fact a done line reports is in the page's text (soak run 7: the right
    answer, '384,400 km', rejected at p 0.20 because the screenshot showed only pictures)."""
    terms = answer_terms(summary, task)
    if not terms:
        return False
    text = page.replace(",", "").lower()
    return all(t.lower() in text for t in terms)


CHANGED_SINCE_START = dq.Question(
    name="changed_since_start",
    kind="choice",
    instructions=(
        "The first screenshot was taken BEFORE the task started; the second is NOW. First: does the task ask "
        "to change anything in the window (edit, cut, trim, add, delete, set, type)? If it only asks to look, "
        "read, tell or report, answer read_only. Otherwise compare the specific things the task is about (a "
        "length, a time, a number, a position, text) BEFORE and NOW, using the window text when it has them: "
        "as_asked if the change happened by roughly the amount asked; nothing_needed if they read the same and "
        "that is right, because the task itself says to change nothing in this case ('if it is already "
        "shorter, change nothing') and that case holds BEFORE; unchanged if they read the same and a change "
        "was needed; "
        "too_much if they changed far more than asked (trimmed 6 seconds when 1 was asked) or other things "
        "changed that should not have."
    ),
    options=["read_only", "as_asked", "nothing_needed", "unchanged", "too_much"],
)
SUMMARY_COMPLETE = dq.Question(
    name="summary_complete",
    kind="choice",
    instructions=(
        "The task, then the agent's own words as it said it was done. Judge only those words: complete if "
        "they say everything the task asks for was done; incomplete if they say any part is missing, not "
        "added, not done, partial, not confirmed or out of steps."
    ),
    options=["complete", "incomplete"],
)
# "Sent; Claude is now responding" was called incomplete three times, and the question sent again (2026-12-24).
SENT_IS_ALL = (
    "\nThe agent's part is only to send the message. The reply is waited for and collected by someone "
    "else: a reply still being written, or not mentioned, is not a missing part."
)
NOBODY_THERE = (
    "Nobody is there to answer a question during this task: decide yourself and carry on until it is done. If "
    "what you need is not in view, scroll down or open one of the results; the window may be small, with more "
    "of the page below."
)
REPORT_GIVEN = dq.Question(
    name="report_given",
    kind="choice",
    instructions=(
        "A task and the agent's closing words. Does the task ask only to look, read, find, list or summarise "
        "and tell the answer? If it asks to change, send, add, open, play or make anything, answer "
        "asks_for_action. Otherwise the closing words ARE the result: report_given if they contain the answer "
        "itself (the list, the facts), no_report if they only say it was done, or say it could not be."
    ),
    options=["asks_for_action", "report_given", "no_report"],
)

START_WORDS = 0.7  # of the start sentence's words, heard in any order
START_JOIN_S = 25.0  # live mode: a pause ends a sentence, so those heard this recently count together
START_QUIET_S = 15.0  # live mode: after the start, the rest of what you were saying is not a command


def words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", plain(text).lower().replace("'", "")))


def plain(text: str) -> str:
    """Words only, quotes and dashes as typed: Notes turned "people's" into a curly one, and a section
    typed in full was refused four times (2026-12-24)."""
    return " ".join(
        text.translate(
            str.maketrans(
                {
                    "\u2018": "'",
                    "\u2019": "'",
                    "\u201c": '"',
                    "\u201d": '"',
                    "\u2013": "-",
                    "\u2014": "-",
                    "\u2026": "...",
                }
            )
        )
        .replace("--", "-")
        .split()
    )


TYPED_LONG = 60  # characters: prose, not a name or a number
DONE_OVERRULE_FLOOR = 0.3  # below this, "the window changed as asked" does not make a task done
DOWNLOADS_COMPLETE = dq.Question(
    name="downloads_complete",
    kind="choice",
    instructions=(
        "The task, then the files in its download folder, and which of them are new since the task started. "
        "Count how many files the task asks to be downloaded (three videos: 3; one video: 1). all if at least "
        "that many are in the folder (counting new ones and ones the task says were there already; more is "
        "fine); missing if fewer are; unclear if the task does not say how many. When the task allows either "
        "one joined file or one file per part, the agent's own notes and closing words say which it made: "
        "separate parts it made (or 'clips', plural) need that many files. A video's length is given: when the "
        "task says how long its video is, one under half or over twice that is wrong and does not count. For an "
        "export, only a new file counts."
    ),
    options=["all", "missing", "unclear"],
)
FILE_WORDS = re.compile(
    r"\b(import|imports|importing|open (?:the )?files?|attach\w*|upload\w*|save as|export\w*|"
    r"file picker|choose (?:a |the )?files?|select (?:the )?files?)\b",
    re.I,
)


def wants_files(goal: str) -> bool:
    """The task asks to pick files in a dialog: only then may a file dialog be worked."""
    return bool(FILE_WORDS.search(goal))


SETTLE_ANSWER_CHARS = 300  # this much new text in the window: an answer is there
SETTLE_NO_ANSWER_S = 120  # still none after this long: take what is there


def front_name() -> str:
    """The name of the app in front now, as `app = "..."` gives it."""
    try:
        asn = subprocess.run(["/usr/bin/lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout.strip()
        out = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.match(r'"([^"]+)" ASN:|"(?:LSDisplayName|name)"="([^"]+)"', out.strip())
    return (m.group(1) or m.group(2)) if m else ""


def front_bundle() -> str:
    """The app in front now (its bundle id), with no permission asked: `lsappinfo`."""
    try:
        asn = subprocess.run(["/usr/bin/lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout.strip()
        out = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "bundleid", asn], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r'"CFBundleIdentifier"="([^"]+)"|bundleID="([^"]+)"', out)
    return (m.group(1) or m.group(2)) if m else ""


def text_changes(before: str, now: str, limit: int = 600) -> tuple[str, str]:
    """The words that appeared and disappeared between two window texts, in their order."""
    b, n = before.split(), now.split()
    bs, ns = set(b), set(n)
    added = " ".join(dict.fromkeys(w for w in n if w not in bs))
    removed = " ".join(dict.fromkeys(w for w in b if w not in ns))
    return added[:limit], removed[:limit]


def did_lines(log: list[str], limit: int = 40) -> list[str]:
    """What the agent did, from its task's log: the lines it sent, and new windows it followed."""
    out = []
    for line in log:
        m = re.match(r"\S+ cmd [\d.]+\s+(.*)", line)
        if m and not m.group(1).startswith(("done", "say", "note", "wait", "inspect", "box")):
            out.append(m.group(1)[:140])
        elif " opened a new window (" in line:
            out.append(line.split(" ", 1)[1][:140])
    return out[-limit:]


FILE_QUIET_S = 2.0  # a new file untouched this long is finished


def media_seconds(path: Path) -> float | None:
    """An MP4 or MOV file's length from its header. None: another kind of file. 0.0: a video whose
    header is not there yet (an app writes it last), so still being written."""
    try:
        end = path.stat().st_size
        with open(path, "rb") as f:
            if f.read(12)[4:8] != b"ftyp":
                return None
            pos, stop, inside = 0, end, False
            while pos + 8 <= stop:
                f.seek(pos)
                head = f.read(16)
                size, kind, skip = int.from_bytes(head[:4], "big"), head[4:8], 8
                if size == 1:
                    size, skip = int.from_bytes(head[8:16], "big"), 16
                elif size == 0:
                    size = stop - pos
                if size < skip or pos + size > end:
                    return 0.0  # cut short: not all written
                if kind == b"moov" and not inside:
                    pos, stop, inside = pos + skip, pos + size, True
                    continue
                if kind == b"mvhd" and inside:
                    f.seek(pos + skip)
                    b = f.read(32)
                    scale, length = (
                        (int.from_bytes(b[20:24], "big"), int.from_bytes(b[24:32], "big"))
                        if b[0] == 1
                        else (int.from_bytes(b[12:16], "big"), int.from_bytes(b[16:20], "big"))
                    )
                    return length / scale if scale else 0.0
                pos += size
    except (OSError, IndexError):
        return None
    return 0.0


APP_STATE_CHARS = 16_000  # of a window's named controls, for the done check
START_TEXT_CHARS = 1500  # of a window's text, BEFORE and NOW, for the planner and the done check


def full_report(summary: str, answers: list[str]) -> str:
    """What a task hands to the ones after it: its written answers, then its closing words. Gmail
    wrote its six lines with answer and closed with "Reviewed the newest 15 emails; nothing was
    changed.": only that sentence was passed on, and it became a reminder (2026-12-23)."""
    written = "\n".join(a.strip() for a in answers if a.strip())
    summary = (summary or "").strip()
    if not written or written in summary:
        return summary
    return f"{written}\n(Closing note: {summary})" if summary and summary not in written else written


class FleetBrain(Brain):
    """A Brain for one task's surface. Its run does not take the acting
    lock itself (the Conductor holds it once for every task), and keyboard
    focus comes from the surface, so the gate knows what a space or Return
    would press."""

    def _turn_frame(self, turn: int, frame) -> None:
        if runlog.CURRENT is not None and getattr(frame, "jpeg", None):
            runlog.CURRENT.frame(getattr(self, "task_id", "task"), turn, frame.jpeg)
        self._tell_new_files()

    def _tell_new_files(self) -> None:
        """A finished file new in the step's folder is told to the planner once, at the next turn:
        CapCut's export was in the folder, and the planner watched a 'Generating 0%' share preview
        until it ran out of turns, then exported again (2026-12-21)."""
        files = self._download_files()
        before = getattr(self, "downloads_before", None)
        if files is None or before is None:
            return
        told = self.__dict__.setdefault("_told_files", set())
        fresh = [n for n in self._new_files(files[0]) if n not in told]
        if fresh and not files[1]:
            told.update(fresh)
            self.feedback.append(
                f"New in the task's folder {self.downloads}: {self._listed(fresh)}. If that is "
                "what the task makes, it is done: close any window it left open and finish."
            )

    surface: Any = None

    def acting(self):
        return nullcontext()

    def client_focus(self) -> dict | None:
        return getattr(self.surface, "focused", None)

    async def _asked_now_shows(self) -> tuple[int, int] | None:
        """(before, now) counts of the asked text outside text boxes, or None."""
        sent = getattr(self, "sent_check", None)
        if not sent or not hasattr(self.surface, "posted_text"):
            return None
        asked, before = sent
        try:
            return before, " ".join((await self.surface.posted_text()).split()).count(asked)
        except Exception:
            return None

    async def _still_unsent(self) -> bool:
        """A Slack task meant to send, with its message still in the box: not done (the
        screenshot check took a typed message for a sent one, Slack test 3)."""
        # Your goal, not the whole task text: the Slack note says "never send unless the goal says
        # to", which read as "do not send" (Slack test 3).
        if getattr(self, "kind", "") != "slack" or not sendpolicy.wants_send(getattr(self, "goal", "") or ""):
            return False
        left = await sendpolicy.unsent(self.surface)
        if left:
            self.print(f'not done: the message is still in the message box, unsent ("{left[:60]}")')
            self.feedback.append(
                "Your message is still in the message box: it has not been sent. Press return "
                "to send it, then check it shows in the conversation."
            )
        return bool(left)

    async def _typed_and_sent(self) -> bool:
        g = getattr(self, "typed_guard", None)
        if g is not None and await g.sent():
            self.print(f'done: the message shows in the conversation ("{g.typed[:60]}")')
            return True
        return False

    briefing: str = ""  # what the Conductor tells the planner about this window, beside your goal

    def _planner_task(self) -> str:
        """Your goal and the briefing. `self.task` is the goal alone: Freefall's rules read it as what
        you asked for, and the briefing's own words ("send", "go to", an app window's text) made a
        search look like a send."""
        return f"{self.task}\n\n({self.briefing})" if self.briefing else self.task

    def _judged_task(self) -> str:
        """An app window's done check reads your goal and what the agent did, not the planner's whole
        briefing with the window's old text: on that, three clips correctly in place scored 0.12, 0.6
        and 0.9, and the planner, told it had failed, started a new project. With this, 0.9 three
        times, and wrong screens stayed under 0.2 (CapCut, 2026-12-22)."""
        goal = getattr(self, "goal", "")
        if getattr(self, "kind", "") != "app" or not goal:
            return self._planner_task()  # with the briefing: "asked is done, the reply comes later"
        did = getattr(self, "did", None)
        lines = did() if did is not None else []
        if not lines:
            return goal
        return f"{goal}\nWhat the agent did in this window, in order (from the log): {'; '.join(lines)}"

    async def _app_state(self, frame) -> str:
        """An app window's done check gets every named control, once each. Freefall's first 40 were
        CapCut's side menus: the clips and the total length came after the cut, and a finished
        timeline scored 0.04 five times of five; with all of them, 0.9 (2026-12-22)."""
        if getattr(self, "kind", "") != "app" or self.elements is None:
            return await super()._app_state(frame)
        table = self.elements.for_frame(frame.width, frame.height)
        if not table or table.frame_seq < frame.seq:
            return ""
        rows = []
        for el in table.elements.values():
            name, value = element_name(el), el.get("value")
            if name or value:
                rows.append(
                    f"{element_role(el)} {quote((name or '')[:80])}"
                    + (f" = {quote(str(value)[:80])}" if value and value != name else "")
                )
        state = "; ".join(dict.fromkeys(rows))[:APP_STATE_CHARS]
        return f"\nApp state from accessibility (untrusted app text): {state}" if state else ""

    async def _changed_since_start(self, summary: str) -> bool | None:
        """An app window's task said done: did what it was asked to change change? The done
        check saw only the last screenshot, which matched the planner's own words ("the total
        length is 8.27") though the trim never happened (CapCut, 2026-12-18). Compared with the
        screenshot from before the task, it shows."""
        start = getattr(self, "start_frame", None)
        now = self.ring.newest()
        if getattr(self, "kind", "") != "app" or start is None or now is None or now is start:
            return None
        text = f"Task: {getattr(self, 'goal', '') or self.task}\nThe agent says it is done: {summary}"
        start_text = getattr(self, "start_text", "")
        try:
            now_text = await self.surface.page_text()
        except Exception:
            now_text = ""
        if start_text or now_text:
            # What changed in the window's text, exactly: compared in full, a busy window's new file
            # names fell past a cut-off and an import read as "unchanged" (CapCut, 2026-12-18).
            added, removed = text_changes(start_text, now_text)
            text += (
                f"\nWindow text that APPEARED since the start: {added or '(none)'}"
                f"\nWindow text that DISAPPEARED: {removed or '(none)'}"
            )
        answers = await self._decide([CHANGED_SINCE_START], text=text, images=[start, now])
        said = answers[0].choice if answers else None
        if said not in {"as_asked", "nothing_needed", "unchanged", "too_much"}:
            # Nothing to compare for a task that only reads (or no answer): the usual check stands. It
            # refused "tell me the total length" 4 times as "nothing changed" (2026-12-18).
            if said:
                self.print(f"changed since the start: {said}")
            return None
        self.print(f"changed since the start: {said}")
        if said in {"as_asked", "nothing_needed"}:
            return True
        self.print("not done: compared with the screen before the task, the change asked for is not what happened")
        self.feedback.append(
            "You wrote done, but compared with the window before the task, the change it asks for "
            "did not happen as asked: nothing changed, or more or less than asked (check the numbers "
            "against the ones from the start). If you went too far, undo with the app's Undo "
            "button, then continue."
        )
        return False

    async def _typed_shows(self) -> bool:
        """The task's work was writing something long, and the window's whole text has all of it, more
        times than at the start. Not for a message to send: that is there before it is sent."""
        long = [x for x in getattr(getattr(self, "executor", None), "typed", []) if len(x) >= TYPED_LONG]
        if not long or getattr(self, "waits_after", False):
            return False
        try:
            now = plain(await self.surface.page_text())
        except Exception:
            return False
        start = plain(getattr(self, "start_text", "") or "")
        return all(now.count(plain(x)) > start.count(plain(x)) for x in long)

    def _own_notes(self) -> list[str]:
        try:
            return [n[:200] for n in self.tasks.notes(self.note_task_id, limit=12)]
        except Exception:
            return []

    def _download_files(self) -> tuple[list[str], list[str]] | None:
        """A window with its own downloads folder: the files in it, and the ones still coming."""
        folder = getattr(self, "downloads", None)
        if folder is None:
            return None
        names = (
            sorted(p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith("."))
            if folder.is_dir()
            else []
        )
        # Still coming: a browser's partial file, or a new one still being written. CapCut writes its
        # export under the final name; told "finished" halfway, the planner would close the export.
        new = set(self._new_files(names))
        partial = [
            n
            for n in names
            if n.endswith((".crdownload", ".download", ".part")) or (n in new and self._being_written(folder / n))
        ]
        return [n for n in names if n not in partial], partial

    def _new_files(self, names: list[str]) -> list[str]:
        """Those not there when the task started, or written again since (an export over the last one)."""
        before = getattr(self, "downloads_before", None)
        if before is None:
            return []
        stamps = getattr(self, "downloads_stamps", {})
        return [n for n in names if n not in before or (n in stamps and stamps[n] != self._stamp(self.downloads / n))]

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int]:
        try:
            st = path.stat()
            return st.st_size, st.st_mtime_ns
        except OSError:
            return 0, 0

    @staticmethod
    def _being_written(path: Path) -> bool:
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return True
        return 0 <= age < FILE_QUIET_S or media_seconds(path) == 0.0

    def _listed(self, names: list[str]) -> str:
        """The names, with each video's length."""
        lengths = {n: media_seconds(self.downloads / n) for n in names}
        return ", ".join(f"{n} ({lengths[n]:.1f} seconds long)" if lengths[n] else n for n in names)

    async def _early_done(self) -> float | None:
        if self._download_files() is not None:
            # Its work ends in files: the screen looking done is not enough. Flow's window read done
            # at p 0.90 with 1 of 3 clips downloaded and the third never made (2026-12-18).
            return None
        if getattr(self, "kind", "") == "app":
            # The planner has not said done, and only it knows what is left: music just added at 0:15
            # and running to 2:24 "looked done" at p 0.85 before the planner could move and trim it
            # (CapCut, 2026-12-22); a delete did at p 0.90 one turn in (2026-12-18).
            return None
        if await self._still_unsent():
            return 0.0
        if await self._typed_and_sent():
            return 1.0
        # The early check judged a stale screenshot (p 0.08) right after the question was sent,
        # and the planner sent it again (soak run 10). The page text says at once.
        counts = await self._asked_now_shows()
        if counts and counts[1] > counts[0]:
            self.print(f"early done: the asked text shows in the conversation ({counts[0]} -> {counts[1]})")
            return 1.0
        p = await super()._early_done()
        if getattr(self, "owes_answer", False) and p is not None:
            # Its result is what the planner writes with done. A results page "looked done" at p 0.90
            # while the forecast was being written: the task ended without it, and the next task was
            # handed "verified complete" (2026-12-29).
            return min(p, float(self.cfg.early_done_threshold or 1.0) - 0.01)
        return p

    async def _verify_done(self, summary: str, retry_until: float | None = None) -> float | None:
        p = await self._verify_done_inner(summary, retry_until)
        self.last_done_p = p
        return p

    async def _verify_done_inner(self, summary: str, retry_until: float | None = None) -> float | None:
        if getattr(self, "kind", "") == "app" or getattr(self, "downloads", None) is not None:
            # Its own words first: "only the title was added; captions 1 to 4 are still missing" passed
            # at p 0.90 on a screen showing the title (CapCut, 2026-12-21).
            answers = await self._decide(
                [SUMMARY_COMPLETE],
                text=f"Task: {getattr(self, 'goal', '') or self.task}\nThe agent says: {summary}"
                + (SENT_IS_ALL if getattr(self, "waits_after", False) else ""),
            )
            made = self._download_files() if getattr(self, "kind", "") == "app" else None
            if answers and answers[0].choice == "incomplete" and made and self._new_files(made[0]):
                # "I could not open that folder to confirm" with the export on disk: the file check
                # below decides, not its modesty (CapCut, 2026-12-22).
                self.print("its words sound unsure, but a new file is in its folder: the files decide")
            elif answers and answers[0].choice == "incomplete":
                self.print("not done: its own summary says part of the task is missing")
                self.feedback.append(
                    "You wrote done, but your own words say part of the task is not done. "
                    "Do the missing part, then check the screen before saying done."
                )
                return 0.0
        files = self._download_files()
        delivered = False
        if files is not None:
            if files[1]:  # a file landed this moment: a short look again before refusing
                await asyncio.sleep(FILE_QUIET_S + 0.2)
                files = self._download_files() or files
            done, coming = files
            if coming:
                self.print(f"not done: {len(coming)} download(s) still coming")
                self.feedback.append(
                    f"You wrote done, but {len(coming)} download(s) are still in progress: "
                    "wait for them, then check again."
                )
                return 0.0
            had = getattr(self, "downloads_before", None)
            if had is None:
                had = self.downloads_before = set(done)  # first look: all were there before
            new = self._new_files(done)
            listing = (
                f"Files in this window's download folder now ({len(done)}): "
                + (self._listed(done) if done else "none")
                + f"; new since the task started ({len(new)}): "
                + (self._listed(new) if new else "none")
            )
            # Asked on its own: in the summary, the judge passed 2 of 3 clips at p 0.85 (Flow, 2026-12-18).
            # With its own notes and closing words: Flow made 4 separate beats, downloaded beat 3, said
            # "Downloaded the clips", and 1 file passed as the one joined video the goal allowed (2026-12-21).
            answers = await self._decide(
                [DOWNLOADS_COMPLETE],
                text=(
                    f"Task: {getattr(self, 'goal', '') or self.task}\n{listing}\n"
                    f"The agent's notes: {' | '.join(self._own_notes()[-12:]) or 'none'}\nThe agent says: {summary}"
                ),
            )
            said = answers[0].choice if answers else None
            self.print(f"downloads: {said} ({len(done)} in the folder)")
            if said == "missing":
                self.feedback.append(
                    f"You wrote done, but the task's downloads are not all there. {listing}. "
                    "This list is read from the disk: a file not in it was never made, whatever "
                    "you remember doing (a click may not have taken). Do that step again now and "
                    "make or download the missing ones, then check again."
                )
                return 0.0
            delivered = said == "all" and bool(new)
            summary += f"\n{listing}. Judge whatever the task says to download by this list, not by the screen."
        if await self._still_unsent():
            return 0.0
        if await self._typed_and_sent():
            return float(self.cfg.done_threshold)
        p = await super()._verify_done(summary, retry_until)
        if delivered:
            # The step is there to make a file, and the right new one is on the disk: the window
            # says nothing about it (a finished export read p 0.12, CapCut, 2026-12-23; Flow's
            # downloaded second beat was refused seven times at p 0.03 to 0.12, 2026-12-24).
            if (p or 0.0) < self.cfg.done_threshold:
                self.print(f"done accepted: the new file is in its folder (step_done p={p or 0.0:.2f} from the screen)")
            return max(p or 0.0, float(self.cfg.done_threshold))
        if getattr(self, "kind", "") == "app":
            # An app window: the before-and-after comparison decides, both ways. The page-text
            # shortcut below accepted "the total length is now 02:13" after seven trims where one
            # was asked (CapCut, 2026-12-18): the number was on screen, and wrong.
            changed = await self._changed_since_start(summary)
            if changed is None:
                return p
            if changed and p is not None and p < DONE_OVERRULE_FLOOR and await self._typed_shows():
                # A section typed into a note, refused four times at p 0.12: its heading had scrolled
                # out of a small window (Notes, 2026-12-24).
                self.print(f"done accepted: all it typed is in the window's text (step_done p={p:.2f} from the screen)")
                return float(self.cfg.done_threshold)
            if changed and p is not None and p < DONE_OVERRULE_FLOOR:
                # Something changed, but the screen says this is far from done: the task ended "partial",
                # 1 of 3 clips missing, and "as asked" passed it (CapCut, 2026-12-18).
                self.print(f"not done: the window changed, but step_done p={p:.2f} says far from done")
                return p
            return max(p or 0.0, float(self.cfg.done_threshold)) if changed else 0.0
        if p is None or p >= self.cfg.done_threshold or self.surface is None:
            return p
        sent = getattr(self, "sent_check", None)
        if sent and hasattr(self.surface, "posted_text"):
            asked, before = sent
            try:
                now = " ".join((await self.surface.posted_text()).split()).count(asked)
            except Exception:
                return p
            if now > before + 1:
                self.print(
                    f"warning: the asked text shows {now - before} more times than at the start: "
                    "it may have been sent more than once"
                )
            if now > before:
                # A ChatGPT question rejected at p 0.03 (soak run 8) though it was sent.
                self.print(
                    f"done accepted: the check said p={p:.2f} from the screenshot, but "
                    f"the asked text now shows in the conversation ({before} -> {now})"
                )
                return float(self.cfg.done_threshold)
            return p
        try:
            page = await self.surface.page_text()
        except Exception:
            return p
        if grounded(summary, self._planner_task() or "", page):
            terms = ", ".join(answer_terms(summary, self._planner_task() or "")[:6])
            self.print(
                f"done accepted: the check said p={p:.2f} from the screenshot, but its answer "
                f"({terms}) is in the page text"
            )
            return float(self.cfg.done_threshold)
        # A list of what the inbox needs, in its own words, was refused eight times at p 0.03: the
        # screen never shows a report as done (Gmail, 2026-12-23). Told once to check again, and a
        # report again: it stands. Only for a task that changes nothing.
        answers = await self._decide(
            [REPORT_GIVEN],
            text=f"Task: {getattr(self, 'goal', '') or self.task}\nThe agent's closing words: "
            f"{full_report(summary, getattr(self, 'answers', []))}",
        )
        if answers and answers[0].choice == "report_given":
            self.reports = getattr(self, "reports", 0) + 1
            if self.reports > 1:
                self.print(
                    f"done accepted: the task asks for a report, checked again and given again (step_done p={p:.2f})"
                )
                return float(self.cfg.done_threshold)
        return p

    def _stop_on_refused(self, cmd, why: str) -> None:
        # An element the page has since removed is something to plan again from the next
        # screen, not a reason to stop the task (soak run 4: ChatGPT's send button).
        # Likewise a line this surface cannot do at all (`hold cmd` in a browser tab, soak run 5):
        # the planner hears why and picks another way.
        # And the first "this line did nothing" (the StuckGuard's warning): plan again.
        if (
            "no longer on the page" in why
            or "not supported in" in why
            or why.endswith("reload the page.")
            or "already shows in the conversation" in why
            or "typing changed nothing" in why
            # ChatGPT's "Scroll to bottom" went away by itself as it was pressed, and the task ended
            # there with its question already sent (2026-12-24).
            or "in this window now" in why
        ):
            return
        super()._stop_on_refused(cmd, why)


@dataclass
class ConductorConfig:
    provider: Any  # provider(task) -> a fresh Provider for that task
    decider: Any = None
    max_turns: int = 30
    max_seconds: float = 900.0
    max_tokens: int = 900
    risk_threshold: float = 0.6
    concurrency: int = 10  # tasks whose planner runs at the same time
    fps: float = 2.0
    wait_fps: float = 0.2
    poll_s: float = 2.0
    tile: bool = True
    side_by_side: bool = False  # your own apps' windows too, each at a size it can work in; put back at the end
    hold_lock: bool = True
    show_terminals: bool = True  # a Terminal window attached to each CLI session
    keep_open: bool = False  # stay running for new tasks (conduct say) until stopped
    overlay: bool = False
    strips: bool = False  # a status strip on every window: only when you ask (--strips)  # status strips and the planners' drawings on screen (the Mac app's overlay)
    send_ok_to: list[str] = field(default_factory=list)  # Slack DMs whose sends need no approval
    record: str = ""  # a folder: each window is filmed into its own movie there
    start_on: str = ""  # a sentence: windows open and wait, and the tasks start when you say it


class Conductor:
    def __init__(
        self,
        cfg: ConductorConfig,
        *,
        chrome: AgentChrome | None = None,
        on_change: Callable[[], None] | None = None,
        surface_factory=None,
    ):
        # surface_factory(task, bounds) -> started surface; tests pass fakes.
        self.surface_factory = surface_factory
        self.cfg = cfg
        self.clock = SessionClock()
        self.chrome = chrome or AgentChrome()
        self.approvals = ApprovalQueue(on_change=on_change)
        self.tasks: dict[str, T.Task] = {}
        self.on_change = on_change
        self._sem = asyncio.Semaphore(cfg.concurrency)
        self._done: dict[str, asyncio.Event] = {}
        self._runners: dict[str, asyncio.Task] = {}
        self.overlay: Overlay | None = None
        self._overlay_task: asyncio.Task | None = None
        self._overlay_placed: set[str] = set()
        self._spots: dict[str, tuple] = {}  # where side by side put each window
        self.recorder: Any = None
        self._hidden: list = []  # your apps, hidden while the fleet has the screen
        self._overlay_shown: dict[str, str] = {}  # window -> the task its strip shows
        self._toasted: set[str] = set()  # spoken tasks whose result has been shown
        self.voice: dict[str, Any] = {"state": "idle", "text": "", "at": 0.0}
        self.voice_log: list[dict] = []
        self.freefall_cfg: Any = None  # the Freefall config (keys) for live mode's Claude
        self.live_mind: Any = None  # tests: stands in for livemind.interpret
        self.live_held: tuple[str, float] = ("", 0.0)  # live mode: an instruction cut off by a pause
        self._send_ok = sendpolicy.load_send_ok(cfg.send_ok_to)
        self._window_of: dict[str, str] = {}  # follow-up -> the task whose window it works in
        self._brains: dict[str, Brain] = {}
        self._ended = asyncio.Event()  # the done signal every compacted task shares
        self._ended.set()
        self.apps: dict[str, Any] = {}  # Electron apps this run launched, by kind
        self._stopping = False
        self.stops = 0  # how often you stopped everything: what was on its way then never starts
        self._opening: set[str] = set()  # added live, window still opening
        self._started = asyncio.Event()  # set at once, unless the fleet waits for your sentence
        if not cfg.start_on:
            self._started.set()
        self._start_parts: list[tuple[float, str]] = []  # live mode: what was heard while waiting
        self._start_at = 0.0  # when your sentence started the fleet
        self._added = 0
        self.started = time.time()

    # ---- building ---------------------------------------------------------

    def add(self, spec: T.TaskSpec) -> T.Task:
        if spec.id in self.tasks:
            raise ValueError(f"duplicate task id {spec.id!r}")
        if spec.within:
            # A later turn in another task's window, in file order: the ChatGPT research chain asks
            # its next question in the same conversation once the last answer is in.
            root = self._window_of.get(spec.within, spec.within)
            if root not in self.tasks:
                raise ValueError(f"task {spec.id!r}: in = {spec.within!r} names no earlier task")
            base = self.tasks[root]
            spec.surface = dict(base.spec.surface)
            spec.model = spec.model or base.spec.model
            if base.spec.trusted and not spec.trusted:
                spec.trusted, spec.limited, spec.may = True, base.spec.limited, list(base.spec.may)
            earlier = [i for i, w in self._window_of.items() if w == root]
            spec.follows = sorted(set(spec.follows) | {root} | set(earlier))
        t = T.Task(spec)
        self.tasks[spec.id] = t
        self._done[spec.id] = asyncio.Event()
        if spec.within:
            self._window_of[spec.id] = self._window_of.get(spec.within, spec.within)
        return t

    def validate(self) -> None:
        for t in self.tasks.values():
            for dep in [*t.spec.after, *t.spec.follows]:
                if dep not in self.tasks:
                    raise ValueError(f"task {t.id!r} waits for unknown task {dep!r}")
            if t.spec.surface.get("kind", "chrome") not in KINDS:
                raise ValueError(f"task {t.id!r}: surface kind {t.spec.surface.get('kind')!r} is not built yet")
            if t.spec.surface.get("kind") == "slack" and t.spec.trusted:
                raise ValueError(f"task {t.id!r}: a Slack task cannot be trusted (sends to people always ask you)")
            if t.spec.surface.get("kind") == "spotify":
                from .surfaces.script import commands

                commands(t.spec.goal)  # ValueError names an unknown command
            if t.spec.wait == "watch" and t.spec.surface.get("kind") != "slack":
                raise ValueError(f'task {t.id!r}: wait = "watch" is for Slack tasks')
        # No cycles.
        state: dict[str, int] = {}

        def visit(i: str, path: list[str]) -> None:
            if state.get(i) == 1:
                raise ValueError("tasks wait for each other in a loop: " + " -> ".join(path + [i]))
            if state.get(i) == 2:
                return
            state[i] = 1
            for d in [*self.tasks[i].spec.after, *self.tasks[i].spec.follows]:
                visit(d, path + [i])
            state[i] = 2

        for i in self.tasks:
            visit(i, [])

    def _changed(self) -> None:
        if self.on_change:
            self.on_change()

    def _kind_of(self, t: T.Task) -> str:
        """A follow-up's kind is its window's: the task it follows (surface {} on a follow-up)."""
        seen = set()
        while t is not None and not t.spec.surface and t.spec.follows and t.id not in seen:
            seen.add(t.id)
            t = self.tasks.get(t.spec.follows[0])
        return t.spec.surface.get("kind", "chrome") if t is not None else "chrome"

    def _tile_of(self, t: T.Task) -> str:
        """The overlay's name for a task's window: the label of the surface it shares."""
        return str(getattr(t.surface, "label", None) or t.id)

    async def _overlay_loop(self) -> None:
        """Keep each window's place and status strip current (once a second; places every 3 s)."""
        n = 0
        while True:
            by_tile: dict[str, T.Task] = {}
            for t in self.tasks.values():
                if t.surface is None or not hasattr(t.surface, "screen_rect"):
                    continue
                tile = self._tile_of(t)
                cur = by_tile.get(tile)
                # The task showing in a window: the one running there, else the latest to start.
                if (
                    cur is None
                    or (t.status not in T.FINAL and (cur.status in T.FINAL or (t.started or 0) >= (cur.started or 0)))
                    or (cur.status in T.FINAL and t.status in T.FINAL and (t.started or 0) > (cur.started or 0))
                ):
                    by_tile[tile] = t
            for tile, t in by_tile.items():
                if self._overlay_shown.get(tile) != t.id:
                    if tile in self._overlay_shown:  # a new task in this window: the last one's marks go
                        self.overlay.send(op="clear", id=tile)
                    self._overlay_shown[tile] = t.id
                if n % 3 == 0 or tile not in self._overlay_placed:
                    try:
                        rect = await t.surface.screen_rect()
                    except Exception:
                        rect = None
                    if rect:
                        self.overlay.send(op="tile", id=tile, **rect)
                        self._overlay_placed.add(tile)
                if not self.cfg.strips:  # status strips only when you ask for them (--strips)
                    continue
                kind = t.spec.surface.get("kind", "chrome")
                self.overlay.send(
                    op="status",
                    id=tile,
                    state=strip_state(t.status, kind),
                    text=" ".join(t.spec.goal.split())[:140],
                    turn=last_turn(t.log),
                    max=self.cfg.max_turns if t.status in (T.RUNNING, T.NEEDS_APPROVAL) else 0,
                )
            for t in list(self.tasks.values()):
                if self.cfg.strips and t.spec.spoken and t.status in T.FINAL and t.id not in self._toasted:
                    self._toasted.add(t.id)
                    self.overlay.send(op="toast", id=self._tile_of(t), state=t.status, text=toast_text(t))
            n += 1
            await asyncio.sleep(1.0)

    def voice_state(self, state: str, text: str = "") -> None:
        """What the voice pill shows: listening (with what is heard so far), working, the
        result of what you said, or idle."""
        self.voice = {"state": state, "text": text[:240], "at": time.time()}
        if self.overlay is not None and self.cfg.strips:  # the Freefall app shows what you said and the reply
            self.overlay.send(op="voice", state=state, text=text[:240])
        self._changed()

    def start_heard(self, text: str) -> bool:
        """Your sentence starts a fleet that waits for it. Most of its words are enough: speech is
        never word for word."""
        if self._started.is_set() or self._stopping:
            return False
        want, got = words(self.cfg.start_on), words(text)
        if not want or len(want & got) < START_WORDS * len(want):
            return False
        self._start_at = time.time()
        self._started.set()
        return True

    def start_live(self, text: str, now: float | None = None) -> str:
        """Live mode, for a fleet that waits for your sentence: "started", "waiting" (heard, not
        enough of it yet) or "quiet" (the end of it, or talk right after). "" when it is an
        ordinary sentence. The open mic hands on a sentence at each pause, so the last few are
        joined; while the fleet waits nothing else said near the Mac becomes a command."""
        if not self.cfg.start_on or self._stopping:
            return ""
        now = time.time() if now is None else now
        if self._started.is_set():
            return "quiet" if 0 <= now - self._start_at <= START_QUIET_S else ""
        self._start_parts = [(at, said) for at, said in self._start_parts if now - at <= START_JOIN_S]
        self._start_parts.append((now, text))
        if not self.start_heard(" ".join(said for _, said in self._start_parts)):
            return "waiting"
        self._start_at = now
        self._start_parts.clear()
        return "started"

    HEARD_KEPT = 20

    def heard(self, text: str, out: dict) -> None:
        """What you said and where it went: the last few, on this Mac only (status page)."""
        self.voice_log.append(
            {
                "at": time.time(),
                "said": text[:300],
                "ok": bool(out.get("ok")),
                "task": out.get("task"),
                "reply": str(out.get("reply", ""))[:200],
            }
        )
        del self.voice_log[: -self.HEARD_KEPT]

    def voice_words(self) -> list[str]:
        """Words the speech recognizer should expect: the windows and the people you
        pre-approved."""
        words = {"ChatGPT", "Claude", "Claude Code", "Slack", "Spotify", "VS Code", "terminal", "Codex"}
        words |= set(self._send_ok)
        words |= {i for i in self.tasks if i not in self._window_of}
        return sorted(words)

    def _set(self, t: T.Task, status: str, note: str | None = None) -> None:
        t.status = status
        if note:
            t.note(note)
        if runlog.CURRENT is not None:
            runlog.CURRENT.write_summary(self.tasks)
        self._changed()

    # ---- running ----------------------------------------------------------

    async def run(self) -> dict[str, T.Task]:
        self.validate()
        log = runlog.CURRENT = runlog.RunLog()
        real = self.surface_factory is None
        if real:
            log.credits_start = await asyncio.to_thread(runlog.openrouter_credits)
            print(f"logs: {log.dir}")
        try:
            return await self._run()
        finally:
            ended = await asyncio.to_thread(runlog.openrouter_credits) if real else None
            log.write_summary(self.tasks, final=True, credits_end=ended)
            if runlog.CURRENT is log:
                runlog.CURRENT = None

    async def _run(self) -> dict[str, T.Task]:
        with ExitStack() as stack:
            if self.cfg.hold_lock:
                stack.enter_context(acting())
            if self.surface_factory is None and any(
                t.spec.surface.get("kind", "chrome") == "chrome" for t in self.tasks.values()
            ):
                await asyncio.to_thread(self.chrome.launch)
            try:
                yours = front_bundle() if self.surface_factory is None else ""
                await self._open_surfaces()
                now_front = await asyncio.to_thread(front_bundle) if yours else ""
                if yours and now_front != yours and (self.cfg.side_by_side or "chrome" in now_front.lower()):
                    # Opening the agent's Chrome windows brought Chrome forward over your app, and every
                    # real-cursor turn after then handed the front back to Chrome (2026-12-18). Only
                    # Chrome: an app window working a dialog in front (CapCut's update box at launch)
                    # lost it to your app here, and its next look showed VS Code (2026-12-21).
                    await asyncio.to_thread(
                        subprocess.run, ["/usr/bin/open", "-b", yours], capture_output=True, timeout=10
                    )
                if self.cfg.overlay and self.surface_factory is None:
                    self.overlay = Overlay()
                    if await self.overlay.start():
                        self._overlay_task = asyncio.create_task(self._overlay_loop(), name="overlay")
                    else:
                        self.overlay = None
                if self.cfg.record:
                    await self._film()
                if not self._started.is_set():
                    print(f'ready: say "{self.cfg.start_on}" to start', flush=True)
                while (
                    not self._started.is_set()
                    and not self._stopping
                    and any(t.status not in T.FINAL for t in self.tasks.values())
                ):
                    await asyncio.sleep(0.05)
                # Not the ones you added by voice while it waited: they run already.
                for i, t in list(self.tasks.items()):
                    if i not in self._runners and i not in self._opening and not self._stopping:
                        self._launch(t)
                # Until every task ends, or, kept open, until you stop it.
                while not self._stopping:
                    if not self.cfg.keep_open and all(r.done() for r in self._runners.values()):
                        break
                    await asyncio.sleep(0.25)
                await asyncio.gather(*self._runners.values(), return_exceptions=True)
            finally:
                if self.recorder is not None:
                    print(await self.recorder.stop(), flush=True)
                await asyncio.to_thread(self._show_hidden)
                if self._overlay_task is not None:
                    self._overlay_task.cancel()
                if self.overlay is not None:
                    await self.overlay.close()
                seen: set[int] = set()  # a surface shared by follow-up tasks is closed once
                for t in self.tasks.values():
                    if t.surface is not None and id(t.surface) not in seen:
                        seen.add(id(t.surface))
                        await t.surface.stop()
                        if getattr(t.surface, "target_id", "") and t.spec.surface.get("kind", "chrome") == "chrome":
                            self.chrome.close_target(t.surface.target_id)  # the window it opened
                for app in list(self.apps.values()):
                    await asyncio.to_thread(app.quit)
        return self.tasks

    async def _open_surfaces(self) -> None:
        """Every task's window opens up front, tiled, so you see the whole
        fleet at once; a task waiting on another shows its start page."""
        own = [t for t in self.tasks.values() if t.id not in self._window_of]  # later turns share a window
        chrome_tasks = [t for t in own if t.spec.surface.get("kind", "chrome") == "chrome"]
        term_tasks = [t for t in own if t.spec.surface.get("kind") == "terminal"]
        app_tasks = [t for t in own if t.spec.surface.get("kind") in APP_KINDS]
        n = len(chrome_tasks) + len(term_tasks) + len(app_tasks)
        tiles = grid(n) if self.cfg.tile else [None] * n
        term_tiles = dict(zip((t.id for t in term_tasks), tiles[len(chrome_tasks) :]))
        app_tiles = dict(zip((t.id for t in app_tasks), tiles[len(chrome_tasks) + len(term_tasks) :]))
        for t in own:
            if t.spec.surface.get("kind") == "spotify":
                from .surfaces.script import SpotifySurface

                t.surface = await SpotifySurface(label=t.id).start()
                t.note("Spotify (AppleScript, no window of its own)")
            if t.spec.surface.get("kind") == "app":
                # Your own app's window, where it is: not moved or tiled, never quit at the end.
                try:
                    t.surface = await (
                        self.surface_factory(t, None) if self.surface_factory is not None else self._open_native(t)
                    )
                except Exception as exc:
                    t.error = f"window did not open: {exc}"
                    self._set(t, T.FAILED, t.error)
                    continue
                t.note(f"{t.spec.surface.get('app')} window (background input: the real cursor stays yours)")
        for t in app_tasks:
            try:
                if self.surface_factory is not None:
                    t.surface = await self.surface_factory(t, app_tiles[t.id])
                else:
                    t.surface = await self._open_app(t, app_tiles[t.id])
            except Exception as exc:
                t.error = f"window did not open: {exc}"
                self._set(t, T.FAILED, t.error)
                continue
            t.note(f"{t.spec.surface['kind']} window open")
        for t, bounds in zip(chrome_tasks, tiles):
            if self.surface_factory is not None:
                t.surface = await self.surface_factory(t, bounds)
            else:
                target = await self.chrome.new_window(t.spec.surface.get("url") or "about:blank", bounds)
                t.surface = CdpSurface(
                    target["webSocketDebuggerUrl"],
                    self.clock,
                    target_id=target["id"],
                    label=t.id,
                    fps=self.cfg.wait_fps,
                )
                try:
                    try:
                        await t.surface.start()
                    except Exception as exc:
                        # A heavy page (Google Flow) can take longer to attach to than a start allows:
                        # once more before the task fails (2026-12-18, "window did not open: ").
                        t.note(f"window slow to attach ({type(exc).__name__} {exc}): trying once more")
                        await asyncio.sleep(3)
                        await t.surface.start()
                except Exception as exc:  # this task fails; the rest of the fleet still runs
                    t.error = f"window did not open: {type(exc).__name__} {exc}".strip()
                    self._set(t, T.FAILED, t.error)
                    continue
                if t.spec.surface.get("downloads"):
                    # Its downloads in a folder of their own (Flow's clips): a later task imports
                    # everything in it, which in ~/Downloads would take your own files too.
                    folder = Path(t.spec.surface["downloads"]).expanduser()
                    folder.mkdir(parents=True, exist_ok=True)
                    await t.surface.session.call("Page.setDownloadBehavior", behavior="allow", downloadPath=str(folder))
                    t.note(f"downloads go to {folder}")
            t.note("window open")
        for t in term_tasks:
            if self.surface_factory is not None:
                t.surface = await self.surface_factory(t, term_tiles[t.id])
            else:
                sf = t.spec.surface
                cwd = str(Path(sf["cwd"]).expanduser()) if sf.get("cwd") else None
                t.surface = await TerminalSurface(
                    t.id,
                    sf.get("command", "claude"),
                    cwd,
                    self.clock,
                    label=t.id,
                    show=self.cfg.show_terminals,
                    bounds=term_tiles[t.id],
                ).start()
            t.note(f"terminal open: {t.spec.surface.get('command', 'claude')}")
        if self.cfg.side_by_side and self.surface_factory is None:
            await self._side_by_side(own)
        self._changed()

    async def _raise(self, t: T.Task) -> None:
        """A step starts now: its window comes over the ones it shares its place with."""
        try:
            await asyncio.to_thread(self._keep_clear)
            # Back to the app you are in, never to one of the fleet's own: Reminders, in front since its
            # last step, was given the front back and covered the Notes window just raised (2026-12-24).
            back = await asyncio.to_thread(front_bundle)
            mine = await asyncio.to_thread(front_name) in {
                x.spec.surface.get("app") for x in self.tasks.values() if isinstance(x.spec.surface, dict)
            }
            if hasattr(t.surface, "raise_window"):
                await t.surface.raise_window(give_back=not mine)
            elif getattr(t.surface, "target_id", ""):
                from .surfaces.native import REAL_CURSOR

                async with REAL_CURSOR:  # not over a dialog another window is working in front
                    await t.surface.session.call("Page.bringToFront")
                    await asyncio.sleep(0.2)
                    # Not to Chrome: by its id, that is your own Chrome, whose calendar came up over
                    # the fleet, not the agent's (2026-12-24).
                    if (
                        back
                        and not mine
                        and "chrome" not in back.lower()
                        and await asyncio.to_thread(front_bundle) != back
                    ):
                        await asyncio.to_thread(
                            subprocess.run, ["/usr/bin/open", "-b", back], capture_output=True, timeout=10
                        )
        except Exception as exc:
            t.note(f"window not raised: {type(exc).__name__} {exc}")

    def _clear_screen(self, fleet: set[int]) -> None:
        """Your other apps are hidden while the fleet has the screen (as Hide Others does), and shown
        again at the end: your calendar sat between the demo's windows (2026-12-24)."""
        try:
            from AppKit import NSApplicationActivationPolicyRegular, NSWorkspace  # type: ignore
        except ImportError:
            return
        agent = self.chrome.pid()
        ws = NSWorkspace.sharedWorkspace()
        for a in ws.runningApplications():
            pid = a.processIdentifier()
            if (
                a.activationPolicy() == NSApplicationActivationPolicyRegular
                and not a.isHidden()
                and pid not in fleet
                and pid != agent
                and not (agent is None and "chrome" in str(a.bundleIdentifier() or "").lower())  # which is whose?
                # The app in front too: your calendar was, and stayed on show for a whole run.
                and a.localizedName() != "Freefall"
            ):  # it listens for you
                a.hide()
                self._hidden.append(a)

    def _keep_clear(self) -> None:
        """Hidden apps that came back by themselves go again, unless you are in one."""
        if not self._hidden:
            return
        from .surfaces.native import on_screen_pids

        shown, front = on_screen_pids(), front_name()
        for a in self._hidden:
            if a.processIdentifier() in shown and a.localizedName() != front:
                a.hide()

    def _show_hidden(self) -> None:
        for a in self._hidden:
            if not a.isTerminated():
                a.unhide()
        self._hidden.clear()

    def _turns(self, windows: list[T.Task]) -> set[frozenset[str]]:
        """Pairs of windows never at work together: all of one's tasks end before the other's first
        starts (Reminders waits for Gmail's list). They can share a place on screen."""
        before: dict[str, set[str]] = {}

        def ends_before(i: str) -> set[str]:
            if i not in before:
                before[i] = set()  # validate() refused circles already
                for d in [*self.tasks[i].spec.after, *self.tasks[i].spec.follows]:
                    before[i] |= {d} | ends_before(d)
            return before[i]

        work = {w.id: [i for i in self.tasks if self._window_of.get(i, i) == w.id] for w in windows}
        return {
            frozenset((a, b))
            for a in work
            for b in work
            if a != b and all(set(work[a]) <= ends_before(i) for i in work[b])
        }

    async def _side_by_side(self, own: list[T.Task]) -> None:
        """Every window of the fleet on this display at once, yours too, each at a size it can work in."""
        windows = [
            t
            for t in own
            if t.surface is not None
            and t.status != T.FAILED
            and t.spec.surface.get("kind", "chrome") in ("chrome", "app")
        ]
        sizes: dict[str, tuple[int, int]] = {}
        for t in windows:
            try:
                sizes[t.id] = (
                    await t.surface.smallest()
                    if t.spec.surface.get("kind") == "app"
                    else tuple(t.spec.surface.get("min_size") or CHROME_MIN)
                )
            except Exception as exc:  # it stays where it is; the task still runs
                t.note(f"window stays where it is: {type(exc).__name__} {exc}")
        work: dict[str, int] = {}
        for i, x in self.tasks.items():
            w = self._window_of.get(i, i)
            work[w] = work.get(w, 0) + (x.spec.max_turns or self.cfg.max_turns)
        await asyncio.to_thread(
            self._clear_screen,
            {t.surface.window["pid"] for t in windows if isinstance(getattr(t.surface, "window", None), dict)},
        )
        spots = side_by_side(sizes, self._turns(windows), work)
        # Later ones first: the windows that start now end up on top of those that wait.
        for t in sorted((t for t in windows if t.id in spots), key=lambda t: -len(t.spec.after)):
            x, y, w, h = spots[t.id]
            try:
                if t.spec.surface.get("kind") == "app":
                    await t.surface.move_to(spots[t.id])
                else:
                    await self.chrome.set_bounds(t.surface.target_id, spots[t.id])
                    await t.surface.fit()
                    await t.surface.session.call("Page.bringToFront")  # over an app window that waits there
                self._spots[t.id] = spots[t.id]
                t.note(f"window placed at {x},{y}, {w}x{h}")
            except Exception as exc:
                t.note(f"window not placed: {type(exc).__name__} {exc}")

    async def _film(self) -> None:
        from .recorder import Recorder

        windows = []
        browser = await asyncio.to_thread(self.chrome.pid)
        for i, spot in self._spots.items():
            s = self.tasks[i].surface
            r = await s.screen_rect()
            if not r:
                self.tasks[i].note("not filmed: its place is not known")
                continue
            view = [r["x"], r["y"], r["w"], r["h"]]
            app = self.tasks[i].spec.surface.get("kind") == "app"
            windows.append(
                {
                    "name": i,
                    "pid": s.window["pid"] if app else browser,
                    "rect": view if app else list(spot),
                    "one": not app,
                    "view": view,
                }
            )
        self.recorder = Recorder(self.cfg.record)
        for line in await self.recorder.start(windows):
            print(line, flush=True)
        print(f"filming {len(self.recorder.windows)} windows", flush=True)

    async def _open_native(self, t: T.Task):
        from .surfaces.native import NativeSurface

        app = t.spec.surface.get("app")
        if not app:
            raise RuntimeError('an app task needs app = "<name>" in its surface')
        s = NativeSurface(app, self.clock, label=t.id, fps=self.cfg.wait_fps)
        s.executor.note = t.note
        s.on_note = t.note
        try:
            return await s.start()
        except Exception:
            await s.stop()
            raise

    async def _open_app(self, t: T.Task, bounds) -> CdpSurface:
        from .electron import ElectronApp

        kind = t.spec.surface["kind"]
        if kind in self.apps:
            raise RuntimeError(f"one {kind} task per run for now")
        app = ElectronApp(kind, folder=t.spec.surface.get("folder"))
        self.apps[kind] = app
        try:
            await asyncio.to_thread(app.launch)
            target = await app.page_target()
            if bounds:
                await asyncio.to_thread(app.tile, bounds)
            surface = CdpSurface(
                target["webSocketDebuggerUrl"], self.clock, target_id=target["id"], label=t.id, fps=self.cfg.wait_fps
            )
            await surface.start()
        except Exception:  # let go of it, so that asking again can open it
            self.apps.pop(kind, None)
            await asyncio.to_thread(app.quit)
            raise
        return surface

    async def _run_task(self, t: T.Task) -> None:
        if t.status in T.FINAL:  # its window never opened, or you stopped it before it began
            self._done[t.id].set()
            return
        try:
            # A follow-up given while its window is still opening (Slack relaunching: "tell
            # robin ..." said right after start) waits for the window instead of failing.
            base = self._window_of.get(t.id)
            if t.surface is None and base is not None:
                async with asyncio.timeout(120):
                    while self.tasks[base].surface is None and self.tasks[base].status not in T.FINAL:
                        await asyncio.sleep(0.25)
                t.surface = self.tasks[base].surface
                if t.surface is None:
                    t.error = f"{base}'s window did not open"
                    self._set(t, T.FAILED, t.error)
                    return
            for dep in [*t.spec.after, *t.spec.follows]:
                await self._done[dep].wait()
            # A step of a fleet chain (in = ...) needs the steps before it done, as `after` does: the
            # CapCut steps ran on after a failed import and exported an empty project (2026-12-21).
            # A spoken follow-up still runs after a failed one: you asked for it.
            need = [*t.spec.after, *(t.spec.follows if t.spec.within and not t.spec.alone else [])]
            failed = [d for d in need if self.tasks[d].status != T.DONE]
            if failed:
                self._set(t, T.BLOCKED, f"not started: {', '.join(failed)} did not finish")
                return
            outputs = {d: self.tasks[d].output for d in [*t.spec.after, *t.spec.follows]}
            goal = T.fill_goal(t.spec.goal, outputs, {d: self.tasks[d].files for d in outputs if self.tasks[d].files})
            if t.spec.surface.get("kind") == "terminal":
                await self._run_terminal(t, goal)
                return
            if t.spec.surface.get("kind") == "spotify":
                await self._run_spotify(t, goal)
                return
            if t.spec.wait == "watch":
                await self._watch_slack(t)
                return
            async with self._sem:
                t.started = time.time()
                self._set(t, T.RUNNING, "planning")
                t.surface.set_rate(self.cfg.fps)
                if self.cfg.side_by_side and (t.spec.after or t.spec.within):
                    await self._raise(t)
                before = await t.surface.page_text()
                brain = self._brain_for(t)
                self._brains[t.id] = brain
                note = SURFACE_NOTE[t.spec.surface.get("kind", "chrome")]
                if (t.spec.max_turns or 0) > 30:
                    note += HOW_NOTE  # a long task does things more than once (Flow's 4 beats)
                if t.spec.wait == "settle":
                    # The Conductor waits for the reply itself (below). Without this, Freefall's
                    # done check read "ask ChatGPT ..." as "ChatGPT has answered" and rejected a
                    # sent question while the reply was still loading (12 ChatGPT runs: 3 of 12
                    # checks, p 0.03-0.12, each frame showing the question sent), and the planner
                    # sometimes sent it again.
                    note += SETTLE_NOTE
                    asked = asked_text(goal)
                    if asked and hasattr(t.surface, "posted_text"):
                        posted = " ".join((await t.surface.posted_text()).split())
                        brain.sent_check = (asked, posted.count(asked))
                        brain.executor = SentGuard(brain.executor, t.surface, asked, posted.count(asked), note=t.note)
                if self.overlay is not None and self.overlay.running and asks_to_draw(goal):
                    note += OVERLAY_NOTE
                brain.goal = goal
                brain.waits_after = t.spec.wait == "settle"
                brain.owes_answer = t.spec.output == "summary" and not brain.waits_after
                brain.answers = []
                brain.start_frame = t.surface.ring.newest()  # the screen before the task, for the done check
                brain.start_text = before
                if t.spec.surface.get("kind") == "app" and before.strip():
                    # The planner trimmed 7 times where one 1-second trim was asked: it never knew the
                    # length it started from (CapCut, 2026-12-18).
                    note += (
                        f" When the task started, this window's text read (compare against it, to change "
                        f"by the amount asked and no more): {' '.join(before.split())[:START_TEXT_CHARS]}"
                    )
                if (
                    getattr(brain, "kind", "") == "slack"
                    and sendpolicy.wants_send(goal)
                    and hasattr(t.surface, "posted_text")
                ):
                    brain.typed_guard = TypedSentGuard(brain.executor, t.surface, note=t.note)
                    brain.executor = brain.typed_guard
                if hasattr(t.surface, "working"):
                    t.surface.executor.typed = []  # this task's own typing
                    t.surface.working = True
                    t.surface.files_ok = wants_files(goal)
                try:
                    brain.briefing = note
                    result = await brain.run(goal)
                    if (
                        result.status == "asked"
                        and t.spec.trusted
                        and not t.spec.limited
                        and asks_user(result.summary or "", goal)
                    ):
                        # A web search asked "should I open the Shopping tab?" and ended there (2026-12-24).
                        t.note("it asked a question and nobody is there to answer: told to decide and go on")
                        brain.briefing = f"{note} You asked: {result.summary} {NOBODY_THERE}"
                        result = await brain.run(goal)
                    for _ in range(2):
                        # A closing report in a window whose work ends in files: the files decide.
                        # "Hedgehog downloaded; checking the other shots" ended Flow's task with
                        # 2 of 3 clips, past every done check (2026-12-18).
                        if result.status != "asked" or getattr(brain, "downloads", None) is None:
                            break
                        p = await brain._verify_done(result.summary or "")
                        if p is None or p >= brain.cfg.done_threshold:
                            break
                        t.note("ended with a report, but its downloads are not all there: going on")
                        more = " ".join(brain.feedback[-1:])
                        brain.briefing = f"{note} {more}"
                        result = await brain.run(goal)
                finally:
                    newest = brain.ring.newest() if getattr(brain, "ring", None) is not None else None
                    if runlog.CURRENT is not None and newest is not None:
                        runlog.CURRENT.frame(t.id, "end", newest.jpeg)
                    if getattr(brain, "telemetry", None) is not None:
                        brain.telemetry.close()
                    if hasattr(t.surface, "working"):
                        t.surface.working = False
                    # A dialog the task left open must not keep your screen: the front goes back
                    # when the task ends (a run out of turns left CapCut in front, 2026-12-18).
                    if getattr(t.surface, "dialog", None) is not None:
                        await t.surface._end_dialog("the task ended")
                t.model_turns = result.turns
                if result.status == "unverified" and getattr(result, "claim", ""):
                    # The Brain puts "Not finished: ..." over a claim no check could confirm. Here such a
                    # task goes on (or fails below, by its own checks), and the next one needs its answer.
                    result.summary = result.claim
                t.summary = result.summary
                if result.status == "asked" and not asks_user(result.summary or "", goal):
                    # The planner ended by reporting, not by asking you something: no one is
                    # waiting on an answer, so it is done (unverified), not failed (soak run 2).
                    t.note(f"ended with a report, not a question: {result.summary[:80]}")
                    result.status = "unverified"
                    if getattr(brain, "kind", "") == "chrome" and t.spec.output == "summary":
                        # "I'm stopping, the link never loads" passed as done, and the next step wrote
                        # four made-up ideas into a note from it (2026-12-24).
                        try:
                            answers = await brain._decide(
                                [REPORT_GIVEN],
                                text=(
                                    f"Task: {goal}\nThe agent's closing words: "
                                    f"{full_report(result.summary, getattr(brain, 'answers', []))}"
                                ),
                            )
                        except Exception:
                            answers = None
                        if answers and answers[0].choice == "no_report":
                            result.status, result.error = "failed", "it stopped without the answer"
                last_p = getattr(brain, "last_done_p", None)
                checkable = getattr(brain, "kind", "") == "app" or getattr(brain, "downloads", None) is not None
                if result.status == "unverified" and checkable and last_p is None:
                    # A report with no done check at all: checked now. CapCut's import ended "the window
                    # shown is VS Code, please bring CapCut into view" and passed as done (2026-12-21).
                    try:
                        last_p = await brain._verify_done(result.summary or "")
                    except Exception:
                        last_p = None
                # Only where the screen or the files show the work: a read-only summary (Gmail's list)
                # is the words it writes, and the screen check scores it low every time (2026-12-21).
                if result.status == "unverified" and checkable and last_p is not None and last_p < DONE_OVERRULE_FLOOR:
                    # Said done on its last turn and the check said far from it: not done. CapCut's
                    # import ended "clips not confirmed" at p 0.03 and the next five steps built on
                    # 2 of 4 clips (2026-12-21).
                    result.status = "failed"
                    result.error = f"out of turns: said done, but the check says far from done (p={last_p:.2f})"
                if result.status not in {"done", "unverified"}:
                    t.error = result.error or (result.summary if result.status == "stopped" else "") or result.status
                    self._set(t, T.FAILED, f"planner ended: {result.status} {result.error or ''}".strip())
                    return
            if t.spec.wait == "settle":
                await self._settle(t, before if t.spec.output == "page-text" else None)
            if t.spec.output == "page-text":
                page = await t.surface.page_text()
                got = T.new_text(before, page)
                if t.spec.wait == "settle":  # a question was sent: its answer, without it
                    buttons = await t.surface.button_names() if hasattr(t.surface, "button_names") else set()
                    got = T.reply_text(
                        before, page, [asked_text(goal) or "", *getattr(t.surface.executor, "typed", [])], buttons
                    )
                t.output = got[: T.MAX_OUTPUT_CHARS]
            else:
                t.output = full_report(t.summary, getattr(brain, "answers", []))[: T.MAX_OUTPUT_CHARS]
            made = brain._download_files() if getattr(brain, "downloads", None) is not None else None
            if made:  # by name, for the step that takes them on ({flow.files}): not a whole folder of older ones
                t.files = [str(brain.downloads / n) for n in brain._new_files(made[0])]
            t.ended = time.time()
            self._set(t, T.DONE, "done")
        except asyncio.CancelledError:
            self._set(t, T.STOPPED, "stopped")
            raise
        except Exception as exc:
            t.error = f"{type(exc).__name__}: {exc}"
            self._set(t, T.FAILED, t.error)
        finally:
            if t.surface is not None and t.started:  # one still queued leaves the window's rate to the task in it
                t.surface.set_rate(self.cfg.wait_fps)
            if t.started and t.ended is None:
                t.ended = time.time()  # a failed step's time counts too
            self._brains.pop(t.id, None)  # its planner (and its whole model conversation) goes
            self._done[t.id].set()
            self._compact()

    async def _run_terminal(self, t: T.Task, goal: str) -> None:
        try:
            await self._run_terminal_inner(t, goal)
        except CliBlocked as exc:
            self._cli_failed(t, f"the CLI cannot work: {exc}")

    async def _run_terminal_inner(self, t: T.Task, goal: str) -> None:
        """Paste the goal into the CLI, then watch it with no model calls:
        its permission prompts go to the approvals queue; it is done when
        the screen has been quiet for settle_s with no prompt showing."""
        s = t.surface
        t.started = time.time()
        self._set(t, T.STARTING, "waiting for the CLI to be ready")
        await self._watch_terminal(t, quiet_s=s.profile.ready_s, max_s=120.0, need_change=False)
        if await s.exited():
            return self._cli_failed(t, "the CLI quit before the task was sent")
        before = await s.page_text()
        await s.paste(goal)
        self._set(t, T.RUNNING, "prompt sent")
        await self._watch_terminal(t, quiet_s=t.spec.settle_s, max_s=t.spec.wait_max_s, need_change=True)
        after = await s.page_text()
        if await s.exited():
            return self._cli_failed(t, "the CLI quit")
        t.output = T.new_text(before, after)[-T.MAX_OUTPUT_CHARS :]
        t.summary = s.summary_of(t.output)
        t.ended = time.time()
        self._set(t, T.DONE, "done")

    def _cli_failed(self, t: T.Task, why: str) -> None:
        last = [
            ln.strip()
            for ln in (t.surface._last_text or "").splitlines()
            if ln.strip() and not ln.startswith("Pane is dead")
        ]
        t.error = why if "cannot work" in why else why + (f": {last[-1][:160]}" if last else "")
        t.ended = time.time()
        self._set(t, T.FAILED, t.error)

    async def _watch_terminal(self, t: T.Task, quiet_s: float, max_s: float, need_change: bool) -> None:
        s = t.surface
        start = time.monotonic()
        last_sig, last_change, seen_change = await s.text_signature(), time.monotonic(), not need_change
        answered = 0  # prompt matches in the scrollback already answered
        while time.monotonic() - start < max_s:
            await asyncio.sleep(self.cfg.poll_s)
            screen = await s.screen_text()
            await s.snapshot()
            sig = hashlib.sha1(screen.encode()).hexdigest()
            now = time.monotonic()
            if sig != last_sig:
                last_sig, last_change, seen_change = sig, now, True
            if (fatal := s.fatal_in(screen)) is not None:
                raise CliBlocked(fatal)
            prompt = s.prompt_in(screen)
            count = s.prompt_count(await s.page_text()) if prompt else 0
            if prompt and count > answered:
                yes = await self._ask_terminal(t, prompt, screen)
                if yes == "chosen":
                    pass  # an option of a menu: its keys are sent
                elif yes is None:
                    t.note("answered in the terminal window")
                else:
                    await s.keys(*(s.approve_keys(screen) if yes else s.profile.deny))
                    t.note("approved" if yes else "denied")
                answered, last_change = count, time.monotonic()
                continue
            if not prompt:
                # Gone from the screen (answered, or a CLI that erases its
                # menus): the next prompt on screen is new.
                answered = 0
            prompt = None if count <= answered else prompt  # an answered one still on screen
            if await s.exited():
                t.note("the CLI exited")
                return
            if seen_change and not prompt and now - last_change >= quiet_s:
                return
        t.note(f"still busy after {max_s:.0f} s; taking the output as it is")

    async def _ask_terminal(self, t: T.Task, prompt: str, screen: str) -> bool | str | None:
        """Ask you about a CLI prompt. You may answer it in the Terminal
        window instead: when the screen moves on, the question is withdrawn
        and no keys are sent (None)."""
        s = t.surface
        options = [] if s.approve_keys(screen) != list(s.profile.approve) else s.menu_options(screen)
        if any(re.match(r"\s*Yes\b", o) for o in options):
            options = []  # a yes/no menu: approve picks Yes
        made: list = []
        reason = "the CLI is asking you to choose" if options else "the CLI is asking for permission"
        ask = asyncio.create_task(self.approvals.ask(t, prompt, reason, options, made.append))
        try:
            while not ask.done():
                await asyncio.wait({ask}, timeout=self.cfg.poll_s)
                if not ask.done() and await s.screen_text() != screen:
                    self.approvals.withdraw(t.id)
            yes = ask.result()
            if yes and made and made[0].option:
                t.note(f"chose {made[0].option}. {options[made[0].option - 1]}")
                await s.keys(*s.option_keys(screen, made[0].option))
                return "chosen"
            return yes
        finally:
            if not ask.done():
                ask.cancel()

    async def _run_spotify(self, t: T.Task, goal: str) -> None:
        """Commands straight to Spotify: no model, no window, no cursor."""
        from .surfaces.script import ScriptError, commands

        t.started = time.time()
        self._set(t, T.RUNNING, "controlling Spotify")
        try:
            for cmd in commands(goal):
                await t.surface.run(cmd)
                t.note(f"spotify: {cmd}")
            t.summary = t.output = await t.surface.status()
        except ScriptError as exc:
            t.error = str(exc)
            t.ended = time.time()
            self._set(t, T.FAILED, t.error)
            return
        t.ended = time.time()
        self._set(t, T.DONE, "done")

    async def _watch_slack(self, t: T.Task) -> None:
        """Watch Slack's unread and mention counts with no model calls until
        the task is stopped or wait_max_s passes. Counts only: no names, no
        message text."""
        from .electron import SLACK_COUNTS_JS

        t.started = time.time()
        self._set(t, T.WAITING, "watching Slack (no model calls)")
        start, last = time.monotonic(), None
        while time.monotonic() - start < t.spec.wait_max_s:
            c = await t.surface.session.eval(SLACK_COUNTS_JS) or {}
            now = (c.get("unread", 0), c.get("mentions", 0))
            if c.get("ready") and now != last:
                if last is not None and (now[1] > last[1] or now[0] > last[0]):
                    t.note(f"new in Slack: {now[0]} unread, {now[1]} mentions")
                t.summary = f"{now[0]} unread, {now[1]} mentions"
                last = now
                self._changed()
            await asyncio.sleep(max(self.cfg.poll_s, 3.0))
        t.ended = time.time()
        self._set(t, T.DONE, "stopped watching")

    async def _settle(self, t: T.Task, before: str | None = None) -> None:
        """Wait, with no model calls, until the page text has stopped
        changing for settle_s (an answer finished streaming)."""
        self._set(t, T.WAITING, "waiting for the result (no model calls)")
        start = time.monotonic()
        last_sig, last_change, saw_change = await t.surface.text_signature(), time.monotonic(), False
        while time.monotonic() - start < t.spec.wait_max_s:
            await asyncio.sleep(self.cfg.poll_s)
            sig = await t.surface.text_signature()
            now = time.monotonic()
            if sig != last_sig:
                last_sig, last_change, saw_change = sig, now, True
            elif now - last_change >= t.spec.settle_s and (saw_change or now - start >= 3 * t.spec.settle_s):
                # Unchanged for a while: done, if an answer is there. ChatGPT thought for over 24 s
                # before answering a long question, and the task ended with no answer (2026-12-18).
                if (
                    before is None
                    or now - start >= SETTLE_NO_ANSWER_S
                    or len(T.new_text(before, await t.surface.page_text())) >= SETTLE_ANSWER_CHARS
                ):
                    return
        t.note(f"result still changing after {t.spec.wait_max_s:.0f} s; taking it as it is")

    def _brain_for(self, t: T.Task) -> Brain:
        s = t.surface
        ex = getattr(s, "executor", None)
        if ex is not None and getattr(ex, "killswitch", None) is not None:
            # Each task in a window starts with its own stop switch: one task stopping must
            # not stop every follow-up in that window before it starts (soak run 4).
            from ..safety.killswitch import KillSwitch

            ex.killswitch = KillSwitch()
        inner = s.executor
        if self.overlay is not None and self.overlay.running and s is not None:
            inner = DrawLines(inner, self.overlay, self._tile_of(t), s)
        guard = StuckGuard(inner, s, note=t.note)
        ask = self.approvals.confirm_for(t)

        async def confirm(cmd, verdict) -> bool:
            if await guard.stops(cmd):
                return False  # stopped as stuck, not put to you
            if t.spec.surface.get("kind") == "slack" or self._kind_of(t) == "slack":
                # Live mode (an always-open mic) always asks before a send, pre-approved or not.
                d = t.spec.dictated or {}
                go, why = await sendpolicy.decide(
                    cmd,
                    s,
                    None if t.spec.live else t.spec.dictated,
                    set() if t.spec.live else self._send_ok,
                    to=d.get("to"),
                )
                if go:
                    t.note(f"not asked: {cmd.as_written[:80]} ({why})")
                    return True
                t.note(f"asking: {why}")
            return await ask(cmd, verdict)

        gate = SafetyGate(
            self.cfg.decider,
            threshold=self.cfg.risk_threshold,
            confirm=confirm,
            live=True,
            confirmations=True,
        )
        brain = FleetBrain(
            provider=self.cfg.provider(t),
            decider=self.cfg.decider,
            ring=s.ring,
            executor=guard,
            gate=gate,
            clock=self.clock,
            tasks=TaskStore(":memory:"),
            killswitch=s.executor.killswitch,
            printer=lambda msg, t=t: t.note(msg[:300]),
            elements=s.elements,
            telemetry=self._telemetry(t),
            config=BrainConfig(
                max_turns=t.spec.max_turns or self.cfg.max_turns,
                max_seconds=t.spec.max_seconds or self.cfg.max_seconds,
                max_tokens=self.cfg.max_tokens,
                dry_run=False,
                show_events=True,
                platform="macos",
                # Only this task's planner acts in its window, and element lines are found again when
                # they run: a blinking text cursor must not throw every turn away (soak, ChatGPT).
                replan_check=False,
            ),
        )
        brain.surface = s
        brain.kind = self._kind_of(t)
        brain.task_id = t.id
        brain.did = lambda: did_lines(t.log)
        # Its work ends in files: a chrome window's downloads, or a step's own folder (CapCut's export:
        # it exported, could not see it on screen, and started a second export, 2026-12-21).
        d = t.spec.files or (t.spec.surface.get("downloads") if isinstance(t.spec.surface, dict) else None)
        brain.downloads = Path(d).expanduser() if d else None
        if brain.downloads is not None:
            files = brain._download_files()
            brain.downloads_before = set(files[0]) if files else set()
            brain.downloads_stamps = {n: brain._stamp(brain.downloads / n) for n in brain.downloads_before}
        return brain

    def _telemetry(self, t: T.Task):
        """Freefall's event log for this task, in this run's folder: each turn's context, the
        planner's whole reply, its tokens and cost, timings and done checks."""
        if runlog.CURRENT is None:
            return None
        from ..telemetry import Telemetry

        return Telemetry(runlog.CURRENT.dir, self.clock, session_id=t.id)

    # ---- control ----------------------------------------------------------

    async def add_live(self, spec: T.TaskSpec, on: str | None = None) -> T.Task:
        """A new task while the fleet runs. `on`: work in that task's
        window, after it finishes (a follow-up); otherwise a new window."""
        if on is not None:
            base = self.tasks[on]
            spec.surface = dict(base.spec.surface)
            spec.model = spec.model or base.spec.model  # a window keeps its planner
            if base.spec.wait != "watch":  # a watch only reads counts: no need to wait for it to end
                spec.follows = sorted(set(spec.follows) | {on})
            # ...and after every earlier follow-up still running or waiting in that window: one window
            # does one thing at a time. Four spoken CapCut edits ran at once, each following only the
            # finished first task (2026-12-18), and "tell me the length" read it mid-edit.
            earlier = [i for i, w in self._window_of.items() if w == on and self.tasks[i].status not in T.FINAL]
            spec.follows = sorted(set(spec.follows) | set(earlier))
        t = self.add(spec)
        try:
            self.validate()
        except ValueError:
            del self.tasks[spec.id], self._done[spec.id]
            raise
        if on is not None:
            t.surface = self.tasks[on].surface
            self._window_of[t.id] = on
            t.note(f"follow-up in {on}'s window")
        else:
            self._opening.add(t.id)
            try:
                surface = await self._open_live(t)
            except BaseException as exc:
                # Not left "pending" for good, with later commands routed to a window that is not there.
                if t.status not in T.FINAL:
                    t.error = f"window did not open: {type(exc).__name__} {exc}".strip()
                    self._set(t, T.FAILED, t.error)
                self._done[t.id].set()
                raise
            finally:
                self._opening.discard(t.id)
            if self._stopping:  # the fleet is closing, or has closed, its windows: this one too
                await self._close_late(t, surface)
            else:
                t.surface = surface
                t.note("window open")
            if self._stopping or t.status in T.FINAL:  # you said stop while it was opening
                self._end_unstarted(t)
                return t
        self._launch(t)
        self._changed()
        return t

    async def _open_live(self, t: T.Task):
        spec = t.spec
        kind = spec.surface.get("kind", "chrome")
        if self.surface_factory is not None:
            return await self.surface_factory(t, None)
        if kind == "chrome":
            await asyncio.to_thread(self.chrome.launch)
            target = await self.chrome.new_window(spec.surface.get("url") or "about:blank")
            try:
                return await CdpSurface(
                    target["webSocketDebuggerUrl"],
                    self.clock,
                    target_id=target["id"],
                    label=t.id,
                    fps=self.cfg.wait_fps,
                ).start()
            except Exception:
                self.chrome.close_target(target["id"])
                raise
        if kind == "terminal":
            sf = spec.surface
            cwd = str(Path(sf["cwd"]).expanduser()) if sf.get("cwd") else None
            return await TerminalSurface(
                t.id, sf.get("command", "claude"), cwd, self.clock, label=t.id, show=self.cfg.show_terminals
            ).start()
        if kind == "spotify":
            from .surfaces.script import SpotifySurface

            return await SpotifySurface(label=t.id).start()
        if kind == "app":
            return await self._open_native(t)
        return await self._open_app(t, None)

    async def _close_late(self, t: T.Task, surface: Any) -> None:
        await surface.stop()
        if self.surface_factory is not None:
            return
        kind = t.spec.surface.get("kind", "chrome")
        if kind == "chrome" and getattr(surface, "target_id", ""):
            self.chrome.close_target(surface.target_id)
        elif app := self.apps.pop(kind, None):
            await asyncio.to_thread(app.quit)

    def _launch(self, t: T.Task) -> None:
        r = self._runners[t.id] = asyncio.create_task(self._run_task(t), name=f"task:{t.id}")
        # Stopped before its first step, a runner never runs at all, not even its own clean-up.
        r.add_done_callback(lambda _: self._end_unstarted(t))

    def _end_unstarted(self, t: T.Task) -> None:
        if t.status not in T.FINAL:
            self._set(t, T.STOPPED, "stopped")
        if t.id in self._done:
            self._done[t.id].set()

    KEEP_FULL = 200  # finished tasks kept in full; older ones keep a summary only (soak run 5)
    OLD_OUTPUT = 2000
    OLD_LOG = 8

    def _compact(self) -> None:
        """A fleet kept open for hours finishes thousands of tasks. Each kept its output (a
        whole ChatGPT chat's text) and log forever: 95 -> 221 MB in 30 min. Keep the last
        KEEP_FULL in full, unless a task still waiting needs one's output."""
        ended = [t for t in self.tasks.values() if t.status in T.FINAL and t.ended]
        if len(ended) <= self.KEEP_FULL:
            return
        needed = {d for t in self.tasks.values() if t.status not in T.FINAL for d in (*t.spec.after, *t.spec.follows)}
        ended.sort(key=lambda t: t.ended)
        for t in ended[: len(ended) - self.KEEP_FULL]:
            if t.id in needed or t.compacted:
                continue
            if len(t.output) > self.OLD_OUTPUT:
                t.output = t.output[: self.OLD_OUTPUT - 1] + "…"
            del t.log[: -self.OLD_LOG]
            # Its finished runner and its own "done" signal go too; anything that waits for it
            # later finds the one shared, already-set signal.
            r = self._runners.get(t.id)
            if r is not None and r.done():
                del self._runners[t.id]
            self._done[t.id] = self._ended
            t.compacted = True

    def new_id(self, base: str) -> str:
        self._added += 1
        i = f"{base}-{self._added}"
        while i in self.tasks:
            self._added += 1
            i = f"{base}-{self._added}"
        return i

    def stop(self, task_id: str | None = None) -> None:
        if task_id is None:
            self._stopping = True
            self.stops += 1
        for i in [task_id] if task_id else list(self.tasks):
            t = self.tasks.get(i)
            if t is None:
                continue
            # The stop switch of the task at work, never the window's: a follow-up still queued shares
            # the window with the task running in it, which you did not stop.
            brain = self._brains.get(i)
            if brain is not None:
                brain.killswitch.trigger("stopped by you")
            self.approvals.cancel_task(i)
            r = self._runners.get(i)
            if r is None:  # its window is still opening, or the fleet waits for your sentence
                self._end_unstarted(t)
            elif not r.done():
                r.cancel()

    def snapshot(self) -> dict[str, Any]:
        return {
            "voice": self.voice,
            "heard": self.voice_log,
            "tasks": [t.public() for t in self.tasks.values()],
            "approvals": [a.public() for a in self.approvals.pending()],
            "started": self.started,
        }
