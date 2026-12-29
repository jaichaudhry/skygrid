"""Native app windows: background input first, a real-cursor turn only when the window shows
no change, learned per app. A fake window helper: no real app, no real cursor."""

import asyncio
import base64
import io

from PIL import Image

from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.conductor.surfaces.native import Learned, NativeSurface


def jpeg(shade: int) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), (shade, shade, shade)).save(buf, "JPEG")
    return base64.b64encode(buf.getvalue()).decode()


class FakeHelper:
    """A window 400x200 points; background input reaches it only if `bg_works`."""

    def __init__(self, bg_works=True):
        self.bg_works = bg_works
        self.calls = []
        self.shade = 0

    async def start(self):
        pass

    async def close(self):
        pass

    async def call(self, timeout=15, **o):
        self.calls.append(o)
        if o["op"] == "find":
            return {"ok": True, "pid": 1, "wid": 2, "x": 0, "y": 0, "w": 400, "h": 200, "title": "t"}
        if o["op"] == "info":  # the main window 400x200 at 0,0; any other (a dialog) 100x50 at 350,180
            return (
                {"ok": True, "x": 0, "y": 0, "w": 400, "h": 200}
                if o.get("wid") == 2
                else {"ok": True, "x": 350, "y": 180, "w": 100, "h": 50}
            )
        if o["op"] == "capture":
            return {"ok": True, "jpeg": jpeg(self.shade), "w": 200, "h": 100, "pw": 400, "ph": 200}
        if o["op"] in ("mouse", "key", "text") and (o.get("real") or self.bg_works):
            self.shade = (self.shade + 120) % 256
        return {"ok": True}


def surface(helper, tmp_path):
    return NativeSurface("Demo", SessionClock(), helper=helper, learned=Learned(tmp_path / "learned.json"))


def mice(h):
    return [{k: v for k, v in c.items() if k not in {"app", "pid", "wid"}} for c in h.calls if c["op"] == "mouse"]


def test_a_background_click_that_works_needs_no_turn_on_the_real_cursor(tmp_path):
    h = FakeHelper(bg_works=True)
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        r = await s.executor.execute(Command("click", {"x": 50, "y": 20}, "click 50 20"), None)
        await s.stop()
        return r

    r = run(go())
    assert r.error is None and r.injected
    assert mice(h) == [{"op": "mouse", "kind": "click", "x": 100.0, "y": 40.0}]  # screenshot px -> window points
    assert s.executor.turns == 0 and s.learned.data["Demo"]["click"] == {"ok": 1, "miss": 0}


def test_no_change_takes_one_real_turn_and_two_misses_go_straight_to_it(tmp_path):
    h = FakeHelper(bg_works=False)
    s = surface(h, tmp_path)
    notes = []
    s.executor.note = notes.append

    async def go():
        await s.start()
        for _ in range(3):
            await s.executor.execute(Command("drag", {"x1": 10, "y1": 10, "x2": 90, "y2": 10}, "drag"), None)
        await s.stop()

    run(go())
    m = mice(h)
    assert [c.get("real", False) for c in m] == [False, True, False, True, True]  # third: no background try
    assert s.executor.turns == 3 and len(notes) == 2 and "real cursor" in notes[0]
    assert Learned(tmp_path / "learned.json").needs_real("Demo", "drag")  # kept for next time


def test_scroll_keys_and_what_an_app_window_does_not_have(tmp_path):
    h = FakeHelper()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        out = [
            await s.executor.execute(c, None)
            for c in [
                Command("scroll", {"x": 10, "y": 10, "dx": 0, "dy": 120}, "scroll"),
                Command("press", {"keys": ["cmd", "="]}, "press cmd+="),
                Command("type", {"text": "hi"}, 'type "hi"'),
                Command("el_press", {"el": 3}, "press #3"),
                Command("open", {"text": "Safari"}, 'open "Safari"'),
            ]
        ]
        await s.stop()
        return out

    scroll, press, typed, el, opened = run(go())
    assert mice(h)[0]["dy"] == -120  # down the page = the wheel turned toward you
    assert press.error is None and any(c["op"] == "key" and c["keys"] == ["cmd", "="] for c in h.calls)
    assert typed.error is None and any(c["op"] == "text" and c["text"] == "hi" for c in h.calls)
    assert "there is no #3" in el.error and "never switch apps" in opened.error


def test_an_app_task_is_a_kind_the_conductor_accepts():
    from freefall.conductor.scheduler import KINDS, SURFACE_NOTE

    assert "app" in KINDS and "never switch apps" in SURFACE_NOTE["app"]


def run(coro):
    return asyncio.run(coro)


def test_an_action_that_does_nothing_either_way_is_not_counted_against_background_input(tmp_path):
    class NoOp(FakeHelper):
        async def call(self, timeout=15, **o):
            r = await super().call(timeout, **o)
            self.shade = 0  # nothing ever changes: AC pressed on a 0
            return r

    h = NoOp()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        for _ in range(3):
            await s.executor.execute(Command("click", {"x": 5, "y": 5}, "click 5 5"), None)
        await s.stop()

    run(go())
    assert [c.get("real", False) for c in mice(h)] == [False, True] * 3  # still tries background each time
    assert not s.learned.needs_real("Demo", "click") and s.learned.data.get("Demo", {}).get("click") is None


def test_a_window_the_app_replaced_is_followed(tmp_path):
    class Replaced(FakeHelper):
        async def call(self, timeout=15, **o):
            r = await super().call(timeout, **o)
            if o["op"] == "capture":
                r["wid"] = 9  # a new project opened a new window
            return r

    s = surface(Replaced(), tmp_path)

    async def go():
        await s.start()
        await s.stop()

    run(go())
    assert s.window["wid"] == 9


class WithControls(FakeHelper):
    """A window 400x200 points listing a button and a clip 300 points wide."""

    async def call(self, timeout=15, **o):
        if o["op"] == "elements":
            self.calls.append(o)
            return {
                "ok": True,
                "elements": [
                    {"role": "AXStaticText", "label": "clip.mp4", "x": 40, "y": 120, "w": 300, "h": 40},
                    {"role": "AXButton", "title": "Split", "x": 10, "y": 10, "w": 20, "h": 20},
                ],
            }
        return await super().call(timeout, **o)


def test_the_planner_gets_the_windows_controls_with_a_wide_items_exact_edges(tmp_path):
    s = surface(WithControls(), tmp_path)

    async def go():
        await s.start()
        await s.stop()
        return s.elements.latest

    t = run(go())
    lines = t.lines()
    # screenshot pixels are half the window's points here; the button comes first
    assert lines[0].startswith('#1 button "Split"') and "box" not in lines[0]
    assert lines[1].endswith("@95,70 box 20,60-170,80") and '"clip.mp4"' in lines[1]


def test_press_by_number_clicks_the_middle_of_that_control(tmp_path):
    h = WithControls()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        r = await s.executor.execute(Command("el_press", {"el": 1}, "press #1"), None)
        await s.stop()
        return r

    r = run(go())
    assert r.error is None and mice(h)[0] == {"op": "mouse", "kind": "click", "x": 20.0, "y": 20.0}


def test_done_is_refused_when_nothing_the_task_asks_about_changed_since_the_start():
    from types import SimpleNamespace

    from freefall.conductor.scheduler import FleetBrain
    from freefall.decide.base import Answer
    from freefall.types import Frame

    start, now = Frame(jpeg=b"a", width=2, height=2, t=0), Frame(jpeg=b"b", width=2, height=2, t=1)
    asked = []

    def brain(choice, kind="app"):
        async def decide(questions, *, text, images=()):
            asked.append((questions[0].name, list(images), text))
            return [Answer("changed_since_start", "choice", choice=choice)]

        async def page_text():
            return "length 00:00:02:13"

        return SimpleNamespace(
            kind=kind,
            start_frame=start,
            ring=SimpleNamespace(newest=lambda: now),
            _decide=decide,
            print=lambda m: None,
            feedback=[],
            goal="trim the clip by 1 s",
            task="",
            start_text="length 00:00:08:27",
            surface=SimpleNamespace(page_text=page_text),
        )

    b = brain("unchanged")
    assert run(FleetBrain._changed_since_start(b, "trimmed; total length 8.27")) is False
    assert "did not happen as asked" in b.feedback[0] and "Undo" in b.feedback[0]
    name, images, text = asked[0]
    assert name == "changed_since_start" and images == [start, now] and "trim the clip" in text
    assert "APPEARED since the start: 00:00:02:13" in text and "DISAPPEARED: 00:00:08:27" in text  # numbers to compare
    assert run(FleetBrain._changed_since_start(brain("as_asked"), "trimmed")) is True
    assert run(FleetBrain._changed_since_start(brain("too_much"), "trimmed 7 s")) is False
    assert run(FleetBrain._changed_since_start(brain("read_only"), "length is 8.27")) is None  # the usual check decides
    assert run(FleetBrain._changed_since_start(brain("unchanged", kind="chrome"), "x")) is None  # app windows only
    assert len(asked) == 4


def test_a_window_that_changed_is_not_done_when_the_screen_says_far_from_it(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    p = {"v": 0.10}

    async def screen(self, summary, *a):
        return p["v"]

    async def changed(self, summary):
        return True  # "as asked": the window did change

    monkeypatch.setattr(Brain, "_verify_done", screen)
    monkeypatch.setattr(FleetBrain, "_changed_since_start", changed)
    b = FleetBrain.__new__(FleetBrain)
    b.kind, b.surface, b.task, b.print, b.feedback = "app", None, "put 3 clips on", lambda m: None, []
    b.downloads = None
    b.cfg = type("C", (), {"done_threshold": 0.5})()

    async def no(*a, **k):
        return False

    b._still_unsent = b._typed_and_sent = no
    own = {"says": "complete"}

    async def decide(questions, text, images=None):
        return [type("A", (), {"choice": own["says"]})()]

    b._decide = decide
    assert run(b._verify_done("partial")) == 0.10  # 1 of 3 clips missing: not passed as done
    p["v"] = 0.40
    assert run(b._verify_done("all on")) == 0.5  # unsure screen: the before-and-after check decides
    p["v"] = 0.90
    own["says"] = "incomplete"  # "only the title was added; captions 1 to 4 are still missing"
    assert run(b._verify_done("Only the title was added; captions 1 to 4 are still missing.")) == 0.0
    assert "your own words" in b.feedback[-1]


def test_a_spoken_command_naming_an_app_goes_to_its_window_or_opens_one():
    from freefall.conductor import task as T
    from freefall.conductor.router import names_app
    from freefall.conductor.spoken import plan

    def task(i, surface):
        return T.Task(T.TaskSpec(id=i, goal="x", surface=surface))

    tasks = {
        "capcut": task("capcut", {"kind": "app", "app": "CapCut"}),
        "web": task("web", {"kind": "chrome", "url": "https://example.com"}),
    }
    for said in (
        "In CapCut, split the clip at 4 seconds.",
        "in cap cut split the clip at 4 seconds",
        "In Cup Cut, split the clip at 4 seconds",
    ):
        a = plan(said, tasks, [], apps=())
        assert (a.kind, a.on) == ("follow", "capcut"), said
        assert a.goal.lower().startswith("split the clip at 4 seconds"), a.goal
    a = plan("split the clip at 4 seconds in CapCut", tasks, [], apps=())
    assert (a.kind, a.on) == ("follow", "capcut")
    # no window for it yet: an installed app opens; not one: a browser window, as before
    a = plan("In Calculator, work out 12 times 7", tasks, [], apps=("Calculator", "CapCut"))
    assert a.kind == "new" and a.surface == {"kind": "app", "app": "Calculator"} and a.goal == "work out 12 times 7"
    a = plan("In the evening, find a recipe for soup", tasks, [], apps=("Calculator", "CapCut"))
    assert a.kind == "new" and a.surface["kind"] == "chrome"
    assert not names_app("can you cut this", "CapCut") and not names_app("the calculation", "Calculator")


def test_live_mode_sees_app_windows_by_name_and_may_send_to_any_app():
    from freefall.conductor import task as T
    from freefall.conductor.dashboard import live_windows
    from freefall.conductor.livemind import PROMPT

    tasks = {
        "capcut": T.Task(T.TaskSpec(id="capcut", goal="x", surface={"kind": "app", "app": "CapCut"})),
        "web": T.Task(T.TaskSpec(id="web", goal="x", surface={"kind": "chrome", "url": "https://x.com"})),
        "capcut-1": T.Task(T.TaskSpec(id="capcut-1", goal="y", surface={})),
    }
    assert live_windows(tasks, {"capcut-1": "capcut"}) == ["capcut (app CapCut)", "web (chrome https://x.com)"]
    assert "in <App>, <instruction>" in PROMPT


def test_follow_ups_in_one_window_run_one_after_another():
    from freefall.conductor import task as T
    from freefall.conductor.scheduler import Conductor, ConductorConfig

    c = Conductor(ConductorConfig(provider=None, hold_lock=False, tile=False, poll_s=0.1, show_terminals=False))
    c.add(T.TaskSpec(id="capcut", goal="look", surface={"kind": "app", "app": "CapCut"}))
    c.tasks["capcut"].status = T.DONE

    async def go():
        a = await c.add_live(T.TaskSpec(id="capcut-1", goal="split", surface={}), on="capcut")
        b = await c.add_live(T.TaskSpec(id="capcut-2", goal="delete", surface={}), on="capcut")
        c.tasks["capcut-1"].status = T.DONE
        d = await c.add_live(T.TaskSpec(id="capcut-3", goal="length", surface={}), on="capcut")
        return a, b, d

    a, b, d = run(go())
    assert a.spec.follows == ["capcut"]
    assert b.spec.follows == ["capcut", "capcut-1"]  # waits for the split still going
    assert d.spec.follows == ["capcut", "capcut-2"]  # not for the finished one


def test_live_mode_treats_a_question_about_an_edit_as_a_question():
    from freefall.conductor.livemind import PROMPT

    assert "never an instruction to do it again" in PROMPT


def test_a_key_press_that_changes_nothing_is_pressed_for_real(tmp_path):
    h = FakeHelper(bg_works=False)
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        await s.executor.execute(Command("press", {"keys": ["delete"]}, "press delete"), None)
        await s.stop()

    run(go())
    keys = [{k: v for k, v in c.items() if k not in {"app", "pid", "wid", "id"}} for c in h.calls if c["op"] == "key"]
    assert keys == [{"op": "key", "keys": ["delete"]}, {"op": "key", "keys": ["delete"], "real": True}]


def test_typing_right_after_a_return_waits_for_the_new_row(tmp_path):
    from freefall.conductor.surfaces.native import RETURN_SETTLE_S

    h = FakeHelper()
    s = surface(h, tmp_path)
    at = {}

    async def go():
        await s.start()
        await s.executor.execute(Command("press", {"keys": ["return"]}, "press return"), None)
        t0 = s.clock.now()
        await s.executor.execute(Command("type", {"text": "Cole Grant"}, "type Cole Grant"), None)
        at["waited"] = s.clock.now() - t0
        t1 = s.clock.now()
        await s.executor.execute(Command("type", {"text": " again"}, "type again"), None)
        at["second"] = s.clock.now() - t1
        await s.stop()

    run(go())
    assert at["waited"] >= RETURN_SETTLE_S - 0.15  # the Return's row had a moment first
    assert at["second"] < RETURN_SETTLE_S - 0.15  # not after typing


def test_open_an_app_brings_it_to_the_front_and_starts_no_task():
    from freefall.conductor import task as T
    from freefall.conductor.spoken import plan

    tasks = {"capcut": T.Task(T.TaskSpec(id="capcut", goal="x", surface={"kind": "app", "app": "CapCut"}))}
    for said in ("OK, can you open CapCut for me?", "show me cap cut", "open Calculator", "bring up CapCut please"):
        a = plan(said, tasks, [], apps=("Calculator",))
        assert a.kind == "front", said
    assert plan("open Calculator", tasks, [], apps=("Calculator",)).surface == {"app": "Calculator"}
    a = plan("open a new tab and search for soup", tasks, [], apps=("Calculator",))
    assert a.kind != "front"  # not an app: as before
    a = plan("In CapCut, open the text panel", tasks, [], apps=())
    assert (a.kind, a.on) == ("follow", "capcut")  # something to do in it: a task


def test_in_a_dialog_a_click_that_lost_the_front_brings_the_app_forward_and_goes_once_more(tmp_path):
    from freefall.conductor.surfaces.native import NativeError

    class LosesFront(FakeHelper):
        lost = 1

        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                return {"ok": True, "wid": 2, "top": 9, "w": 100, "h": 50, "title": "Version update"}
            if o["op"] == "front":
                self.calls.append(o)
                return {"ok": True, "prev": 77}
            if o["op"] == "mouse" and o.get("real") and self.lost:
                self.lost -= 1
                self.calls.append({**o, "failed": True})
                raise NativeError("the app is no longer in front (Code is): real input stopped")
            return await super().call(timeout, **o)

    h = LosesFront()
    s = surface(h, tmp_path)
    s.working = True
    notes = []

    async def go():
        await s.start()
        await s.capture_once()
        assert s.dialog is not None
        r = await s.executor.execute(Command("click", {"x": 10, "y": 10}, "click 10 10"), None, note=notes.append)
        assert r.error is None
        await s.stop()

    run(go())
    got = [(c["op"], bool(c.get("failed"))) for c in h.calls if c["op"] in ("front", "mouse")]
    assert got == [("front", False), ("mouse", True), ("front", False), ("mouse", False)]
    assert any("bringing" in n for n in notes)


def test_a_dialog_on_top_is_worked_in_front_with_real_input_then_the_front_goes_back(tmp_path):
    from freefall.conductor.surfaces.native import REAL_CURSOR

    class WithDialog(FakeHelper):
        dialog_open = False

        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                self.calls.append(o)
                return {"ok": True, "wid": 2, "top": 9 if self.dialog_open else 2, "w": 100, "h": 50, "title": "Open"}
            if o["op"] == "front":
                self.calls.append(o)
                return {"ok": True, "prev": 77}
            return await super().call(timeout, **o)

    h = WithDialog()
    s = surface(h, tmp_path)
    s.working = True
    s.files_ok = True
    notes = []
    s.on_note = notes.append

    async def go():
        await s.start()
        h.dialog_open = True
        await s.capture_once()
        # the app's window and the dialog together, at steady coordinates
        assert s.dialog and s.window["wid"] == 2 and s.window["area"] == [0, 0, 450, 230] and REAL_CURSOR.locked()
        await s.executor.execute(Command("click", {"x": 10, "y": 10}, "click 10 10"), None)
        await s.executor.execute(Command("type", {"text": "~/x"}, "type ~/x"), None)
        h.dialog_open = False
        await s.capture_once()
        assert s.dialog is not None  # the app's own window on top for an instant: not closed yet
        h.dialog_open = True
        await s.capture_once()
        h.dialog_open = False
        await s.capture_once()
        await asyncio.sleep(0.85)  # on top a moment: now it has closed
        await s.capture_once()
        assert s.dialog is None and s.window["wid"] == 2 and "area" not in s.window and not REAL_CURSOR.locked()
        await s.stop()

    run(go())
    ops = [
        (c["op"], c.get("wid"), c.get("real"), c.get("screen"), c.get("prev"))
        for c in h.calls
        if c["op"] in ("front", "unfront", "mouse", "text") or (c["op"] == "capture" and c.get("screen"))
    ]
    ops = ops[:2] + [o for o in ops[2:] if o[0] != "capture"]  # the first look, then the input
    assert ops == [
        ("front", 9, None, None, None),
        ("capture", 2, None, True, None),
        ("mouse", 2, True, None, None),
        ("text", 2, True, None, None),
        ("unfront", 2, None, None, 77),
    ]
    assert "opened a dialog (Open)" in notes[0] and "back in the background" in notes[1]


def test_when_the_apps_window_closes_and_another_takes_its_place_the_task_follows_it(tmp_path):
    """CapCut's home window closes when a project opens: the helper finds the app's window again
    (its reply's wid), and the task goes on there, even from inside a dialog's session."""
    from freefall.conductor.surfaces.native import REAL_CURSOR

    class Replaced(FakeHelper):
        found = 2

        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                return {"ok": True, "top": 9, "w": 100, "h": 50, "title": "", "subrole": "AXDialog", "wid": self.found}
            if o["op"] == "front":
                return {"ok": True, "prev": 77}
            return await super().call(timeout, **o)

    h = Replaced()
    s = surface(h, tmp_path)
    s.working = True
    notes = []
    s.on_note = notes.append

    async def go():
        await s.start()
        await s.capture_once()  # a small window on top: worked as a dialog
        assert s.dialog is not None
        h.found = 5  # the home window closed; the project's window is the app's window now
        await s.capture_once()
        assert s.dialog is None and s.main_wid == 5 and s.window["wid"] == 5 and not REAL_CURSOR.locked()
        await s.stop()

    run(go())
    assert any("following it" in n for n in notes)


def test_a_new_main_window_of_the_app_is_followed_not_worked_as_a_dialog(tmp_path):
    from freefall.conductor.surfaces.native import REAL_CURSOR, is_new_main

    class NewProject(FakeHelper):
        top_is = {"top": 2}

        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                self.calls.append(o)
                return {"ok": True, "w": 2000, "h": 1200, "title": "1221 (6)", **self.top_is}
            return await super().call(timeout, **o)

    h = NewProject()
    s = surface(h, tmp_path)
    s.working = True
    notes = []
    s.on_note = notes.append

    async def go():
        await s.start()
        h.top_is = {"top": 7, "subrole": "AXStandardWindow", "modal": False}  # File > New project
        await s.capture_once()
        assert s.main_wid == 7 and s.window["wid"] == 7 and s.dialog is None and not REAL_CURSOR.locked()
        await s.capture_once()  # on top and the task's own now: nothing more happens
        assert s.dialog is None and s.main_wid == 7
        await s.stop()

    run(go())
    assert "opened a new window (1221 (6)): following it" in notes[0] and len(notes) == 1
    assert not [c for c in h.calls if c["op"] == "front"]  # never brought to the front
    # a dialog, a sheet, a modal window or a small window is not a new main window
    assert not is_new_main({"subrole": "AXDialog", "w": 900, "h": 900}, (1000, 1000))
    assert not is_new_main({"subrole": "AXStandardWindow", "modal": True, "w": 900, "h": 900}, (1000, 1000))
    assert not is_new_main({"subrole": "AXStandardWindow", "w": 300, "h": 300}, (1000, 1000))
    assert is_new_main({"subrole": "AXStandardWindow", "w": 900, "h": 800}, (1000, 1000))


def test_a_box_over_the_dialog_keeps_the_session_and_nothing_changes_mid_action(tmp_path):
    from freefall.conductor.surfaces.native import REAL_CURSOR

    class Nested(FakeHelper):
        top_wid = 2

        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                self.calls.append(o)
                return {"ok": True, "wid": 2, "top": self.top_wid, "w": 100, "h": 50, "title": ""}
            if o["op"] == "front":
                self.calls.append(o)
                return {"ok": True, "prev": 77}
            return await super().call(timeout, **o)

    h = Nested()
    s = surface(h, tmp_path)
    s.working = True
    s.files_ok = True

    async def go():
        await s.start()
        h.top_wid = 9  # the file picker
        await s.capture_once()
        h.top_wid = 11  # its "Go to folder" box on top of it
        await s.capture_once()
        assert s.dialog and s.dialog["wid"] == 11 and REAL_CURSOR.locked()  # still in the session
        h.top_wid = 9  # the box closed: back to the picker
        await s.capture_once()
        assert s.dialog and s.dialog["wid"] == 9
        h.top_wid = 2  # the picker closed, but an action is under way: the session waits for it
        async with s.acting:
            await s.capture_once()
            assert s.dialog is not None
        await s.capture_once()
        await asyncio.sleep(0.85)
        await s.capture_once()
        assert s.dialog is None and not REAL_CURSOR.locked()
        await s.stop()

    run(go())
    assert [c["op"] for c in h.calls if c["op"] in ("front", "unfront")] == ["front", "unfront"]


def test_a_dialog_left_open_between_tasks_is_left_alone(tmp_path):
    class Open(FakeHelper):
        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                return {"ok": True, "wid": 2, "top": 9, "w": 100, "h": 50, "title": "Open"}
            return await super().call(timeout, **o)

    h = Open()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        await s.capture_once()
        assert s.dialog is None  # no task running in the window: it does not take the front
        await s.stop()

    run(go())
    assert not [c for c in h.calls if c["op"] == "front"]


def test_the_done_check_is_told_exactly_which_text_appeared_and_disappeared():
    from freefall.conductor.scheduler import text_changes

    before = "Media Import shot-1.mp4 shot-2.mp4 " + "x " * 2000
    added, removed = text_changes(before, before + " clip-a.mp4 clip-a.mp4")
    assert added == "clip-a.mp4" and removed == ""
    assert text_changes("length 00:00:08:27", "length 00:00:07:27") == ("00:00:07:27", "00:00:08:27")


class TextBox(FakeHelper):
    """A text box whose words show in the window's text only if background typing reaches it."""

    def __init__(self, bg_works):
        super().__init__(bg_works)
        self.typed = ""

    async def call(self, timeout=15, **o):
        if o["op"] == "text" and (o.get("real") or self.bg_works):
            self.typed = o["text"]
        if o["op"] == "text_of":
            self.calls.append(o)
            return {"ok": True, "text": f"Ask anything\n{self.typed}"}
        if o["op"] == "front":
            self.calls.append(o)
            return {"ok": True, "prev": 77}
        return await super().call(timeout, **o)


def test_typing_into_a_box_is_judged_by_its_text_and_goes_real_in_one_front_turn(tmp_path):
    for bg, real_ops in ((True, []), (False, ["front", "mouse", "key", "text", "unfront"])):
        h = TextBox(bg_works=bg)
        s = surface(h, tmp_path)

        async def go(h=h, s=s):
            await s.start()
            s.rects = {4: (10, 10, 100, 20)}
            r = await s.executor.execute(Command("el_type", {"el": 4, "text": "a counting game"}, "type #4 ..."), None)
            assert r.error is None and h.typed == "a counting game"
            await s.stop()

        run(go())
        start = next(i for i, c in enumerate(h.calls) if c["op"] == "text_of")
        got = [c["op"] for c in h.calls[start:] if c.get("real") or c["op"] in ("front", "unfront")]
        assert got == real_ops


def test_typed_text_that_shows_late_is_not_typed_again_on_the_real_keyboard(tmp_path):
    class SlowBox(TextBox):
        """The ChatGPT app: the words show in its box a few seconds after typing."""

        def __init__(self):
            super().__init__(bg_works=True)
            self.looks = 0

        async def call(self, timeout=15, **o):
            if o["op"] == "text_of":
                self.looks += 1
                if self.looks == 1:
                    self.calls.append(o)
                    return {"ok": True, "text": "Ask anything"}
            return await super().call(timeout, **o)

    h = SlowBox()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        s.rects = {4: (10, 10, 100, 20)}
        r = await s.executor.execute(Command("el_type", {"el": 4, "text": "a counting game"}, "type #4 ..."), None)
        assert r.error is None
        await s.stop()

    run(go())
    assert h.looks == 2 and not [c for c in h.calls if c.get("real") or c["op"] == "front"]


def test_a_trusted_task_may_use_everyday_shortcuts_but_not_quit_close_or_delete():
    from freefall.commands import parse_line
    from freefall.conductor.approvals import trusted_line

    for line, ok in (
        ("press cmd+n", True),
        ("press cmd+shift+g", True),
        ("press backspace", True),
        ("press cmd+q", False),
        ("press cmd+w", False),
        ("press cmd+backspace", False),
    ):
        assert trusted_line(parse_line(line)) is ok, line


def test_a_control_keeps_its_number_across_screenshots_while_it_is_there(tmp_path):
    s = surface(FakeHelper(), tmp_path)
    first = [
        {"role": "AXButton", "label": "New", "x": 0, "y": 0},
        {"role": "AXTextArea", "label": "Ask", "x": 10, "y": 90},
        {"role": "AXButton", "label": "", "x": 5, "y": 5},
    ]
    s._number(first)
    box = next(e["n"] for e in first if e["role"] == "AXTextArea")
    # A new chat: the box moved, a button went, two came
    second = [
        {"role": "AXButton", "label": "Stop", "x": 3, "y": 3},
        {"role": "AXTextArea", "label": "Ask", "x": 300, "y": 50},
        {"role": "AXButton", "label": "", "x": 5, "y": 5},
    ]
    s._number(second)
    assert next(e["n"] for e in second if e["role"] == "AXTextArea") == box
    n = {e["label"] or "unnamed": e["n"] for e in second}
    assert n["unnamed"] == next(e["n"] for e in first if not e["label"])  # it stayed where it was
    assert n["Stop"] not in {e["n"] for e in first}  # a new control: a new number


def test_a_dialog_the_task_did_not_ask_for_is_closed_not_worked(tmp_path):
    from freefall.conductor.surfaces.native import REAL_CURSOR

    class Picker(FakeHelper):
        def __init__(self):
            super().__init__()
            self.open = True

        async def call(self, timeout=15, **o):
            if o["op"] == "top":
                return {"ok": True, "wid": 2, "top": 9 if self.open else 2, "w": 100, "h": 50, "title": "Open"}
            if o["op"] == "front":
                self.calls.append(o)
                return {"ok": True, "prev": 77}
            if o["op"] == "key" and o.get("keys") == ["escape"]:
                self.open = False
            return await super().call(timeout, **o)

    h = Picker()
    s = surface(h, tmp_path)
    s.working, s.files_ok = True, False  # "ask ChatGPT ...": no files in it
    notes = []
    s.on_note = notes.append

    async def go():
        await s.start()
        await s.capture_once()
        assert s.dialog is None and not REAL_CURSOR.locked()
        await s.stop()

    run(go())
    keys = [c for c in h.calls if c["op"] == "key"]
    assert keys == [dict(keys[0], keys=["escape"], real=True)] and "did not ask for: closed it" in notes[0]
    assert not [c for c in h.calls if c["op"] in ("mouse", "text")]  # nothing picked in it


def test_only_a_task_about_files_may_work_a_file_dialog():
    from freefall.conductor.scheduler import wants_files

    assert wants_files("Import the three clips shot-1.mp4 ... with the Import button")
    assert wants_files("attach the report and send it")
    assert not wants_files("In the message box, ask: 'Now the same for early math' and send it.")


def test_an_unnamed_control_keeps_its_number_where_it_stays():
    s = NativeSurface("Demo", SessionClock(), helper=FakeHelper(), learned=None)
    a = [
        {"role": "AXTextField", "label": "", "x": 100, "y": 100},
        {"role": "AXTextField", "label": "", "x": 100, "y": 300},
    ]
    s._number(a)
    b = [
        {"role": "AXTextField", "label": "", "x": 104, "y": 302},
        {"role": "AXTextField", "label": "", "x": 98, "y": 101},
    ]
    s._number(b)
    assert {(e["y"] // 100, e["n"]) for e in b} == {(e["y"] // 100, e["n"]) for e in a}
    c = [{"role": "AXTextField", "label": "", "x": 600, "y": 600}]  # far from both: a new number
    s._number(c)
    assert c[0]["n"] not in {e["n"] for e in a}


def test_an_apps_own_sheet_is_worked_even_in_a_task_with_no_files():
    from freefall.conductor.surfaces.native import FILE_PICKER

    assert FILE_PICKER.match("Open") and FILE_PICKER.match("Save As…") and FILE_PICKER.match("Import Media")
    assert not FILE_PICKER.match("Untitled") and not FILE_PICKER.match("New List")


def test_words_in_the_box_itself_count_as_typed():
    """The window's text missed the ChatGPT app's message box, so typing that had worked was done
    again on the real keyboard, and the task failed there (2026-12-21)."""
    from freefall.commands import Command
    from freefall.conductor.surfaces.native import NativeExecutor

    class S:
        scale = 0.5
        value = "Now the same for early  reading and language"

        async def call(self, **o):
            return {"elements": [{"role": "AXTextArea", "x": 400, "y": 900, "w": 700, "h": 40, "value": self.value}]}

    ex = NativeExecutor.__new__(NativeExecutor)
    ex.s = S()
    inside, outside = Command("click", {"x": 300, "y": 460}, ""), Command("click", {"x": 10, "y": 10}, "")
    assert run(ex._box_holds(inside, "Now the same for early reading"))
    assert not run(ex._box_holds(outside, "Now the same for early reading"))
    assert not run(ex._box_holds(inside, "Something else"))


def test_typing_that_lands_nowhere_is_reported_and_nothing_planned_with_it_is_sent(tmp_path, monkeypatch):
    """A click had closed Reminders' open row: six reminders were typed into nothing, each counted
    as done (2026-12-23)."""
    from freefall.conductor.scheduler import FleetBrain
    from freefall.conductor.surfaces import native

    monkeypatch.setattr(native, "TYPED_SHOWS_S", 0.05)
    h = FakeHelper(bg_works=False)
    s = surface(h, tmp_path)
    first, later = object(), object()
    out = {}

    async def go():
        await s.start()
        ex = s.executor
        out["typed"] = await ex.execute(Command("type", {"text": "Reply to Cole"}, ""), first)
        out["same plan"] = await ex.execute(Command("press", {"keys": ["return"]}, ""), first)
        sent = [c["op"] for c in h.calls if c["op"] in ("text", "key")]
        out["sent"] = list(sent)
        h.bg_works = True
        out["next plan"] = await ex.execute(Command("type", {"text": "Reply to Cole"}, ""), later)
        await s.stop()

    run(go())
    assert "changed nothing" in out["typed"].error and "changed nothing" in out["same plan"].error
    assert out["sent"] == ["text"]  # typed once, no stray Return
    assert out["next plan"].error is None
    # The planner is told and tries again; the task is not stopped.
    b = FleetBrain.__new__(FleetBrain)
    assert b._stop_on_refused(Command("type", {"text": "x"}, ""), f"type failed: {native.TYPED_NOWHERE}") is None


def test_a_click_after_lost_typing_lets_the_same_plan_type_again(tmp_path, monkeypatch):
    from freefall.conductor.surfaces import native

    monkeypatch.setattr(native, "TYPED_SHOWS_S", 0.05)
    h = FakeHelper(bg_works=False)
    s = surface(h, tmp_path)
    frame = object()
    out = {}

    async def go():
        await s.start()
        out["lost"] = await s.executor.execute(Command("type", {"text": "a line"}, ""), frame)
        h.bg_works = True
        await s.executor.execute(Command("click", {"x": 10, "y": 10}, ""), frame)
        out["again"] = await s.executor.execute(Command("type", {"text": "a line"}, ""), frame)
        await s.stop()

    run(go())
    assert out["lost"].error and out["again"].error is None


def test_a_list_is_typed_a_line_at_a_time(tmp_path, monkeypatch):
    """Reminders lost the letters typed before Return had made the next row: "Age 2 of 4"."""
    from freefall.conductor.surfaces import native

    monkeypatch.setattr(native, "NEW_ROW_S", 0.0)
    h = FakeHelper()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        await s.executor.execute(Command("type", {"text": "Sponges\nBowl\n\nTowel"}, "type"), None)
        await s.stop()

    run(go())
    assert [c["text"] for c in h.calls if c["op"] == "text"] == ["Sponges\n", "Bowl\n\n", "Towel"]


def test_the_names_on_controls(tmp_path):
    class Voice(FakeHelper):
        async def call(self, timeout=15, **o):
            if o["op"] == "names":
                return {"ok": True, "names": ["Start  Voice", "Message actions", ""]}
            return await super().call(timeout, **o)

    s = surface(Voice(), tmp_path)

    async def go():
        await s.start()
        n = await s.button_names()
        await s.stop()
        return n

    assert run(go()) == {"Start Voice", "Message actions"}
