"""Freefall's own push to talk and typing, handed to a running Conductor.

With a Conductor running (`freefall conduct run ...`), what you say to the Freefall app goes to
the Conductor, which picks the window for it, instead of to Freefall's own single agent.
FREEFALL_CONDUCTOR=off turns the hand-off off.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import sys
import urllib.error
import urllib.request

from .dashboard import MAX_BODY, STATE_FILE

CHECK_S = 3.0  # a Conductor that does not answer a small question within this is hung


def running() -> dict | None:
    """The running Conductor's address and token, or None."""
    if os.environ.get("FREEFALL_CONDUCTOR", "auto").lower() in {"off", "0", "no", "false"}:
        return None
    if sys.platform == "win32":  # it runs on macOS only, and there os.kill(pid, 0) sends Ctrl+C
        return None
    try:
        st = json.loads(STATE_FILE.read_text())
        os.kill(int(st["pid"]), 0)  # a file left by one that crashed is not a running Conductor
        if not str(st["url"]).startswith(("http://127.0.0.1:", "http://localhost:")):
            return None
        return st
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _post(st: dict, path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        st["url"].rstrip("/") + path,
        method="POST",
        data=json.dumps(body).encode(),
        headers={"X-Conductor-Token": st["token"], "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return {"ok": False, "reply": f"The Conductor refused it (HTTP {exc.code})"}
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "reply": "The Conductor did not answer in time. It may still do it: check before "
            f"you ask again ({type(exc).__name__})",
        }


def _check(st: dict) -> str:
    """ "up"; "gone": nothing of ours is there (a state file left by a crash, its process number
    taken by another program); "hung": it is there and does not answer."""
    req = urllib.request.Request(st["url"].rstrip("/") + "/asking", headers={"X-Conductor-Token": st["token"]})
    try:
        with urllib.request.urlopen(req, timeout=CHECK_S) as r:
            return "up" if "asking" in json.loads(r.read()) else "gone"
    except urllib.error.HTTPError:
        return "gone"
    except (OSError, ValueError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        return "hung" if isinstance(reason, TimeoutError) else "gone"


def _get(st: dict, path: str, timeout: float) -> dict:
    try:
        req = urllib.request.Request(st["url"].rstrip("/") + path, headers={"X-Conductor-Token": st["token"]})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except (OSError, ValueError, http.client.HTTPException):
        return {}


async def asking(st: dict | None = None) -> list[dict]:
    """The Conductor's questions waiting for you ({"id", "task", "say"}), to say out loud."""
    st = st or running()
    if st is None:
        return []
    return list((await asyncio.to_thread(_get, st, "/asking", 3)).get("asking") or [])


async def say(text: str, st: dict | None = None, live: bool = False) -> dict | None:
    """Hand `text`, said or typed by you, to the Conductor. None when none is running (or only its
    state file is left): the caller does the work itself. A hung one is reported, with nothing sent.
    `live`: heard by the always-open mic, so the Conductor first asks whether it was for us."""
    st = st or running()
    if st is None:
        return None
    state = await asyncio.to_thread(_check, st)
    if state == "gone":
        return None
    if state == "hung":
        return {
            "ok": False,
            "reply": "The Conductor is not answering, so nothing was started. Stop it "
            "(freefall conduct stop, or Ctrl+C in its window) and try again.",
        }
    body = {"text": text, "spoken": True, **({"live": True} if live else {})}
    if len(json.dumps(body)) > MAX_BODY:
        return {"ok": False, "reply": "That is too long to send to the Conductor. Nothing was started."}
    return await asyncio.to_thread(_post, st, "/say", body, 90)
