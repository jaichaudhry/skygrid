"""Apps with an AppleScript dictionary, driven with no model: Spotify.

A Spotify task's goal is a short command, one or more separated by ";":
`volume 40`, `volume up`, `volume down`, `play`, `pause`, `playpause`,
`next`, `previous`, `status`. The first one asks macOS for permission to
control Spotify (System Settings > Privacy & Security > Automation).
"""

from __future__ import annotations

import asyncio
import re
import subprocess

STEP = 10  # volume up/down, in percent


class ScriptError(RuntimeError):
    pass


def osascript(script: str, timeout: float = 60.0) -> str:
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        msg = r.stderr.strip()
        if "-1743" in msg or "Not authorized" in msg:
            raise ScriptError(
                "not allowed to control Spotify: allow it in System Settings > Privacy & Security > Automation"
            )
        if "-600" in msg or "isn't running" in msg:
            raise ScriptError("Spotify is not running")
        raise ScriptError(msg or "AppleScript failed")
    return r.stdout.strip()


def spotify_script(cmd: str) -> str:
    """The AppleScript for one command; ValueError for an unknown one."""
    c = cmd.strip().lower()
    tell = 'tell application "Spotify" to '
    if m := re.fullmatch(r"volume\s+(\d{1,3})%?", c):
        return tell + f"set sound volume to {min(100, int(m.group(1)))}"
    if c in {"volume up", "louder"}:
        return tell + f"set sound volume to (sound volume + {STEP})"
    if c in {"volume down", "quieter"}:
        return tell + f"set sound volume to (sound volume - {STEP})"
    simple = {
        "play": "play",
        "pause": "pause",
        "playpause": "playpause",
        "next": "next track",
        "previous": "previous track",
    }
    if c in simple:
        return tell + simple[c]
    if c == "status":
        return (
            'tell application "Spotify" to return (player state as text) & " | volume " & '
            '(sound volume as text) & " | " & (name of current track) & " - " & (artist of current track)'
        )
    raise ValueError(f"unknown Spotify command {cmd!r} (volume N, volume up/down, play, pause, next, previous, status)")


def commands(goal: str) -> list[str]:
    cmds = [c.strip() for c in goal.split(";") if c.strip()]
    for c in cmds:
        spotify_script(c)  # raises on an unknown command
    return cmds


class SpotifySurface:
    kind = "spotify"

    def __init__(self, label: str = ""):
        self.label = label
        self.frames = 0
        self.ring = None

    async def start(self) -> "SpotifySurface":
        return self

    async def stop(self) -> None:
        pass

    def set_rate(self, fps: float) -> None:
        pass

    async def run(self, cmd: str) -> str:
        return await asyncio.to_thread(osascript, spotify_script(cmd))

    async def status(self) -> str:
        return await self.run("status")
