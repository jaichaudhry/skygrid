"""Live mode with Claude: the mic is always open, so each sentence heard is judged first.

Claude has no realtime voice API. Apple's speech on the Mac turns what you say into text (your
voice never leaves the Mac), and Claude reads each sentence: was it said to the assistant or to
someone in the room? If to the assistant, it becomes Conductor commands, or a short answer.

Safety in live mode: a Slack send always asks (an open mic can mishear, or hear the TV), and
"stop" stops without asking any model.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

LIVE_MODEL = os.environ.get("FREEFALL_LIVE_MODEL", "openrouter:anthropic/claude-haiku-5.5")
MAX_COMMANDS = 4

PROMPT = """You are the voice of a Mac assistant called the Conductor. The microphone is always on,
so you hear everything said near the computer. For each sentence, decide whether it was said TO
YOU (an instruction or a question for the assistant) or not (talking to someone else, thinking
aloud, the TV, a phone call). When unsure, it was not to you.

If it was to you, turn it into short Conductor commands, using only these forms:
- ask ChatGPT <question>          - ask Claude <question>
- tell <person> <message>         (a Slack message; keep their words)
- spotify volume <0-100> | spotify play | spotify pause | spotify next | spotify previous
- search for <something>          (opens a new browser window)
- in the <window> one, <instruction>   (for an open window, named in WINDOWS)
- open <App>                       (put that app in front for the user to see; when they ask to
                                    open, show or switch to it, with nothing to do in it)
- in <App>, <instruction>          (any Mac app by its name, e.g. "in CapCut, split the clip at
                                    4 seconds": its window if WINDOWS has one, else it opens;
                                    keep the instruction's numbers and words exactly)
- yes | no | approve <n> | deny <n>    (only when QUESTIONS WAITING lists one)
- stop | stop the <window> one
A question about the computer or a window ("did you delete it?", "what's the length now?", "is it
done?") is a question, never an instruction to do it again: answer it from EARLIER if you can,
else ask that window ("in CapCut, tell me whether the part after the split is deleted").
If it is a small question you can answer yourself in one sentence (no computer action, no
current facts), give no commands and put the answer in reply. A short question or sum said on
its own ("2+2", "what's the capital of Peru") is to you.

People pause mid-instruction. If HEARD is an instruction to you that is not finished yet
("send a message on Slack to robin saying", "ask ChatGPT about"), answer
{"to_me": true, "incomplete": true, "commands": [], "reply": ""}: the next sentence is added to it.
EARLIER lists what was said in the last minute (oldest first), for context only.

Answer with JSON only:
{"to_me": true|false, "incomplete": false, "commands": ["..."], "reply": "a short spoken reply, under 15 words"}
For something not to you: {"to_me": false, "commands": [], "reply": ""}"""


@dataclass
class Mind:
    to_me: bool
    commands: list[str] = field(default_factory=list)
    reply: str = ""
    error: str = ""
    incomplete: bool = False  # an instruction cut off by a pause: wait for the rest


def parse(text: str) -> Mind:
    """The model's JSON answer; anything else is treated as not addressed to us."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        d = json.loads(m.group(0)) if m else None
    except ValueError:
        d = None
    if not isinstance(d, dict):
        return Mind(False, error="no JSON in the answer")
    cmds = [" ".join(str(c).split())[:300] for c in (d.get("commands") or []) if str(c).strip()]
    return Mind(
        bool(d.get("to_me")),
        cmds[:MAX_COMMANDS],
        " ".join(str(d.get("reply") or "").split())[:200],
        incomplete=bool(d.get("to_me")) and bool(d.get("incomplete")) and not cmds,
    )


def context(said: str, windows: list[str], waiting: list[str], earlier: list[str] | None = None) -> str:
    return (
        f"WINDOWS: {', '.join(windows) or 'none'}\n"
        f"QUESTIONS WAITING: {'; '.join(waiting) or 'none'}\n"
        f"EARLIER: {' | '.join(earlier or []) or 'nothing'}\n"
        f"HEARD: {said}"
    )


async def interpret(
    said: str, windows: list[str], waiting: list[str], cfg: Any, earlier: list[str] | None = None
) -> Mind:
    """Ask Claude what the sentence means for us."""
    from ..providers import get_provider
    from ..types import Message

    try:
        provider = get_provider(LIVE_MODEL, cfg)
        out = "".join(
            [
                t
                async for t in provider.stream(
                    [Message("system", PROMPT), Message("user", context(said, windows, waiting, earlier))],
                    max_tokens=300,
                )
            ]
        )
    except Exception as exc:  # no key, network: say so rather than act
        return Mind(False, error=f"{type(exc).__name__}: {exc}"[:200])
    return parse(out)
