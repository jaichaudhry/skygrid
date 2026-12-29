"""Catch a line the planner keeps sending although it does nothing.

Freefall's own check catches a whole plan repeated three times. In the soak,
the planner instead sent one line (`press #4` on a stale results page, `press
#439` on a Send button that no longer sent) turn after turn while the page
stayed the same, until it ran out of turns.

`StuckGuard` wraps a window's executor. Before each acting line it reads the
page's text signature. When the same line comes again and the page is exactly
as it was before that line last ran, the last run did nothing. After `limit`
such runs the line is not sent: the planner hears that it did nothing and to
try another way. Sending it once more anyway stops the task, with that reason.
"""

from __future__ import annotations

from typing import Any

# Lines that are meant to change something on the page.
ACTING = {"click", "double", "el_press", "el_focus", "el_type", "type", "press", "scroll"}
# Looking again at the same spot of an unchanged page is no better than clicking it again
# (live check: `inspect 30 110 600 40` four turns running). Same-line rule only: a look
# changes nothing by design, so it never counts toward the any-line limit.
LOOKING = {"inspect"}
# A wait this long says the planner is waiting for something (a video generating): the line
# after it is a look (scroll the feed to the top to check) and not a try. Flow was stopped as
# stuck while beat 2 generated: wait, wait, scroll up, look, eight turns running (2026-12-21).
WAITING_MS = 5000
CHECKING = {"scroll", "inspect"}  # after such a wait: checks, until a line that tries something
DID_NOTHING = "did nothing"


def line_key(cmd: Any) -> str:
    """The line as the planner wrote it (`press #2`). Not its parsed arguments: an element
    line carries a description of the element that differs from turn to turn, so `press #2`
    never matched the one before it (live check, dead Search button)."""
    written = getattr(cmd, "as_written", "") or ""
    if written:
        return " ".join(written.split())
    args = {k: v for k, v in (cmd.args or {}).items() if k != "element"}
    return f"{cmd.verb} {sorted((k, str(v)) for k, v in args.items())}"


SENT_AGAIN = "your text already shows in the conversation: it was sent. Do not send it again; finish with done"


class SentGuard:
    """For a task that types one message and waits for the reply: once the message shows in
    the conversation, typing it again is refused (soak run 10: Freefall's early check judged a
    stale screenshot, said not done, and the planner typed and sent the question again)."""

    def __init__(self, inner: Any, surface: Any, asked: str, before: int, note: Any = None):
        self.inner, self.surface, self.asked, self.before = inner, surface, asked, before
        self.note = note or (lambda msg: None)

    async def sent(self) -> bool:
        try:
            return " ".join((await self.surface.posted_text()).split()).count(self.asked) > self.before
        except Exception:
            return False

    async def execute(self, cmd: Any, frame: Any = None) -> Any:
        text = " ".join(str(cmd.args.get("text", "")).split()) if cmd.verb in ("type", "el_type") else ""
        if text and self.asked in text and await self.sent():
            self.note(f"held back `{cmd.as_written}`: {SENT_AGAIN}")
            return StuckGuard._refused(self, cmd, SENT_AGAIN)
        return await self.inner.execute(cmd, frame)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class TypedSentGuard:
    """For a Slack task that sends a message the agent words itself: remember what it typed,
    and once that shows in the conversation, it was sent. Typing it again is refused (Slack
    test 3: the screenshot check rejected a sent message and the agent typed and sent it
    again)."""

    def __init__(self, inner: Any, surface: Any, note: Any = None):
        self.inner, self.surface = inner, surface
        self.note = note or (lambda msg: None)
        self.typed = ""
        self.before = 0

    async def _count(self, text: str) -> int:
        try:
            return " ".join((await self.surface.posted_text()).split()).count(text)
        except Exception:
            return 0

    async def sent(self) -> bool:
        return bool(self.typed) and await self._count(self.typed) > self.before

    async def execute(self, cmd: Any, frame: Any = None) -> Any:
        if cmd.verb in ("type", "el_type"):
            text = " ".join(str(cmd.args.get("text", "")).replace("\r", "\n").split("\n")[0].split())
            if len(text) >= 8:
                if text == self.typed and await self.sent():
                    self.note(f"held back `{cmd.as_written[:80]}`: {SENT_AGAIN}")
                    return StuckGuard._refused(self, cmd, SENT_AGAIN)
                if text != self.typed:
                    self.typed, self.before = text, await self._count(text)
        return await self.inner.execute(cmd, frame)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class StuckGuard:
    def __init__(self, inner: Any, surface: Any, limit: int = 2, note: Any = None, any_limit: int = 8):
        self.inner = inner
        self.note = note or (lambda msg: None)  # the task's log, for the status page
        self.surface = surface
        self.limit = limit  # runs with no effect before the line is held back
        self.last_key: str | None = None
        self.sig_before_last: str | None = None
        self.no_effect = 0
        self.warned = False
        # Any acting lines in a row, whatever they were, that left the page as it was: the
        # planner trying one dead button by element, by position, by key in turn (live check).
        self.prev_sig: str | None = None
        self.unchanged = 0
        self.any_limit = any_limit
        self.waited = False  # a long wait came before this line

    def __getattr__(self, name: str) -> Any:  # held, killswitch, release_all, ...
        return getattr(self.inner, name)

    async def _signature(self) -> str | None:
        sig = getattr(self.surface, "look_signature", None) or getattr(self.surface, "text_signature", None)
        if sig is None:
            return None
        try:
            return await sig()
        except Exception:
            return None  # no reading: never block a line on it

    async def execute(self, cmd: Any, frame: Any) -> Any:
        if cmd.verb == "wait":
            self.waited = self.waited or int((cmd.args or {}).get("ms") or 0) >= WAITING_MS
        if cmd.verb not in ACTING and cmd.verb not in LOOKING:
            return await self.inner.execute(cmd, frame)
        if self.waited and cmd.verb in CHECKING:
            return await self.inner.execute(cmd, frame)  # a check while waiting: not a try, no counts
        self.waited = False
        key = line_key(cmd)
        now = await self._signature()
        if cmd.verb in LOOKING:
            pass  # not an action: neither counts toward nor resets the any-line limit
        elif now is not None and now == self.prev_sig:
            self.unchanged += 1  # the acting line before this one changed nothing
        else:
            self.unchanged = 0
        if cmd.verb not in LOOKING:
            self.prev_sig = now
        if self.unchanged >= self.any_limit:
            why = (
                f"stuck: the last {self.unchanged} actions changed nothing on the page "
                f"(about to send `{cmd.as_written or cmd.verb}`)"
            )
            self.note(why)
            self.inner.killswitch.trigger(why)
            return self._refused(cmd, why)
        if key == self.last_key and now is not None and now == self.sig_before_last:
            self.no_effect += 1  # the last run of this very line changed nothing
        elif key != self.last_key:
            self.no_effect, self.warned = 0, False
        else:
            self.no_effect = 0  # same line, but the page did change since
        self.last_key, self.sig_before_last = key, now
        if self.no_effect >= self.limit:
            text = cmd.as_written or cmd.verb
            if self.warned:
                why = (
                    f"stuck: `{text}` {DID_NOTHING} {self.no_effect} times in a row and was sent again after a warning"
                )
                self.inner.killswitch.trigger(why)
                return self._refused(cmd, why)
            self.warned = True
            self.note(f"held back `{text}`: it {DID_NOTHING} the last {self.no_effect} times; planner told")
            return self._refused(
                cmd,
                f"`{text}` {DID_NOTHING} the last {self.no_effect} times (the page "
                "did not change), so it was not sent again. Try another way: a "
                "different element, a key, or reload the page.",
            )
        return await self.inner.execute(cmd, frame)

    async def stops(self, cmd: Any) -> bool:
        """Before the gate would ask you about a line: True (and the task is stopped) when
        it is the line just held back for doing nothing, on the same unchanged page. Asking
        you to approve a click that is about to be refused anyway helps no one."""
        if not self.warned or (cmd.verb not in ACTING and cmd.verb not in LOOKING) or line_key(cmd) != self.last_key:
            return False
        now = await self._signature()
        if now is None or now != self.sig_before_last:
            return False
        text = cmd.as_written or cmd.verb
        self.inner.killswitch.trigger(
            f"stuck: `{text}` {DID_NOTHING} {self.no_effect} times in a row and was planned again after a warning"
        )
        return True

    def _refused(self, cmd: Any, why: str) -> Any:
        from ..act.executor import ExecResult

        res = ExecResult(cmd)
        res.error = why
        res.posted_t = getattr(getattr(self.surface, "clock", None), "now", lambda: 0.0)()
        res.injected = False
        return res
