"""One approvals queue for every task.

A task whose next line needs confirming (the safety gate said `confirm`)
parks here; the other tasks keep going. You answer from the dashboard or the
command line. Nothing is ever approved by default or by timeout.
"""

from __future__ import annotations

import asyncio
import itertools
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..commands import Command, command_element, describe_command, element_describe
from ..safety.gate import risky
from . import task as T


@dataclass
class Approval:
    id: int
    task_id: str
    line: str
    reason: str
    asked: float = field(default_factory=time.time)
    answer: bool | None = None
    withdrawn: bool = False  # answered somewhere else (in the app's own window)
    # A menu with no Yes option: you pick one (1-based); a plain approve is refused.
    options: list[str] = field(default_factory=list)
    option: int | None = None
    future: asyncio.Future | None = None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task": self.task_id,
            "line": self.line,
            "reason": self.reason,
            "asked": self.asked,
            "answer": self.answer,
            "options": self.options,
        }


# What a trusted task may do without asking: put text in and submit it.
TRUSTED_VERBS = {"type", "el_type", "click", "double", "el_press", "el_focus", "scroll", "move", "wait"}
TRUSTED_KEYS = {
    "return",
    "enter",
    "tab",
    "shift",
    "space",
    "delete",
    "backspace",
    "escape",
    "up",
    "down",
    "left",
    "right",
    "pageup",
    "pagedown",
    "home",
    "end",
}
# Everyday shortcuts that make, find, select or copy; never paste (your clipboard), open files,
# quit, close or delete:
# new chat (cmd+n) asked for approval in a trusted ChatGPT task (2026-12-18).
TRUSTED_CHORDS = {
    frozenset(k)
    for k in (
        ("cmd", "n"),
        ("cmd", "t"),
        ("cmd", "l"),
        ("cmd", "f"),
        ("cmd", "a"),
        ("cmd", "c"),
        ("cmd", "z"),
        ("cmd", "shift", "g"),
        ("cmd", "k"),
    )
}


def trusted_line(cmd: Command) -> bool:
    if cmd.verb in TRUSTED_VERBS:
        return True
    if cmd.verb != "press":
        return False
    keys = [k.lower() for k in cmd.args.get("keys", [])]
    return set(keys) <= TRUSTED_KEYS or frozenset(keys) in TRUSTED_CHORDS


_DELETE_KEYS = {"delete", "backspace"}
_SUBMIT_KEYS = {"return", "enter", "space"}
_SEND_NAME = re.compile(r"\b(send|submit|ask)\b", re.I)
_DELETE_WORDS = re.compile(r"\b(delete|remove|erase|cut|trim|clear)\b", re.I)


def asked_for(goal: str) -> list[str]:
    """What your own words allow in a window with limited trust. A send or a payment is never
    here: those always ask."""
    return ["delete"] if _DELETE_WORDS.search(goal) else []


def _search_field(el: Any) -> bool:
    if not isinstance(el, dict):
        return False
    d = element_describe(el)
    return "search" in d.lower() and not risky(d)


def limited_line(cmd: Command, may: list[str], focused: Any = None) -> bool:
    """What goes unasked, of the lines the gate flagged, when the Conductor (not you) trusted the
    task: one line of text, moving around, Return in a search field, and what `may` names. A click
    the gate flagged always asks, except the send button of a question you asked a chat."""
    if cmd.verb in {"scroll", "move", "wait"}:
        return True
    if cmd.verb in {"type", "el_type"}:
        text = str(cmd.args.get("text", ""))
        if "\n" not in text and "\r" not in text:
            return True
        return "send" in may or _search_field(command_element(cmd) or focused)
    if cmd.verb == "el_press":
        el = command_element(cmd)
        return "send" in may and bool(el) and bool(_SEND_NAME.search(element_describe(el)))
    if cmd.verb != "press":
        return False
    keys = {k.lower() for k in cmd.args.get("keys", [])}
    if frozenset(keys) in TRUSTED_CHORDS:
        return True
    if not keys <= TRUSTED_KEYS:
        return False
    if keys & _DELETE_KEYS and "delete" not in may:
        return False
    if keys & _SUBMIT_KEYS and "shift" not in keys:
        return "send" in may or _search_field(focused)
    return True


class ApprovalQueue:
    def __init__(self, on_change: Callable[[], None] | None = None):
        self._ids = itertools.count(1)
        self.items: dict[int, Approval] = {}
        self.on_change = on_change

    def pending(self) -> list[Approval]:
        return [a for a in self.items.values() if a.answer is None and not a.withdrawn]

    async def ask(
        self, task: T.Task, line: str, reason: str = "", options: list[str] | None = None, on_created=None
    ) -> bool | None:
        """Park `task` until you answer; other tasks keep going. None: the
        question was withdrawn (you answered it in the app itself)."""
        a = Approval(next(self._ids), task.id, line, reason, options=list(options or []))
        if on_created is not None:
            on_created(a)
        a.future = asyncio.get_running_loop().create_future()
        self.items[a.id] = a
        before, task.status = task.status, T.NEEDS_APPROVAL
        task.note(f"waiting for your approval: {line}")
        self._changed()
        try:
            r = await a.future
            return None if r is None else bool(r)
        finally:
            if task.status == T.NEEDS_APPROVAL:
                task.status = before
            self._changed()

    def confirm_for(self, task: T.Task):
        """The gate's `confirm` callback for one task."""

        async def confirm(cmd: Command, verdict) -> bool:
            s = task.spec
            if s.trusted and (
                limited_line(cmd, s.may, getattr(task.surface, "focused", None)) if s.limited else trusted_line(cmd)
            ):
                task.note(f"trusted task, not asked: {describe_command(cmd)} ({getattr(verdict, 'reason', '')})")
                return True
            return await self.ask(task, describe_command(cmd), getattr(verdict, "reason", "") or "")

        return confirm

    def answer(self, approval_id: int, yes: bool, option: int | None = None) -> bool:
        """False when there is no such pending question, or when a menu
        question is approved without choosing one of its options."""
        a = self.items.get(approval_id)
        if a is None or a.answer is not None or a.withdrawn:
            return False
        if yes and a.options and not (option and 1 <= option <= len(a.options)):
            return False
        if yes and option is not None and not a.options:
            return False
        a.answer, a.option = yes, option
        if a.future and not a.future.done():
            a.future.set_result(yes)
        self._changed()
        return True

    def withdraw(self, task_id: str) -> None:
        for a in self.pending():
            if a.task_id == task_id:
                a.withdrawn = True
                if a.future and not a.future.done():
                    a.future.set_result(None)
        self._changed()

    def cancel_task(self, task_id: str) -> None:
        for a in self.pending():
            if a.task_id == task_id:
                self.answer(a.id, False)

    def _changed(self) -> None:
        if self.on_change:
            self.on_change()
