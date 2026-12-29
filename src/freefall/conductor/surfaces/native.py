"""A native Mac app window (CapCut, iMovie, Finder, ...) as a task's whole world.

The task's planner sees only this window: frames are screenshots of the window
alone (taken even when other windows cover it), and its lines become input for
that window. The input does not use the real cursor: each event is built for the
window's number and posted to its process, so several apps are worked at the same
time, each with its own invisible pointer, while you keep the mouse and the front
app (CapCut took clicks, drags, playhead and trim this way).

Nothing here knows any app. When a background click, drag or scroll changes
nothing in the window, the same action is done once more with a short turn on the
real cursor (it goes there, acts and comes back; the app you had in front stays in
front), one task at a time. What worked is remembered per app and action, so an
app that ignores background scrolls goes straight to a turn next time.

The window side is `freefall-client conductor-window`
(app/Sources/FreefallClient/ConductorWindow.swift), one process per window.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import base64
import io
import json
import re
import time
from pathlib import Path

from ...act.events import HeldState
from ...act.executor import ExecResult
from ...capture.ring import FrameRing
from ...clock import SessionClock
from ...commands import Command
from ...elements import ElementStore
from ...safety import KillSwitch
from ...types import Frame
from .. import runlog
from ..overlay import client_binary

MAX_EDGE = 1280
THUMB_EDGE = 360
PIXEL_DELTA = 24
DROP_NEAR = 45.0  # window points: a drop shows within this of where it was let go
DROP_WIDE = 0.03  # or changes this much of the window
HEARTBEAT_S = 5.0
SETTLE_S = 0.45  # after an action, before checking it did something (a pressed button's highlight is gone)
CHECKED = {"click", "double", "drag", "scroll"}  # actions whose effect is checked on screen
# A file picker's window title (the system Open and Save panels, and apps' own Import and Export):
# only a task about files may work one. An app's own sheet (Reminders' New List) is worked as ever.
FILE_PICKER = re.compile(
    r"^(open|open files?|save|save as.*|import.*|export.*|choose.*|select (a )?files?.*|upload.*)$", re.I
)
UNNAMED_NEAR_PX = 40  # an unnamed control this near where one of its role was keeps that one's number
DIALOG_MAX_S = 180
DIALOG_CLOSED_S = 0.8  # the app's own window back on top this long: the dialog has closed
DIALOG_OPENING_S = 3.0  # a key this soon after a click first waits this long for a dialog it may open.0  # a dialog holds the real cursor at most this long, then the front goes back
RETURN_SETTLE_S = 0.6  # typing this soon after a Return waits the rest of it
SPAN_PX = 60  # an element this wide or tall shows its box edges in the planner's list
ACTION_ROLES = ("Button", "Field", "CheckBox", "RadioButton", "PopUpButton", "MenuButton", "Slider", "Tab", "Link")
LEARNED = Path.home() / ".freefall" / "native_learned.json"

# One turn on the real cursor at a time, across every native window in the fleet.
REAL_CURSOR = asyncio.Lock()


@contextlib.asynccontextmanager
async def _real_turn(note, s=None):
    """REAL_CURSOR, with a note when another window held it for long (who waited how long). Gives False,
    without it, once a dialog of the window's own opens: that dialog's session holds it, and waiting for
    it froze CapCut, ChatGPT and Notes for three minutes (the Import picker, 2026-12-24)."""
    t0 = time.monotonic()
    while True:
        if s is not None and s.dialog is not None:
            yield False
            return
        try:
            async with asyncio.timeout(0.25 if s is not None else None):
                await REAL_CURSOR.acquire()
            break
        except TimeoutError:
            continue
    try:
        waited = time.monotonic() - t0
        if waited > 1.0:
            note(f"waited {waited:.1f} s for the real cursor (another window was using it)")
        yield True
    finally:
        REAL_CURSOR.release()


SIGNATURE_EDGE = 640  # pixels: enough for a digit in a box to show
TOO_SHORT_TO_SEE = 4  # characters
TYPED_NOWHERE = (
    "typing changed nothing in the window: probably no text box or row had the keyboard. Look at the "
    "screen, click the box (or make a new row) and type it again"
)
TYPED_SHOWS_S = 2.5  # a second look at the box before typing again on the real keyboard
NEW_ROW_S = 0.4  # after Return, before more typing


def on_screen_pids() -> set[int]:
    """Processes with a normal window showing now."""
    try:
        from Quartz import CGWindowListCopyWindowInfo  # type: ignore
    except ImportError:
        return set()
    return {
        int(w["kCGWindowOwnerPID"]) for w in CGWindowListCopyWindowInfo(1 | 16, 0) or [] if w.get("kCGWindowLayer") == 0
    }


def is_new_main(top: dict, main_pts: tuple[float, float]) -> bool:
    """A window on top that is a new main window of the app, not a dialog: a standard, non-modal
    window at least half the size of the one the task had."""
    mw, mh = main_pts
    area = float(top.get("w", 0)) * float(top.get("h", 0))
    return top.get("subrole") == "AXStandardWindow" and not top.get("modal") and mw * mh > 0 and area >= 0.5 * mw * mh


Rect = tuple[int, int, int, int]


class NativeError(RuntimeError):
    pass


class Learned:
    """Per app and action: how often background input worked, and how often it changed
    nothing. Two misses and no success: that action goes straight to a real-cursor turn."""

    def __init__(self, path: Path | None = LEARNED):
        self.path = path
        self.data: dict[str, dict[str, dict[str, int]]] = {}
        if path is not None and path.exists():
            try:
                self.data = json.loads(path.read_text())
            except (OSError, ValueError):
                self.data = {}

    def _row(self, app: str, verb: str) -> dict[str, int]:
        return self.data.setdefault(app, {}).setdefault(verb, {"ok": 0, "miss": 0})

    def needs_real(self, app: str, verb: str) -> bool:
        r = self.data.get(app, {}).get(verb)
        return bool(r) and r["miss"] >= 2 and r["ok"] == 0

    def record(self, app: str, verb: str, worked: bool) -> None:
        self._row(app, verb)["ok" if worked else "miss"] += 1
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(self.data, indent=1))
            except OSError:
                pass


LEARNED_ALL = Learned()


class WindowHelper:
    """The one conductor-window process for every native window of the fleet (two processes
    capturing at once hang). Requests carry an id; replies come back in any order, so input to
    two windows runs at the same time."""

    _shared: "WindowHelper | None" = None

    @classmethod
    def shared(cls) -> "WindowHelper":
        if cls._shared is None or cls._shared.closed:
            cls._shared = cls()
        return cls._shared

    def __init__(self, binary: Path | None = None):
        self.binary = binary or client_binary()
        self.proc: asyncio.subprocess.Process | None = None
        self.users = 0
        self.closed = False
        self._ids = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._starting = asyncio.Lock()

    async def start(self) -> None:
        async with self._starting:
            self.users += 1
            if self.proc is not None and self.proc.returncode is None:
                return
            if self.binary is None:
                raise NativeError(
                    "the Freefall client is not built (swift build -c release --product freefall-client in app/)"
                )
            self.proc = await asyncio.create_subprocess_exec(
                str(self.binary),
                "conductor-window",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=64 * 1024 * 1024,
            )
            self._reader = asyncio.create_task(self._read(), name="conductor-window")

    async def _read(self) -> None:
        while line := await self.proc.stdout.readline():
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            fut = self._waiting.pop(reply.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(reply)
        for fut in self._waiting.values():
            if not fut.done():
                fut.set_exception(NativeError("the window helper quit"))
        self._waiting.clear()

    async def call(self, timeout: float = 25, **obj) -> dict:
        if self.proc is None or self.proc.returncode is not None:
            raise NativeError("the window helper is not running")
        self._ids += 1
        i = self._ids
        fut = asyncio.get_running_loop().create_future()
        self._waiting[i] = fut
        self.proc.stdin.write((json.dumps({**obj, "id": i}) + "\n").encode())
        await self.proc.stdin.drain()
        t0 = time.monotonic()
        try:
            async with asyncio.timeout(timeout):
                reply = await fut
        except TimeoutError:
            _helper_log(obj, time.monotonic() - t0, "timed out")
            raise NativeError(f"the window helper took over {timeout:.0f} s to {obj.get('op')}") from None
        finally:
            self._waiting.pop(i, None)
        took = time.monotonic() - t0
        if not reply.get("ok") or took > runlog.SLOW_HELPER_S:
            _helper_log(obj, took, "" if reply.get("ok") else str(reply.get("error") or "failed"))
        if not reply.get("ok"):
            raise NativeError(reply.get("error") or "failed")
        return reply

    async def close(self) -> None:
        """One window is done with it; the last one stops the process."""
        self.users = max(0, self.users - 1)
        if self.users or self.proc is None or self.proc.returncode is not None:
            return
        self.closed = True
        try:
            self.proc.stdin.write(b'{"op":"quit","id":0}\n')
            async with asyncio.timeout(3):
                await self.proc.wait()
        except Exception:
            self.proc.kill()
        if self._reader:
            self._reader.cancel()


def _helper_log(obj: dict, took: float, error: str) -> None:
    """A slow or failed helper call, for the run's helper.log (which op, which app, how long)."""
    if runlog.CURRENT is None:
        return
    what = {k: v for k, v in obj.items() if k in ("op", "app", "keys", "real", "x", "y")}
    if "text" in obj:
        what["text_len"] = len(str(obj["text"]))
    runlog.CURRENT.helper(f"{took:.1f}s {json.dumps(what)}" + (f" ERROR {error[:200]}" if error else ""))


def _gray(jpeg: bytes):
    from PIL import Image

    return Image.open(io.BytesIO(jpeg)).convert("L")


def changed(a: bytes, b: bytes) -> bool:
    """Did anything visible change between two small screenshots of the window?"""
    from PIL import ImageChops

    ga, gb = _gray(a), _gray(b)
    if ga.size != gb.size:
        return True
    hist = ImageChops.difference(ga, gb).histogram()
    return sum(hist[PIXEL_DELTA:]) > 0


def landed(a: bytes, b: bytes, drop: tuple[float, float, float, float], size: tuple[float, float]) -> bool:
    """Did a drag do something: a change where it was let go, or across much of the window. A tile
    lighting up under the pointer passed for a drop, five times over (CapCut, 2026-12-24)."""
    from PIL import ImageChops

    ga, gb = _gray(a), _gray(b)
    if ga.size != gb.size or not all(size):
        return changed(a, b)
    diff = ImageChops.difference(ga, gb).point(lambda v: 255 if v >= PIXEL_DELTA else 0)
    kx, ky = ga.width / size[0], ga.height / size[1]
    x1, y1, x2, y2 = drop
    if max(abs(x2 - x1), abs(y2 - y1)) <= 2 * DROP_NEAR:  # a trim, a slider: both ends are one place
        return diff.getbbox() is not None
    near = (
        max(0, round((x2 - DROP_NEAR) * kx)),
        max(0, round((y2 - DROP_NEAR) * ky)),
        min(ga.width, round((x2 + DROP_NEAR) * kx)),
        min(ga.height, round((y2 + DROP_NEAR) * ky)),
    )
    return (
        near[0] < near[2]
        and near[1] < near[3]
        and diff.crop(near).getbbox() is not None
        or diff.histogram()[255] > ga.width * ga.height * DROP_WIDE
    )


class NativeSurface:
    kind = "app"

    def __init__(
        self,
        app: str,
        clock: SessionClock,
        *,
        label: str = "",
        fps: float = 2.0,
        ring_size: int = 8,
        helper: WindowHelper | None = None,
        learned: Learned | None = None,
    ):
        self.app = app
        self.clock = clock
        self.label = label or app
        self.fps = fps
        self.ring = FrameRing(ring_size)
        self.elements = ElementStore()
        self.helper = helper or WindowHelper.shared()
        self.window: dict = {"app": app}  # app, pid, wid: which window every request is about
        self.learned = learned or LEARNED_ALL
        self.executor = NativeExecutor(self)
        self.scale = 1.0  # frame pixels per window point
        self.focused = None
        self.boxes: dict = {}
        self.rects: dict = {}
        self.frames = 0
        self.errors = 0
        self.last_error: str | None = None
        self.info: dict = {}
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._last_thumb: bytes | None = None
        self._last_kept = 0.0
        self.main_wid = 0  # the app's own window; a dialog on top of it is worked in front (below)
        self.main_pts = (0.0, 0.0)
        self.dialog: dict | None = None  # {"wid", "prev", "since", "title"} while one is open
        self.on_note = lambda msg: None
        self.acting = asyncio.Lock()  # held through each action: a dialog never ends mid-action
        self.working = False  # a task is running in this window: only then is a dialog worked in front
        self.home: Rect | None = None  # where your window was, while the fleet has it somewhere else
        self.spot: Rect | None = None  # its place in the side-by-side layout
        self.files_ok = False  # the task asks to open, import, attach or save files: only then is a dialog worked

    async def start(self) -> "NativeSurface":
        await self.helper.start()
        self.info = await self.helper.call(op="find", app=self.app, launch=True, timeout=60)
        self.window = {"app": self.app, "pid": self.info["pid"], "wid": self.info["wid"]}
        self.main_wid = self.info["wid"]
        for attempt in range(3):  # the first screenshot of a window can be slow while others start too
            try:
                await self.capture_once()
                break
            except (NativeError, TimeoutError):
                if attempt == 2:
                    raise
                await asyncio.sleep(1.0)
        self._task = asyncio.create_task(self._loop(), name=f"native:{self.label}")
        return self

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self.dialog is not None:
            await self._end_dialog("the task ended")
        if self.home is not None:  # your window, back where it was
            try:
                await self._place(self.home)
            except (NativeError, TimeoutError) as exc:
                self.on_note(f"{self.app}'s window could not be put back where it was: {exc}")
        await self.helper.close()

    async def _place(self, r: Rect) -> dict:
        return await self.helper.call(
            app=self.app,
            pid=self.window["pid"],
            wid=self.main_wid,
            op="place",
            x=float(r[0]),
            y=float(r[1]),
            w=float(r[2]),
            h=float(r[3]),
        )

    async def smallest(self) -> tuple[int, int]:
        """The smallest size the app allows its window; the window is left at it, to be given its spot."""
        i = await self.helper.call(app=self.app, pid=self.window["pid"], wid=self.main_wid, op="info")
        self.home = self.home or (round(i["x"]), round(i["y"]), round(i["w"]), round(i["h"]))
        r = await self._place((self.home[0], self.home[1], 200, 200))
        return round(r["w"]), round(r["h"])

    async def move_to(self, spot: Rect) -> None:
        self.spot = spot
        r = await self._place(spot)
        self.main_pts = (float(r["w"]), float(r["h"]))
        await self.raise_window(give_back=False)
        self._last_thumb = None
        await self.capture_once()  # no step works from a screenshot of the old size

    async def raise_window(self, give_back: bool = True) -> None:
        """On top of the windows sharing its place; the app you are in keeps the keyboard."""
        async with _real_turn(self.on_note, self) as mine:
            if not mine:
                return  # its dialog has it in front already
            r = await self.helper.call(app=self.app, pid=self.window["pid"], wid=self.main_wid, op="front")
            await self.helper.call(
                app=self.app,
                pid=self.window["pid"],
                wid=self.main_wid,
                op="unfront",
                prev=int(r.get("prev") or 0) if give_back else 0,
            )

    async def uncover(self, *points: tuple[float, float]) -> str:
        """Bring the window up if another one lies over any of these points (a drag's two ends).
        Returns who was over it."""
        first = ""
        for give_back in (True, False):  # the app given the front back may be the one in the way
            by = str((await self.call(op="covered", points=[list(p) for p in points])).get("by") or "")
            if not by:
                break
            first = first or by
            await self.raise_window(give_back=give_back)
        return first

    async def _watch_dialog(self) -> None:
        """A file picker, alert or other window the app opened on top of its own: worked with the
        real cursor and keyboard, with the app in front, until it closes. A system file picker is
        drawn by another process: it takes no background input and no capture of its window (CapCut's
        Import, 2026-12-18). Any app's dialogs, the same way."""
        if self.acting.locked():
            return  # never mid-action: the front changing under a path being typed sent it into VS Code
        top = await self.helper.call(app=self.app, pid=self.window["pid"], wid=self.main_wid, op="top")
        tw = int(top.get("top") or 0)
        now = self.clock.now()
        moved = int(top.get("wid") or 0)  # the helper found the app's window again: the old one closed
        if moved and self.main_wid and moved != self.main_wid:
            # The app's own window replaced the one the task had (CapCut's home window closes when a
            # project opens; worked as a dialog, the next click found "no window open", 2026-12-21).
            if self.dialog is not None:
                await self._end_dialog("the app's window it was over closed")
            self._follow(
                moved, top if tw == moved else {"w": self.main_pts[0], "h": self.main_pts[1], "title": top.get("title")}
            )
            await self._settle_in()
            return
        if self.dialog is None and tw and self.main_wid and tw != self.main_wid and is_new_main(top, self.main_pts):
            # The app opened a new main window (CapCut's new project): the task follows it. Taken for a
            # dialog, it flickered open and shut while the planner saw the old project, and made a new
            # project five times over (2026-12-21).
            self._follow(tw, top)
            await self._settle_in()
            return
        if self.dialog is None:
            mw, mh = self.main_pts
            # Between tasks, a dialog is left alone: after a task ended, the open picker took the
            # front again with nothing running (2026-12-18).
            if (
                self.working
                and tw
                and tw != self.main_wid
                and float(top.get("w", 0)) * float(top.get("h", 0)) < mw * mh
            ):
                if not self.files_ok and FILE_PICKER.match(str(top.get("title") or "").strip()):
                    await self._refuse_dialog(tw, str(top.get("title") or ""))
                    return
                await self._begin_dialog(tw, str(top.get("title") or ""))
        elif tw and tw != self.main_wid and tw != self.dialog["wid"]:
            self.dialog.pop("closing", None)
            # Another window on top of the dialog (a file picker's "Go to folder" box), or back to the
            # dialog from it: still the dialog. Ending here handed the front back mid-typing.
            self.dialog["wid"] = tw
            if "area" in self.window:
                try:
                    await self._grow_area(tw)
                except Exception:
                    pass
            else:
                self.window["wid"] = tw
        elif tw != self.dialog["wid"]:
            # Closed only once the app's own window has stayed on top a moment: between the "Go to
            # folder" box and the picker, the main window showed on top for an instant, and the
            # session ended and began again mid-typing (CapCut, 2026-12-18).
            first = self.dialog.setdefault("closing", now)
            if now - first >= DIALOG_CLOSED_S:
                await self._end_dialog("it closed")
        elif "closing" in self.dialog:
            self.dialog.pop("closing")
        elif now - self.dialog["since"] > DIALOG_MAX_S:
            await self._end_dialog(f"still open after {DIALOG_MAX_S:.0f} s: giving the screen back")

    async def _settle_in(self) -> None:
        """A new window of the app (CapCut's new project opens full size) takes the old one's spot."""
        if self.spot is None:
            return
        try:
            r = await self._place(self.spot)
            self.main_pts = (float(r["w"]), float(r["h"]))
        except (NativeError, TimeoutError) as exc:
            self.on_note(f"{self.app}'s new window could not be placed: {exc}")

    def _follow(self, tw: int, top: dict) -> None:
        self.main_wid = tw
        self.window["wid"] = tw
        self.window.pop("area", None)
        self.main_pts = (float(top.get("w", 0)), float(top.get("h", 0)))
        if self.on_note:
            self.on_note(f"{self.app} opened a new window ({top.get('title') or 'untitled'}): following it")

    async def _refuse_dialog(self, wid: int, title: str) -> None:
        """A dialog the task did not ask for is closed (Escape), never worked: a file picker opened
        in a ChatGPT question task, real input picked a file in your home folder, and it was
        attached to the message (2026-12-18)."""
        async with REAL_CURSOR:
            r = await self.helper.call(app=self.app, pid=self.window["pid"], wid=wid, op="front")
            try:
                if r.get("ok"):
                    await self.helper.call(
                        app=self.app, pid=self.window["pid"], wid=wid, op="key", keys=["escape"], real=True
                    )
            finally:
                await self.helper.call(
                    app=self.app, pid=self.window["pid"], wid=wid, op="unfront", prev=int(r.get("prev") or 0)
                )
        if self.on_note:
            self.on_note(f"{self.app} opened a dialog ({title or 'untitled'}) this task did not ask for: closed it")

    async def _begin_dialog(self, wid: int, title: str) -> None:
        await REAL_CURSOR.acquire()  # one real cursor: other tasks' real turns wait for this dialog
        try:
            r = await self.helper.call(app=self.app, pid=self.window["pid"], wid=wid, op="front")
        except BaseException:
            REAL_CURSOR.release()
            raise
        self.dialog = {"wid": wid, "prev": int(r.get("prev") or 0), "since": self.clock.now(), "title": title}
        try:
            m = await self.helper.call(app=self.app, pid=self.window["pid"], wid=self.main_wid, op="info")
            self.window["area"] = [m["x"], m["y"], m["w"], m["h"]]
            await self._grow_area(wid)
        except Exception:  # never leave the real cursor held on a surprise
            self.window.pop("area", None)
            self.window["wid"] = wid  # no main window to show it in: just the dialog
        self.on_note(
            f"{self.app} opened a dialog{f' ({title})' if title else ''}: working it in front, with the "
            "real cursor and keyboard, until it closes"
        )

    async def _grow_area(self, wid: int) -> None:
        """See and act in the app's window and the dialog together, at steady coordinates: the
        planner retyped a path 20 times as its screenshot jumped between the picker and the box
        over it (2026-12-18)."""
        d = await self.helper.call(app=self.app, pid=self.window["pid"], wid=wid, op="info")
        x, y, w, h = self.window.get("area") or [d["x"], d["y"], d["w"], d["h"]]
        x2, y2 = max(x + w, d["x"] + d["w"]), max(y + h, d["y"] + d["h"])
        x, y = min(x, d["x"]), min(y, d["y"])
        self.window["area"] = [x, y, x2 - x, y2 - y]

    async def _end_dialog(self, why: str) -> None:
        d, self.dialog = self.dialog, None
        self.window.pop("area", None)
        self.window["wid"] = self.main_wid
        try:
            await self.helper.call(
                app=self.app, pid=self.window["pid"], wid=self.main_wid, op="unfront", prev=d["prev"]
            )
        except (NativeError, TimeoutError):
            pass
        finally:
            REAL_CURSOR.release()
        self.on_note(f"the dialog is done ({why}): back in the background")

    def set_rate(self, fps: float) -> None:
        self.fps = max(0.1, fps)
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                async with asyncio.timeout(1.0 / self.fps):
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
        try:
            await self._watch_dialog()
        except (NativeError, TimeoutError):
            pass
        r = await self.call(op="capture", max=MAX_EDGE, screen=self.dialog is not None)
        if self.dialog is None and r.get("wid", self.main_wid) == self.main_wid:
            self.main_pts = (float(r["pw"]), float(r["ph"]))
        jpeg = base64.b64decode(r["jpeg"])
        w, h = int(r["w"]), int(r["h"])
        self.scale = w / max(1.0, float(r["pw"]))
        small = _gray(jpeg).resize((max(1, w // 8), max(1, h // 8)))
        thumb = small.tobytes()
        now = self.clock.now()
        moved = self._last_thumb is None or len(self._last_thumb) != len(thumb) or thumb != self._last_thumb
        self._last_thumb = thumb
        if not moved and now - self._last_kept < HEARTBEAT_S:
            return None
        self._last_kept = now
        frame = self.ring.push(
            Frame(
                jpeg=jpeg,
                width=w,
                height=h,
                t=now,
                changed=True,
                diff=255.0 if moved else 0.0,
                label=self.label,
                meta={"window_scale": self.scale},
            )
        )
        self.frames += 1
        await self._elements(frame)
        return frame

    async def _elements(self, frame: Frame) -> None:
        """The window's controls from Accessibility, numbered, in screenshot pixels: what the
        planner aims at (an app without Accessibility just has no list)."""
        if self.dialog is not None:
            # A system dialog has none, and the app's list is in other coordinates: no list.
            self.rects = {}
            self.elements.clear()
            return
        try:
            raw = (await self.call(op="elements", limit=300)).get("elements", [])
        except (NativeError, TimeoutError):
            return
        k = self.scale or 1.0
        rows = []
        for e in raw:
            x, y = max(0, round(e["x"] * k)), max(0, round(e["y"] * k))
            w = round((e["x"] + e["w"]) * k) - x
            h = round((e["y"] + e["h"]) * k) - y
            w, h = min(w, frame.width - x), min(h, frame.height - y)
            if w < 2 or h < 2:
                continue
            el = {k2: e[k2] for k2 in ("role", "title", "label", "id", "value", "enabled") if k2 in e}
            el.update(x=x, y=y, w=w, h=h)
            if w >= SPAN_PX or h >= SPAN_PX:
                el["span"] = True
            rows.append(el)
        rows.sort(key=lambda el: not el["role"].endswith(ACTION_ROLES))  # controls first, then the rest
        self._number(rows)
        if self.rects:
            self.recent_rects = [*getattr(self, "recent_rects", [])[-2:], self.rects]
        self.rects = {el["n"]: (el["x"], el["y"], el["w"], el["h"]) for el in rows}
        try:
            self.elements.receive(
                {
                    "table": f"t{frame.seq}",
                    "frame_seq": frame.seq,
                    "frame": [frame.width, frame.height],
                    "elements": rows[:300],
                }
            )
        except ValueError:
            pass

    def _number(self, rows: list[dict]) -> None:
        """Numbers that last: a control keeps its number while it is there (the same role and
        name, the nearest one if several), wherever it moves. Renumbered on every screenshot, the
        Claude app's message box changed number between "press cmd+n" and "type #119 ..." in one
        turn, and the task failed (2026-12-18)."""

        def key(el):
            return (el["role"], el.get("label") or el.get("title") or el.get("id") or "")

        old = getattr(self, "_numbers", {})  # key -> [(n, x, y)]
        taken, new = set(), {}
        for named in (True, False):  # named controls first; then unnamed ones, by role and nearness
            for el in rows:
                k = key(el)
                if bool(k[1]) != named or "n" in el:
                    continue
                free = [
                    (n, x, y)
                    for n, x, y in old.get(k, [])
                    if n not in taken and (named or abs(x - el["x"]) + abs(y - el["y"]) <= UNNAMED_NEAR_PX)
                ]
                if free:
                    n = min(free, key=lambda c: abs(c[1] - el["x"]) + abs(c[2] - el["y"]))[0]
                    el["n"] = n
                    taken.add(n)
        nxt = max([*taken, *(n for v in old.values() for n, _, _ in v), 0]) + 1
        for el in rows:
            if "n" not in el:
                el["n"], nxt = nxt, nxt + 1
            new.setdefault(key(el), []).append((el["n"], el["x"], el["y"]))
        self._numbers = new
        rows.sort(key=lambda el: el["n"])

    async def call(self, **obj) -> dict:
        if obj.get("op") == "text" and "timeout" not in obj:
            # One key at a time, 12 ms apart: a whole parents' manual (3000 characters) took longer
            # than the 25 s answer limit and Notes failed "did not answer" (2026-12-21).
            obj["timeout"] = 25 + 0.03 * len(obj.get("text") or "")
        r = await self.helper.call(**self.window, **obj)
        if r.get("wid") and r["wid"] != self.window.get("wid"):
            self.window["wid"] = r["wid"]  # the app replaced its window (a new project): follow it
            if self.dialog is None:
                self.main_wid = r["wid"]
        return r

    async def thumb(self) -> bytes:
        """A small screenshot of the window, for checking that an action did something."""
        return base64.b64decode((await self.call(op="capture", max=THUMB_EDGE, screen=self.dialog is not None))["jpeg"])

    async def page_text(self, limit: int = 20_000) -> str:
        try:
            return (await self.call(op="text_of", limit=limit)).get("text", "")
        except NativeError:
            return ""

    async def text_signature(self) -> str:
        """For "has the reply stopped growing": the text only, or a blinking cursor never stops."""
        return await self.page_text()

    async def look_signature(self) -> str:
        """For "did that action change anything": the text and the picture. CapCut says little through Accessibility, and
        a title added, worded and sized counted as 8 actions that changed nothing (2026-12-24)."""
        text = await self.page_text()
        try:
            shot = _gray(base64.b64decode((await self.call(op="capture", max=SIGNATURE_EDGE))["jpeg"]))
            look = hashlib.sha1(bytes(int(p) >> 4 for p in shot.tobytes())).hexdigest()
        except (NativeError, TimeoutError, KeyError):
            look = ""
        return f"{look}\n{text}"

    async def button_names(self) -> set[str]:
        """The names of the window's own controls (buttons, toolbars, ...), to tell them from what it says."""
        try:
            return {" ".join(n.split()) for n in (await self.call(op="names")).get("names", [])} - {""}
        except (NativeError, TimeoutError):
            return set()

    async def screen_rect(self) -> dict | None:
        try:
            i = await self.call(op="info")
        except NativeError:
            return None
        return {
            "x": i["x"],
            "y": i["y"],
            "w": i["w"],
            "h": i["h"],
            "shot_w": round(i["w"] * self.scale),
            "shot_h": round(i["h"] * self.scale),
        }


class NativeExecutor:
    """CommandSink for a NativeSurface: Freefall lines become input for one window."""

    def __init__(self, surface: NativeSurface):
        self.s = surface
        self.typed: list[str] = []  # what the task typed, words only
        self.held = HeldState()
        self.killswitch = KillSwitch()
        self.turns = 0  # real-cursor turns taken
        self.last_click = float("-inf")

    def _pt(self, x: float, y: float) -> tuple[float, float]:
        k = self.s.scale or 1.0
        return x / k, y / k

    def _mouse(self, cmd: Command) -> dict:
        a = cmd.args
        if cmd.verb == "drag":
            x, y = self._pt(a["x1"], a["y1"])
            x2, y2 = self._pt(a["x2"], a["y2"])
            return {"kind": "drag", "x": x, "y": y, "x2": x2, "y2": y2}
        x, y = self._pt(a["x"], a["y"])
        if cmd.verb == "scroll":
            # The grammar's DY is how far to scroll down; a wheel turned toward you is negative.
            return {"kind": "scroll", "x": x, "y": y, "dx": -a["dx"], "dy": -a["dy"]}
        if cmd.verb == "move":
            return {"kind": "move", "x": x, "y": y}
        if a.get("button") == "right":
            return {"kind": "right", "x": x, "y": y}
        double = cmd.verb == "double" or a.get("count", 1) >= 2
        return {"kind": "double" if double else "click", "x": x, "y": y}

    async def _checked(self, cmd: Command, note) -> None:
        """Background first; if the window shows no change, a turn on the real cursor."""
        app, verb = self.s.app, cmd.verb
        if self.s.dialog is not None:
            # A dialog in front: real input only, nothing to check against background input. The
            # dialog's session holds the real cursor already.
            m = (
                {"op": "key", "keys": list(cmd.args["keys"])}
                if verb == "press"
                else {"op": "mouse", **self._mouse(cmd)}
            )
            try:
                await self.s.call(real=True, **m)
            except NativeError as exc:
                if "in front" not in str(exc):
                    raise
                # Another app took the front back (at the start of a run, the Conductor hands it back
                # to the app you were in, as CapCut's update dialog opened, 2026-12-21): forward
                # again, once.
                note(f"{exc}; bringing {app} forward again")
                await self.s.call(op="front")
                await self.s.call(real=True, **m)
            return
        # A key press is checked the same way: CapCut ignored Delete sent in the background, and the
        # task said done with nothing deleted (2026-12-18).
        m = {"op": "key", "keys": list(cmd.args["keys"])} if verb == "press" else {"op": "mouse", **self._mouse(cmd)}
        tried = not self.s.learned.needs_real(app, verb)
        drop = (m["x"], m["y"], m["x2"], m["y2"]) if verb == "drag" else None
        if tried and drop and (over := await self.s.uncover(drop[:2], drop[2:])):
            note(f"{over} was over the drag: {app} brought up first")

        def did(a: bytes, b: bytes) -> bool:
            return landed(a, b, drop, self.s.main_pts) if drop else changed(a, b)

        if tried:
            before = await self.s.thumb()
            await self.s.call(**m)
            await asyncio.sleep(SETTLE_S)
            after = await self.s.thumb()
            if did(before, after):
                self.s.learned.record(app, verb, True)
                return
            note(
                f"background {verb} changed nothing in {app}: "
                + (
                    "a real key press, with the app in front for a moment"
                    if verb == "press"
                    else "a turn on the real cursor"
                )
            )
        async with _real_turn(note, self.s) as mine:
            if not mine:
                return await self._checked(cmd, note)  # into the dialog that just opened
            self.turns += 1
            before = after if tried else await self.s.thumb()
            try:
                await self.s.call(real=True, **m)
            except NativeError as exc:
                if "no longer in front" not in str(exc) and "did not come to the front" not in str(exc):
                    raise
                # Another app took the front for a moment (a window opening): once more.
                note(f"{exc}; trying once more")
                await asyncio.sleep(0.4)
                await self.s.call(real=True, **m)
            await asyncio.sleep(SETTLE_S)
            if tried and did(before, await self.s.thumb()):
                # Only now is it background input's fault: the real cursor did what it could not.
                # Both changing nothing: the action does nothing here (AC on a 0), not a miss.
                self.s.learned.record(app, verb, False)

    async def _type_into(self, click: Command, text: str, note) -> None:
        """Click a text box and type: judged by the words showing in the window's text, not by
        the screen (a click into a box changes only a caret: the Claude app's box read as a miss
        and went to the real cursor, 2026-12-18)."""
        probe = " ".join(text.split())[:40]
        real = self.s.dialog is not None
        if not real:
            await self.s.call(op="mouse", **self._mouse(click))
            await self.s.call(op="key", keys=["cmd", "a"])
            await self.s.call(op="text", text=text)
            # Looked at twice: the ChatGPT app shows typed text in its box seconds later, and a
            # real-cursor retry then failed with the text already typed (2026-12-21).
            for wait in (SETTLE_S, TYPED_SHOWS_S):
                await asyncio.sleep(wait)
                if not probe or probe in " ".join((await self.s.page_text()).split()):
                    return
                if await self._box_holds(click, probe):
                    return
            shown = " ".join((await self.s.page_text()).split())
            note(
                f"background typing did not show in the box: a turn on the real cursor (looked for "
                f"{probe!r}; the window's text ends {shown[-160:]!r})"
            )
            async with _real_turn(note, self.s):
                self.turns += 1
                await self._real_type(click, text)
            return
        await self._real_type(click, text)

    async def _type_here(self, text: str) -> None:
        """Type where the keyboard is, and say so when nothing in the window changed: a click had
        closed Reminders' open row, and six reminders were typed into nothing (2026-12-23)."""
        if self.s.dialog is not None or not text.strip():
            await self.s.call(op="text", text=text, real=self.s.dialog is not None)
            return
        before = await self.s.thumb()
        # A line at a time: Return makes a new row in a list, and the letters typed before it was
        # there were lost ("Message 2" came out "Age 2" in Reminders, 2026-12-24).
        parts = re.findall(r"[^\n]*\n+|[^\n]+", text)
        for i, part in enumerate(parts):
            if i:
                await asyncio.sleep(NEW_ROW_S)
            await self.s.call(op="text", text=part)
        for wait in (0.1, SETTLE_S, TYPED_SHOWS_S):  # some apps show typed text seconds later (ChatGPT)
            await asyncio.sleep(wait)
            if changed(before, await self.s.thumb()):
                return
        if len(text.strip()) <= TOO_SHORT_TO_SEE:
            return  # a digit in a small box may not show in a small screenshot: CapCut's font size 7,
            # called lost, had its Return held back, 6 times over (2026-12-24)
        raise NativeError(TYPED_NOWHERE)

    async def _box_holds(self, click: Command, probe: str) -> bool:
        """The box under the click has the words in it, whatever the window's text says."""
        x, y = self._pt(click.args["x"], click.args["y"])
        try:
            found = (await self.s.call(op="elements")).get("elements", [])
        except (NativeError, TimeoutError):
            return False
        want = probe[:40]
        return any(
            want in " ".join(str(e.get("value", "")).split())
            for e in found
            if e["x"] <= x <= e["x"] + e["w"] and e["y"] <= y <= e["y"] + e["h"]
        )

    async def _real_type(self, click: Command, text: str) -> None:
        """Click, select and type as one turn in front: each real step alone gives the front
        back, and typing then found the app behind (the Claude app, 2026-12-18)."""
        if self.s.dialog is not None:  # a dialog's session already holds the front
            await self.s.call(op="mouse", real=True, **self._mouse(click))
            await self.s.call(op="key", keys=["cmd", "a"], real=True)
            await self.s.call(op="text", text=text, real=True)
            return
        for attempt in (1, 2):
            f = await self.s.call(op="front")
            try:
                if not f.get("ok"):
                    raise NativeError(f"{self.s.app} did not come to the front: nothing typed")
                await self.s.call(op="mouse", real=True, **self._mouse(click))
                await self.s.call(op="key", keys=["cmd", "a"], real=True)
                await self.s.call(op="text", text=text, real=True)
                return
            except NativeError as exc:
                # Another window's app jumped forward mid-typing (a CapCut drag, 2026-12-18): select
                # all and type it again, once.
                if attempt == 2 or not ("in front" in str(exc) or "to the front" in str(exc)):
                    raise
            finally:
                await self.s.call(op="unfront", prev=int(f.get("prev") or 0))
            await asyncio.sleep(0.5)

    async def execute(self, cmd: Command, frame: Frame | None, note=lambda msg: None) -> ExecResult:
        if cmd.verb in {"press", "type", "click", "double", "drag", "right"}:
            # A dialog the last line opened (Import's file picker) is noticed now, not at the next
            # screenshot: the keys after it went to the app in the background and were lost.
            try:
                await self.s._watch_dialog()
                if cmd.verb in {"press", "type"} and self.s.dialog is None and self.s.working:
                    # A system file picker takes 2-5 s to show after its button: keys sent before it
                    # went to the app behind it (CapCut, 2026-12-18). Soon after a click, wait for it.
                    while self.s.dialog is None and self.s.clock.now() - self.last_click < DIALOG_OPENING_S:
                        await asyncio.sleep(0.25)
                        await self.s._watch_dialog()
            except (NativeError, TimeoutError):
                pass
        if cmd.verb in {"click", "double", "el_press"}:
            self.last_click = self.s.clock.now()
            self.lost_on = None  # a click may give the keyboard a place again
        if cmd.verb in {"type", "el_type"}:
            # Typing right after a Return: the row or box the Return made is not ready for a moment,
            # and the first letters went nowhere ("ant: follow up" for "Cole Grant: ...", Reminders,
            # 2026-12-21).
            left = RETURN_SETTLE_S - (self.s.clock.now() - getattr(self, "last_return", -1e9))
            if left > 0:
                await asyncio.sleep(left)
        async with self.s.acting:
            res = await self._execute(cmd, frame, note)
        if cmd.verb in {"type", "el_type"} and res.error is None:
            self.typed.append(" ".join(str(cmd.args.get("text", "")).split()))
        if cmd.verb == "press" and set(cmd.args.get("keys", [])) & {"return", "enter"}:
            self.last_return = self.s.clock.now()  # from when the Return was done
        return res

    async def _execute(self, cmd: Command, frame: Frame | None, note=lambda msg: None) -> ExecResult:
        res = ExecResult(cmd)
        a = cmd.args
        try:
            if self.killswitch.stopped:
                res.error = "stopped"
            elif cmd.verb in {"type", "press"} and frame is not None and getattr(self, "lost_on", None) is frame:
                # Planned from the same screenshot as typing that went nowhere: a Return or more
                # text would go nowhere too, or press something.
                res.error = getattr(self, "lost_why", TYPED_NOWHERE)
            elif cmd.verb in CHECKED:
                await self._checked(cmd, getattr(self, "note", note))
            elif cmd.verb == "move":
                await self.s.call(op="mouse", **self._mouse(cmd))
            elif cmd.verb == "type":
                await self._type_here(a["text"])
            elif cmd.verb == "press":
                await self._checked(cmd, getattr(self, "note", note))
            elif cmd.verb == "wait":
                await asyncio.sleep(min(30_000, a["ms"]) / 1000.0)
            elif cmd.verb == "hold":
                res.error = "holding keys or the mouse is not supported in an app window"
            elif cmd.verb in {"el_press", "el_focus", "el_type"}:
                box = self.s.rects.get(int(a["el"]))
                for older in reversed(getattr(self.s, "recent_rects", [])):
                    # Seen a screenshot or two ago and gone from the newest (a list redrawn as the
                    # planner wrote its line): where it was is better than failing the task.
                    box = box or older.get(int(a["el"]))
                if box is None:
                    res.error = f"there is no #{a['el']} in this window now: use click X Y on the screenshot"
                    self.lost_on, self.lost_why = frame, res.error  # keys planned to follow it have no place to go
                else:
                    x, y, w, h = box
                    click = Command("click", {"x": x + w / 2, "y": y + h / 2}, cmd.raw)
                    if cmd.verb == "el_type":
                        await self._type_into(click, a["text"], getattr(self, "note", note))
                    else:
                        await self._checked(click, getattr(self, "note", note))
            elif cmd.verb == "open":
                res.error = "this task lives in one app window: never switch apps"
            elif cmd.verb == "copy":
                res.error = "copy is not supported in an app window"
        except NativeError as exc:
            res.error = str(exc)
            if res.error == TYPED_NOWHERE:
                self.lost_on, self.lost_why = frame, TYPED_NOWHERE
        except TimeoutError:
            res.error = "the app window did not answer"
        res.posted_t = self.s.clock.now()
        res.injected = res.error is None and cmd.verb not in {"say", "done", "note", "task", "inspect", "wait"}
        return res

    def release_all(self) -> list:
        self.held = HeldState()
        return []
