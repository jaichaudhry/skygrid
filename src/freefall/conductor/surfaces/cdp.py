"""A browser tab or window as a task's whole world, driven over CDP.

The task's planner sees only this tab: frames are the tab's own screenshots,
the element table lists the tab's interactive elements, and every line it
writes becomes CDP input to this tab. No OS input is posted, so the real
cursor and the front app never change, and many tabs run at once (the spike:
20 tabs, 20/20, under a second, with focus emulation on).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
from urllib.parse import urlparse

from ...act.events import HeldState
from ...act.executor import ExecResult
from ...capture.ring import FrameRing
from ...clock import SessionClock
from ...commands import Command
from ...elements import ElementStore
from ...safety import KillSwitch
from ...types import Frame
from ..cdp import CdpError, CdpSession

MAX_EDGE = 1280
JPEG_QUALITY = 60
# A link that opens a new tab opens in this one: the planner sees only this tab. Search results opened
# behind its back, and it pressed the same link five times, "nothing loads" (2026-12-24). A sized pop-up
# (a sign-in) is left alone.
ONE_TAB_JS = """(() => {
  if (window.__oneTab) return; window.__oneTab = true;
  addEventListener('click', e => {
    const a = e.composedPath().find(n => n.tagName === 'A' && n.href);
    if (a && /^https?:/.test(a.href) && a.target && !/^_(self|top|parent)$/.test(a.target)) a.target = '_self';
  }, true);
  const open = window.open;
  window.open = function (url, name, features) {
    if (url && !features && /^https?:/.test(new URL(url, location.href).href)) { location.href = url; return window; }
    return open.apply(this, arguments);
  };
})()"""
PAGE_WIDTH = 1200  # what most sites lay out for, in points
# A frame counts as changed when any spot of a 1/4-size grey copy moved by
# more than PIXEL_DELTA. A mean over the frame misses a line of new text on
# a tall page (the first build did: "done refused, nothing changed").
THUMB_DIV = 4
PIXEL_DELTA = 40
HEARTBEAT_S = 5.0  # an unchanged frame is still kept this often

# Interactive elements, tagged with data-ff-n so element lines can find them
# again. Password values are never read. Names are page text: untrusted.
POSTED_JS = r"""(() => {
  let text = document.body ? document.body.innerText : '';
  for (const e of document.querySelectorAll('textarea, input, [contenteditable=""], [contenteditable="true"]')) {
    const t = (e.isContentEditable ? e.innerText : e.value) || '';
    if (t.trim()) { const at = text.indexOf(t); if (at >= 0) text = text.slice(0, at) + text.slice(at + t.length); }
  }
  return text;
})()"""


SIGNATURE_JS = r"""
(() => {
  // Scrolling changes no text: count scrolls anywhere on the page (the window or any inner
  // panel), or a scroll that worked looks like nothing happened (overlay demo: Wikipedia).
  if (!window.__ffScrollHook) {
    window.__ffScrollHook = true;
    window.__ffScrolls = 0;
    addEventListener('scroll', () => { window.__ffScrolls++; }, {capture: true, passive: true});
  }
  const vals = [...document.querySelectorAll('input,textarea,select,[contenteditable=""],[contenteditable=true]')]
    .filter(e => (e.type || '').toLowerCase() !== 'password')
    .map(e => e.isContentEditable ? e.innerText : (e.type === 'checkbox' || e.type === 'radio') ? String(e.checked) : e.value);
  return location.href + '\n' + window.__ffScrolls + '\n' + (document.body ? document.body.innerText : '') + '\n' + vals.join('\u0001');
})()
"""


def name_of(e: dict) -> str:
    """What an element is called, for finding it again after a redraw."""
    return str(e.get("title") or e.get("label") or e.get("description") or e.get("placeholder") or "")


COLLECT_JS = r"""
(() => {
  const sel = 'a[href],button,input,textarea,select,summary,[role=button],[role=link],[role=tab],'
    + '[role=checkbox],[role=radio],[role=menuitem],[role=option],[role=textbox],[role=combobox],'
    + '[role=switch],[role=searchbox],[contenteditable=""],[contenteditable=true],'
    // Clickable rows of lists and trees (Slack's conversation list, file trees).
    + '[role=listitem],[role=treeitem],[role=row],[role=gridcell],[role=menuitemradio],[role=menuitemcheckbox]';
  const W = innerWidth, H = innerHeight, out = [];
  const text = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 200);
  const roleOf = e => {
    const r = (e.getAttribute('role') || '').toLowerCase(), t = e.tagName.toLowerCase();
    const it = (e.getAttribute('type') || 'text').toLowerCase();
    if (r === 'button' || t === 'button' || t === 'summary') return 'AXButton';
    if (r === 'link' || t === 'a') return 'AXLink';
    if (r === 'tab') return 'AXTab';
    if (r === 'checkbox' || r === 'switch' || (t === 'input' && it === 'checkbox')) return 'AXCheckBox';
    if (r === 'radio' || (t === 'input' && it === 'radio')) return 'AXRadioButton';
    if (r === 'menuitem' || r === 'option' || r === 'menuitemradio' || r === 'menuitemcheckbox') return 'AXMenuItem';
    if (r === 'listitem' || r === 'treeitem' || r === 'row' || r === 'gridcell') return 'AXRow';
    // A text box that offers suggestions (Google's search box is a textarea with role=combobox)
    // is still a place to type: show it as one, not as a pop-up button.
    if (r === 'combobox' && (t === 'textarea' || e.isContentEditable)) return 'AXTextArea';
    if (r === 'combobox' && t === 'input' && !['checkbox', 'radio', 'button', 'submit'].includes(it)) return 'AXSearchField';
    if (r === 'combobox' || t === 'select') return 'AXPopUpButton';
    if (t === 'input' && ['submit', 'button', 'reset', 'image'].includes(it)) return 'AXButton';
    if (t === 'textarea' || r === 'textbox' || e.isContentEditable) return 'AXTextArea';
    if (t === 'input' && it === 'search' || r === 'searchbox') return 'AXSearchField';
    if (t === 'input') return 'AXTextField';
    return 'AXGroup';
  };
  // Numbers are stable: an element keeps its number for as long as it is on the page, so a
  // line planned from an older table never lands on a different element (soak: ChatGPT).
  let count = 0, focused = null;
  const seen = new Set();
  const active = document.activeElement;
  for (const e of document.querySelectorAll(sel)) {
    const r = e.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || r.bottom <= 0 || r.right <= 0 || r.top >= H || r.left >= W) continue;
    const st = getComputedStyle(e);
    if (st.visibility === 'hidden' || st.display === 'none' || st.pointerEvents === 'none') continue;
    if (++count > 300) break;
    let n = Number(e.getAttribute('data-ff-n')) || 0;
    if (!n || seen.has(n)) {  // new, or a copy of a tagged node
      n = window.__ffNext = (window.__ffNext || 0) + 1;
      e.setAttribute('data-ff-n', String(n));
    }
    seen.add(n);
    const role = roleOf(e), t = e.tagName.toLowerCase();
    const el = {n, role, x: r.x, y: r.y, w: r.width, h: r.height};
    const label = e.getAttribute('aria-label') || (e.labels && e.labels[0] && e.labels[0].innerText) || e.getAttribute('alt');
    if (label) el.label = text(label);
    if (['AXButton', 'AXLink', 'AXTab', 'AXMenuItem', 'AXCheckBox', 'AXRadioButton', 'AXRow'].includes(role)) {
      const own = text(e.innerText || e.value);
      if (own) el.title = own;
    }
    if (e.title) el.help = text(e.title);
    if (e.placeholder) el.placeholder = text(e.placeholder);
    if (e.id) el.id = text(e.id);
    const secret = t === 'input' && (e.type || '').toLowerCase() === 'password';
    if (!secret && (t === 'input' || t === 'textarea' || t === 'select')) { const v = text(e.value); if (v) el.value = v; }
    else if (!secret && e.isContentEditable) { const v = text(e.innerText); if (v) el.value = v; }
    if (e.disabled === true || e.getAttribute('aria-disabled') === 'true') el.enabled = false;
    const dlg = e.closest('[role=dialog],[role=alertdialog],dialog[open],[aria-modal=true]');
    if (dlg) { el.layer = 'dialog'; el.dialog = text(dlg.getAttribute('aria-label') || dlg.innerText).slice(0, 160); }
    out.push(el);
    if (e === active) focused = el;
  }
  // Focus on something not in the table (body, an iframe): unknown, so the
  // safety gate asks before a space or Return lands there.
  return {elements: out, w: W, h: H, focused};
})()
"""

CENTER_JS = r"""
((n) => {
  const e = document.querySelector('[data-ff-n="' + n + '"]');
  if (!e) return null;
  e.scrollIntoView({block: 'center', inline: 'center'});
  const r = e.getBoundingClientRect();
  return [r.x + r.width / 2, r.y + r.height / 2, e.isContentEditable, e.tagName.toLowerCase()];
})
"""

SELECT_ALL_JS = r"""
((n) => {
  const e = document.querySelector('[data-ff-n="' + n + '"]');
  if (!e) return false;
  e.focus();
  if (typeof e.select === 'function') { e.select(); return true; }
  const range = document.createRange(); range.selectNodeContents(e);
  const s = getSelection(); s.removeAllRanges(); s.addRange(range); return true;
})
"""

# CDP key data: key, code, Windows virtual key code, text it types.
SPECIAL_KEYS: dict[str, tuple[str, str, int, str]] = {
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "space": (" ", "Space", 32, " "),
    "delete": ("Backspace", "Backspace", 8, ""),
    "forwarddelete": ("Delete", "Delete", 46, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
}
MOD_BITS = {
    "option": 1,
    "rightoption": 1,
    "control": 2,
    "rightcontrol": 2,
    "cmd": 4,
    "rightcmd": 4,
    "shift": 8,
    "rightshift": 8,
}
# Menu shortcuts never reach a page over CDP (macOS routes them through the
# menu bar), so the editing ones are sent as editor commands.
CMD_EDIT = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}


def looks_like_url(text: str) -> bool:
    s = text.strip()
    if " " in s:
        return False
    p = urlparse(s if "://" in s else "https://" + s)
    return p.scheme in {"http", "https"} and "." in (p.hostname or "")


class CdpSurface:
    """One page target. `ring`, `elements` and `executor` are what a
    task's Brain is built with."""

    kind = "chrome"

    def __init__(
        self,
        ws_url: str,
        clock: SessionClock,
        *,
        target_id: str = "",
        label: str = "",
        fps: float = 2.0,
        ring_size: int = 8,
    ):
        self.ws_url = ws_url
        self.target_id = target_id
        self.label = label
        self.clock = clock
        self.fps = fps
        self.ring = FrameRing(ring_size)
        self.elements = ElementStore()
        self.session = CdpSession(ws_url)
        self.executor = CdpExecutor(self)
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._last_thumb: bytes | None = None
        self._last_kept = 0.0
        self.scale = 1.0  # frame pixels per CSS pixel
        self.metrics: dict | None = None  # the page size asked for, set again on a reconnect
        self.zoom, self.view = 1.0, None  # how much smaller the page is shown, and where (fit)
        # The element with keyboard focus at the last capture, as an element
        # dict (the brain's client_focus): what Space or Return would press.
        self.focused: dict | None = None
        # The last kept element table, in page (CSS) pixels: n -> (cx, cy, role, name). When a
        # page redraws an element (ChatGPT's message box), its tag is gone; this finds it again.
        self.boxes: dict[int, tuple[float, float, str, str]] = {}
        self.rects: dict[int, tuple[float, float, float, float]] = {}  # screenshot pixels, for drawing on #N
        self.frames = 0
        self.errors = 0
        self.last_error: str | None = None

    async def start(self) -> "CdpSurface":
        await self.session.open()
        self.session.on_reconnect = self._setup
        await self._setup()
        # A page still loading (or a window still appearing) refuses
        # screenshots for a moment: retry the first one.
        for attempt in range(30):
            try:
                await self.capture_once()
                break
            except CdpError:
                if attempt == 29:
                    raise
                await asyncio.sleep(0.5)
        self._task = asyncio.create_task(self._loop())
        return self

    async def _setup(self) -> None:
        # A hidden tab hangs (timers, scroll, screenshots) unless it is told
        # it has focus: the spike's fix (20/20 tabs with it, 1/20 without).
        # Chrome keeps this per connection, so it is set again on reconnect.
        await self.session._call("Emulation.setFocusEmulationEnabled", 20.0, {"enabled": True})
        await self.session._call("Page.enable", 20.0, {})
        await self.session._call("Page.addScriptToEvaluateOnNewDocument", 20.0, {"source": ONE_TAB_JS})
        await self.session._call("Runtime.evaluate", 20.0, {"expression": ONE_TAB_JS})  # the page already open
        if self.metrics:
            await self.session._call("Emulation.setDeviceMetricsOverride", 20.0, self.metrics)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        await self.session.close()

    def set_rate(self, fps: float) -> None:
        """Waiting tasks capture slowly; acting tasks at full rate. A change
        takes effect at once (the loop is woken, not left asleep)."""
        self.fps = max(0.1, fps)
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                async with asyncio.timeout(1.0 / self.fps):  # not wait_for: see tests/test_no_wait_for.py
                    await self._wake.wait()
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self.capture_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"

    async def capture_once(self) -> Frame | None:
        from PIL import Image

        shot = await self.session.call("Page.captureScreenshot", format="jpeg", quality=JPEG_QUALITY)
        raw = base64.b64decode(shot["data"])
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        collected = await self.session.eval(COLLECT_JS)
        css_w = max(1, int((collected or {}).get("w") or img.width))
        if max(img.size) > MAX_EDGE:
            img.thumbnail((MAX_EDGE, MAX_EDGE))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=JPEG_QUALITY)
        self.scale = img.width / css_w
        small = img.convert("L").resize((max(1, img.width // THUMB_DIV), max(1, img.height // THUMB_DIV)))
        thumb = small.tobytes()
        if self._last_thumb is None or len(self._last_thumb) != len(thumb):
            diff = 255.0
        else:
            from PIL import ImageChops

            prev = Image.frombytes("L", small.size, self._last_thumb)
            hist = ImageChops.difference(small, prev).histogram()
            moved = sum(hist[PIXEL_DELTA:])
            diff = 255.0 * moved / max(1, len(thumb))  # share of the frame that moved, on the 0..255 scale
        now = self.clock.now()
        changed = diff > 0 or now - self._last_kept >= HEARTBEAT_S
        self._last_thumb = thumb
        f = (collected or {}).get("focused")
        self.focused = {k: v for k, v in f.items() if k not in {"x", "y", "w", "h"}} if f else None
        if not changed:
            return None
        self._last_kept = now
        frame = Frame(
            jpeg=buf.getvalue(),
            width=img.width,
            height=img.height,
            t=now,
            changed=True,
            diff=diff,
            label=self.label,
            meta={"css_scale": self.scale},
        )
        frame = self.ring.push(frame)
        self.frames += 1
        s = self.scale
        els = []
        self.boxes = {
            int(e["n"]): (e["x"] + e["w"] / 2, e["y"] + e["h"] / 2, e.get("role", ""), name_of(e))
            for e in (collected or {}).get("elements", [])
            if "n" in e
        }
        self.rects = {
            int(e["n"]): (e["x"] * s, e["y"] * s, e["w"] * s, e["h"] * s)
            for e in (collected or {}).get("elements", [])
            if "n" in e
        }
        for e in (collected or {}).get("elements", []):
            x, y, w, h = round(e["x"] * s), round(e["y"] * s), round(e["w"] * s), round(e["h"] * s)
            el = {k: v for k, v in e.items() if k not in {"x", "y", "w", "h"}}
            el.update(x=max(0, x), y=max(0, y), w=max(1, w), h=max(1, h))
            els.append(el)
        self.elements.receive(
            {"table": f"t{frame.seq}", "frame_seq": frame.seq, "frame": [img.width, img.height], "elements": els}
        )
        return frame

    async def page_text(self, limit: int = 200_000) -> str:
        return (await self.session.eval("document.body ? document.body.innerText : ''") or "")[:limit]

    async def fit(self, width: int = PAGE_WIDTH) -> None:
        """In a window narrower than `width`, lay the page out at that width and show it smaller,
        as zooming out does. At 560 points Gmail hid half of each subject, and a search showed only
        ads above the fold (2026-12-24). Clicks go by the window, so they scale with it."""
        await self.session.call("Emulation.clearDeviceMetricsOverride")
        self.zoom, self.view, self.metrics = 1.0, None, None
        r = await self.session.eval(
            "[screenX, screenY + Math.max(0, outerHeight - innerHeight), innerWidth, innerHeight]"
        )
        if not r or not 0 < r[2] < width or r[3] <= 0:
            return
        zoom = r[2] / width
        self.metrics = dict(width=width, height=round(r[3] / zoom), deviceScaleFactor=0, mobile=False, scale=zoom)
        await self.session.call("Emulation.setDeviceMetricsOverride", **self.metrics)
        self.zoom, self.view = zoom, r

    async def screen_rect(self) -> dict | None:
        """Where the page is on screen (global points, top-left origin) and the size of the
        screenshots the planner sees, for the overlay."""
        r = self.view or await self.session.eval(
            "[screenX, screenY + Math.max(0, outerHeight - innerHeight), innerWidth, innerHeight]"
        )
        if not r or r[2] <= 0 or r[3] <= 0:
            return None
        newest = self.ring.newest()
        shot_w, shot_h = (
            (newest.width, newest.height) if newest else (round(r[2] * self.scale), round(r[3] * self.scale))
        )
        return {"x": r[0], "y": r[1], "w": r[2], "h": r[3], "shot_w": shot_w, "shot_h": shot_h}

    async def posted_text(self, limit: int = 200_000) -> str:
        """The page's text without what is still in its text boxes: a question typed but not
        sent is in the box, a sent one is in the conversation."""
        return (await self.session.eval(POSTED_JS) or "")[:limit]

    async def text_signature(self) -> str:
        """Cheap "did the page change" check, no screenshot, no model: the page's text, its
        address, and what is typed in its fields (never a password's value; typing into a
        form changes no visible text, and must not look like nothing happened)."""
        t = await self.session.eval(SIGNATURE_JS) or ""
        return hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()

    async def navigate(self, url: str) -> None:
        if "://" not in url:
            url = "https://" + url
        await self.session.call("Page.navigate", url=url)


_BROWSER_KEYS = {"l", "t", "n", "w", "d", "[", "]"}


def browser_shortcut(keys) -> bool:
    """Cmd with a key that Chrome itself handles (address bar, new tab or window, close,
    bookmark, back and forward), which a page never receives. Not Ctrl (text editing keys on
    a Mac) and not Cmd+arrows (the cursor in a text field)."""
    keys = [str(k).lower() for k in keys]
    mains = [k for k in keys if k not in ("cmd", "command", "shift", "alt", "option")]
    return any(k in ("cmd", "command") for k in keys) and len(mains) == 1 and mains[0] in _BROWSER_KEYS


class CdpExecutor:
    """CommandSink for a CdpSurface: Freefall lines become CDP input."""

    def __init__(self, surface: CdpSurface):
        self.s = surface
        self.held = HeldState()
        self.killswitch = KillSwitch()

    def _css(self, x: float, y: float) -> tuple[float, float]:
        k = self.s.scale or 1.0
        return x / k, y / k

    async def _mouse(self, kind: str, x: float, y: float, button: str = "left", count: int = 1, **extra) -> None:
        await self.s.session.call(
            "Input.dispatchMouseEvent",
            type=kind,
            x=x * self.s.zoom,
            y=y * self.s.zoom,
            button=button,
            clickCount=count,
            **extra,
        )

    async def _click_css(self, x: float, y: float, button: str = "left", count: int = 1) -> None:
        await self._mouse("mouseMoved", x, y, button="none", count=0)
        for n in range(1, count + 1):
            await self._mouse("mousePressed", x, y, button, n)
            await self._mouse("mouseReleased", x, y, button, n)

    async def _type_text(self, text: str) -> None:
        """Insert the text; a line break in it is the Return key, as typing it would be. Sent
        as text, Google dropped the "\n" of `type #5 "capital of Mongolia\n"` and never
        searched (soak run 7: the search box kept the old query)."""
        parts = text.replace("\r\n", "\n").split("\n")
        for i, part in enumerate(parts):
            if part:
                await self.s.session.call("Input.insertText", text=part)
            if i < len(parts) - 1:
                await self._key("return", 0)

    async def _element_center(self, n: int) -> list:
        c = await self.s.session.eval(f"({CENTER_JS})({int(n)})")
        if c:
            return c
        # Redrawn since the planner saw it: tag the page again and take the element with the
        # same role and name, nearest to where it was. Never a different kind of element.
        old = self.s.boxes.get(int(n))
        if old is not None:
            cx, cy, role, name = old
            fresh = await self.s.session.eval(COLLECT_JS) or {}
            same = [e for e in fresh.get("elements", []) if e.get("role") == role and name_of(e) == name]
            if same:
                best = min(same, key=lambda e: abs(e["x"] + e["w"] / 2 - cx) + abs(e["y"] + e["h"] / 2 - cy))
                c = await self.s.session.eval(f"({CENTER_JS})({int(best['n'])})")
                if c:
                    return c
        raise CdpError(f"element #{n} is no longer on the page")

    async def _key(self, name: str, mods: int) -> None:
        if name in SPECIAL_KEYS:
            key, code, vk, text = SPECIAL_KEYS[name]
        elif len(name) == 1:
            key, code, vk, text = name, (f"Key{name.upper()}" if name.isalpha() else ""), ord(name.upper()), name
        else:
            raise CdpError(f"key {name!r} is not supported in a browser tab")
        cmds = []
        if mods & 4 and name in CMD_EDIT:
            cmds, text = [CMD_EDIT[name]], ""
        elif mods & (1 | 2 | 4):
            text = ""  # a chord types nothing
        down = dict(
            type="keyDown" if text else "rawKeyDown", key=key, code=code, windowsVirtualKeyCode=vk, modifiers=mods
        )
        if text:
            down["text"] = text
        if cmds:
            down["commands"] = cmds
        await self.s.session.call("Input.dispatchKeyEvent", **down)
        await self.s.session.call(
            "Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk, modifiers=mods
        )

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        a = cmd.args
        try:
            if self.killswitch.stopped:
                res.error = "stopped"
            elif cmd.verb in {"click", "double"}:
                x, y = self._css(a["x"], a["y"])
                count = 2 if cmd.verb == "double" else a.get("count", 1)
                await self._click_css(x, y, a.get("button", "left"), count)
            elif cmd.verb == "move":
                x, y = self._css(a["x"], a["y"])
                await self._mouse("mouseMoved", x, y, button="none", count=0)
            elif cmd.verb == "drag":
                x1, y1 = self._css(a["x1"], a["y1"])
                x2, y2 = self._css(a["x2"], a["y2"])
                await self._mouse("mousePressed", x1, y1)
                for i in range(1, 9):
                    await self._mouse("mouseMoved", x1 + (x2 - x1) * i / 8, y1 + (y2 - y1) * i / 8, buttons=1)
                await self._mouse("mouseReleased", x2, y2)
            elif cmd.verb == "scroll":
                x, y = self._css(a["x"], a["y"])
                dx, dy = self._css(a["dx"], a["dy"])
                await self._mouse("mouseWheel", x, y, button="none", count=0, deltaX=dx, deltaY=dy)
            elif cmd.verb == "type":
                await self._type_text(a["text"])
            elif cmd.verb == "press" and browser_shortcut(a["keys"]):
                # Keys reach the page, not Chrome's toolbar: Cmd+L did nothing and the typing
                # after it landed nowhere, 8 times, until the task was stopped (soak run 9).
                res.error = (
                    f"{'+'.join(a['keys'])} (the address bar, tabs and windows) is not supported in "
                    "a browser tab: use `open <link>` to go to a page, or the page's own search box"
                )
            elif cmd.verb == "press":
                keys = list(a["keys"])
                mods = sum({MOD_BITS[k] for k in keys if k in MOD_BITS})
                mains = [k for k in keys if k not in MOD_BITS]
                for k in mains or []:
                    await self._key(k, mods)
            elif cmd.verb == "wait":
                await asyncio.sleep(min(30_000, a["ms"]) / 1000.0)
            elif cmd.verb in {"hold", "release"}:
                if cmd.verb == "hold":
                    res.error = "holding keys or the mouse is not supported in a browser tab"
            elif cmd.verb == "el_press":
                x, y, *_ = await self._element_center(a["el"])
                await self._click_css(x, y)
            elif cmd.verb == "el_focus":
                x, y, *_ = await self._element_center(a["el"])
                await self._click_css(x, y)
            elif cmd.verb == "el_type":
                x, y, *_ = await self._element_center(a["el"])
                await self._click_css(x, y)
                await self.s.session.eval(f"({SELECT_ALL_JS})({int(a['el'])})")
                await self._type_text(a["text"])
            elif cmd.verb == "open":
                if not looks_like_url(a["text"]):
                    res.error = "this task lives in a browser tab: open takes a link, not an app"
                else:
                    await self.s.navigate(a["text"])
            elif cmd.verb == "copy":
                res.error = "copy is not supported in a browser tab"
            # Other verbs (say, done, note, inspect, ...) are the planner's own.
        except CdpError as exc:
            res.error = str(exc)
        res.posted_t = self.s.clock.now()
        res.injected = res.error is None and cmd.verb not in {"say", "done", "note", "task", "inspect", "wait"}
        return res

    def release_all(self) -> list:
        self.held = HeldState()
        return []
