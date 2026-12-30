"""What you say to the fleet, typed or spoken, turned into one action.

Spoken commands get more help than typed ones, because you can't add `--on` or `--new` out loud:
- "yes" / "send it" / "no" answer the one question waiting (or "approve 2" when there are several);
- "stop" stops what is running; "stop the chatgpt one" stops that window's work;
- "tell robin I'm late" goes to the Slack window, as your own words (no approval for them);
- "ask ChatGPT why the sky is blue" goes to the ChatGPT window, or opens one;
- "in CapCut, split the clip at 4 seconds" goes to the CapCut window, or opens one (any app, by name);
- anything that fits no window opens a new browser window for it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..audio.utterance import is_stop
from . import task as T
from .approvals import asked_for
from .router import app_lead, installed_apps, names_app, route, spotify_goal
from .sendpolicy import parse_dictated

NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten".split())}
_NUM = r"(\d+|" + "|".join(NUMBERS) + r")"
YES = re.compile(
    rf"^(?:yes|yeah|yep|yup|sure|ok(?:ay)?|approve(?:d)?|go ahead|do it|send it|confirm(?:ed)?|"
    rf"(?:yes,?\s+)?send\s+(?:it|that|the(?:\s+slack)?\s+message|the message)(?:\s+now)?)"
    rf"(?:\s+(?:number\s+)?{_NUM})?(?:\s+(?:please|thanks|thank you))?$"
)
NO = re.compile(
    rf"^(?:no|nope|deny|denied|don'?t|do not|cancel|reject)(?:\s+(?:send\s+it|do\s+it|that))?"
    rf"(?:\s+(?:number\s+)?{_NUM})?(?:\s+(?:please|thanks))?$"
)
STOP_ALL = re.compile(r"^(?:stop|halt|cancel)(?:\s+(?:it|that|everything|all(?:\s+of\s+(?:it|them))?|now))*$")
STOP_ONE = re.compile(r"^(?:stop|halt|cancel)\s+(?:the\s+)?(?P<what>.+?)(?:\s+(?:one|window|task|tab))?$")
ASK_CHAT = re.compile(
    r"^(?:please\s+)?(?:ask|tell)\s+(?P<who>chat ?gpt|claude)(?![\s-]?code)\s*[,:]?\s*"
    r"(?:(?:to|about|if|whether)\s+)?(?P<q>.+)$",
    re.I,
)
# "open CapCut for me", "show me Calculator", "bring up CapCut": put that app in front, nothing else.
FRONT = re.compile(
    r"^(?:(?:ok(?:ay)?|hey|so|and)\s*,?\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:open|show(?:\s+me)?|bring\s+(?:up|forward)|switch\s+to|go\s+to)\s+(?:the\s+)?(?P<app>.+?)"
    r"(?:\s+app)?(?:\s+(?:for\s+me|up|forward|to\s+the\s+front))?(?:\s+please)?[\s?.!]*$",
    re.I,
)
CHAT_URL = {"chatgpt": "https://chatgpt.com", "claude": "https://claude.ai/new"}
NEW_PAGE = "https://duckduckgo.com"
PENDING_LIMIT = 6


def clean(text: str) -> str:
    """Speech text as a command: no trailing punctuation, single spaces."""
    return " ".join(text.strip().strip(".!?,;").split())


# A sentence that starts a new command (the next one in the same breath), not more words of a message.
COMMAND_START = re.compile(
    r"^(?:(?:and|then|also|and then|now)\s+)?(?:please\s+)?(?:ask|tell|message|msg|dm|text|send|reply|post|"
    r"search|look up|find|open|go to|play|pause|skip|next|previous|stop|cancel|spotify|chat ?gpt|claude|slack|"
    r"vs ?code|terminal|codex|volume|turn|set|in the|on the|yes|no|approve|deny)\b",
    re.I,
)


def _starts(names: set[str] | frozenset[str]) -> re.Pattern:
    """Where a new command starts mid-speech, with no full stop (Apple's on-device speech writes
    none): a command shape, not just a word, so "ask ChatGPT what Spotify is" stays whole."""
    people = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True) if n)
    tell = rf"|(?:tell|message|msg|text|dm)\s+(?:{people})\b" if people else ""
    return re.compile(
        rf"\b(?:(?:and|then|also)\s+)?(?:ask\s+(?:chat ?gpt|claude)\b|"
        rf"spotify\s+(?:volume\s+\w+|play|pause|next|previous|skip)\b{tell})",
        re.I,
    )


def _split_unpunctuated(part: str, names) -> list[str]:
    if parse_dictated(part):  # a message to someone: the rest is its words
        return [part]
    starts = [m.start() for m in _starts(names).finditer(part) if m.start() > 0]
    if not starts:
        return [part]
    cut = starts[0]
    head = part[:cut].strip().rstrip(",;")
    rest = re.sub(r"^(?:and then|and|then|also)\s+", "", part[cut:].strip(), flags=re.I)
    return [head, *_split_unpunctuated(rest, names)]


def split_commands(text: str, names=frozenset()) -> list[str]:
    """One breath, several commands: "Ask ChatGPT what a fjord is. Spotify volume 30." -> two.
    A sentence joins the one before unless it starts a command, so "tell robin I'm late. See you
    soon." stays one message. With no full stops, it splits where a command starts: "ask
    ChatGPT ...", "spotify volume N", "tell <a pre-approved person> ..." (`names`)."""
    parts = re.split(r"(?<=[.!?;])\s+", " ".join(text.split()))
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if out and not COMMAND_START.match(p):
            out[-1] = f"{out[-1]} {p}"
        else:
            out.append(re.sub(r"^(?:and then|and|then|also|now)\s+", "", p, flags=re.I))
    return [q for p in out for q in _split_unpunctuated(p, names)] or [text]


def _number(word: str | None) -> int | None:
    if not word:
        return None
    return int(word) if word.isdigit() else NUMBERS.get(word.lower())


@dataclass
class Action:
    kind: str  # answer | stop | follow | new | none
    reply: str = ""  # what to show you
    approval: int | None = None
    yes: bool = False
    stop: list[str] = field(default_factory=list)
    on: str | None = None  # follow: the window's task
    goal: str = ""
    surface: dict = field(default_factory=dict)  # new: the window to open
    extra: dict = field(default_factory=dict)  # TaskSpec fields
    which: list[str] = field(default_factory=list)
    everything: bool = False  # a stop meant for all of it, whether or not anything runs yet


def slack_goal(d: dict) -> str:
    """A message you said, as an instruction that leaves nothing to guess (live test: "tell robin
    Hey, what's up" was typed, then the agent stopped to ask whether to send it)."""
    text = d["text"].replace("'", "’")
    return f"Open the Slack DM with {d['to']} and send this message: '{text}'"


def _chat_question(q: str) -> str:
    q = q.strip().strip("'\"").replace("'", "’")
    return f"In the message box, ask: '{q}' and send it."


def _window_tasks(tasks: dict[str, T.Task], window_of: dict[str, str], base: str) -> list[str]:
    return [i for i, t in tasks.items() if (i == base or window_of.get(i) == base) and t.status not in T.FINAL]


def plan(
    text: str,
    tasks: dict[str, T.Task],
    pending: list[Any],
    window_of: dict[str, str] | None = None,
    spoken: bool = True,
    on: str | None = None,
    apps: tuple[str, ...] | list[str] | None = None,
) -> Action:
    """Decide what `text` asks for. Pure but for the list of installed apps (pass `apps` to
    fix it): nothing runs here. `on`: the window is named already."""
    window_of = window_of or {}
    said = clean(text)
    low = said.lower()
    # Typed (`conduct say "stop"`) counts too: it answered "not routed" and the task ran on.
    if on is None and (spoken or is_stop(text) or STOP_ALL.match(clean(text).lower())):
        # "never mind", "abort", "arrête": every stop word Freefall knows. "Cancel" also says no: with
        # one question waiting it answers that, otherwise it stops everything.
        halt = bool(STOP_ALL.match(low)) or is_stop(said)
        m = None if halt and not (NO.match(low) and len(pending) == 1) else YES.match(low) or NO.match(low)
        if m:
            yes = bool(YES.match(low))
            n = _number(m.group(1))
            if not pending:
                return Action("none", reply="Nothing is waiting for a yes or no")
            if n is None and len(pending) > 1:
                ids = ", ".join(str(a.id) for a in pending[:PENDING_LIMIT])
                return Action(
                    "none", reply=f'Which one? Say "approve N": waiting are {ids}', which=[str(a.id) for a in pending]
                )
            a = pending[0] if n is None else next((p for p in pending if p.id == n), None)
            if a is None:
                return Action("none", reply=f"No question {n} is waiting")
            return Action(
                "answer", approval=a.id, yes=yes, reply=f"{'Approved' if yes else 'Denied'}: {a.task_id} {a.line[:60]}"
            )
        if halt:
            running = [i for i, t in tasks.items() if t.status not in T.FINAL and t.spec.wait != "watch"]
            if not running:
                return Action("none", reply="Nothing is running", everything=True)
            return Action("stop", stop=running, reply=f"Stopped {', '.join(running)}", everything=True)
        m = STOP_ONE.match(low)
        if m:
            r = route(m.group("what"), {i: t for i, t in tasks.items() if i not in window_of})
            if r.task is None:
                return Action("none", reply=f"Stop which? {', '.join(r.which) if r.which else r.reason}", which=r.which)
            if tasks[r.task].spec.surface.get("kind") == "spotify":  # "stop the music": pause it
                return Action("follow", on=r.task, goal="pause", reply="→ spotify: pause")
            ids = _window_tasks(tasks, window_of, r.task)
            busy = [i for i in ids if tasks[i].spec.wait != "watch"] or ids
            if not busy:
                return Action("none", reply=f"Nothing is running in {r.task}")
            return Action("stop", stop=busy, reply=f"Stopped {', '.join(busy)}")
        m = FRONT.match(said.strip())
        if m:
            names = [t.spec.surface["app"] for t in tasks.values() if t.spec.surface.get("app")]
            names += list(installed_apps() if apps is None else apps)
            app = next((n for n in names if names_app(m.group("app"), n) and len(m.group("app")) <= len(n) + 6), None)
            if app:
                return Action("front", surface={"app": app}, reply=f"→ {app} in front")
        m = ASK_CHAT.match(said)
        if m:
            who = "chatgpt" if "gpt" in m.group("who").lower() else "claude"
            extra = {"wait": "settle", "output": "page-text", "trusted": True, "limited": True, "may": ["send"]}
            r = route(who if who == "claude" else "chatgpt", _bases(tasks, window_of))
            goal = _chat_question(m.group("q"))
            if r.task is not None:
                return Action("follow", on=r.task, goal=goal, extra=extra, reply=f"→ {r.task}: {m.group('q')[:70]}")
            return Action(
                "new",
                surface={"kind": "chrome", "url": CHAT_URL[who]},
                goal=goal,
                extra=extra,
                reply=f"→ new {who} window: {m.group('q')[:70]}",
            )
        d = parse_dictated(said)
        if d:
            slack = [i for i, t in _bases(tasks, window_of).items() if t.spec.surface.get("kind") == "slack"]
            if len(slack) == 1:
                return Action(
                    "follow",
                    on=slack[0],
                    goal=slack_goal(d),
                    extra={"dictated": d},
                    reply=f"→ Slack, to {d['to']}: {d['text'][:70]}",
                )
            if not slack:
                return Action("none", reply="No Slack window is open (start the fleet with a Slack task)")
    r = route(said, tasks if on else _bases(tasks, window_of), on)
    if r.task is not None:
        base = tasks[r.task]
        kind = base.spec.surface.get("kind", "chrome")
        goal = r.goal
        if kind == "spotify":
            goal = spotify_goal(said)
            if not goal:
                return Action("none", reply="No Spotify command in that (volume N/up/down, play, pause, next)")
        extra: dict = {}
        if kind == "slack":
            extra["dictated"] = parse_dictated(said)
        return Action("follow", on=r.task, goal=goal, extra=extra, reply=f"→ {r.task}: {goal[:70]}")
    if r.which:
        return Action("none", reply=f"Which one? {', '.join(r.which)}", which=r.which)
    if spoken and r.reason == "no task named":
        # "in CapCut, ..." with no CapCut window yet: open one (any installed app, by name).
        lead = app_lead(said, installed_apps() if apps is None else apps)
        if lead and lead[1]:
            app, goal = lead
            return Action(
                "new",
                surface={"kind": "app", "app": app},
                goal=goal,
                extra=_limited(goal),
                reply=f"→ new {app} window: {goal[:70]}",
            )
        return Action(
            "new",
            surface={"kind": "chrome", "url": NEW_PAGE},
            goal=said,
            extra=_limited(said),
            reply=f"→ new window: {said[:70]}",
        )
    return Action("none", reply=f"Not routed: {r.reason}")


def _limited(goal: str) -> dict:
    """You did not say this window may act unasked, so it types and searches but asks before a
    click the safety check flags (buy, pay, delete ...)."""
    return {"trusted": True, "limited": True, "may": asked_for(goal)}


def _bases(tasks: dict[str, T.Task], window_of: dict[str, str]) -> dict[str, T.Task]:
    """One task per window: the one that opened it (a follow-up is in its base's window)."""
    return {i: t for i, t in tasks.items() if i not in window_of and not no_window(t)}


def no_window(t: T.Task) -> bool:
    """Ended before its window opened: there is nothing to send a command to."""
    return t.surface is None and t.status in {T.FAILED, T.STOPPED}


async def _add(c: Any, spec: Any, reply: str, on: str | None = None) -> dict:
    """Start it; the reply says so when it was stopped, or its window would not open."""
    try:
        t = await c.add_live(spec, on=on)
    except (ValueError, KeyError):
        raise  # a request that makes no sense: the caller says so
    except Exception as exc:
        return {
            "ok": False,
            "task": spec.id,
            "reply": f"Its window did not open: {str(exc)[:160] or type(exc).__name__}",
        }
    if t.status == T.STOPPED:
        return {"ok": False, "task": t.id, "reply": "Stopped before it started"}
    return {"ok": True, "task": t.id, "reply": reply}


async def handle(
    c: Any,
    text: str,
    on: str | None = None,
    new: dict | None = None,
    trusted: bool | None = None,
    spoken: bool = False,
    live: bool = False,
) -> dict:
    """Carry out what `text` asks for in the running Conductor `c`; the reply for the caller."""
    from .task import TaskSpec

    if new:
        spec = TaskSpec(id=c.new_id(new.get("kind", "chrome")), goal=text, surface=dict(new), trusted=bool(trusted))
        spec.spoken = spoken
        return {**await _add(c, spec, f"→ new window: {text[:70]}"), "window": "new"}
    a = plan(text, c.tasks, c.approvals.pending(), c._window_of, spoken=spoken, on=on)
    if a.everything:
        c.stops += 1  # also what is still on its way: the rest of a breath, a sentence being read
    if a.kind == "answer":
        ok = c.approvals.answer(a.approval, a.yes)
        return {"ok": ok, "answered": a.approval, "reply": a.reply if ok else "That question was already answered"}
    if a.kind == "stop":
        for i in a.stop:
            c.stop(i)
        return {"ok": True, "stopped": a.stop, "reply": a.reply, "everything": a.everything}
    if a.kind == "none":
        return {"ok": False, "which": a.which, "reason": a.reply, "reply": a.reply, "everything": a.everything}
    if a.kind == "front":
        # You asked to see it: the one time an app window is brought to the front. ("Open CapCut
        # for me" ran as a task that said "already in front", and it was not, 2026-12-18.)
        import asyncio

        p = await asyncio.create_subprocess_exec("open", "-a", a.surface["app"])
        ok = await p.wait() == 0
        return {"ok": ok, "front": a.surface["app"], "reply": a.reply if ok else f"Could not open {a.surface['app']}"}
    if a.kind == "new":
        spec = TaskSpec(id=c.new_id(a.surface.get("kind", "chrome")), goal=a.goal, surface=dict(a.surface))
    else:
        base = c.tasks[a.on]
        spec = TaskSpec(id=c.new_id(a.on), goal=a.goal, surface={})
        spec.trusted = bool(base.spec.trusted if trusted is None else trusted)
        if trusted is None and spec.trusted and (base.spec.limited or base.spec.spoken):
            spec.limited, spec.may = True, asked_for(a.goal)
    for k, v in a.extra.items():
        setattr(spec, k, v)
    if live:
        spec.may = [m for m in spec.may if m != "delete"]  # an open mic can mishear "delete"
    if base_kind(c, a) == "slack":
        spec.trusted = False  # Slack always goes through the send policy
        # Live mode: an open mic can mishear, so a send always asks (scheduler: live tasks get no
        # "your words" or pre-approved pass); `dictated` stays, naming who it is for.
    spec.spoken = spoken
    spec.live = live
    out = await _add(c, spec, a.reply, on=a.on if a.kind == "follow" else None)
    if a.kind == "follow":
        out["on"] = a.on
    else:
        out["window"] = "new"
    return out


def base_kind(c: Any, a: Action) -> str:
    if a.kind == "follow" and a.on in c.tasks:
        return c.tasks[a.on].spec.surface.get("kind", "chrome")
    return a.surface.get("kind", "chrome")
