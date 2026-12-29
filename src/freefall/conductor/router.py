"""Pick the task a spoken or typed instruction is about.

"in the slack one, reply 'on it'" goes to the Slack task; "spotify volume
30" to the Spotify one; "chatgpt: ask for sources" to the task on
chatgpt.com. When more than one task fits, nothing is guessed: the answer
lists them ("which one?"). The text is the user's own request, so routing
never acts on its own: the Conductor then runs it as a new task.
"""

from __future__ import annotations

import difflib
import functools
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import task as T

# A word in the text -> what a task must be to fit it.
KEYWORDS: list[tuple[str, str]] = [
    (r"\bclaude[\s-]?code\b", "cmd:claude"),
    (r"\bcodex\b", "cmd:codex"),
    (r"\bslack\b", "kind:slack"),
    (r"\bspotify\b|\bmusic\b|\bvolume\b", "kind:spotify"),
    (r"\bvs ?code\b|\bvisual studio\b|\beditor\b", "kind:vscode"),
    (r"\bchat ?gpt\b", "url:chatgpt.com"),
    (r"\bclaude\b(?![\s-]?code)", "url:claude.ai"),
    (r"\bterminal\b", "kind:terminal"),
    (r"\bchrome\b|\bbrowser\b|\bweb\b|\btab\b", "kind:chrome"),
]
# "in the slack one," / "on the chatgpt window:" at the start: not part of the goal.
LEAD = re.compile(r"^\s*(in|on|for)\s+(the\s+)?[\w .-]{1,30}?\s+(one|window|task|tab|screen)\s*[,:-]\s*", re.I)
# "in CapCut, ..." / "using Calculator: ..." at the start, naming an app: not part of the goal.
APP_LEAD = re.compile(
    r"^\s*(?:please\s+)?(?:in|on|with|using|open)\s+(?:the\s+)?(?P<app>[\w .'-]{1,30}?)"
    r"(?:\s+app)?\s*(?:[,:-]|\s+and\s+(?:then\s+)?)\s*",
    re.I,
)
APP_WORD = re.compile(r"^\s*(?:please\s+)?(?:in|on|with|using|open)\s+(?:the\s+)?", re.I)
APP_DIRS = ("/Applications", "/System/Applications", "/System/Applications/Utilities", "~/Applications")
SPOTIFY_CMD = re.compile(r"volume\s+(\d{1,3}|up|down)|\b(playpause|play|pause|next|previous|status)\b", re.I)


@dataclass
class Route:
    task: str | None  # the task the text is about
    goal: str  # the text without the routing words
    which: list[str] = field(default_factory=list)  # more than one fits: ask
    reason: str = ""


def squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def names_app(text: str, app: str) -> bool:
    """Whether `text` names `app`, as speech writes it: "CapCut", "cap cut", "Cup Cut"."""
    want = squash(app)
    if not want:
        return False
    words = re.findall(r"[\w']+", text.lower())
    for n in (1, 2, 3):
        for i in range(len(words) - n + 1):
            got = squash("".join(words[i : i + n]))
            # Fuzzy only at the same length: a misheard vowel ("cup cut"), not another word ("calculation").
            if got == want or (
                len(want) >= 5 and len(got) == len(want) and difflib.SequenceMatcher(None, got, want).ratio() >= 0.8
            ):
                return True
    return False


@functools.cache
def installed_apps() -> tuple[str, ...]:
    out = []
    for d in APP_DIRS:
        p = Path(d).expanduser()
        if p.is_dir():
            out += [a.stem for a in p.glob("*.app")]
    return tuple(sorted(set(out)))


def app_lead(text: str, apps: tuple[str, ...] | list[str]) -> tuple[str, str] | None:
    """("CapCut", the rest) when the text starts by naming an installed app ("in CapCut, ...")."""
    m = APP_LEAD.match(text)
    if m:
        said = m.group("app")
        for app in apps:
            if names_app(said, app) and len(squash(said)) <= len(squash(app)) + 3:
                return app, text[m.end() :].strip()
    # Speech often leaves the comma out: "in cap cut split the clip". Try the first 1-3 words
    # after "in" as the app's name.
    m = APP_WORD.match(text)
    if not m:
        return None
    words = list(re.finditer(r"[\w'.-]+", text[m.end() :]))
    for app in apps:
        for n in (1, 2, 3):
            if (
                n <= len(words)
                and squash("".join(w.group() for w in words[:n]))
                and names_app(" ".join(w.group() for w in words[:n]), app)
                and len(squash("".join(w.group() for w in words[:n]))) <= len(squash(app)) + 1
            ):
                rest = text[m.end() + words[n - 1].end() :].lstrip(" ,:-").strip()
                rest = re.sub(r"^(?:app\b\s*,?\s*)?(?:and\s+(?:then\s+)?)?", "", rest, flags=re.I)
                return app, rest
    return None


def fits(t: T.Task, need: str) -> bool:
    kind = t.spec.surface.get("kind", "chrome")
    what, _, value = need.partition(":")
    if what == "kind":
        return kind == value
    if what == "cmd":
        return kind == "terminal" and value in t.spec.surface.get("command", "claude").rsplit("/", 1)[-1]
    if what == "url":
        return kind == "chrome" and value in t.spec.surface.get("url", "")
    if what == "app":
        return kind == "app" and squash(t.spec.surface.get("app", "")) == value
    return False


def route(text: str, tasks: dict[str, T.Task], on: str | None = None) -> Route:
    goal = LEAD.sub("", text).strip() or text.strip()
    if on is not None:
        if on not in tasks:
            return Route(None, goal, reason=f"no task {on!r}")
        return Route(on, goal, reason="named")
    # A task named by its id wins.
    named = [i for i in tasks if re.search(rf"(?<![\w-]){re.escape(i)}(?![\w-])", text, re.I)]
    # ...unless it is part of a longer name: "claude" in "ask Claude Code" is the terminal.
    for rx, need in KEYWORDS:
        if re.search(rx, text, re.I):
            named = [i for i in named if fits(tasks[i], need)] or (
                [] if any(fits(t, need) for t in tasks.values()) else named
            )
            break
    if len(named) == 1:
        app = tasks[named[0]].spec.surface.get("app") if tasks[named[0]].spec.surface.get("kind") == "app" else None
        lead = app_lead(text, [app]) if app else None
        return Route(named[0], lead[1] if lead and lead[1] else goal, reason="task id")
    if len(named) > 1:
        return Route(None, goal, which=named, reason="names more than one task")
    # An app window, named the way speech writes it ("in cap cut, split the clip").
    apps = {
        t.spec.surface["app"]
        for t in tasks.values()
        if t.spec.surface.get("kind") == "app" and t.spec.surface.get("app")
    }
    said = [a for a in apps if names_app(text, a)]
    if len(said) == 1:
        lead = app_lead(text, [said[0]])
        hits = [i for i, t in tasks.items() if fits(t, "app:" + squash(said[0]))]
        if len(hits) == 1:
            return Route(hits[0], lead[1] if lead and lead[1] else goal, reason="app:" + said[0])
        return Route(None, goal, which=hits, reason=f"more than one {said[0]} window")
    for rx, need in KEYWORDS:
        if re.search(rx, text, re.I):
            hits = [i for i, t in tasks.items() if fits(t, need)]
            if len(hits) == 1:
                return Route(hits[0], goal, reason=need)
            if len(hits) > 1:
                return Route(None, goal, which=hits, reason=f"more than one task fits {need}")
            return Route(None, goal, reason=f"no task fits {need}")
    return Route(None, goal, reason="no task named")


def spotify_goal(text: str) -> str:
    """'turn spotify volume down' -> 'volume down'."""
    cmds = []
    for m in SPOTIFY_CMD.finditer(text):
        cmds.append(f"volume {m.group(1).lower()}" if m.group(1) else m.group(2).lower())
    return "; ".join(cmds)
