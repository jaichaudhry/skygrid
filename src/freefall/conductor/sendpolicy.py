"""When a Slack line asks you first.

A send asks (Return in the message box, or the send button), and so does anything not known to be
harmless: this runs only for lines the safety check already flagged. Opening a conversation,
scrolling, moving around and typing a draft go through: nothing leaves until the send.

A send goes through without asking in two cases, and only when Slack itself shows the
conversation (its window title and its message box both name it):
- to a person you pre-approved (`--send-ok-to NAME`, or a line in ~/.freefall/send_ok_to.txt),
  in a direct message with them, never a channel;
- your own words: the task came from `conduct say` (typed, or spoken once voice is wired) as
  "tell NAME ...", "send NAME ...", "message NAME: ..." and the message box holds exactly
  those words, for that person. Words the agent wrote itself still ask.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..safety.gate import COMMITS, FAST_CLICK_NEVER, risky, spaced

OK_FILE = Path.home() / ".freefall" / "send_ok_to.txt"

# What a click or press on an element does, by its name: these reach other people.
OUTWARD = re.compile(
    r"\b(delete|remove|leave|huddle|call|archive|share|forward|invite|post|publish|"
    r"react|reaction|emoji|kick|mute|remind|schedule)\b",
    re.I,
)
# The message box's own send button, and nothing else with "send" in its name.
SEND_BUTTON = re.compile(r"(?:texty )?send(?: now| message)?(?: button)?", re.I)
# The only clicks known to do nothing to anyone: the message box, and moving around. Any other name
# ("Add to channel", "Pin to channel", "Edit message") is put to you.
MESSAGE_BOX = re.compile(r"message to \S.*", re.I)
HARMLESS_CLICK = re.compile(
    r"home|dms|direct messages|activity|channels|threads|messages|search(?: [\w ]+)?|(?:go |history )?back|"
    r"(?:jump|scroll) to (?:the )?(?:bottom|latest|present|latest messages?)|(?:show|see) more|(?:view|open) thread",
    re.I,
)
_PRESENCE = re.compile(r"\s*(?:\((?:dm|active|away)\)|,? direct message)$", re.I)

CONVERSATION_JS = r"""(() => {
  const box = document.querySelector('[data-qa="message_input"] [contenteditable], .ql-editor[contenteditable]');
  return {title: document.title || '', box_label: box ? (box.getAttribute('aria-label') || '') : '',
          box_text: box ? box.innerText : ''};
})()"""

# The element at a point: its name, for telling a send button from anything else.
NAME_AT_JS = r"""((x, y) => {
  let e = document.elementFromPoint(x, y);
  for (let i = 0; e && i < 5; i++, e = e.parentElement) {
    const n = e.getAttribute && (e.getAttribute('aria-label') || e.getAttribute('data-qa') || e.getAttribute('title'));
    if (n) return n;
  }
  return '';
})"""


# "message", "dm" and "text" are also nouns ("open the DM with robin"): verbs only at the start.
_SEND_GOAL = re.compile(r"\b(send|tell|reply|post)\b|^\s*(?:in the slack one,\s*)?(message|msg|dm|text)\b", re.I)
_NO_SEND = re.compile(r"\b(don'?t|do not|never|without)\s+(send|post)|\bdraft\b|\bwatch\b", re.I)


def wants_send(goal: str) -> bool:
    """A Slack goal whose message should end up sent (not a draft, not a watch)."""
    return bool(_SEND_GOAL.search(goal or "")) and not _NO_SEND.search(goal or "")


async def unsent(surface: Any) -> str:
    """The text still in Slack's message box ("" when it is empty or cannot be read)."""
    try:
        info = await surface.session.eval(CONVERSATION_JS) or {}
    except Exception:
        return ""
    return " ".join((info.get("box_text") or "").split())


def load_send_ok(extra: list[str] | None = None, path: Path = OK_FILE) -> set[str]:
    names = {norm(n) for n in (extra or []) if n.strip()}
    try:
        names |= {norm(line) for line in path.read_text().splitlines() if line.strip() and not line.startswith("#")}
    except OSError:
        pass
    return names


def norm(s: str) -> str:
    return " ".join(s.strip().lstrip("@#").casefold().split())


def norm_text(s: str) -> str:
    """For comparing words: spacing, a closing full stop, case, and curly vs straight quotes
    (Slack and the agent may type ’ for ') do not count."""
    s = s.replace("\u00a0", " ").translate(str.maketrans("‘’“”", "''\"\""))
    return " ".join(s.split()).strip().rstrip(".!").casefold()


# ---- your own words -------------------------------------------------------------------------

_Q = "\"“”'‘’"
_NAME = r"@?(?P<to>[A-Za-z][\w.\-]{0,30})"
DICTATED = [
    # message Dave Smith: hi  (a name of more than one word needs the colon)
    re.compile(
        r"^(?:tell|message|msg|dm|text|send|reply to|write to)\s+@?(?P<to>[A-Za-z][\w.\- ]{0,40}?)\s*:\s*"
        rf"[{_Q}]?(?P<text>[^{_Q}].*?)[{_Q}]?\s*$",
        re.I,
    ),
    # send "hi there" to robin
    re.compile(rf"^(?:send|reply|write|say)\s+[{_Q}](?P<text>.+?)[{_Q}]\s+to\s+{_NAME}\s*[.!]?$", re.I),
    # tell robin "hi" / message robin: hi / tell robin that hi / send robin a message saying hi
    re.compile(
        rf"^(?:tell|message|msg|dm|text|send|reply to|write to)\s+{_NAME}\s*"
        rf"(?:a\s+(?:message|dm|note)\s+)?(?:saying|that|:|,|-)?\s*[{_Q}]?(?P<text>[^{_Q}].*?)[{_Q}]?\s*$",
        re.I,
    ),
    # send a message to robin saying hi
    re.compile(
        rf"^(?:send|write)\s+(?:a\s+)?(?:message|dm|note)\s+to\s+{_NAME}\s*(?:saying|that|:|,|-)\s*"
        rf"[{_Q}]?(?P<text>.+?)[{_Q}]?\s*$",
        re.I,
    ),
]
_LEAD = re.compile(r"^\s*(?:(?:in|on)\s+(?:the\s+)?slack(?:\s+one)?\s*[,:-]?\s*|slack\s*[,:-]\s*)", re.I)
_NOT_NAMES = {"a", "the", "him", "her", "them", "it", "me", "message", "dm", "note"}


def parse_dictated(said: str) -> dict | None:
    """ "tell robin I'll be late" -> {"to": "robin", "text": "I'll be late"}; None if it is not
    a message with both a person and the words."""
    s = _LEAD.sub("", said.strip())
    for rx in DICTATED:
        m = rx.match(s)
        if m and norm(m.group("to")) not in _NOT_NAMES and m.group("text").strip():
            return {"to": m.group("to").strip().lstrip("@"), "text": m.group("text").strip()}
    return None


# ---- what a line does -----------------------------------------------------------------------


def typed_text(cmd: Any) -> str:
    return str(cmd.args.get("text", "")) if cmd.verb in ("type", "el_type") else ""


def sends(cmd: Any) -> bool | None:
    """True: this line sends. None: depends on what it clicks. False: it does not send."""
    if cmd.verb == "press":
        keys = [str(k).lower() for k in cmd.args.get("keys", [])]
        return any(k in ("return", "enter") for k in keys) and "shift" not in keys
    if cmd.verb in ("type", "el_type"):
        return "\n" in typed_text(cmd) or "\r" in typed_text(cmd)
    if cmd.verb in ("click", "double", "el_press", "el_focus"):
        return None
    return False


# Keys that only move around, edit the draft or jump to a conversation. Anything else (cmd+q,
# cmd+w, a bare space, which presses the focused button) is put to you.
HARMLESS_KEYS = {
    "up",
    "down",
    "left",
    "right",
    "tab",
    "escape",
    "pageup",
    "pagedown",
    "home",
    "end",
    "shift",
    "delete",
    "backspace",
}
HARMLESS_CHORDS = {
    frozenset(k)
    for k in (
        ("cmd", "k"),
        ("cmd", "t"),
        ("cmd", "f"),
        ("cmd", "g"),
        ("cmd", "a"),
        ("cmd", "c"),
        ("cmd", "z"),
        ("shift", "return"),
        ("shift", "enter"),
    )
}


def harmless(cmd: Any) -> bool:
    """A line that is not a send and is known to do nothing else to anyone."""
    if cmd.verb in {"type", "el_type", "scroll", "move", "wait"}:
        return True
    if cmd.verb != "press":
        return False
    keys = frozenset(str(k).lower() for k in cmd.args.get("keys", []))
    return bool(keys) and (keys <= HARMLESS_KEYS or keys in HARMLESS_CHORDS)


def conversation(info: dict) -> tuple[str, bool, str]:
    """(name from the window title, whether it is a DM, name from the message box)."""
    title = (info.get("title") or "").split(" - ")[0].strip()
    dm = title.endswith("(DM)")
    name = title.removesuffix("(DM)").strip()
    box = (info.get("box_label") or "").strip()
    box_name = box.removeprefix("Message to ").strip() if box.startswith("Message to ") else ""
    return name, dm, box_name


async def decide(
    cmd: Any, surface: Any, dictated: dict | None, send_ok: set[str], to: str | None = None
) -> tuple[bool, str]:
    """(go ahead without asking, why). False means put it to you. `to`: the person you named;
    a send anywhere else always asks, saying both names (a name can be misheard)."""
    session = surface.session
    kind = sends(cmd)
    if kind is None:  # a click: on what?
        name = ""
        try:
            if cmd.verb in ("el_press", "el_focus"):
                from .overlay import element_number

                box = getattr(surface, "boxes", {}).get(element_number(cmd))
                name = box[3] if box else ""
            else:
                k = getattr(surface, "scale", 1.0) or 1.0
                name = await session.eval(f"({NAME_AT_JS})({cmd.args['x'] / k}, {cmd.args['y'] / k})") or ""
        except Exception:
            return False, "could not tell what that click is on"
        if not name.strip():
            return False, "could not tell what that click is on"
        name = " ".join(name.split())
        plain = spaced(name)
        people = {norm(n) for n in (to, (dictated or {}).get("to")) if n} | send_ok
        if SEND_BUTTON.fullmatch(plain):
            kind = True
        elif MESSAGE_BOX.fullmatch(name):
            return True, "the message box"
        elif OUTWARD.search(plain):
            return False, f'it clicks "{name[:40]}", which reaches other people'
        elif any(risky(n) or COMMITS.search(n) or FAST_CLICK_NEVER.search(n) for n in (name, plain)):
            return False, f'it clicks "{name[:40]}"'
        elif (
            HARMLESS_CLICK.fullmatch(name) or HARMLESS_CLICK.fullmatch(plain) or norm(_PRESENCE.sub("", name)) in people
        ):
            return True, "not a send"
        else:
            return False, f'it clicks "{name[:40]}", which is not known to be harmless'
    if not kind:
        return (True, "not a send") if harmless(cmd) else (False, "not a send, and not a line known to be harmless")
    try:
        info = await session.eval(CONVERSATION_JS) or {}
    except Exception:
        return False, "a send, and Slack's conversation could not be read"
    name, dm, box_name = conversation(info)
    if not name or not box_name or norm(name) != norm(box_name):
        return False, f"a send, and Slack does not clearly show which conversation ({name or '?'})"
    if to and norm(to) != norm(name):
        return False, f"a send to {name}, but you said {to}"
    if dm and norm(name) in send_ok:
        return True, f"a send to {name}, whom you pre-approved"
    if dictated and norm(dictated.get("to", "")) == norm(name):
        # Every line: each line break in Slack's box sends, so only one, at the very end, is the
        # send of your words. A second line would go out as a message you never said.
        typed = re.sub(r"(?:\r\n|\n|\r)\Z", "", typed_text(cmd))
        if "\n" in typed or "\r" in typed:
            return False, f"more than one message to {name}, and you said one"
        if cmd.verb == "el_type":  # it replaces what is in the box
            box_text = typed
        else:
            box_text = (info.get("box_text") or "") + typed
        if norm_text(box_text) == norm_text(dictated.get("text", "")):
            return True, f"a send to {name} of exactly your words"
        return False, f"a send to {name}, but the message box does not hold exactly your words"
    return False, f"a send to {name}"
