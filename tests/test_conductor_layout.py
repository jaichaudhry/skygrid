"""Side by side: every window of the fleet on one display, each at a size its app takes."""

import asyncio
import itertools

from freefall.clock import SessionClock
from freefall.conductor.layout import CHROME_MIN, overlap, side_by_side
from freefall.conductor.scheduler import Conductor, ConductorConfig
from freefall.conductor.surfaces.native import Learned, NativeSurface
from freefall.conductor.task import TaskSpec

DISPLAY = (1728, 1117)
# Measured on 2026-12-24: the smallest each app lets its window be.
SIZES = {
    "chat": (480, 600),
    "claude": (600, 400),
    "editor": (1268, 650),
    "todo": (570, 520),
    "notes": (701, 320),
    "web": CHROME_MIN,
    "mail": CHROME_MIN,
    "video": (1100, 640),
}
TURNS = {
    frozenset(p)
    for p in [("editor", "video"), ("editor", "claude"), ("video", "claude"), ("todo", "mail"), ("notes", "chat")]
}


def test_every_window_is_on_the_display_at_a_size_it_takes():
    spots = side_by_side(SIZES, TURNS, size=DISPLAY)
    assert set(spots) == set(SIZES)
    for k, (x, y, w, h) in spots.items():
        assert x >= 0 and y >= 33 and x + w <= 1728 and y + h <= 1117, k
        assert w >= SIZES[k][0] and h >= SIZES[k][1], k


def test_windows_at_work_together_stay_nearly_uncovered():
    spots = side_by_side(SIZES, TURNS, size=DISPLAY)
    for a, b in itertools.combinations(spots, 2):
        if frozenset((a, b)) not in TURNS:
            small = min(spots[a][2] * spots[a][3], spots[b][2] * spots[b][3])
            assert overlap(spots[a], spots[b]) < 0.2 * small, (a, b)


def test_with_room_nothing_overlaps_and_the_room_is_used():
    spots = side_by_side({"a": (500, 400), "b": (500, 400)}, size=(1600, 1000))
    assert overlap(spots["a"], spots["b"]) == 0
    assert sum(w * h for _, _, w, h in spots.values()) == 1600 * (1000 - 33)
    assert side_by_side({}, size=DISPLAY) == {}
    assert side_by_side({"big": (3000, 2000)}, size=DISPLAY)["big"] == (0, 33, 1728, 1084)


def test_windows_take_turns_only_when_one_ends_before_the_other_starts():
    c = Conductor(ConductorConfig(provider=None))
    for d in [
        dict(id="mail"),
        dict(id="todo", after=["mail"]),
        dict(id="chat"),
        {"id": "chat2", "in": "chat"},
        dict(id="early", after=["chat"]),
        dict(id="late", after=["chat2"]),
    ]:
        c.add(
            TaskSpec.from_dict(
                {"goal": "x", "surface": "https://example.com", **d} if "in" not in d else {"goal": "x", **d}
            )
        )
    own = [t for t in c.tasks.values() if t.id not in c._window_of]
    turns = c._turns(own)
    assert frozenset(("mail", "todo")) in turns and frozenset(("chat", "late")) in turns
    assert frozenset(("chat", "early")) not in turns  # chat's second question still runs beside it
    assert frozenset(("mail", "chat")) not in turns


class MovingHelper:
    """A window that stops at 300x250, and the frames it was given."""

    def __init__(self):
        self.frame, self.calls = [10, 40, 900, 700], []

    async def start(self):
        pass

    async def close(self):
        pass

    async def call(self, timeout=15, **o):
        self.calls.append(o)
        if o["op"] == "place":
            self.frame = [o["x"], o["y"], max(300, o["w"]), max(250, o["h"])]
        x, y, w, h = self.frame
        if o["op"] == "capture":
            from test_conductor_native import jpeg

            return {"ok": True, "jpeg": jpeg(9), "w": w, "h": h, "pw": w, "ph": h}
        return {"ok": True, "pid": 1, "wid": o.get("wid", 2), "x": x, "y": y, "w": w, "h": h, "title": "t", "prev": 7}


def test_your_window_goes_back_where_it_was_even_after_the_app_replaced_it(tmp_path):
    h = MovingHelper()
    s = NativeSurface("Demo", SessionClock(), helper=h, learned=Learned(tmp_path / "l.json"))

    async def go():
        await s.start()
        assert await s.smallest() == (300, 250)
        await s.move_to((0, 33, 400, 300))
        assert h.frame == [0, 33, 400, 300] and s.main_pts == (400, 300)
        h.frame = [0, 0, 1700, 1000]  # a new project opens full size
        s._follow(3, {"w": 1700, "h": 1000})
        await s._settle_in()
        assert h.frame == [0, 33, 400, 300]
        await s.stop()

    asyncio.run(go())
    assert h.frame == [10, 40, 900, 700]


def test_without_side_by_side_your_window_is_never_moved(tmp_path):
    h = MovingHelper()
    s = NativeSurface("Demo", SessionClock(), helper=h, learned=Learned(tmp_path / "l.json"))

    async def go():
        await s.start()
        s._follow(3, {"w": 1700, "h": 1000})
        await s._settle_in()
        await s.stop()

    asyncio.run(go())
    assert "place" not in [c["op"] for c in h.calls]


# ---- what the first side-by-side run failed on (2026-12-24)


def test_a_question_with_nobody_there_is_answered_once_with_carry_on():
    from test_conductor import make, spec

    from freefall.brain.loop import RunResult
    from freefall.conductor import task as T

    for trusted, status, runs in ((True, T.DONE, 2), (False, T.FAILED, 1)):
        c, _ = make({"web": 'done "x"\n'})
        s = spec("web")
        s.trusted = trusted
        c.add(s)
        orig, goals = Conductor._brain_for, []

        def brain_for(self, t, orig=orig, goals=goals):
            b = orig(self, t)

            async def run_(goal):
                goals.append(f"{goal} {b.briefing}")
                if len(goals) == 1:
                    return RunResult(status="asked", summary="Should I open the Shopping tab?")
                return RunResult(status="done", summary="- blocks (example.com)")

            b.run = run_
            return b

        c._brain_for = brain_for.__get__(c)
        tasks = asyncio.run(asyncio.wait_for(c.run(), 30))
        assert tasks["web"].status == status and len(goals) == runs
        if trusted:
            assert "Shopping tab?" in goals[1] and "decide yourself" in goals[1]


def test_a_control_that_went_away_is_planned_again_and_ends_nothing(tmp_path):
    from test_conductor_native import FakeHelper, surface

    from freefall.commands import Command
    from freefall.conductor.scheduler import FleetBrain

    h, first, out = FakeHelper(), object(), []
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        out.append(await s.executor.execute(Command("el_press", {"el": 229}, ""), first))
        out.append(await s.executor.execute(Command("type", {"text": "hello"}, ""), first))  # meant for that control
        out.append(await s.executor.execute(Command("type", {"text": "hello"}, ""), object()))
        await s.stop()

    asyncio.run(go())
    assert "no #229" in out[0].error and "no #229" in out[1].error and out[2].error is None
    assert [c["op"] for c in h.calls].count("text") == 1
    b = FleetBrain.__new__(FleetBrain)
    assert b._stop_on_refused(Command("el_press", {"el": 229}, ""), f"el_press failed: {out[0].error}") is None


def test_a_reply_still_being_written_is_no_missing_part_of_a_task_that_only_sends():
    from types import SimpleNamespace

    from freefall.conductor.scheduler import SENT_IS_ALL, FleetBrain

    for waits in (True, False):
        b, seen = FleetBrain.__new__(FleetBrain), []

        async def decide(questions, text, images=None, seen=seen):
            seen.append(text)
            return [SimpleNamespace(choice="incomplete")]

        b.kind, b.goal, b.task, b.waits_after, b.feedback = "app", "ask X and send it", "", waits, []
        b.print, b._decide = lambda *_: None, decide
        assert asyncio.run(b._verify_done_inner("Sent; it is responding.")) == 0.0
        assert (SENT_IS_ALL in seen[0]) is waits


def test_the_windows_that_work_longest_are_the_ones_left_uncovered():
    sizes = {"edit": (1268, 650), "video": (760, 434), "short": (1100, 434), "chat": (480, 600)}
    spots = side_by_side(sizes, work={"edit": 150, "video": 300, "short": 5, "chat": 40}, size=DISPLAY)
    assert overlap(spots["edit"], spots["video"]) == 0
    assert overlap(spots["edit"], spots["short"]) + overlap(spots["video"], spots["short"]) > 0


def test_a_small_window_shows_the_page_at_full_width_and_clicks_land_where_it_is_shown():
    from freefall.conductor.surfaces.cdp import PAGE_WIDTH, CdpSurface

    class Session:
        def __init__(self, inner):
            self.inner, self.calls = inner, []

        async def eval(self, js):
            return self.inner

        async def call(self, method, **kw):
            self.calls.append((method, kw))

    async def go(inner):
        s = CdpSurface("ws://x", SessionClock(), label="x")
        s.session = Session(inner)
        await s.fit()
        await s.executor._mouse("mousePressed", 1000, 500)
        return s, s.session.calls, await s.screen_rect()

    s, calls, rect = asyncio.run(go([10, 80, 600, 343]))
    metrics = dict(calls)["Emulation.setDeviceMetricsOverride"]
    assert metrics["width"] == PAGE_WIDTH and metrics["scale"] == 0.5 and metrics["height"] == 686
    assert (calls[-1][1]["x"], calls[-1][1]["y"]) == (500, 250)
    assert (rect["x"], rect["y"], rect["w"], rect["h"]) == (10, 80, 600, 343)
    s, calls, _ = asyncio.run(go([0, 80, 1400, 900]))  # wide enough: left alone
    assert "Emulation.setDeviceMetricsOverride" not in dict(calls) and calls[-1][1]["x"] == 1000


def test_a_goal_names_the_files_an_earlier_step_made():
    from freefall.conductor.task import fill_goal

    assert (
        fill_goal("import {flow.files}: {flow.output}", {"flow": "ok"}, {"flow": ["/a/b 1.mp4"]})
        == "import /a/b 1.mp4: ok"
    )


def test_the_demo_script_is_valid_and_keeps_windows_working_side_by_side():
    import pathlib
    import tomllib

    c = Conductor(ConductorConfig(provider=None))
    for d in tomllib.loads((pathlib.Path(__file__).parent.parent / "examples/conductor/demo.toml").read_text())["task"]:
        c.add(TaskSpec.from_dict(d))
    c.validate()
    for t in c.tasks.values():  # every {x.output} is one it waits for, so it is filled in
        import re

        for dep in re.findall(r"\{([\w-]+)\.(?:output|files)\}", t.spec.goal):
            assert dep in [*t.spec.after, *t.spec.follows], (t.id, dep)
    assert "flow-2" not in c.tasks["capcut"].spec.after  # editing starts on the first clip


def test_the_front_is_never_handed_to_the_fleets_own_app_or_to_your_chrome(monkeypatch):
    from types import SimpleNamespace

    from freefall.conductor import scheduler

    opened, front = [], {"name": "Notes", "bundle": "com.apple.Notes"}
    monkeypatch.setattr(scheduler, "front_name", lambda: front["name"])
    monkeypatch.setattr(scheduler, "front_bundle", lambda: front["bundle"])
    monkeypatch.setattr(scheduler.subprocess, "run", lambda cmd, **k: opened.append(cmd[-1]))
    c = Conductor(ConductorConfig(provider=None))
    c.add(TaskSpec.from_dict(dict(id="notes", goal="x", surface={"kind": "app", "app": "Notes"})))
    web = c.add(TaskSpec.from_dict(dict(id="web", goal="x", surface="https://example.com")))
    gave = []

    class App:
        async def raise_window(self, give_back=True):
            gave.append(give_back)

    class Session:
        async def call(self, *_a, **_k):
            front.update(name="Google Chrome", bundle="com.google.Chrome")

    c.tasks["notes"].surface = App()
    web.surface = SimpleNamespace(target_id="t", session=Session())

    async def go():
        await c._raise(c.tasks["notes"])  # Notes in front already: the fleet's own
        front.update(name="Mail", bundle="com.apple.mail")
        await c._raise(c.tasks["notes"])
        await c._raise(web)  # over Mail, which gets the keyboard back
        await c._raise(web)  # over Chrome: whose it is can't be told

    asyncio.run(go())
    assert gave == [False, True] and opened == ["com.apple.mail"]


def test_separate_steps_in_one_window_run_even_when_one_before_them_failed():
    from test_conductor import make

    from freefall.conductor import task as T

    c, _ = make({"a": "wait 10\n", "b": 'done "x"\n', "c": 'done "x"\n'}, max_turns=1)
    base = {"goal": "g", "surface": "https://example.com"}
    c.add(T.TaskSpec.from_dict({"id": "a", **base}))
    c.add(T.TaskSpec.from_dict({"id": "b", "goal": "g", "in": "a", "alone": True}))
    c.add(T.TaskSpec.from_dict({"id": "c", "goal": "g", "in": "a"}))
    tasks = asyncio.run(asyncio.wait_for(c.run(), 30))
    assert tasks["a"].status == T.FAILED and tasks["b"].status != T.BLOCKED and tasks["c"].status == T.BLOCKED


def test_long_text_typed_into_a_small_window_counts_though_its_start_scrolled_away():
    from types import SimpleNamespace

    from freefall.conductor.scheduler import FleetBrain

    section = "MUSIC Age 1: Clap, sway and move along to music. Explore sounds using simple instruments."

    async def shows(typed, now, start="", waits=False):
        async def page_text():
            return now

        b = FleetBrain.__new__(FleetBrain)
        b.executor, b.surface = SimpleNamespace(typed=typed), SimpleNamespace(page_text=page_text)
        b.start_text, b.waits_after = start, waits
        return await b._typed_shows()

    note = "Little learners\n" + section.replace(" Age", "\nAge")
    assert asyncio.run(shows([section], note))
    assert not asyncio.run(shows([section], "Little learners"))
    assert not asyncio.run(shows([section], note, start=note))  # it was there before
    assert not asyncio.run(shows([section], note, waits=True))  # typed, maybe not sent
    assert not asyncio.run(shows(["Little Hands"], "Little Hands"))  # a name proves nothing


def test_one_digit_in_a_small_box_is_not_called_lost(tmp_path, monkeypatch):
    from test_conductor_native import FakeHelper, surface

    from freefall.commands import Command
    from freefall.conductor.surfaces import native

    monkeypatch.setattr(native, "TYPED_SHOWS_S", 0.05)
    h, plan = FakeHelper(bg_works=False), object()  # nothing it does shows in the small screenshot
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        one = await s.executor.execute(Command("type", {"text": "7"}, ""), plan)
        two = await s.executor.execute(Command("press", {"keys": ["return"]}, ""), plan)
        await s.stop()
        return one, two

    one, two = asyncio.run(go())
    assert one.error is None and two.error is None and "key" in [c["op"] for c in h.calls]


def test_a_browser_window_keeps_links_in_its_tab_and_its_size_on_a_reconnect():
    from freefall.conductor.surfaces.cdp import ONE_TAB_JS, CdpSurface

    class Session:
        def __init__(self):
            self.calls = []

        async def _call(self, method, timeout, params):
            self.calls.append((method, params))

    s = CdpSurface("ws://x", SessionClock(), label="x")
    s.session, s.metrics = Session(), {"width": 1200, "scale": 0.5}
    asyncio.run(s._setup())
    assert ("Page.addScriptToEvaluateOnNewDocument", {"source": ONE_TAB_JS}) in s.session.calls
    assert s.session.calls[-1] == ("Emulation.setDeviceMetricsOverride", {"width": 1200, "scale": 0.5})


def test_stopping_without_the_answer_is_not_a_finished_search():
    from types import SimpleNamespace

    from test_conductor import make, spec

    from freefall.brain.loop import RunResult
    from freefall.conductor import task as T

    for said, status in (("no_report", T.FAILED), ("report_given", T.DONE)):
        c, _ = make({"web": 'done "x"\n'})
        c.add(spec("web"))
        orig = Conductor._brain_for

        def brain_for(self, t, orig=orig, said=said):
            b = orig(self, t)
            b.kind = "chrome"

            async def run_(goal):
                return RunResult(status="asked", summary="The link never loads, so I'm stopping.")

            async def decide(questions, text, images=None):
                return [SimpleNamespace(choice=said, probability=None)]

            b.run, b._decide = run_, decide
            return b

        c._brain_for = brain_for.__get__(c)
        assert asyncio.run(asyncio.wait_for(c.run(), 30))["web"].status == status


def test_a_change_only_the_picture_shows_is_a_change(tmp_path):
    from test_conductor_native import FakeHelper, surface

    h = FakeHelper()
    s = surface(h, tmp_path)

    async def go():
        await s.start()
        a, same = await s.look_signature(), await s.look_signature()
        text = await s.text_signature()
        h.shade = 120
        b = await s.look_signature()
        assert await s.text_signature() == text  # a waiting reply is judged by its words
        await s.stop()
        return a, same, b

    a, same, b = asyncio.run(go())
    assert a == same and a != b


def test_a_drag_is_judged_by_the_place_it_was_dropped():
    import io

    from PIL import Image, ImageDraw

    from freefall.conductor.surfaces.native import landed

    def shot(*boxes):
        im = Image.new("RGB", (360, 180), (30, 30, 30))
        for b in boxes:
            ImageDraw.Draw(im).rectangle(b, fill=(220, 220, 220))
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()

    size, drop = (1440.0, 720.0), (160.0, 120.0, 200.0, 480.0)  # four points to a pixel
    before = shot()
    assert not landed(before, before, drop, size)
    assert not landed(before, shot((35, 25, 50, 35)), drop, size)  # only the tile lit up
    assert landed(before, shot((48, 116, 90, 122)), drop, size)  # a clip where it was let go
    assert landed(before, shot((100, 10, 300, 80)), drop, size)  # it landed elsewhere, plainly
    assert landed(before, shot((36, 28, 40, 32)), (160.0, 120.0, 190.0, 120.0), size)  # a trim


def test_a_window_over_the_drop_is_brought_under_before_the_drag(tmp_path):
    from test_conductor_native import FakeHelper, surface

    from freefall.commands import Command

    class Covered(FakeHelper):
        over = ["Reminders", "Reminders", ""]  # still there after the front was given back to it

        async def call(self, timeout=15, **o):
            r = await super().call(timeout, **o)
            return {"ok": True, "by": self.over.pop(0)} if o["op"] == "covered" else r

    h = Covered()
    s = surface(h, tmp_path)
    notes = []
    s.executor.note = notes.append

    async def go():
        await s.start()
        await s.executor.execute(Command("drag", {"x1": 10, "y1": 10, "x2": 150, "y2": 80}, "drag"), None)
        await s.stop()

    asyncio.run(go())
    ops = [c["op"] for c in h.calls]
    assert ops.count("front") == 2 and max(i for i, o in enumerate(ops) if o == "front") < ops.index("mouse")
    assert any("Reminders was over the drag" in n for n in notes)


def test_a_turn_on_the_real_cursor_gives_way_to_the_windows_own_dialog():
    from types import SimpleNamespace

    from freefall.conductor.surfaces import native

    async def go():
        s = SimpleNamespace(dialog=None)
        await native.REAL_CURSOR.acquire()  # the dialog's session, just begun
        try:

            async def opens():
                await asyncio.sleep(0.05)
                s.dialog = {"wid": 9}

            opened = asyncio.create_task(opens())
            async with asyncio.timeout(3):
                async with native._real_turn(lambda n: None, s) as mine:
                    assert mine is False and native.REAL_CURSOR.locked()
            await opened
        finally:
            native.REAL_CURSOR.release()
        s.dialog = None
        async with native._real_turn(lambda n: None, s) as mine:
            assert mine is True and native.REAL_CURSOR.locked()
        assert not native.REAL_CURSOR.locked()

    asyncio.run(go())


def test_text_typed_in_full_counts_when_the_app_curled_its_quotes():
    from freefall.conductor.scheduler import plain

    assert plain('other people\'s  feelings -- "play"') == plain("other people\u2019s feelings \u2014 \u201cplay\u201d")
    assert plain("one thing") != plain("another thing")
