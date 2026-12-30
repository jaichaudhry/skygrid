"""The Conductor's status page: every screen's latest frame, the task list,
and the approvals queue with Approve / Deny. Served on 127.0.0.1 only.

Everything but the empty page itself needs the run's token in a header: the
state, logs and screenshots as much as approve, deny and stop. So neither
another web page nor another user of this Mac can read your windows or press
the buttons. The token is in the link `conduct run` prints (after the #, which
a browser never sends) and in ~/.freefall/conductor.json (mode 0600) for the CLI.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import time
import os
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STATE_FILE = Path.home() / ".freefall" / "conductor.json"
DEFAULT_PORT = 8790  # not 8765: that is the Freefall app's own brain
MAX_HEAD = 16 * 1024
MAX_BODY = 256 * 1024
LIVE_HOLD_S = 12  # how long a cut-off instruction waits for the rest

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Conductor</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:light dark;--bg:#f6f5f2;--card:#fff;--ink:#1d1d1b;--mute:#6b6a65;--line:#e3e1db;
--run:#2f6fde;--wait:#a26b00;--ask:#c2410c;--ok:#1f7a4d;--bad:#b42318}
@media(prefers-color-scheme:dark){:root{--bg:#161615;--card:#20201e;--ink:#ecebe6;--mute:#9b9a94;--line:#33322f}}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 -apple-system,system-ui,sans-serif}
header{display:flex;gap:16px;align-items:baseline;padding:14px 20px;border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0}.mute{color:var(--mute)}
#asks{margin:14px 20px 0}
.ask{display:flex;gap:12px;align-items:center;background:var(--card);border:1px solid var(--ask);
border-radius:8px;padding:10px 12px;margin-bottom:8px}
.ask code{flex:1;white-space:pre-wrap;word-break:break-word}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:6px;
padding:5px 12px;cursor:pointer}button.yes{background:var(--ok);border-color:var(--ok);color:#fff}
#grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px;padding:14px 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden;display:flex;flex-direction:column}
.card img{width:100%;aspect-ratio:16/10;object-fit:cover;object-position:top;background:var(--line);display:block}
.body{padding:10px 12px;display:flex;flex-direction:column;gap:4px}
.top{display:flex;justify-content:space-between;gap:8px;align-items:center}
.pill{font-size:12px;font-weight:600;border-radius:999px;padding:1px 9px;color:#fff;background:var(--mute)}
.running,.starting{background:var(--run)}.waiting{background:var(--wait)}.needs-approval{background:var(--ask)}
.done{background:var(--ok)}.failed,.blocked{background:var(--bad)}
.goal{font-size:13px}.log{font:11px/1.4 ui-monospace,monospace;color:var(--mute);white-space:pre-wrap;
max-height:5.6em;overflow:hidden;word-break:break-word}
</style></head><body>
<header><h1>Conductor</h1><span class="mute" id="sum"></span></header>
<div id="asks"></div><div id="grid"></div>
<script>
let TOKEN = new URLSearchParams(location.hash.slice(1)).get("t") || sessionStorage.getItem("t") || "";
if (TOKEN) sessionStorage.setItem("t", TOKEN);
history.replaceState(null, "", location.pathname);
const AUTH = {headers: {"X-Conductor-Token": TOKEN}};
const shots = {};  // task -> {n: frame number, url}
async function shot(id, n){
  if (!n || (shots[id] && shots[id].n === n)) return;
  try {
    const r = await fetch(`/frame/${encodeURIComponent(id)}.jpg`, AUTH);
    if (!r.ok) return;
    const old = shots[id];
    shots[id] = {n, url: URL.createObjectURL(await r.blob())};
    document.querySelectorAll("img[data-t]").forEach(i => { if (i.dataset.t === id) i.src = shots[id].url; });
    if (old) URL.revokeObjectURL(old.url);
  } catch {}
}
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function post(path){ await fetch(path,{method:"POST",headers:{"X-Conductor-Token":TOKEN}}); tick(); }
async function tick(){
  let s; try { const r = await fetch("/state", AUTH);
    if (r.status === 403) { document.getElementById("sum").textContent = "Open the link that `freefall conduct run` printed."; return; }
    s = await r.json(); } catch { return; }
  const counts = {}; s.tasks.forEach(t => counts[t.status] = (counts[t.status]||0)+1);
  document.getElementById("sum").textContent = Object.entries(counts).map(([k,v]) => v+" "+k).join(" · ");
  document.getElementById("asks").innerHTML = s.approvals.map(a =>
    `<div class="ask"><b>${esc(a.task)}</b><code>${esc(a.line)}</code><span class="mute">${esc(a.reason)}</span>
     ${(a.options && a.options.length) ? a.options.map((o, i) =>
        `<button onclick="post('/approve/${a.id}?option=${i + 1}')">${i + 1}. ${esc(o)}</button>`).join("")
       : `<button class="yes" onclick="post('/approve/${a.id}')">Approve</button>`}
     <button onclick="post('/deny/${a.id}')">${(a.options && a.options.length) ? "Skip (Esc)" : "Deny"}</button></div>`).join("");
  document.getElementById("grid").innerHTML = s.tasks.map(t =>
    `<div class="card"><img alt="${esc(t.id)} screen" data-t="${esc(t.id)}" ${shots[t.id] ? `src="${shots[t.id].url}"` : ""}>
     <div class="body"><div class="top"><b>${esc(t.id)}</b><span class="pill ${esc(t.status)}">${esc(t.status)}</span></div>
     <div class="goal">${esc(t.goal)}</div>
     ${t.summary ? `<div>${esc(t.summary)}</div>` : ""}${t.error ? `<div style="color:var(--bad)">${esc(t.error)}</div>` : ""}
     <div class="log">${esc(t.log.slice(-4).join("\n"))}</div>
     <div class="top"><span class="mute">${t.turns} turns${t.after.length ? " · after " + esc(t.after.join(", ")) : ""}</span>
     ${["done","failed","stopped","blocked"].includes(t.status) ? "" : `<button onclick="post('/stop/${encodeURIComponent(t.id)}')">Stop</button>`}</div>
     </div></div>`).join("");
  s.tasks.forEach(t => shot(t.id, t.frames));
}
tick(); setInterval(tick, 1000);
</script></body></html>
"""


def live_windows(tasks: dict, window_of: dict) -> list[str]:
    """The open windows as live mode's interpreter sees them: "capcut (app CapCut)"."""
    out = []
    for i, t in tasks.items():
        if i in window_of:
            continue
        sf = t.spec.surface
        out.append(f"{i} ({sf.get('kind', 'chrome')} {sf.get('app') or sf.get('url', '')})".replace(" )", ")"))
    return out


YES_HEARD_S = 20.0  # how long after a question a bare "yes" from the open mic answers it
_SAYS_NO = re.compile(r"\?|\byes or no\b|\b(?:don'?t|do not|didn'?t|not|never)\b", re.I)
_SAYS_SEND = re.compile(r"\b(?:approved?|send (?:it|that|the (?:slack )?message))\b", re.I)
_SAYS_YES = re.compile(r"\byes\b", re.I)


def heard_yes(said: str, asked: float, now: float) -> bool:
    """Whether words from live mode's open mic may approve a question asked at `asked`. "Okay" and
    "yeah" never do: people say them all day. "Send it" and "approve" do; a bare "yes" only soon
    after the question."""
    if _SAYS_NO.search(said):
        return False
    return bool(_SAYS_SEND.search(said) or (_SAYS_YES.search(said) and 0 <= now - asked <= YES_HEARD_S))


class Dashboard:
    def __init__(self, conductor, port: int = DEFAULT_PORT, host: str = "127.0.0.1"):
        self.c = conductor
        self.port = port
        self.host = host
        self.token = secrets.token_urlsafe(24)
        self.server: asyncio.base_events.Server | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    @property
    def link(self) -> str:
        """The page's address with its token, for you to open."""
        return f"{self.url}#t={self.token}"

    def _refused(self, headers: dict[str, str], token: bool = True) -> tuple[int, str, bytes] | None:
        # Only answer requests addressed to this host (stops DNS rebinding).
        if headers.get("host", "").rsplit(":", 1)[0] not in {"127.0.0.1", "localhost"}:
            return 403, "text/plain", b"forbidden"
        if token and not hmac.compare_digest(headers.get("x-conductor-token", "").encode(), self.token.encode()):
            return 403, "text/plain", b"bad token"
        return None

    async def start(self) -> "Dashboard":
        self.server = await asyncio.start_server(self._handle, self.host, self.port, limit=MAX_HEAD)
        self.port = self.server.sockets[0].getsockname()[1]
        STATE_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(STATE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        if hasattr(os, "fchmod"):  # not on every Python on Windows
            os.fchmod(fd, 0o600)  # the mode above counts only for a new file
        with os.fdopen(fd, "w") as f:
            json.dump({"url": self.url, "token": self.token, "pid": os.getpid()}, f)
        return self

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        try:
            if json.loads(STATE_FILE.read_text()).get("pid") == os.getpid():
                STATE_FILE.unlink()
        except Exception:
            pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
            n = int(headers.get("content-length", "0") or 0)
            u = urlparse(target)
            refused = self._refused(headers, token=not (method == "GET" and u.path == "/"))
            data = b""
            if refused is None and n > MAX_BODY:
                refused = 413, "text/plain", b"too long"
            elif refused is None and n > 0:
                data = await reader.readexactly(n)
            if refused is not None:
                status, ctype, body = refused
            elif method == "POST" and u.path == "/say":
                status, ctype, body = await self.say(headers, data)
            elif method == "POST" and u.path == "/voice":
                status, ctype, body = self.voice(headers, data)
            else:
                status, ctype, body = self.route(method, u.path, headers, parse_qs(u.query))
        except Exception:
            status, ctype, body = 400, "text/plain", b"bad request"
        writer.write(
            f"HTTP/1.1 {status} {'OK' if status < 400 else 'Error'}\r\nContent-Type: {ctype}\r\n"
            f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
            f"Connection: close\r\n\r\n".encode()
            + body
        )
        try:
            await writer.drain()
        finally:
            writer.close()

    async def say(self, headers: dict[str, str], data: bytes) -> tuple[int, str, bytes]:
        """A new instruction: routed to a task's window, or a new window."""
        from .spoken import handle, split_commands

        if (no := self._refused(headers)) is not None:
            return no
        try:
            req = json.loads(data or b"{}")
            text = str(req["text"])
            if req.get("live"):
                out = await self.live(text)
                return 200, "application/json", json.dumps(out).encode()
            spoken = bool(req.get("spoken"))
            if not req.get("on") and not req.get("new") and self.c.start_heard(text):
                out = {"ok": True, "started": True, "reply": "Starting"}
                self.c.heard(text, out)
                self.c.voice_state("result", out["reply"])
                return 200, "application/json", json.dumps(out).encode()
            if spoken:
                self.c.voice_state("working", text)
            parts = (
                split_commands(text, self.c._send_ok) if spoken and not req.get("on") and not req.get("new") else [text]
            )
            outs, stops = [], self.c.stops
            for part in parts:
                if self.c.stops != stops:  # you said stop while an earlier part was being started
                    outs.append({"ok": False, "reply": "Stopped"})
                    break
                o = await handle(
                    self.c,
                    part,
                    on=req.get("on"),
                    new=req.get("new"),
                    trusted=req["trusted"] if "trusted" in req else None,
                    spoken=spoken,
                )
                outs.append(o)
                if spoken:
                    self.c.heard(part, o)
                if o.get("everything"):  # its own "stop. then ...": what comes after it still runs
                    stops = self.c.stops
            out = (
                outs[0]
                if len(outs) == 1
                else {
                    "ok": any(o.get("ok") for o in outs),
                    "parts": outs,
                    "reply": " · ".join(o.get("reply", "") for o in outs),
                }
            )
            if spoken:
                self.c.voice_state("result" if out.get("ok") else "unrouted", out.get("reply", ""))
            return 200, "application/json", json.dumps(out).encode()
        except (KeyError, ValueError, TypeError) as exc:
            return 400, "application/json", json.dumps({"ok": False, "reason": str(exc)}).encode()

    async def live(self, said: str) -> dict:
        """Live mode: a sentence the always-open mic heard. Claude judges whether it was said to
        us and what it asks for; "stop" stops without asking any model."""
        from ..audio.utterance import is_stop
        from .livemind import interpret
        from .spoken import NO, YES, clean, handle

        c = self.c
        # "yes" / "send it" / "send the Slack message" with a question waiting: answered at once, no model.
        if c.approvals.pending():
            low = clean(said).lower()
            asked = max(a.asked for a in c.approvals.pending())
            if NO.match(low) or (YES.match(low) and heard_yes(said, asked, time.time())):
                c.live_held = ("", 0.0)
                out = await handle(c, said, spoken=True, live=True)
                c.heard(said, out)
                return out
        if is_stop(said):
            c.live_held = ("", 0.0)
            out = await handle(c, "stop", spoken=True, live=True)
            c.heard(said, out)
            return out
        # A fleet that waits for your sentence: matched here, no model.
        if start := c.start_live(said):
            c.live_held = ("", 0.0)
            if start == "started":
                out = {"ok": True, "started": True, "reply": "Starting"}
                c.heard(said, out)
                c.voice_state("result", out["reply"])
                return out
            c.heard(
                said,
                {
                    "ok": False,
                    "reply": "(waiting for the start sentence)" if start == "waiting" else "(said while starting)",
                },
            )
            return {"ok": False, "ignored": True, "reply": ""}
        windows = live_windows(c.tasks, c._window_of)
        waiting = [f"{a.id}: {a.task_id} wants to {a.line[:60]}" for a in c.approvals.pending()]
        now = time.time()
        # An instruction cut off by a pause ("... to robin saying"): this sentence finishes it.
        held, at = c.live_held
        if held and now - at <= LIVE_HOLD_S:
            said = f"{held} {said}"
        c.live_held = ("", 0.0)
        earlier = [h["said"].split(" => ")[0] for h in c.voice_log if now - h["at"] <= 60][-4:]
        stops = c.stops
        mind = await (c.live_mind or interpret)(said, windows, waiting, c.freefall_cfg, earlier)
        if c.stops != stops:  # you said stop while it was being read
            c.heard(said, {"ok": False, "reply": "Stopped"})
            return {"ok": False, "ignored": True, "reply": ""}
        if mind.incomplete:
            c.live_held = (said, now)
            c.heard(said, {"ok": True, "reply": "(waiting for the rest)"})
            return {"ok": True, "waiting": True, "reply": ""}
        if not mind.to_me:
            c.heard(said, {"ok": False, "reply": f"(not to me) {mind.error}".strip()})
            return {"ok": False, "ignored": True, "reply": "", "error": mind.error}
        outs = []
        for cmd in mind.commands:
            # The model may read "okay, okay" as a yes: the words heard decide, not the model.
            if YES.match(clean(cmd).lower()):
                waits = [a.asked for a in c.approvals.pending()]
                if waits and not heard_yes(said, max(waits), time.time()):
                    o = {"ok": False, "reply": 'To approve, say "send it" or "approve"'}
                    c.heard(f"{said} => {cmd} (not taken as a yes)", o)
                    outs.append(o)
                    continue
            if c.stops != stops:
                break
            o = await handle(c, cmd, spoken=True, live=True)
            c.heard(f"{said} => {cmd}", o)
            outs.append(o)
            if o.get("everything"):
                stops = c.stops
        if not outs:
            c.heard(said, {"ok": True, "reply": mind.reply})
        reply = mind.reply or " · ".join(o.get("reply", "") for o in outs)
        c.voice_state("result", reply)
        return {"ok": not outs or any(o.get("ok") for o in outs), "parts": outs, "reply": reply}

    def voice(self, headers: dict[str, str], data: bytes) -> tuple[int, str, bytes]:
        """The voice app: listening, what it hears so far, or idle."""
        if (no := self._refused(headers)) is not None:
            return no
        try:
            req = json.loads(data or b"{}")
            state = str(req.get("state", ""))
            if state not in {"listening", "idle", "error"}:
                raise ValueError(f"unknown voice state {state!r}")
            self.c.voice_state(state, str(req.get("text", "")))
            return 200, "application/json", b'{"ok": true}'
        except (ValueError, TypeError) as exc:
            return 400, "application/json", json.dumps({"ok": False, "reason": str(exc)}).encode()

    def asking(self) -> list[dict]:
        """Questions waiting for you, as the Freefall app says them out loud. A Slack send names
        the conversation it will really go to (from the screen), and who you said, if they differ."""
        out = []
        for a in self.c.approvals.pending():
            t = self.c.tasks.get(a.task_id)
            text = f"{a.task_id} wants to {a.line[:60]}. Say yes or no."
            m = re.match(r"a send to (.+?)(?:, but you said (.+))?$", a.reason or "")
            if t is not None and self.c._kind_of(t) == "slack" and m:
                words = (t.spec.dictated or {}).get("text") or ""
                g = re.match(r"Open the Slack DM with \S+ and send this message: '(.+)'$", t.spec.goal)
                words = words or (g.group(1) if g else "")
                what = f"'{words[:80]}'" if words else "the message"
                text = (
                    (
                        f"This is {m.group(1)}'s chat, but you said {m.group(2)}. Send {what} to {m.group(1)}? "
                        "Say yes or no."
                    )
                    if m.group(2)
                    else f"Send {what} to {m.group(1)}? Say yes or no."
                )
            out.append({"id": a.id, "task": a.task_id, "say": text})
        return out

    def route(
        self, method: str, path: str, headers: dict[str, str], query: dict[str, list[str]] | None = None
    ) -> tuple[int, str, bytes]:
        if (no := self._refused(headers, token=not (method == "GET" and path == "/"))) is not None:
            return no
        if method == "GET":
            if path == "/":
                return 200, "text/html; charset=utf-8", PAGE.encode()
            if path == "/state":
                return 200, "application/json", json.dumps(self.c.snapshot()).encode()
            if path == "/asking":
                return 200, "application/json", json.dumps({"asking": self.asking()}).encode()
            if path == "/voice/words":
                return 200, "application/json", json.dumps({"words": self.c.voice_words()}).encode()
            if path.startswith("/log/"):  # one task's whole log (the state shows the last 8 lines)
                t = self.c.tasks.get(path[len("/log/") :])
                if t is None:
                    return 404, "text/plain", b"no such task"
                return 200, "text/plain; charset=utf-8", "\n".join(t.log).encode()
            if path.startswith("/output/"):  # what a task brought back (an answer, a summary)
                t = self.c.tasks.get(path[len("/output/") :])
                if t is None:
                    return 404, "text/plain", b"no such task"
                return 200, "text/plain; charset=utf-8", t.output.encode()
            if path.startswith("/frame/") and path.endswith(".jpg"):
                t = self.c.tasks.get(path[len("/frame/") : -4])
                ring = getattr(t.surface, "ring", None) if t is not None else None
                frame = ring.newest() if ring is not None else None
                if frame is None:
                    return 404, "text/plain", b"no frame yet"
                return 200, "image/jpeg", frame.jpeg
            return 404, "text/plain", b"not found"
        if method != "POST":
            return 405, "text/plain", b"method not allowed"
        verb, _, arg = path.strip("/").partition("/")
        if verb in {"approve", "deny"} and arg.isdigit():
            opt = (query or {}).get("option", [""])[0]
            ok = self.c.approvals.answer(int(arg), verb == "approve", int(opt) if opt.isdigit() else None)
            return (200 if ok else 404), "application/json", json.dumps({"ok": ok}).encode()
        if verb == "stop":
            if arg and arg not in self.c.tasks:
                return 404, "application/json", b'{"ok": false}'
            self.c.stop(arg or None)
            return 200, "application/json", b'{"ok": true}'
        return 404, "text/plain", b"not found"
