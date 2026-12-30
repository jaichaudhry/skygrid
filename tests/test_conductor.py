"""Conductor: many tasks, each with its own planner and surface. Fake
surfaces and the scripted provider: no Chrome, no model, no OS input."""

from __future__ import annotations

import asyncio
import json
import io

import pytest
from PIL import Image

from freefall.act.events import HeldState
from freefall.act.executor import ExecResult
from freefall.capture.ring import FrameRing
from freefall.conductor import task as T
from freefall.conductor.approvals import ApprovalQueue
from freefall.conductor.layout import grid
from freefall.conductor.scheduler import Conductor, ConductorConfig
from freefall.conductor.surfaces.cdp import CdpExecutor
from freefall.commands import Command
from freefall.decide import get_decider
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.safety import KillSwitch
from freefall.types import Frame


def jpeg(shade: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), (shade % 256, 90, 120)).save(buf, "JPEG")
    return buf.getvalue()


class FakeExecutor:
    def __init__(self, surface: "FakeSurface"):
        self.s = surface
        self.held = HeldState()
        self.killswitch = KillSwitch()

    async def execute(self, cmd: Command, frame):
        res = ExecResult(cmd)
        if cmd.verb == "type":
            self.s.text += "\n" + cmd.args["text"]
        if cmd.verb in {"click", "type", "press", "el_press", "el_type"}:
            self.s.ran.append(cmd.raw.strip())
            # The screen changes a moment after the action, as a real one does.
            asyncio.get_running_loop().call_later(0.02, self.s.push)
        res.posted_t = self.s.clock.now()
        res.injected = True
        return res

    def release_all(self):
        return []


class FakeSurface:
    def __init__(self, task: T.Task, clock, text: str = "start page"):
        self.task = task
        self.clock = clock
        self.ring = FrameRing(8)
        self.elements = ElementStore()
        self.executor = FakeExecutor(self)
        self.text = text
        self.ran: list[str] = []
        self.frames = 0
        self.rates: list[float] = []
        self.signature_calls = 0
        self.focused = {"role": "AXTextField", "label": "Search"}
        self.push()

    def push(self):
        self.frames += 1
        self.ring.push(
            Frame(
                jpeg=jpeg(self.frames * 40),
                width=320,
                height=200,
                t=self.clock.now(),
                changed=True,
                diff=50.0,
                label=self.task.id,
            )
        )

    def set_rate(self, fps):
        self.rates.append(fps)

    async def page_text(self):
        return self.text

    async def text_signature(self):
        self.signature_calls += 1
        return str(hash(self.text))

    async def stop(self):
        pass


class CountingProvider(FakeProvider):
    calls = 0

    async def stream(self, *a, **kw):
        type(self).calls += 1
        async for x in super().stream(*a, **kw):
            yield x


def make(scripts: dict[str, str], focus: dict[str, dict] | None = None, **cfg):
    surfaces: dict[str, FakeSurface] = {}
    goals: dict[str, str] = {}

    def provider(t):
        return CountingProvider(script=[scripts[t.id]])

    c = Conductor(
        ConductorConfig(
            provider=provider, decider=get_decider("local"), hold_lock=False, tile=False, poll_s=0.02, **cfg
        ),
        surface_factory=None,
    )

    async def factory(t, bounds):
        surfaces[t.id] = FakeSurface(t, c.clock)
        if focus and t.id in focus:
            surfaces[t.id].focused = focus[t.id]
        return surfaces[t.id]

    c.surface_factory = factory
    c.goals = goals
    return c, surfaces


def spec(i, goal="do it", **kw):
    return T.TaskSpec(id=i, goal=goal, surface={"kind": "chrome", "url": "about:blank"}, **kw)


def run(coro):
    return asyncio.run(coro)


def test_tasks_run_at_the_same_time_on_their_own_surfaces():
    scripts = {i: f'type "{i}-text"\nwait 300\ndone "did {i}"\n' for i in "abc"}
    c, surfaces = make(scripts)
    for i in "abc":
        c.add(spec(i))
    tasks = run(asyncio.wait_for(c.run(), 30))
    assert {t.status for t in tasks.values()} == {T.DONE}
    for i in "abc":
        # Each planner's lines reached only its own surface.
        assert surfaces[i].ran == [f'type "{i}-text"']
        assert tasks[i].summary == f"did {i}"
    # They overlapped: every task started before any ended.
    assert max(t.started for t in tasks.values()) < min(t.ended for t in tasks.values())


def test_dependency_waits_and_receives_upstream_output():
    scripts = {
        "research": 'type "the sky is blue"\ndone "found it"\n',
        "follow": 'type "using it"\ndone "used it"\n',
    }
    c, surfaces = make(scripts)
    c.add(spec("research", output="page-text"))
    c.add(spec("follow", goal="write a note about {research.output}", after=["research"]))
    seen = {}
    orig = Conductor._brain_for

    def brain_for(self, t):
        b = orig(self, t)
        real = b.run

        async def run_(goal):
            seen[t.id] = goal
            return await real(goal)

        b.run = run_
        return b

    c._brain_for = brain_for.__get__(c)
    tasks = run(asyncio.wait_for(c.run(), 30))
    assert tasks["research"].output == "the sky is blue"
    assert "write a note about the sky is blue" in seen["follow"]
    assert tasks["follow"].started >= tasks["research"].ended


def test_a_written_answer_is_what_the_next_task_receives():
    # Gmail wrote its list with answer and closed with one sentence; only the sentence was passed
    # on, and it was added as a reminder (2026-12-23).
    scripts = {
        "mail": 'answer "- Diana: reply\\n- Gap: check the date"\ndone "Reviewed 15 emails; nothing changed."\n',
        "add": 'type "added"\ndone "added them"\n',
    }
    c, surfaces = make(scripts)
    c.add(spec("mail"))
    c.add(spec("add", goal="add each of these: {mail.output}", after=["mail"], trusted=True))
    tasks = run(asyncio.wait_for(c.run(), 30))
    out = tasks["mail"].output
    assert "- Diana: reply" in out and "- Gap: check the date" in out
    assert out.index("- Gap") < out.index("(Closing note: Reviewed 15 emails")
    assert tasks["mail"].summary == "Reviewed 15 emails; nothing changed."
    assert tasks["add"].status == T.DONE


def test_full_report_keeps_the_newest_answers_and_never_repeats_itself():
    from freefall.conductor.scheduler import FleetBrain, full_report

    assert full_report("the capital is Paris", []) == "the capital is Paris"
    assert full_report("- a\n- b", ["- a\n- b"]) == "- a\n- b"
    assert full_report("", ["- a"]) == "- a"
    b = FleetBrain.__new__(FleetBrain)
    b._note_answer("first half")
    b._note_answer("second half")
    assert b.answers == ["first half", "second half"]
    b._answers_closed = True  # a done, refused: the next answer replaces the earlier try
    b._note_answer("corrected")
    assert b.answers == ["corrected"]


def test_failed_upstream_blocks_dependents():
    scripts = {"a": "wait 10\n", "b": 'done "x"\n'}
    c, _ = make(scripts, max_turns=1)
    c.add(spec("a"))
    c.add(spec("b", after=["a"]))
    tasks = run(asyncio.wait_for(c.run(), 30))
    assert tasks["a"].status == T.FAILED
    assert tasks["b"].status == T.BLOCKED
    assert tasks["b"].started is None


def test_an_app_windows_report_with_no_done_check_is_checked_before_it_counts():
    from freefall.brain.loop import RunResult

    c, _ = make({"import": 'done "x"\n', "trim": 'done "y"\n'})
    c.add(spec("import"))
    c.add(spec("trim", after=["import"]))
    orig = Conductor._brain_for
    checked = []

    def brain_for(self, t):
        b = orig(self, t)
        if t.id == "import":
            b.kind = "app"

            async def run_(goal):
                return RunResult(status="asked", summary="The window shown is VS Code. Please bring CapCut into view.")

            async def verify(summary):
                checked.append(summary)
                return 0.02

            b.run, b._verify_done = run_, verify
        return b

    c._brain_for = brain_for.__get__(c)
    tasks = run(asyncio.wait_for(c.run(), 30))
    assert checked and tasks["import"].status == T.FAILED and "far from done" in tasks["import"].error
    assert tasks["trim"].status == T.BLOCKED


def test_a_last_turn_done_the_check_refused_strongly_fails_and_blocks_what_builds_on_it():
    from freefall.brain.loop import RunResult

    c, _ = make({"import": 'done "x"\n', "trim": 'done "y"\n'})
    c.add(spec("import"))
    c.add(spec("trim", after=["import"]))
    orig = Conductor._brain_for

    def brain_for(self, t):
        b = orig(self, t)
        if t.id == "import":
            b.kind = "app"

            async def run_(goal):
                b.last_done_p = 0.03  # "clips not confirmed on the timeline", out of turns
                return RunResult(status="unverified", summary="Stopped at turn limit; clips not confirmed.")

            b.run = run_
        return b

    c._brain_for = brain_for.__get__(c)
    tasks = run(asyncio.wait_for(c.run(), 30))
    assert tasks["import"].status == T.FAILED and "far from done" in tasks["import"].error
    assert tasks["trim"].status == T.BLOCKED


def test_a_long_task_can_have_its_own_time_limit():
    s = T.TaskSpec.from_dict(
        {"id": "flow", "goal": "make a video", "surface": "https://example.com", "max_seconds": 3000}
    )
    assert s.max_seconds == 3000.0
    assert T.TaskSpec.from_dict({"id": "a", "goal": "g", "surface": "https://example.com"}).max_seconds is None


def test_a_step_can_name_the_folder_its_work_lands_in(tmp_path):
    s = T.TaskSpec.from_dict({"id": "export", "goal": "export it", "in": "capcut", "files": str(tmp_path)})
    assert s.files == str(tmp_path) and s.within == "capcut"
    from freefall.conductor.scheduler import FleetBrain

    (tmp_path / "old.mp4").write_bytes(b"x")
    (tmp_path / "sub").mkdir()  # a folder in it is not a file it made
    b = FleetBrain.__new__(FleetBrain)
    b.downloads = tmp_path
    assert b._download_files() == (["old.mp4"], [])
    (tmp_path / "Little Hands Big Learning.mp4").write_bytes(b"x")
    assert b._download_files() == (["Little Hands Big Learning.mp4", "old.mp4"], [])


def test_a_failed_step_of_a_chain_blocks_the_steps_after_it():
    c, _ = make({"import": "wait 10\n", "trim": 'done "y"\n', "export": 'done "z"\n'}, max_turns=1)
    c.add(spec("import"))
    c.add(T.TaskSpec(id="trim", goal="trim it", surface={}, within="import"))
    c.add(T.TaskSpec(id="export", goal="export it", surface={}, within="import"))
    tasks = run(asyncio.wait_for(c.run(), 30))
    assert tasks["import"].status == T.FAILED
    assert tasks["trim"].status == T.BLOCKED and tasks["export"].status == T.BLOCKED


def test_cycles_and_unknown_dependencies_are_refused():
    c, _ = make({})
    c.add(spec("a", after=["b"]))
    c.add(spec("b", after=["a"]))
    with pytest.raises(ValueError, match="loop"):
        c.validate()
    c2, _ = make({})
    c2.add(spec("a", after=["nope"]))
    with pytest.raises(ValueError, match="unknown task"):
        c2.validate()


def test_waiting_for_a_result_makes_no_model_calls(monkeypatch):
    from freefall.conductor import scheduler

    monkeypatch.setattr(scheduler, "SETTLE_NO_ANSWER_S", 2)  # a short answer is taken after this long
    CountingProvider.calls = 0
    c, surfaces = make({"r": 'type "question"\ndone "asked"\n'})
    c.add(spec("r", wait="settle", settle_s=0.15, output="page-text"))

    async def go():
        runner = asyncio.create_task(c.run())
        while "r" not in surfaces or c.tasks["r"].status != T.WAITING:
            assert not runner.done(), c.tasks["r"].log
            await asyncio.sleep(0.01)
        calls = CountingProvider.calls
        for n in range(5):  # the answer streams in
            surfaces["r"].text += f"\npart {n}"
            await asyncio.sleep(0.05)
        await runner
        return calls

    calls_before_wait = run(go())
    t = c.tasks["r"]
    assert t.status == T.DONE
    assert CountingProvider.calls == calls_before_wait  # nothing while waiting
    assert surfaces["r"].signature_calls >= 5
    assert "part 4" in t.output


def test_approval_parks_only_its_own_task():
    q = ApprovalQueue()
    a, b = T.Task(spec("a")), T.Task(spec("b"))
    a.status = b.status = T.RUNNING

    async def go():
        cmd = Command("click", {"x": 1, "y": 1, "button": "left", "count": 1}, "click 1 1")
        waiting = asyncio.create_task(q.confirm_for(a)(cmd, None))
        await asyncio.sleep(0)
        assert a.status == T.NEEDS_APPROVAL and b.status == T.RUNNING
        [item] = q.pending()
        assert item.task_id == "a"
        assert q.answer(item.id, True)
        assert await waiting is True
        assert a.status == T.RUNNING
        assert not q.answer(item.id, False)  # answered once only

        denied = asyncio.create_task(q.confirm_for(b)(cmd, None))
        await asyncio.sleep(0)
        q.cancel_task("b")  # stopping a task denies what it was waiting on
        assert await denied is False

    run(go())


def test_a_line_that_needs_approval_waits_for_you_and_others_go_on():
    # Keyboard focus is on a destructive button: a typed space would press it.
    c, surfaces = make(
        {"pay": 'type "4242 4242"\ndone "typed"\n', "free": 'type "hello"\ndone "ok"\n'},
        focus={"pay": {"role": "AXButton", "title": "Delete account"}},
    )
    c.add(spec("pay"))
    c.add(spec("free"))

    async def go():
        runner = asyncio.create_task(c.run())
        while not c.approvals.pending():
            assert not runner.done(), {t.id: t.log for t in c.tasks.values()}
            await asyncio.sleep(0.01)
        [item] = c.approvals.pending()
        assert item.task_id == "pay" and "4242" in item.line
        assert c.tasks["pay"].status == T.NEEDS_APPROVAL
        while c.tasks["free"].status != T.DONE:  # the other task is not held up
            await asyncio.sleep(0.01)
        assert surfaces["pay"].ran == []  # nothing typed before you answer
        c.approvals.answer(item.id, True)
        await asyncio.wait_for(runner, 30)

    run(go())
    assert c.tasks["pay"].status == T.DONE
    assert surfaces["pay"].ran == ['type "4242 4242"']


def test_helpers():
    assert T.fill_goal("use {x.output}!", {"x": "this"}) == "use this!"
    assert T.new_text("a\nb", "a\nb\nc\n\nd") == "c\nd"
    tiles = grid(10, (1600, 1033))
    assert len(tiles) == 10 and len({t[:2] for t in tiles}) == 10
    assert all(x + w <= 1600 and y + h <= 1033 for x, y, w, h in tiles)
    assert grid(1, (1000, 800))[0] == (0, 33, 1000, 767)
    with pytest.raises(ValueError):
        T.TaskSpec.from_dict({"id": "a", "goal": "g", "surface": "x", "bogus": 1})
    assert T.TaskSpec.from_dict({"id": "a", "goal": "g", "surface": "https://x.test"}).surface["kind"] == "chrome"


def test_only_the_answer_goes_on_to_the_next_step():
    """The Claude app's text as it came on 2026-12-24: the question again, labels, the answer."""
    asked = "Now a list of 6 cheap household supplies parents need for these ideas, one per line. No other text. Ideas:"
    sent = asked + " - Squishy Sponges: squeeze wet sponges. Source: Zero to Three"
    got = "\n".join(
        [
            "Message 1 of 4",
            "Message 3 of 4",
            "You said: Now a list of 6 cheap household supplies parents need for these ideas, one per line.",
            sent,
            "Message 4 of 4",
            "Show message actions",
            "Claude responded: Large kitchen sponges",
            "\u2022 ",
            "Large kitchen sponges",
            "Shallow plastic bowl for water",
            "Age 1: a small towel",
            "3:13 PM",
            "Expand",
            "Start Voice",
        ]
    )
    assert (
        T.answer_only(got, [asked, sent], {"Expand", "Start Voice", "Show message actions"})
        == "Large kitchen sponges\nShallow plastic bowl for water\nAge 1: a small towel"
    )
    # A question of several lines, given back line by line.
    assert (
        T.answer_only(
            "Turn these ideas into a card.\nPop some popcorn\nTitle: Popcorn play",
            ["Turn these ideas into a card. Pop some popcorn"],
        )
        == "Title: Popcorn play"
    )
    # An answer that is not there, or no question known: the text as it came.
    assert T.answer_only("What is a good first book?", ["What is a good first book?"]) == "What is a good first book?"
    assert T.answer_only("Monday: paint\nTuesday: sing", [""]) == "Monday: paint\nTuesday: sing"


def test_an_answer_keeps_a_line_an_earlier_chat_had_word_for_word():
    """Claude still showed an old chat of the same request; CAPTION 1 came out the same and was dropped (2026-12-24)."""
    asked = "Write a story video in 2 beats, with a caption for each one."
    before = "\n".join(
        [asked, "CAPTION 1: Pinching builds finger strength", "CAPTION 2: Old words", "Reply", "Opus 5.6"]
    )
    page = "\n".join(
        [
            asked,
            "BEAT 1: a bead",
            "CAPTION 1: Pinching builds finger strength",
            "BEAT 2: a lace",
            "CAPTION 2: New words",
            "Reply",
            "Opus 5.6",
        ]
    )
    assert (
        T.reply_text(before, page, [asked])
        == "BEAT 1: a bead\nCAPTION 1: Pinching builds finger strength\nBEAT 2: a lace\nCAPTION 2: New words"
    )
    # The question is not on the page: what is new on it, as before.
    assert T.reply_text("a\nb", "a\nb\nc", ["What is a good first book?"]) == "c"


class RecordingSession:
    def __init__(self, center=(50.0, 20.0, False, "input")):
        self.calls: list[tuple[str, dict]] = []
        self.evals: list[str] = []
        self.center = center

    async def call(self, method, timeout=20.0, **params):
        self.calls.append((method, params))
        return {}

    async def eval(self, expr, timeout=20.0):
        self.evals.append(expr)
        return list(self.center) if "scrollIntoView" in expr else True


class FakeCdpSurface:
    def __init__(self):
        from freefall.clock import SessionClock

        self.session = RecordingSession()
        self.scale = 2.0
        self.zoom = 1.0
        self.clock = SessionClock()

    async def navigate(self, url):
        self.session.calls.append(("navigate", {"url": url}))


def test_cdp_executor_maps_lines_to_cdp_input():
    s = FakeCdpSurface()
    ex = CdpExecutor(s)

    async def go():
        r = await ex.execute(Command("click", {"x": 100, "y": 40, "button": "left", "count": 1}, "click"), None)
        assert r.error is None
        pressed = [p for m, p in s.session.calls if p.get("type") == "mousePressed"]
        assert pressed[0]["x"] == 50 and pressed[0]["y"] == 20  # frame px -> CSS px
        s.session.calls.clear()

        await ex.execute(Command("el_type", {"el": 3, "text": "hi"}, "type #3"), None)
        methods = [m for m, _ in s.session.calls]
        assert methods[-1] == "Input.insertText" and "Input.dispatchMouseEvent" in methods
        assert any("data-ff-n" in e for e in s.session.evals)
        s.session.calls.clear()

        await ex.execute(Command("press", {"keys": ["cmd", "a"]}, "press cmd+a"), None)
        down = s.session.calls[0][1]
        assert down["commands"] == ["selectAll"] and down["modifiers"] == 4 and "text" not in down
        s.session.calls.clear()

        await ex.execute(Command("press", {"keys": ["return"]}, "press return"), None)
        assert s.session.calls[0][1]["key"] == "Enter"

        r = await ex.execute(Command("open", {"text": "Slack"}, 'open "Slack"'), None)
        assert r.error and "link" in r.error
        r = await ex.execute(Command("open", {"text": "example.com/x"}, "open"), None)
        assert r.error is None and s.session.calls[-1] == ("navigate", {"url": "example.com/x"})

    run(go())


def test_fleet_file_loads_and_rejects_typos(tmp_path):
    from freefall.conductor.cli import load_fleet

    f = tmp_path / "fleet.toml"
    f.write_text(
        '[[task]]\nid="a"\nsurface="https://x.test"\ngoal="g"\nwait="settle"\n'
        '[[task]]\nid="b"\nsurface="https://y.test"\ngoal="use {a.output}"\nafter=["a"]\n'
    )
    a, b = load_fleet(f)
    assert (a.wait, b.after, b.surface) == ("settle", ["a"], {"kind": "chrome", "url": "https://y.test"})
    f.write_text('[[task]]\nid="a"\nsurface="u"\ngoal="g"\naftr=["x"]\n')
    with pytest.raises(ValueError, match="aftr"):
        load_fleet(f)


def test_status_page_answers_only_local_requests_with_the_token():
    from freefall.conductor.dashboard import Dashboard

    c, _ = make({})
    c.add(spec("a"))
    d = Dashboard(c)
    q = ApprovalQueue()
    c.approvals = q
    local = {"host": "127.0.0.1:8765"}

    async def go():
        cmd = Command("click", {"x": 1, "y": 1, "button": "left", "count": 1}, "click 1 1")
        waiting = asyncio.create_task(q.confirm_for(c.tasks["a"])(cmd, None))
        await asyncio.sleep(0)
        [item] = q.pending()
        assert d.route("GET", "/", {"host": "evil.test"})[0] == 403  # DNS rebinding
        assert d.route("GET", "/", local)[0] == 200
        assert d.token.encode() not in d.route("GET", "/", local)[2]  # the page never gives it away
        assert d.link.endswith(f"#t={d.token}")
        for path in ("/state", "/asking", "/voice/words", "/log/a", "/output/a", "/frame/a.jpg"):
            assert d.route("GET", path, local)[0] == 403, path  # your windows and logs need it too
        mine = {**local, "x-conductor-token": d.token}
        assert json_of(d.route("GET", "/state", mine))["approvals"][0]["id"] == item.id
        assert d.route("POST", f"/approve/{item.id}", local)[0] == 403  # no token
        assert d.route("POST", f"/approve/{item.id}", {**local, "x-conductor-token": "nope"})[0] == 403
        assert d.route("GET", f"/approve/{item.id}", mine)[0] == 404  # GET never changes state
        assert q.pending()  # still waiting
        ok = d.route("POST", f"/approve/{item.id}", {**local, "x-conductor-token": d.token})
        assert ok[0] == 200 and await waiting is True
        assert d.route("POST", "/stop/nope", {**local, "x-conductor-token": d.token})[0] == 404

    run(go())


def json_of(resp):
    import json

    return json.loads(resp[2])


FAKE_CLI = str(__import__("pathlib").Path(__file__).parent / "fixtures" / "fake_cli.py")


@pytest.mark.skipif(__import__("shutil").which("tmux") is None, reason="needs tmux")
@pytest.mark.parametrize("approve", [True, False])
def test_terminal_task_routes_permission_prompts_to_approvals(approve):
    import shlex
    import sys

    c = Conductor(ConductorConfig(provider=None, hold_lock=False, tile=False, poll_s=0.1, show_terminals=False))
    c.add(
        T.TaskSpec(
            id=f"cli-{approve}",
            goal="make the report",
            settle_s=1.0,
            wait_max_s=30,
            surface={"kind": "terminal", "command": f"{shlex.quote(sys.executable)} -u {shlex.quote(FAKE_CLI)}"},
        )
    )

    async def go():
        runner = asyncio.create_task(c.run())
        try:
            async with asyncio.timeout(30):
                while not c.approvals.pending():
                    assert not runner.done()
                    await asyncio.sleep(0.05)
                [item] = c.approvals.pending()
                assert "Do you want to proceed?" in item.line
                c.approvals.answer(item.id, approve)
                await runner
        finally:
            for t in c.tasks.values():
                if t.surface is not None:
                    await t.surface.stop()

    run(go())
    [t] = c.tasks.values()
    assert t.status == T.DONE and t.model_turns == 0
    assert ("Wrote result.txt" if approve else "Cancelled by user") in t.output
    assert t.summary == "Finished: make the report"


@pytest.mark.skipif(__import__("shutil").which("tmux") is None, reason="needs tmux")
def test_answering_in_the_terminal_withdraws_the_approval():
    import shlex
    import sys

    c = Conductor(ConductorConfig(provider=None, hold_lock=False, tile=False, poll_s=0.1, show_terminals=False))
    c.add(
        T.TaskSpec(
            id="cli-self",
            goal="make the report",
            settle_s=1.0,
            wait_max_s=30,
            surface={"kind": "terminal", "command": f"{shlex.quote(sys.executable)} -u {shlex.quote(FAKE_CLI)}"},
        )
    )

    async def go():
        runner = asyncio.create_task(c.run())
        try:
            async with asyncio.timeout(30):
                while not c.approvals.pending():
                    assert not runner.done()
                    await asyncio.sleep(0.05)
                await c.tasks["cli-self"].surface.keys("Enter")  # you, typing in the window
                await runner
        finally:
            for t in c.tasks.values():
                if t.surface is not None:
                    await t.surface.stop()

    run(go())
    t = c.tasks["cli-self"]
    assert t.status == T.DONE and "Wrote result.txt" in t.output
    assert not c.approvals.pending()
    assert any("answered in the terminal window" in ln for ln in t.log)


def test_approve_moves_to_the_yes_option():
    from freefall.clock import SessionClock
    from freefall.conductor.surfaces.terminal import TerminalSurface

    s = TerminalSurface.__new__(TerminalSurface)
    TerminalSurface.__init__(s, "x", "claude", None, SessionClock(), show=False, tmux="/usr/bin/true")
    trust = " Quick safety check: Is this a project you created or one you trust?\n ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel"
    assert s.prompt_in(trust)
    assert s.approve_keys(trust) == ["Down", "Enter"]
    perm = " Do you want to proceed?\n ❯ 1. Yes\n   2. No"
    assert s.approve_keys(perm) == ["Enter"]
    assert s.approve_keys("no menu here") == ["Enter"]
    screen = (
        "❯ make primes\n  Ran 1 shell command\n⏺ The output was 2 3 5 7.\n✻ Cogitated for 3s\n"
        "────────\n❯ \n────────\n  ⏵⏵ auto mode on (shift+tab to cycle)"
    )
    assert s.summary_of(screen) == "The output was 2 3 5 7."
    s.profile.answer = None
    assert s.summary_of(screen) == "✻ Cogitated for 3s"


def test_env_file_loads_only_api_keys(tmp_path, monkeypatch):
    import os

    from freefall.conductor.cli import load_env_keys

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "already-set")
    f = tmp_path / ".env"
    f.write_text(
        "OPENROUTER_API_KEY='sk-or-test'\nexport OPENAI_API_KEY=sk-o\nANTHROPIC_API_KEY=other\nPATH=/evil\n# c\n"
    )
    assert load_env_keys(f) == ["OPENROUTER_API_KEY", "OPENAI_API_KEY"]
    assert os.environ["OPENROUTER_API_KEY"] == "sk-or-test"
    assert os.environ["ANTHROPIC_API_KEY"] == "already-set"
    assert os.environ["PATH"] != "/evil"


def test_cdp_session_reconnects_once_after_a_dropped_connection():
    from websockets.exceptions import ConnectionClosedError

    from freefall.conductor.cdp import CdpSession

    s = CdpSession("ws://unused")
    calls, setups = [], []

    async def _call(method, timeout, params):
        calls.append(method)
        if len(calls) == 1:
            raise ConnectionClosedError(None, None)
        return {"ok": method}

    async def _reconnect():
        setups.append(1)

    s._call = _call
    s._reconnect = _reconnect
    assert run(s.call("Input.insertText", text="x")) == {"ok": "Input.insertText"}
    assert calls == ["Input.insertText", "Input.insertText"] and setups == [1]


def test_trusted_task_types_and_sends_without_asking_but_not_more():
    q = ApprovalQueue()
    t = T.Task(spec("chat", trusted=True))
    confirm = q.confirm_for(t)

    async def go():
        typed = await confirm(Command("type", {"text": "hi there"}, 'type "hi there"'), None)
        sent = await confirm(Command("press", {"keys": ["return"]}, "press return"), None)
        assert typed and sent and not q.pending()
        other = asyncio.create_task(confirm(Command("press", {"keys": ["cmd", "w"]}, "press cmd+w"), None))
        await asyncio.sleep(0)
        assert [a.line for a in q.pending()] == ["press cmd+w"]  # still asks
        q.cancel_task("chat")
        assert await other is False

    run(go())
    assert any("trusted task, not asked" in ln for ln in t.log)


HOOKS_MENU = """  Hooks need review
  7 hooks are new or changed.
  Hooks can run outside the sandbox after you trust them.
› 1. Review hooks
  2. Trust all and continue
  3. Continue without trusting (hooks won't run)
  enter confirm · esc skip"""


def test_a_menu_without_yes_needs_you_to_choose_an_option():
    from freefall.clock import SessionClock
    from freefall.conductor.surfaces.terminal import TerminalSurface

    s = TerminalSurface("x", "codex", None, SessionClock(), show=False, tmux="/usr/bin/true")
    assert s.prompt_in(HOOKS_MENU)
    assert s.menu_options(HOOKS_MENU) == [
        "Review hooks",
        "Trust all and continue",
        "Continue without trusting (hooks won't run)",
    ]
    assert s.option_keys(HOOKS_MENU, 3) == ["Down", "Down", "Enter"]
    assert s.option_keys(HOOKS_MENU, 1) == ["Enter"]

    q = ApprovalQueue()
    t = T.Task(spec("codex"))

    async def go():
        made = []
        ask = asyncio.create_task(q.ask(t, "hooks", "", s.menu_options(HOOKS_MENU), made.append))
        await asyncio.sleep(0)
        [a] = q.pending()
        assert not q.answer(a.id, True)  # a plain approve is refused: choose one
        assert not q.answer(a.id, True, option=9)
        assert q.answer(a.id, True, option=3)
        assert await ask is True and made[0].option == 3

    run(go())


def test_a_cli_at_its_usage_limit_fails_the_task_with_the_reason():
    from freefall.clock import SessionClock
    from freefall.conductor.surfaces.terminal import TerminalSurface

    s = TerminalSurface("x", "codex", None, SessionClock(), show=False, tmux="/usr/bin/true")
    screen = (
        "› make squares\n■ You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase "
        "more credits or try again at Dec 22nd.\n› 1. Switch to gpt-6-luna\n  2. Keep current model\n"
        "  enter select · esc back"
    )
    assert "hit your usage limit" in s.fatal_in(screen)
    assert s.prompt_in(screen)  # the menu is still a prompt
    assert s.fatal_in(HOOKS_MENU) is None


def test_slack_tasks_are_never_trusted_and_watch_is_slack_only():
    c, _ = make({})
    c.add(T.TaskSpec(id="s", goal="reply", surface={"kind": "slack"}, trusted=True))
    with pytest.raises(ValueError, match="cannot be trusted"):
        c.validate()
    c2, _ = make({})
    c2.add(spec("w", wait="watch"))
    with pytest.raises(ValueError, match="for Slack"):
        c2.validate()


def test_spotify_commands_map_to_applescript_and_typos_are_refused():
    from freefall.conductor.surfaces.script import commands, spotify_script

    assert spotify_script("volume 40") == 'tell application "Spotify" to set sound volume to 40'
    assert spotify_script("Volume 250").endswith("set sound volume to 100")
    assert "sound volume + 10" in spotify_script("volume up")
    assert spotify_script("next").endswith("next track")
    assert commands("volume 30; pause") == ["volume 30", "pause"]
    with pytest.raises(ValueError, match="unknown Spotify command"):
        commands("volume 30; delete playlist")
    c, _ = make({})
    c.add(T.TaskSpec(id="sp", goal="volume loud", surface={"kind": "spotify"}))
    with pytest.raises(ValueError):
        c.validate()


def router_tasks():
    out = {}
    for i, surface in {
        "research": {"kind": "chrome", "url": "https://chatgpt.com"},
        "ask-claude": {"kind": "chrome", "url": "https://claude.ai/new"},
        "slack": {"kind": "slack"},
        "music": {"kind": "spotify"},
        "cc": {"kind": "terminal", "command": "/opt/homebrew/bin/claude"},
        "cx": {"kind": "terminal", "command": "/opt/homebrew/bin/codex"},
    }.items():
        out[i] = T.Task(T.TaskSpec(id=i, goal="g", surface=surface))
    return out


def test_router_picks_the_task_or_asks_which_one():
    from freefall.conductor.router import route, spotify_goal

    ts = router_tasks()
    r = route("in the slack one, reply 'on it' to the last message", ts)
    assert (r.task, r.goal) == ("slack", "reply 'on it' to the last message")
    assert route("ask chatgpt for sources", ts).task == "research"
    assert route("tell claude to shorten it", ts).task == "ask-claude"
    assert route("in claude code, run the tests", ts).task == "cc"
    assert route("codex: fix the lint errors", ts).task == "cx"
    assert route("turn the volume down", ts).task == "music"
    assert route("research: add a table", ts).task == "research"  # by task id
    two = route("open a new tab with the docs", {**ts, "web2": T.Task(spec("web2")), "web3": T.Task(spec("web3"))})
    assert two.task is None and set(two.which) == {"research", "ask-claude", "web2", "web3"}  # every Chrome task
    assert route("do something", ts).task is None
    assert spotify_goal("spotify volume 30 then pause") == "volume 30; pause"


def test_say_adds_a_follow_up_in_the_same_window_after_the_task():
    c, surfaces = make({"a": 'type "first"\ndone "one"\n', "a-1": 'type "second"\ndone "two"\n'}, keep_open=True)
    c.add(spec("a"))

    async def go():
        runner = asyncio.create_task(c.run())
        while "a" not in surfaces:
            await asyncio.sleep(0.01)
        t = await c.add_live(T.TaskSpec(id="a-1", goal="again", surface={}), on="a")
        assert t.surface is surfaces["a"] and t.spec.follows == ["a"] and t.spec.after == []
        while c.tasks["a-1"].status != T.DONE:
            await asyncio.sleep(0.02)
        assert not runner.done()  # kept open for more
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())
    assert surfaces["a"].ran == ['type "first"', 'type "second"']  # in order, one window


def test_a_follow_up_runs_after_a_failed_task_in_its_window():
    c, surfaces = make({"a": "wait 10\n", "a-1": 'type "retry"\ndone "ok"\n'}, keep_open=True, max_turns=1)
    c.add(spec("a"))

    async def go():
        runner = asyncio.create_task(c.run())
        while "a" not in surfaces:
            await asyncio.sleep(0.01)
        await c.add_live(T.TaskSpec(id="a-1", goal="again", surface={}), on="a")
        while c.tasks["a-1"].status not in {T.DONE, T.FAILED, T.BLOCKED}:
            await asyncio.sleep(0.02)
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())
    assert c.tasks["a"].status == T.FAILED
    assert c.tasks["a-1"].status == T.DONE  # not blocked by the failure before it


def test_a_closing_report_is_done_but_a_question_is_not():
    c, _ = make({"a": 'say "Sent the question."\n', "b": 'say "Which file do you mean?"\n'})
    c.add(spec("a"))
    c.add(spec("b"))
    run(c.run())
    assert c.tasks["a"].status == T.DONE
    assert c.tasks["b"].status == T.FAILED


class RedrawnSession(RecordingSession):
    """Element 19 was redrawn: its tag is gone, the same box is now element 40."""

    async def eval(self, expr, timeout=20.0):
        self.evals.append(expr)
        if "scrollIntoView" in expr:
            return list(self.center) if expr.rstrip().endswith("(40)") else None
        if "querySelectorAll" in expr:
            return {
                "elements": [
                    {"n": 39, "role": "AXButton", "title": "Send", "x": 900, "y": 500, "w": 30, "h": 30},
                    {"n": 40, "role": "AXTextArea", "placeholder": "Ask ChatGPT", "x": 60, "y": 480, "w": 800, "h": 40},
                ]
            }
        return True


def test_a_redrawn_element_is_found_again_by_role_and_name_only():
    s = FakeCdpSurface()
    s.session = RedrawnSession()
    s.boxes = {19: (460.0, 500.0, "AXTextArea", "Ask ChatGPT"), 7: (10.0, 10.0, "AXButton", "Gone")}
    ex = CdpExecutor(s)

    async def go():
        r = await ex.execute(Command("el_type", {"el": 19, "text": "hi"}, "type #19"), None)
        assert r.error is None and s.session.calls[-1][0] == "Input.insertText"
        r = await ex.execute(Command("el_press", {"el": 7}, "click #7"), None)
        assert r.error and "no longer on the page" in r.error  # nothing else with that name: refused

    run(go())


def test_a_stopped_task_does_not_stop_the_next_one_in_its_window():
    c, surfaces = make({"a": 'type "first"\ndone "one"\n', "a-1": 'type "second"\ndone "two"\n'}, keep_open=True)
    c.add(spec("a"))

    async def go():
        runner = asyncio.create_task(c.run())
        while c.tasks["a"].status != T.DONE:
            await asyncio.sleep(0.02)
        surfaces["a"].executor.killswitch.trigger("a line of task a failed")
        await c.add_live(T.TaskSpec(id="a-1", goal="again", surface={}), on="a")
        while c.tasks["a-1"].status not in {T.DONE, T.FAILED}:
            await asyncio.sleep(0.02)
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())
    assert c.tasks["a-1"].status == T.DONE


def test_a_question_quoted_from_the_goal_is_not_a_question_for_you():
    from freefall.conductor.scheduler import asks_user

    goal = "In the message box, ask: 'In one sentence, what is bloom filters?' and send it."
    assert not asks_user("Sent: In one sentence, what is bloom filters?", goal)
    assert not asks_user("Sent 'In one sentence, what is bloom filters?'", goal)
    assert asks_user("Which chat should I use?", goal)
    assert not asks_user("Message sent.", goal)


def test_an_unsupported_line_is_replanned_not_a_stop():
    from freefall.conductor.scheduler import FleetBrain

    b = FleetBrain.__new__(FleetBrain)
    b.stops_on_refused_line = True
    b.killswitch = KillSwitch()
    b._stop_on_refused(
        Command("hold", {"key": "cmd"}, "hold cmd"),
        "hold failed: holding keys or the mouse is not supported in a browser tab",
    )
    assert not b.killswitch.stopped
    b._stop_on_refused(Command("click", {"x": 1, "y": 1}, "click 1 1"), "click failed: refused")
    assert b.killswitch.stopped


def test_an_app_left_running_is_adopted_and_put_back(monkeypatch):
    from freefall.conductor import electron as E

    monkeypatch.setattr(E, "port_up", lambda port: True)
    seen = []
    monkeypatch.setattr(E, "pids", lambda pattern: seen.append(pattern) or [4242])
    vs = E.ElectronApp("vscode")
    vs.launch()
    assert vs.adopted == 4242 and "--user-data-dir=" in seen[-1]  # never your own VS Code or Slack
    killed = []
    monkeypatch.setattr(E.os, "kill", lambda pid, sig: killed.append(pid))
    vs.quit()
    assert killed == [4242]
    sl = E.ElectronApp("slack")
    sl.launch()
    assert sl.relaunched_slack  # restored to normal Slack when the fleet ends


# --- Open issue 1: the same line, again and again, with no effect -------------------------


def run_blinking(c, surfaces):
    """Run the fleet while every window keeps sending new frames with the same text, as a
    real page does (a blinking text cursor, the 5 s heartbeat). Freefall's own repeat check
    counts a turn as stuck only when no frame arrived, so on real pages it never fired."""

    async def go():
        runner = asyncio.create_task(c.run())
        while not runner.done():
            for s in list(surfaces.values()):
                s.push()
            await asyncio.sleep(0.3)  # a new frame now and then, never a still screen for long
        await runner

    run(go())


def test_a_click_that_does_nothing_is_flagged_then_stops_the_task():
    # Every turn the planner presses the same spot; the page text never changes (a dead button).
    c, surfaces = make({"a": "click 100 40\n"}, max_turns=12)
    c.add(spec("a"))
    run_blinking(c, surfaces)
    t = c.tasks["a"]
    assert t.status == T.FAILED
    assert "did nothing" in t.error  # said why, not just max_turns
    assert surfaces["a"].ran.count("click 100 40") <= 3  # stopped early, not 12 times
    assert any("did nothing" in ln for ln in t.log)  # the planner was told first


def test_the_same_click_that_changes_the_page_each_time_is_fine():
    c, surfaces = make({"a": "click 100 40\n"}, max_turns=5)
    c.add(spec("a"))

    async def go():
        runner = asyncio.create_task(c.run())
        while "a" not in surfaces:
            await asyncio.sleep(0.005)
        s = surfaces["a"]
        real = s.executor.execute

        async def changing(cmd, frame):
            s.text += "\nnext page"  # e.g. "next" on a paged list: each click shows more
            return await real(cmd, frame)

        s.executor.execute = changing
        await runner

    run(go())
    assert "did nothing" not in (c.tasks["a"].error or "")
    assert surfaces["a"].ran.count("click 100 40") == 5  # ran out of turns the normal way


def test_a_different_line_in_between_resets_the_count():
    c, surfaces = make({"a": "click 100 40\nclick 200 40\n"}, max_turns=4)
    c.add(spec("a"))
    run_blinking(c, surfaces)
    assert "did nothing" not in (c.tasks["a"].error or "")


# --- Open issue 2: the Conductor's own memory -----------------------------------------------


@pytest.mark.timeout_s(300)  # 1500 tasks: slow under coverage on a small CI machine
def test_a_long_fleet_does_not_keep_every_task_in_memory():
    import gc
    import tracemalloc

    big = "answer text " * 4000  # ~48 KB of page text per task, like a long ChatGPT chat
    c, surfaces = make({}, keep_open=True)

    def provider(t):
        return CountingProvider(script=['done "ok"\n'])

    c.cfg.provider = provider
    c.add(T.TaskSpec(id="w", goal="g", surface={"kind": "chrome"}, output="page-text"))

    async def go():
        runner = asyncio.create_task(c.run())
        while "w" not in surfaces:
            await asyncio.sleep(0.005)
        surfaces["w"].text = big
        last = "w"

        async def batch(n):
            nonlocal last
            for _ in range(n):
                t = await c.add_live(T.TaskSpec(id=c.new_id("w"), goal="g", surface={}, output="page-text"), on=last)
                while t.status not in {T.DONE, T.FAILED}:
                    await asyncio.sleep(0.001)
                last = t.id

        await batch(900)  # warm up past the tasks kept in full, and past what Freefall loads once
        gc.collect()
        tracemalloc.start()
        before = tracemalloc.take_snapshot()
        await batch(600)
        gc.collect()
        after = tracemalloc.take_snapshot()
        tracemalloc.stop()
        # One block is Python's own table of interned file names, doubling: not kept per task.
        table = [s for s in after.compare_to(before, "lineno") if "pathlib" in str(s.traceback) and s.count_diff <= 1]
        grew = sum(s.size_diff for s in after.compare_to(before, "filename")) - sum(s.size_diff for s in table)
        c.stop()
        await asyncio.wait_for(runner, 20)
        return grew

    grew = run(go())
    assert grew / 600 < 3000, f"{grew / 600:.0f} bytes kept per finished task"
    assert len(c._brains) <= 1  # a finished task's planner is let go
    assert c.tasks["w-1"].compacted and len(c.tasks["w-1"].log) <= 8  # old tasks keep a summary only
    assert len(c._runners) <= c.KEEP_FULL + 2  # finished runners let go too


def test_a_long_run_writes_its_summary_at_most_once_a_second_and_always_the_last(tmp_path):
    from freefall.conductor.runlog import LONG_RUN, RunLog

    def tasks(n):
        return {f"t{i}": T.Task(T.TaskSpec(id=f"t{i}", goal="g", surface={"kind": "chrome"})) for i in range(n)}

    for n, second in ((3, T.DONE), (LONG_RUN + 1, T.PENDING)):  # a normal run writes every change
        log, ts = RunLog(tmp_path / str(n)), tasks(n)
        log.write_summary(ts)
        ts["t0"].status = T.DONE
        log.write_summary(ts)
        assert json.loads((log.dir / "summary.json").read_text())["tasks"]["t0"]["status"] == second
        log.write_summary(ts, final=True)
        assert json.loads((log.dir / "summary.json").read_text())["tasks"]["t0"]["status"] == T.DONE


def test_old_finished_tasks_are_trimmed_recent_and_needed_ones_kept():
    c, _ = make({})
    for i in range(260):
        t = c.add(T.TaskSpec(id=f"t{i}", goal="g", surface={"kind": "chrome"}))
        t.status, t.ended, t.output = T.DONE, 1000.0 + i, "x" * 8000
        t.log[:] = [f"line {n}" for n in range(50)]
    c.add(T.TaskSpec(id="later", goal="use {t3.output}", surface={"kind": "chrome"}, after=["t3"]))
    c._compact()
    assert c.tasks["t0"].compacted and len(c.tasks["t0"].output) <= c.OLD_OUTPUT and len(c.tasks["t0"].log) == 8
    assert not c.tasks["t3"].compacted and len(c.tasks["t3"].output) == 8000  # a waiting task needs it
    assert not c.tasks["t259"].compacted and len(c.tasks["t259"].output) == 8000  # among the newest 200
    assert sum(t.compacted for t in c.tasks.values()) == 59  # 260 - 200 kept - t3


def test_the_same_element_line_matches_although_its_element_details_change():
    from freefall.conductor.stuck import StuckGuard

    class Inner:
        killswitch = KillSwitch()
        ran = 0

        async def execute(self, cmd, frame):
            self.ran += 1
            r = ExecResult(cmd)
            r.injected = True
            return r

    class Page:
        async def text_signature(self):
            return "same page"

    inner = Inner()
    g = StuckGuard(inner, Page())

    async def go():
        out = []
        for turn in range(4):  # the planner's element details differ every turn (table, frame)
            cmd = Command("el_press", {"el": 2, "element": {"role": "AXButton", "table": f"t{turn}"}}, "press #2")
            out.append((await g.execute(cmd, None)).error)
        return out

    errors = run(go())
    assert errors[0] is None and errors[1] is None  # sent twice
    assert errors[2] and "did nothing" in errors[2]  # held back the third time
    assert inner.ran == 2 and inner.killswitch.stopped  # the fourth stops the task


def test_different_lines_that_all_change_nothing_stop_the_task():
    from freefall.conductor.stuck import StuckGuard

    class Inner:
        killswitch = KillSwitch()

        async def execute(self, cmd, frame):
            r = ExecResult(cmd)
            r.injected = True
            return r

    class Page:
        async def text_signature(self):
            return "same page"

    inner = Inner()
    g = StuckGuard(inner, Page(), any_limit=5)
    assert StuckGuard(inner, Page()).any_limit == 8  # the default: a slip (typing that did not land) can recover
    lines = ["press #2", "click 211 92", "press return", "press #2", "click 211 92", "press return"]

    async def go():
        out = []
        for text in lines:
            verb = "press" if text.startswith("press") else "click"
            out.append((await g.execute(Command(verb, {}, text), None)).error)
        return out

    errors = run(go())
    assert all(e is None for e in errors[:5])
    assert errors[5] and "changed nothing" in errors[5] and inner.killswitch.stopped


def test_checking_while_waiting_for_something_is_not_being_stuck():
    from freefall.conductor.stuck import StuckGuard

    class Inner:
        killswitch = KillSwitch()

        async def execute(self, cmd, frame):
            return ExecResult(cmd)

    class Page:
        async def text_signature(self):
            return "still generating"

    inner = Inner()
    g = StuckGuard(inner, Page())

    async def go():
        out = []
        for _ in range(20):  # a video generating: wait, wait, scroll the feed up, look
            for text, verb, args in (
                ("wait 10000", "wait", {"ms": 10000}),
                ("wait 10000", "wait", {"ms": 10000}),
                ("scroll 368 600 0 -600", "scroll", {}),
                ("inspect 0 0 739 700", "inspect", {}),
            ):
                out.append((await g.execute(Command(verb, args, text), None)).error)
        return out

    assert all(e is None for e in run(go())) and not inner.killswitch.stopped
    # A short pause is not waiting for anything: trying the same dead line still counts
    g2 = StuckGuard(Inner(), Page(), any_limit=3)

    async def go2():
        out = []
        for _ in range(4):
            await g2.execute(Command("wait", {"ms": 500}, "wait 500"), None)
            out.append((await g2.execute(Command("click", {}, f"click {len(out)} 9"), None)).error)
        return out

    assert run(go2())[-1]


def test_filling_a_form_is_not_mistaken_for_doing_nothing():
    c, surfaces = make({"a": 'type "a"\ntype "b"\ntype "c"\ntype "d"\ntype "e"\ntype "f"\ntype "g"\ndone "filled"\n'})
    c.add(spec("a"))
    run_blinking(c, surfaces)
    assert c.tasks["a"].status == T.DONE


def test_looking_at_the_same_spot_again_and_again_is_held_back_too():
    from freefall.conductor.stuck import StuckGuard

    class Inner:
        killswitch = KillSwitch()

        async def execute(self, cmd, frame):
            r = ExecResult(cmd)
            r.injected = True
            return r

    class Page:
        async def text_signature(self):
            return "same page"

    g = StuckGuard(Inner(), Page())

    async def go():
        return [(await g.execute(Command("inspect", {}, "inspect 30 110 600 40"), None)).error for _ in range(3)]

    errors = run(go())
    assert errors[:2] == [None, None] and "did nothing" in errors[2]


def test_a_task_that_waits_for_a_reply_tells_the_planner_its_part_ends_at_send():
    seen = {}
    c, _ = make({"a": 'done "sent"\n', "b": 'done "ok"\n'})
    real = c._brain_for

    def spy(t):
        brain = real(t)
        run_ = brain.run

        async def recording(text):
            brain.task = text
            seen[t.id] = brain._planner_task()
            return await run_(text)

        brain.run = recording
        return brain

    c._brain_for = spy
    c.add(T.TaskSpec(id="a", goal="ask it", surface={"kind": "chrome"}, wait="settle", settle_s=0.05))
    c.add(T.TaskSpec(id="b", goal="search", surface={"kind": "chrome"}))
    run(c.run())
    assert "as soon as your text shows in the conversation" in seen["a"]
    assert "shows in the conversation" not in seen["b"]
    assert c.tasks["a"].status == T.DONE  # and no approval asked for plain typing


# --- Issue 4: a correct answer the screenshot does not show ---------------------------------


def test_an_answer_found_in_the_page_text_counts_and_a_copied_or_missing_one_does_not():
    from freefall.conductor.scheduler import grounded

    task = "Search for 'distance from Earth to the Moon' and finish with done and a one-line answer."
    page = "AI Overview\nThe Moon is an average of 384,400 km (238,855 miles) from Earth.\nImages"
    assert grounded("The average distance from Earth to the Moon is about 384,400 km.", task, page)
    assert grounded("It is about 238,855 miles (about 384,400 km).", task, page)
    assert not grounded("It is about 400,000 km.", task, page)  # a number the page does not have
    assert not grounded("Searched for distance from Earth to the Moon.", task, page)  # nothing reported
    mongolia = "Search for 'capital of Mongolia' and finish with done and a one-line answer."
    assert grounded("The capital of Mongolia is Ulaanbaatar.", mongolia, "Ulaanbaatar is the capital")
    assert not grounded("The capital of Mongolia is Ulaanbaatar.", mongolia, "Mongolia - Wikipedia")
    seattle = "Search for 'weather in Seattle tomorrow' and finish with done and a one-line answer."
    shown = "The search for 'weather in Seattle tomorrow' was submitted; results are shown in DuckDuckGo."
    assert not grounded(shown, seattle, "DuckDuckGo weather in Seattle tomorrow 48°F rain")  # the site, not an answer
    chat = "In the message box, ask: 'In one sentence, what is CRDTs?' and send it."
    assert not grounded("Sent 'In one sentence, what is CRDTs?' to ChatGPT.", chat, "CRDTs ...")  # ChatGPT: a name


def test_a_rejected_done_is_accepted_only_when_its_answer_is_on_the_page(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    async def says_no(self, summary, *a):
        return 0.20

    monkeypatch.setattr(Brain, "_verify_done", says_no)

    class Page:
        async def page_text(self):
            return "The Moon is an average of 384,400 km from Earth."

    b = FleetBrain.__new__(FleetBrain)
    b.decider = None
    b.surface, b.task, b.print = Page(), "Search for 'distance from Earth to the Moon'.", lambda m: None
    b.cfg = type("C", (), {"done_threshold": 0.5})()
    assert run(b._verify_done("It is about 384,400 km.")) == 0.5
    assert run(b._verify_done("It is about 500,000 km.")) == 0.20


def test_a_window_with_a_downloads_folder_is_done_by_its_files_not_its_screen(monkeypatch, tmp_path):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    seen = []

    async def judge(self, summary, *a):
        seen.append(summary)
        return 0.9

    monkeypatch.setattr(Brain, "_verify_done", judge)
    b = FleetBrain.__new__(FleetBrain)
    b.surface, b.task, b.print, b.feedback = None, "Make 3 videos and download them.", lambda m: None, []
    b.cfg = type("C", (), {"done_threshold": 0.5, "early_done_threshold": 0.9})()
    b.downloads, b.goal = tmp_path, "Make 3 videos and download them."
    b.downloads_before = set()
    counted = []

    async def decide(questions, text, images=None):
        if questions[0].name == "summary_complete":
            return [type("A", (), {"choice": "complete"})()]
        counted.append(text)
        import re

        n = int(re.search(r"now \((\d+)\)", text).group(1))
        return [type("A", (), {"choice": "all" if n >= 3 else "missing"})()]

    b._decide = decide
    assert run(b._early_done()) is None  # the screen looking done is not enough
    (tmp_path / "shot1.mp4").write_bytes(b"x")
    (tmp_path / "shot2.mp4.crdownload").write_bytes(b"x")
    assert run(b._verify_done("All 3 downloaded.")) == 0.0  # one still coming
    assert "still in progress" in b.feedback[-1] and not seen
    (tmp_path / "shot2.mp4.crdownload").rename(tmp_path / "shot2.mp4")
    assert run(b._verify_done("All 3 downloaded.")) == 0.0  # 2 of 3: asked on its own, not passed
    assert "(2): shot1.mp4, shot2.mp4" in counted[-1] and "missing ones" in b.feedback[-1] and not seen
    (tmp_path / "shot3.mp4").write_bytes(b"x")
    assert run(b._verify_done("All 3 downloaded.")) == 0.9
    assert "download folder now (3)" in seen[-1] and "new since the task started (3)" in seen[-1]

    # The right new files are on the disk: a screen that says nothing about them does not undo that,
    # in a browser either (Flow's second beat, refused seven times at p 0.03 to 0.12, 2026-12-24).
    async def unsure(self, summary, *a):
        return 0.03

    monkeypatch.setattr(Brain, "_verify_done", unsure)
    assert run(b._verify_done("All 3 downloaded.")) == 0.5
    monkeypatch.setattr(Brain, "_verify_done", judge)
    # The check reads what the agent wrote: 4 beats made separately need 4 files, not 1 "joined" one
    from freefall.tasks import TaskStore

    b.tasks, b.note_task_id = TaskStore(), None
    b.tasks.note_for(None, "progress 60% Beat 3 generated")
    run(b._verify_done("Downloaded the clips at 720p"))
    assert "Beat 3 generated" in counted[-1] and "Downloaded the clips" in counted[-1]


# --- Typing that did not land in Google's search box ----------------------------------------


def test_a_line_break_in_typed_text_is_the_return_key():
    s = FakeCdpSurface()
    ex = CdpExecutor(s)
    run(
        ex.execute(
            Command("el_type", {"el": 5, "text": "capital of Mongolia\n"}, 'type #5 "capital of Mongolia\\n"'), None
        )
    )
    sent = [(m, p.get("text"), p.get("type"), p.get("key")) for m, p in s.session.calls if m.startswith("Input.")]
    inserts = [t for m, t, *_ in sent if m == "Input.insertText"]
    assert inserts == ["capital of Mongolia"]  # no "\n" inserted as text
    assert ("Input.dispatchKeyEvent", "\r", "keyDown", "Enter") in [(m, t, ty, k) for m, t, ty, k in sent]


def test_a_text_box_with_suggestions_is_listed_as_a_place_to_type():
    from freefall.conductor.surfaces.cdp import COLLECT_JS

    assert "r === 'combobox' && (t === 'textarea' || e.isContentEditable)) return 'AXTextArea'" in COLLECT_JS


def test_a_sent_question_counts_once_it_shows_outside_the_message_box(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain, asked_text

    goal = "In the message box, ask: 'In one sentence, what is the Rosetta Stone?' and send it."
    q = asked_text(goal)
    assert q == "In one sentence, what is the Rosetta Stone?"
    assert asked_text("ask: 'what's a B-tree?' and send it.") == "what's a B-tree?"

    async def says_no(self, summary, *a):
        return 0.03

    monkeypatch.setattr(Brain, "_verify_done", says_no)

    class Chat:
        posted = "ChatGPT\\nEarlier question"

        async def posted_text(self):
            return self.posted

        async def page_text(self):
            return self.posted + "\\n" + q  # still typed in the box

    page = Chat()
    b = FleetBrain.__new__(FleetBrain)
    b.surface, b.task, b.print = page, goal, lambda m: None
    b.cfg = type("C", (), {"done_threshold": 0.5})()
    b.sent_check = (q, 0)
    assert run(b._verify_done("Sent the message to ChatGPT.")) == 0.03  # only in the box: not sent
    page.posted += "\\n" + q
    assert run(b._verify_done("Sent the message to ChatGPT.")) == 0.5


def test_asking_the_same_question_again_needs_a_new_copy_in_the_conversation(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    async def says_no(self, summary, *a):
        return 0.05

    monkeypatch.setattr(Brain, "_verify_done", says_no)
    q = "In one sentence, what is CRDTs?"

    class Chat:
        async def posted_text(self):
            return f"{q}\\nCRDTs are ..."  # the earlier ask, nothing new

    b = FleetBrain.__new__(FleetBrain)
    b.surface, b.task, b.print = Chat(), f"ask: '{q}' and send it.", lambda m: None
    b.cfg = type("C", (), {"done_threshold": 0.5})()
    b.sent_check = (q, 1)
    assert run(b._verify_done("Sent it.")) == 0.05


def test_a_browser_toolbar_shortcut_is_reported_not_silently_dropped():
    from freefall.conductor.surfaces.cdp import browser_shortcut

    assert browser_shortcut(["cmd", "l"]) and browser_shortcut(["cmd", "t"]) and browser_shortcut(["cmd", "["])
    assert not browser_shortcut(["cmd", "a"])  # select all: the page handles it
    assert not browser_shortcut(["cmd", "left"])  # start of line in a text field
    assert not browser_shortcut(["ctrl", "l"]) and not browser_shortcut(["return"])
    s = FakeCdpSurface()
    r = run(CdpExecutor(s).execute(Command("press", {"keys": ["cmd", "l"]}, "press cmd+l"), None))
    assert "not supported in a browser tab" in r.error and "open <link>" in r.error
    assert not [m for m, _ in s.session.calls if m == "Input.dispatchKeyEvent"]


# --- The same question sent twice -------------------------------------------------------------


def test_a_question_already_in_the_conversation_is_not_typed_again():
    from freefall.conductor.stuck import SentGuard

    q = "In one sentence, what is the Fibonacci heap?"

    class Chat:
        posted = "Earlier"

        async def posted_text(self):
            return self.posted

    class Inner:
        ran = []

        async def execute(self, cmd, frame=None):
            self.ran.append(cmd.as_written)
            return "ran"

    page, inner, notes = Chat(), Inner(), []
    g = SentGuard(inner, page, q, 0, note=notes.append)
    typing = Command("el_type", {"el": 94, "text": q}, f'type #94 "{q}"')
    assert run(g.execute(typing)) == "ran"  # the first time: not sent yet
    page.posted += "\n" + q  # it went out
    r = run(g.execute(typing))
    assert "already shows in the conversation" in r.error and inner.ran == [typing.as_written]
    assert notes and "held back" in notes[0]
    other = Command("type", {"text": "thanks"}, 'type "thanks"')
    assert run(g.execute(other)) == "ran"  # anything else still goes through


def test_the_early_check_ends_a_sent_question_from_the_page_text(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    async def stale(self):
        return 0.08

    monkeypatch.setattr(Brain, "_early_done", stale)
    q = "In one sentence, what is the Fibonacci heap?"

    class Chat:
        posted = "Earlier"

        async def posted_text(self):
            return self.posted

    b = FleetBrain.__new__(FleetBrain)
    b.surface, b.print, b.sent_check = Chat(), lambda m: None, (q, 0)
    assert run(b._early_done()) == 0.08  # not sent yet: the screenshot check decides
    b.surface.posted += "\n" + q
    assert run(b._early_done()) == 1.0


def test_a_refused_resend_is_replanned_not_a_stop():
    from freefall.conductor.scheduler import FleetBrain
    from freefall.conductor.stuck import SENT_AGAIN

    b = FleetBrain.__new__(FleetBrain)
    stopped = []
    b.killswitch = type("K", (), {"trigger": lambda self, why: stopped.append(why)})()
    FleetBrain._stop_on_refused(b, Command("type", {"text": "x"}, 'type "x"'), SENT_AGAIN)
    assert not stopped


# --- On-screen overlay (the Mac app's drawing layer) -----------------------------------------


def test_a_drawing_on_an_element_is_sent_with_its_pixels():
    from freefall.conductor.overlay import element_line

    r = (100, 40, 200, 30)
    assert element_line('box #12 "Send" @s keep', "el_box", r) == 'box 100 40 200 30 "Send" @s keep'
    assert element_line("circle #12", "el_circle", r) == "circle 200 55 104"
    assert element_line('label #12 "here"', "el_label", r) == 'label 200 70 "here"'
    assert element_line('arrow #3 "click"', "el_arrow", r).startswith("arrow 10 0 ")


def test_draw_lines_go_to_the_overlay_and_other_lines_to_the_window():
    from freefall.conductor.overlay import DrawLines

    class FakeOverlay:
        sent = []
        reply = "ok"

        async def call(self, **obj):
            self.sent.append(obj)
            return self.reply

    class Inner:
        ran = []

        async def execute(self, cmd, frame=None):
            self.ran.append(cmd.verb)
            return "ran"

    s = FakeCdpSurface()
    s.rects = {7: (10, 20, 30, 40)}
    ov, inner = FakeOverlay(), Inner()
    d = DrawLines(inner, ov, "web1", s)
    r = run(d.execute(Command("box", {"x": 1, "y": 2, "w": 3, "h": 4}, 'box 1 2 3 4 "hi"')))
    assert r.error is None and ov.sent[-1] == {"op": "draw", "id": "web1", "line": 'box 1 2 3 4 "hi"'}
    r = run(d.execute(Command("el_box", {"el": 7, "element": {"n": 7, "role": "AXButton"}}, 'box #7 "Send"')))
    assert ov.sent[-1]["line"] == 'box 10 20 30 40 "Send"'
    r = run(d.execute(Command("el_box", {"el": 99, "element": {"n": 99}}, "box #99")))
    assert "not on the page now" in r.error
    ov.reply = "error draw_limit: too many"
    r = run(d.execute(Command("box", {}, "box 1 2 3 4")))
    assert r.error.startswith("the drawing was not shown")
    assert run(d.execute(Command("click", {"x": 1, "y": 1}, "click 1 1"))) == "ran" and inner.ran == ["click"]


def test_the_status_strip_shows_the_latest_turn():
    from freefall.conductor.overlay import last_turn, strip_state

    assert last_turn(["12:00 planning", "12:00 turn 1: frame #3", "12:01 cmd 1.1 click", "12:02 turn 4: frame #9"]) == 4
    assert last_turn(["window open"]) == 0
    assert strip_state("waiting", "slack") == "watching" and strip_state("waiting", "chrome") == "waiting"


def test_the_overlay_is_off_without_the_mac_client(monkeypatch, tmp_path):
    from freefall.conductor import overlay

    monkeypatch.setattr(overlay, "BINARIES", (tmp_path / "missing",))
    monkeypatch.delenv("FREEFALL_OVERLAY_CLIENT", raising=False)
    o = overlay.Overlay()
    assert run(o.start()) is False and not o.running and o.send(op="x") is None


def test_a_progress_note_becomes_a_bar_and_stays_a_note():
    from freefall.conductor.overlay import DrawLines, OVERLAY_NOTE, progress_of

    assert progress_of("progress 40% Exporting") == (0.4, "Exporting")
    assert progress_of("Progress 100 - done") == (1.0, "done")
    assert progress_of("progress 250%") == (1.0, "Progress")
    assert progress_of("made progress on it") is None

    class FakeOverlay:
        sent = []

        def send(self, **obj):
            self.sent.append(obj)

    class Inner:
        async def execute(self, cmd, frame=None):
            return "noted"

    ov = FakeOverlay()
    d = DrawLines(Inner(), ov, "vscode", FakeCdpSurface())
    assert (
        run(d.execute(Command("note", {"text": "progress 40% Exporting"}, 'note "progress 40% Exporting"'))) == "noted"
    )
    assert ov.sent == [{"op": "progress", "id": "vscode", "name": "progress", "value": 0.4, "label": "Exporting"}]
    for word in ("send", "sent", "submit", "message", "reply"):
        assert word not in OVERLAY_NOTE.lower()


# --- Slack: ask only at a send; pre-approved people and your own words go through ------------


def test_your_own_message_is_read_from_what_you_said():
    from freefall.conductor.sendpolicy import parse_dictated

    assert parse_dictated("tell robin I'll be 10 minutes late") == {"to": "robin", "text": "I'll be 10 minutes late"}
    assert parse_dictated("in the slack one, message Robin: on it") == {"to": "Robin", "text": "on it"}
    assert parse_dictated('send "lunch at 1?" to robin') == {"to": "robin", "text": "lunch at 1?"}
    assert parse_dictated("send a message to robin saying the demo works") == {"to": "robin", "text": "the demo works"}
    assert parse_dictated("tell robin that the build is green") == {"to": "robin", "text": "the build is green"}
    assert parse_dictated("reply something nice to robin") is None  # the words would be the agent's
    assert parse_dictated("check my unread messages") is None
    assert parse_dictated("tell him hi") is None


def test_which_slack_lines_are_sends():
    from freefall.conductor.sendpolicy import sends

    assert sends(Command("press", {"keys": ["return"]}, "press return")) is True
    assert sends(Command("press", {"keys": ["shift", "return"]}, "press shift+return")) is False  # a new line
    assert sends(Command("type", {"text": "hi\n"}, 'type "hi\\n"')) is True
    assert sends(Command("type", {"text": "hi"}, 'type "hi"')) is False
    assert sends(Command("click", {"x": 1, "y": 1}, "click 1 1")) is None  # depends on what it is on
    assert sends(Command("scroll", {"x": 1, "y": 1, "dx": 0, "dy": 5}, "scroll 1 1 0 5")) is False


class FakeSlack:
    def __init__(self, title="Robin (DM) - Acme - Slack", box_label="Message to Robin", box_text="", at=""):
        self.info = {"title": title, "box_label": box_label, "box_text": box_text}
        self.at = at
        self.scale = 1.0
        self.boxes = {}
        outer = self

        class S:
            async def eval(self, js):
                return outer.at if "elementFromPoint" in js else outer.info

        self.session = S()


def test_a_slack_send_asks_unless_pre_approved_or_your_own_words():
    from freefall.conductor.sendpolicy import decide

    ret = Command("press", {"keys": ["return"]}, "press return")
    ok = {"robin"}
    # Not a send: no question.
    assert run(decide(Command("type", {"text": "draft"}, 'type "draft"'), FakeSlack(), None, set()))[0] is True
    assert run(decide(Command("click", {"x": 5, "y": 5}, "click 5 5"), FakeSlack(at="Robin"), None, ok))[0] is True
    # Clicks that reach people ask, even with no send.
    go, why = run(decide(Command("click", {"x": 5, "y": 5}, "click 5 5"), FakeSlack(at="Start a huddle"), None, ok))
    assert go is False and "huddle" in why
    # A send: asks by default, goes to a pre-approved DM.
    assert run(decide(ret, FakeSlack(box_text="hi"), None, set()))[0] is False
    go, why = run(decide(ret, FakeSlack(box_text="hi"), None, ok))
    assert go is True and "pre-approved" in why
    assert run(decide(Command("click", {"x": 5, "y": 5}, "click 5 5"), FakeSlack(at="Send now"), None, ok))[0] is True
    # A channel with the same name is not the DM you approved.
    assert run(decide(ret, FakeSlack(title="robin - Acme - Slack", box_label="Message to robin"), None, ok))[0] is False
    # Slack must clearly show the conversation: title and message box agree.
    assert run(decide(ret, FakeSlack(box_label="Message to Dave"), None, ok))[0] is False
    # Your own words, to the person you named.
    mine = {"to": "dave", "text": "on it"}
    dave = dict(title="Dave (DM) - Acme - Slack", box_label="Message to Dave")
    assert run(decide(ret, FakeSlack(box_text="On it.", **dave), mine, set()))[0] is True
    assert run(decide(ret, FakeSlack(box_text="on it, will do", **dave), mine, set()))[0] is False  # other words
    assert run(decide(ret, FakeSlack(box_text="on it"), mine, set()))[0] is False  # someone else
    typed = Command("el_type", {"el": 3, "element": {"n": 3}, "text": "on it\n"}, 'type #3 "on it\\n"')
    assert run(decide(typed, FakeSlack(**dave), mine, set()))[0] is True


def test_pre_approved_names_come_from_the_flag_and_the_file(tmp_path):
    from freefall.conductor.sendpolicy import load_send_ok

    f = tmp_path / "ok.txt"
    f.write_text("# people whose DMs need no approval\n@Robin\n\n")
    assert load_send_ok(["Dave "], path=f) == {"robin", "dave"}
    assert load_send_ok([], path=tmp_path / "missing.txt") == set()


def test_a_longer_name_needs_a_colon():
    from freefall.conductor.sendpolicy import parse_dictated

    assert parse_dictated("message Dave Smith: see you at 3") == {"to": "Dave Smith", "text": "see you at 3"}


def test_the_status_page_serves_a_tasks_whole_log():
    from freefall.conductor.dashboard import Dashboard

    c, _ = make({})
    c.add(spec("a"))
    for i in range(20):
        c.tasks["a"].note(f"line {i}")
    d = Dashboard.__new__(Dashboard)
    d.c, d.token = c, "x"
    status, _, body = d.route("GET", "/log/a", {"host": "127.0.0.1:8765", "x-conductor-token": "x"})
    assert status == 200 and body.decode().count("line ") == 20
    assert d.route("GET", "/log/nope", {"host": "127.0.0.1:8765", "x-conductor-token": "x"})[0] == 404
    assert d.route("GET", "/log/a", {"host": "evil.example:8765", "x-conductor-token": "x"})[0] == 403


def test_a_slack_message_still_in_the_box_is_not_done(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain
    from freefall.conductor.sendpolicy import wants_send

    assert wants_send("tell robin I'll be late") and wants_send("open the DM with robin and send a note")
    assert not wants_send("watch") and not wants_send("draft a reply to robin but don't send it")
    assert not wants_send("open the DM with robin and scroll up")

    async def looks_done(self, *a):
        return 0.9

    monkeypatch.setattr(Brain, "_early_done", looks_done)
    monkeypatch.setattr(Brain, "_verify_done", looks_done)
    slack = FakeSlack(box_text="Hi Robin! This is a test")
    b = FleetBrain.__new__(FleetBrain)
    b.surface, b.print, b.feedback, b.kind = slack, lambda m: None, [], "slack"
    b.goal = "open the DM with robin and send a note"
    b.task = b.goal + "\n\n(... Never send a message unless the goal says to; a send may ask the user first.)"
    b.cfg = type("C", (), {"done_threshold": 0.5})()
    assert run(b._early_done()) == 0.0 and run(b._verify_done("Sent it.")) == 0.0
    assert "still in the message box" in b.feedback[-1]
    slack.info["box_text"] = ""  # it went out
    assert run(b._early_done()) == 0.9
    b.goal = "draft a reply to robin but don't send it"
    slack.info["box_text"] = "a draft"
    assert run(b._early_done()) == 0.9  # a draft is meant to stay


def test_a_follow_up_given_while_its_window_opens_waits_for_it():
    c, surfaces = make({"a": 'done "ok"\n', "a-1": 'done "ok too"\n'})
    c.cfg.keep_open = True
    c.add(spec("a"))
    real = c.surface_factory

    async def slow(t, bounds):
        await asyncio.sleep(0.5)  # Slack relaunching
        return await real(t, bounds)

    c.surface_factory = slow

    async def go():
        r = asyncio.create_task(c.run())
        await asyncio.sleep(0.05)
        assert c.tasks["a"].surface is None  # still opening
        f = await c.add_live(spec("a-1"), on="a")
        while c.tasks[f.id].status not in T.FINAL:
            await asyncio.sleep(0.05)
        c.stop()
        await r
        return f.id

    fid = run(go())
    assert c.tasks[fid].status == T.DONE and c.tasks[fid].surface is c.tasks["a"].surface


def test_clicking_an_element_in_slack_is_judged_by_its_name():
    from freefall.conductor.sendpolicy import decide

    slack = FakeSlack(box_text="hi")
    slack.boxes = {
        12: (10, 10, "AXButton", "Send now"),
        13: (10, 10, "AXButton", "Start a huddle"),
        14: (10, 10, "AXLink", "Robin"),
    }

    def press(n):
        return Command("el_press", {"el": n, "element": {"n": n}}, f"click #{n}")

    assert run(decide(press(12), slack, None, {"robin"}))[0] is True  # a send, pre-approved DM
    assert run(decide(press(12), slack, None, set()))[0] is False  # a send: asks
    assert run(decide(press(13), slack, None, {"robin"}))[0] is False  # a huddle reaches people
    assert run(decide(press(14), slack, None, set(), to="robin"))[0] is True  # the conversation you named
    assert run(decide(press(14), slack, None, set()))[0] is False  # one nobody named: asks


def test_a_drawing_that_fails_never_ends_the_task():
    from freefall.conductor.overlay import DrawLines

    class Broken:
        async def call(self, **obj):
            raise RuntimeError("overlay gone")

    d = DrawLines(None, Broken(), "slack", FakeCdpSurface())
    r = run(d.execute(Command("box", {}, "box 1 2 3 4")))
    assert "not shown" in r.error


def test_a_slack_message_the_agent_worded_is_sent_once():
    from freefall.conductor.stuck import TypedSentGuard

    class Chat:
        posted = "Robin: earlier"

        async def posted_text(self):
            return self.posted

    class Inner:
        ran = []

        async def execute(self, cmd, frame=None):
            self.ran.append(cmd.as_written)
            return "ran"

    page, inner = Chat(), Inner()
    g = TypedSentGuard(inner, page)
    msg = "Hey! This is Conductor test 3, an automated test. Please ignore."
    typing = Command("el_type", {"el": 114, "text": msg}, f'type #114 "{msg}"')
    assert run(g.execute(typing)) == "ran" and run(g.sent()) is False  # only in the box
    page.posted += "\nJai: " + msg  # Return went out
    assert run(g.sent()) is True
    r = run(g.execute(typing))
    assert "already shows in the conversation" in r.error and len(inner.ran) == 1
    other = "A different message to the same person"
    assert run(g.execute(Command("type", {"text": other}, f'type "{other}"'))) == "ran"


# --- Step 3: what you say, turned into one action --------------------------------------------


def _fleet(**kinds):
    """id -> TaskSpec surface; tasks as the router sees them."""
    out = {}
    for i, sf in kinds.items():
        out[i] = T.Task(T.TaskSpec(id=i, goal="g", surface=sf))
        out[i].status = T.RUNNING
    return out


FLEET = dict(
    chatgpt={"kind": "chrome", "url": "https://chatgpt.com"},
    claude={"kind": "chrome", "url": "https://claude.ai/new"},
    slack={"kind": "slack"},
    spotify={"kind": "spotify"},
    cc1={"kind": "terminal", "command": "claude"},
)


class _Ask:
    def __init__(self, i, task="slack-3", line="press return"):
        self.id, self.task_id, self.line = i, task, line


def test_spoken_commands_go_to_the_right_window():
    from freefall.conductor.spoken import plan

    tasks = _fleet(**FLEET)
    a = plan("tell robin I'm running late.", tasks, [])
    assert (a.kind, a.on, a.extra["dictated"]) == ("follow", "slack", {"to": "robin", "text": "I'm running late"})
    a = plan("Ask ChatGPT why the sky is blue?", tasks, [])
    assert (a.kind, a.on) == (
        "follow",
        "chatgpt",
    ) and a.goal == "In the message box, ask: 'why the sky is blue' and send it."
    assert a.extra == {"wait": "settle", "output": "page-text", "trusted": True, "limited": True, "may": ["send"]}
    assert plan("ask claude what a tide pool is", tasks, []).on == "claude"
    assert plan("ask Claude Code to run the tests", tasks, []).on == "cc1"  # not the claude.ai window
    a = plan("spotify volume 30", tasks, [])
    assert (a.on, a.goal) == ("spotify", "volume 30")
    a = plan("search for flights to Tokyo", tasks, [])
    assert a.kind == "new" and a.surface["kind"] == "chrome" and a.goal == "search for flights to Tokyo"
    assert a.extra == {"trusted": True, "limited": True, "may": []}


def test_asking_a_chat_with_no_window_open_opens_one():
    from freefall.conductor.spoken import plan

    a = plan("ask chatgpt what is a fjord", _fleet(slack={"kind": "slack"}), [])
    assert a.kind == "new" and a.surface == {"kind": "chrome", "url": "https://chatgpt.com"}


def test_yes_and_no_answer_the_question_waiting():
    from freefall.conductor.spoken import plan

    tasks = _fleet(**FLEET)
    assert plan("yes", tasks, []).kind == "none"  # nothing waiting
    a = plan("Send it.", tasks, [_Ask(4)])
    assert (a.kind, a.approval, a.yes) == ("answer", 4, True)
    assert (plan("no", tasks, [_Ask(4)]).yes, plan("no", tasks, [_Ask(4)]).kind) == (False, "answer")
    two = [_Ask(4), _Ask(5)]
    assert plan("yes", tasks, two).kind == "none"  # which one?
    a = plan("approve five", tasks, two)
    assert (a.kind, a.approval) == ("answer", 5)
    assert plan("approve 9", tasks, two).kind == "none"


def test_stop_stops_running_work_but_not_a_watch():
    from freefall.conductor.spoken import plan

    tasks = _fleet(**FLEET)
    tasks["slack"].spec.wait = "watch"
    a = plan("stop", tasks, [])
    assert a.kind == "stop" and "slack" not in a.stop and "chatgpt" in a.stop
    a = plan("stop the chatgpt one", tasks, [])
    assert (a.kind, a.stop) == ("stop", ["chatgpt"])
    a = plan("stop the music", tasks, [])  # pauses rather than ending the Spotify window
    assert (a.kind, a.on, a.goal) == ("follow", "spotify", "pause")


def test_a_follow_up_is_in_its_base_window_not_a_window_of_its_own():
    from freefall.conductor.spoken import plan

    tasks = _fleet(**FLEET)
    tasks["chatgpt-7"] = T.Task(
        T.TaskSpec(id="chatgpt-7", goal="g", surface={"kind": "chrome", "url": "https://chatgpt.com"})
    )
    a = plan("ask chatgpt about tides", tasks, [], window_of={"chatgpt-7": "chatgpt"})
    assert a.on == "chatgpt"  # not "which one: chatgpt, chatgpt-7?"


def test_typed_say_is_unchanged_it_never_opens_a_window_by_itself():
    from freefall.conductor.spoken import plan

    a = plan("search for flights to Tokyo", _fleet(**FLEET), [], spoken=False)
    assert a.kind == "none"
    assert plan("yes", _fleet(**FLEET), [_Ask(4)], spoken=False).kind != "answer"


def test_saying_runs_in_the_live_fleet_and_shows_the_result():
    from freefall.conductor.spoken import handle

    c, surfaces = make({"chatgpt": "wait 10\n", "chatgpt-1": 'done "blue light scatters"\n'}, keep_open=True)
    c.add(T.TaskSpec(id="chatgpt", goal="watch", surface={"kind": "chrome", "url": "https://chatgpt.com"}))
    sent = []

    class Ov:
        running = True

        def send(self, **obj):
            sent.append(obj)

        async def close(self):
            pass

    async def go():
        runner = asyncio.create_task(c.run())
        while "chatgpt" not in surfaces:
            await asyncio.sleep(0.01)
        c.overlay = Ov()
        out = await handle(c, "ask chatgpt why is the sky blue", spoken=True)
        assert out["ok"] and out["on"] == "chatgpt" and out["reply"].startswith("→ chatgpt")
        t = c.tasks[out["task"]]
        assert t.spec.spoken and t.spec.wait == "settle" and t.spec.trusted
        c.voice_state("result", out["reply"])
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())
    assert sent == []  # nothing on screen by default: the Freefall app shows the reply
    assert c.snapshot()["voice"] == {**c.voice, "state": "result", "text": "→ chatgpt: why is the sky blue"}


def test_a_spoken_slack_message_is_never_trusted():
    from freefall.conductor.spoken import handle

    c, surfaces = make({"slack": "wait 10\n", "slack-1": "wait 10\n"}, keep_open=True)
    c.add(T.TaskSpec(id="slack", goal="watch", surface={"kind": "slack"}))

    async def go():
        runner = asyncio.create_task(c.run())
        while "slack" not in surfaces:
            assert not runner.done(), runner.exception()
            await asyncio.sleep(0.01)
        out = await handle(c, "tell robin see you at 5", spoken=True, trusted=True)  # asked for, refused
        t = c.tasks[out["task"]]
        assert t.spec.trusted is False and t.spec.dictated == {"to": "robin", "text": "see you at 5"}
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())


def test_toast_text_says_what_a_spoken_task_found():
    from freefall.conductor.scheduler import toast_text

    t = T.Task(T.TaskSpec(id="a", goal="g", surface={}))
    t.status, t.summary = T.DONE, "Sent a note to Robin."
    assert toast_text(t) == "Sent a note to Robin."
    t.summary = "verified complete by step_done (p=0.90) without another planner turn"
    assert toast_text(t) == "Done"
    t.status, t.error = T.FAILED, "ran out of turns"
    assert toast_text(t) == "failed: ran out of turns"


def test_voice_endpoint_needs_the_token_and_a_known_state():
    from freefall.conductor.dashboard import Dashboard

    c, _ = make({})
    d = Dashboard(c, port=0)
    d.token = "t"
    h = {"host": "127.0.0.1:1", "x-conductor-token": "t"}
    assert d.voice(h, b'{"state": "listening", "text": "tell bu"}')[0] == 200
    assert c.voice["state"] == "listening" and c.voice["text"] == "tell bu"
    assert d.voice({**h, "x-conductor-token": "x"}, b'{"state": "idle"}')[0] == 403
    assert d.voice(h, b'{"state": "shout"}')[0] == 400
    import json

    words = json.loads(d.route("GET", "/voice/words", h)[2])["words"]
    assert "ChatGPT" in words


def test_nothing_is_drawn_unless_you_ask():
    from freefall.conductor.overlay import asks_to_draw

    assert not asks_to_draw("ask: 'what is a fjord' and send it")
    assert not asks_to_draw("Search for 'capital of Mongolia' and finish with done")
    assert asks_to_draw("edit the video and show me a progress bar")
    assert asks_to_draw("draw a box around the answer")
    assert asks_to_draw("highlight the export button")
    assert ConductorConfig(provider=None).strips is False


def test_several_commands_in_one_breath_are_split_but_a_message_stays_whole():
    from freefall.conductor.spoken import split_commands

    assert split_commands(
        "Ask ChatGPT what a fjord is in one sentence. Spotify volume 30. "
        "Tell robin voice test from the Conductor, please ignore."
    ) == [
        "Ask ChatGPT what a fjord is in one sentence.",
        "Spotify volume 30.",
        "Tell robin voice test from the Conductor, please ignore.",
    ]
    assert split_commands("tell robin I'm late. See you soon.") == ["tell robin I'm late. See you soon."]
    assert split_commands("Spotify pause. And then ask Claude what time it is in Tokyo?") == [
        "Spotify pause.",
        "ask Claude what time it is in Tokyo?",
    ]
    assert split_commands("spotify volume 30") == ["spotify volume 30"]


def test_commands_said_with_no_full_stops_are_split_where_each_starts():
    from freefall.conductor.spoken import split_commands

    heard = (
        "Ask ChatGPT what a feud is in one sentence Spotify volume 50 tell robin voice test "
        "from conductor please ignore"
    )  # Apple's on-device speech, live (no punctuation)
    assert split_commands(heard, {"robin"}) == [
        "Ask ChatGPT what a feud is in one sentence",
        "Spotify volume 50",
        "tell robin voice test from conductor please ignore",
    ]
    # A message keeps every word, even ones that look like commands.
    assert split_commands("tell robin ask chatgpt later spotify volume 10 is too low", {"robin"}) == [
        "tell robin ask chatgpt later spotify volume 10 is too low"
    ]
    # A word is not a command: "ask ChatGPT what Spotify is" stays whole.
    assert split_commands("ask ChatGPT what Spotify is", {"robin"}) == ["ask ChatGPT what Spotify is"]
    # Someone not pre-approved is not a split point.
    assert split_commands("ask claude how to tell dave hello", {"robin"}) == ["ask claude how to tell dave hello"]


# --- Live mode with Claude: an always-open mic, so each sentence is judged first ---------------


def test_livemind_reads_claudes_json_and_treats_anything_else_as_not_for_us():
    from freefall.conductor.livemind import parse

    m = parse(
        'Sure: {"to_me": true, "commands": ["spotify volume 30", "ask ChatGPT what a fjord is"], "reply": "On it"}'
    )
    assert m.to_me and m.commands == ["spotify volume 30", "ask ChatGPT what a fjord is"] and m.reply == "On it"
    assert parse("I think so").to_me is False
    assert parse('{"to_me": false}').commands == []
    assert len(parse('{"to_me": true, "commands": ["a","b","c","d","e","f"]}').commands) == 4


def _live_fleet():
    # Fake windows only: a Spotify task would drive the real Spotify.
    c, surfaces = make({"slack": "wait 10\n", "chatgpt": "wait 10\n"}, keep_open=True)
    c.add(T.TaskSpec(id="slack", goal="watch", surface={"kind": "slack"}))
    c.add(T.TaskSpec(id="chatgpt", goal="look", surface={"kind": "chrome", "url": "https://chatgpt.com"}))
    return c, surfaces


def test_live_mode_ignores_what_was_not_said_to_it_and_runs_what_was():
    from freefall.conductor.dashboard import Dashboard
    from freefall.conductor.livemind import Mind

    c, surfaces = _live_fleet()
    seen = []

    async def mind(said, windows, waiting, cfg, earlier=None):
        seen.append((said, windows))
        if "dinner" in said:
            return Mind(False)
        return Mind(True, ["ask ChatGPT what a fjord is", "tell robin running late"], "")

    c.live_mind = mind
    d = Dashboard(c, port=0)

    async def go():
        runner = asyncio.create_task(c.run())
        while len(surfaces) < 2:
            assert not runner.done(), runner.exception()
            await asyncio.sleep(0.01)
        out = await d.live("what do you want for dinner")
        assert out["ignored"] and len(c.tasks) == 2  # nothing ran
        out = await d.live("ask chatgpt what a fjord is and tell robin I'm running late")
        assert out["ok"] and len(out["parts"]) == 2
        slack = c.tasks[out["parts"][1]["task"]]
        assert slack.spec.live and not slack.spec.trusted  # live: a Slack send asks
        assert c.tasks[out["parts"][0]["task"]].spec.goal == "In the message box, ask: 'what a fjord is' and send it."
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())
    assert "slack (slack)" in seen[0][1] and "chatgpt (chrome https://chatgpt.com)" in seen[0][1]


def test_live_stop_needs_no_model():
    from freefall.conductor.dashboard import Dashboard

    c, surfaces = _live_fleet()

    async def mind(*a):
        raise AssertionError("stop must not wait for a model")

    c.live_mind = mind
    d = Dashboard(c, port=0)

    async def go():
        runner = asyncio.create_task(c.run())
        while len(surfaces) < 2:
            await asyncio.sleep(0.01)
        out = await d.live("Stop.")
        assert out["reply"].startswith(("Stopped", "Nothing is running"))
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())


def test_live_an_instruction_cut_off_by_a_pause_is_finished_by_the_next_sentence():
    from freefall.conductor.dashboard import Dashboard
    from freefall.conductor.livemind import Mind

    c, surfaces = _live_fleet()
    seen = []

    async def mind(said, windows, waiting, cfg, earlier=None):
        seen.append((said, list(earlier or [])))
        if said.endswith("saying"):
            return Mind(True, incomplete=True)
        return Mind(True, ["tell robin Hey, what's up?"], "")

    c.live_mind = mind
    d = Dashboard(c, port=0)

    async def go():
        runner = asyncio.create_task(c.run())
        while len(surfaces) < 2:
            await asyncio.sleep(0.01)
        assert (await d.live("Send a message on Slack to robin saying"))["waiting"]
        out = await d.live("Hey, what's up?")
        assert out["ok"] and out["parts"][0]["on"] == "slack"
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(go())
    assert seen[1][0] == "Send a message on Slack to robin saying Hey, what's up?"
    assert seen[1][1] == ["Send a message on Slack to robin saying"]  # and what came before, for context


def test_a_spoken_slack_message_is_an_explicit_send_and_its_words_still_match():
    from freefall.conductor.sendpolicy import norm_text
    from freefall.conductor.spoken import plan

    a = plan("tell robin I'm running late", _fleet(**FLEET), [])
    assert a.goal == "Open the Slack DM with robin and send this message: 'I’m running late'"
    assert norm_text("I’m running late.") == norm_text(a.extra["dictated"]["text"])


def test_live_mode_asks_before_every_slack_send_even_to_someone_pre_approved():
    from freefall.conductor.sendpolicy import decide

    slack = FakeSlack(box_text="Conductor live test")
    send = Command("press", {"keys": ["return"]}, "press return")
    assert run(decide(send, slack, None, {"robin"}))[0] is True  # push to talk: pre-approved goes
    assert run(decide(send, slack, None, set()))[0] is False  # live passes no pre-approved people: asks


def test_send_it_or_send_the_slack_message_answers_the_question_waiting():
    from freefall.conductor.spoken import plan

    for said in ["Send it", "send the Slack message", "yes, send the message now", "go ahead"]:
        a = plan(said, _fleet(**FLEET), [_Ask(7)])
        assert (a.kind, a.approval, a.yes) == ("answer", 7, True), said


def test_a_waiting_slack_send_is_said_with_its_words_and_person():
    from freefall.conductor.dashboard import Dashboard

    c, _ = make({})
    c.add(T.TaskSpec(id="slack", goal="watch", surface={"kind": "slack"}))
    f = c.add(
        T.TaskSpec(
            id="slack-7",
            goal="Open the Slack DM with robin and send this message: 'parallel test'",
            surface={},
            follows=["slack"],
        )
    )

    async def go():
        asyncio.create_task(c.approvals.ask(f, "press return", "a send to Robin"))
        asyncio.create_task(c.approvals.ask(f, "press return", "a send to Robin, but you said Rowan"))
        await asyncio.sleep(0.01)
        return Dashboard(c, port=0).asking()

    out = run(go())
    assert out[0]["say"] == "Send 'parallel test' to Robin? Say yes or no."
    assert out[1]["say"] == "This is Robin's chat, but you said Rowan. Send 'parallel test' to Robin? Say yes or no."


def test_a_send_to_someone_other_than_you_named_always_asks_even_if_pre_approved():
    from freefall.conductor.sendpolicy import decide

    slack = FakeSlack(box_text="you are amazing")  # Robin's DM is open
    send = Command("press", {"keys": ["return"]}, "press return")
    go, why = run(decide(send, slack, None, {"robin"}, to="Rowan"))  # "robin" misheard as "Rowan"
    assert go is False and why == "a send to Robin, but you said Rowan"
    go, why = run(decide(send, slack, {"to": "dave", "text": "you are amazing"}, {"robin"}, to="dave"))
    assert go is False and "you said dave" in why  # "tell dave ..." never lands in Robin's chat unasked
    assert run(decide(send, slack, None, {"robin"}, to="robin"))[0] is True


def test_a_fleet_file_can_chain_turns_in_one_window_with_in():
    c, surfaces = make(
        {
            "a": 'type "first"\ndone "one"\n',
            "a2": 'type "second"\ndone "two"\n',
            "a3": 'type "third"\ndone "three"\n',
            "b": 'done "b"\n',
        }
    )
    c.add(spec("a"))
    c.add(T.TaskSpec.from_dict({"id": "a2", "goal": "next, using {a.output}", "in": "a"}))
    c.add(T.TaskSpec.from_dict({"id": "a3", "goal": "last", "in": "a2"}))
    c.add(spec("b"))
    assert c.tasks["a3"].spec.follows == ["a", "a2"] and c.tasks["a3"].spec.surface == c.tasks["a"].spec.surface

    run(c.run())
    assert set(surfaces) == {"a", "b"}  # one window for the chain, not three
    assert surfaces["a"].ran == ['type "first"', 'type "second"', 'type "third"']
    assert all(c.tasks[i].status == T.DONE for i in ("a", "a2", "a3", "b"))
    try:
        c.add(T.TaskSpec.from_dict({"id": "x", "goal": "g", "in": "nope"}))
        raise AssertionError("an unknown window must be refused")
    except ValueError:
        pass


def test_settle_waits_for_an_answer_that_is_slow_to_start():
    c, surfaces = make({"q": 'done "asked"\n'})
    c.add(
        T.TaskSpec(
            id="q",
            goal="ask",
            surface={"kind": "chrome", "url": "https://x"},
            wait="settle",
            output="page-text",
            settle_s=0.05,
        )
    )
    c.cfg.poll_s = 0.02

    async def go():
        runner = asyncio.create_task(c.run())
        while "q" not in surfaces or c.tasks["q"].status != T.WAITING:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.4)  # thinking: nothing new on the page for a while
        assert c.tasks["q"].status == T.WAITING  # still waiting, not done with no answer
        surfaces["q"].text = "x " * 400  # the answer comes
        await asyncio.wait_for(runner, 10)

    run(go())
    assert c.tasks["q"].status == T.DONE and len(c.tasks["q"].output) >= 300


def test_a_run_leaves_a_folder_with_what_is_needed_to_find_out_why_a_window_failed(tmp_path):
    import json

    from freefall.conductor import runlog
    from freefall.conductor import task as conductor_task

    c, surfaces = make({"a": 'type "a-text"\ndone "did a"\n', "b": 'type "b-text"\ndone "did b"\n'})
    c.add(spec("a"))
    c.add(spec("b"))
    run(asyncio.wait_for(c.run(), 30))
    assert runlog.CURRENT is None  # only while a run goes
    latest = conductor_task.LOG_DIR / "latest"
    d = latest.resolve()
    summary = json.loads((d / "summary.json").read_text())
    assert summary["final"] and set(summary["tasks"]) == {"a", "b"}
    assert summary["tasks"]["a"]["status"] == T.DONE and summary["tasks"]["a"]["turns"] >= 1
    assert "planner_cost" in summary["tasks"]["a"]
    assert "did a" in summary["tasks"]["a"]["summary"]
    on_disk = (d / "a.log").read_text()  # the notes, in this run's own folder
    assert "[typed 6 chars: text]" in on_disk and "a-text" not in on_disk  # typed text never on disk
    assert any("a-text" in line for line in c.tasks["a"].log)  # the done check still reads it
    events = [json.loads(line) for line in (d / "a.jsonl").read_text().splitlines()]
    replies = [e for e in events if e["type"] == "turn_done"]
    assert replies and replies[0]["text"] == 'type [typed 6 chars: text]\ndone "did a"\n'  # its whole reply
    assert "cost" in replies[0]
    shots = sorted(p.name for p in (d / "frames" / "a").iterdir())
    assert "001.jpg" in shots and "end.jpg" in shots  # what each turn saw, and the last screen


def test_a_second_run_gets_its_own_folder():
    from freefall.conductor import task as conductor_task

    for _ in range(2):
        c, _s = make({"a": 'done "ok"\n'})
        c.add(spec("a"))
        run(asyncio.wait_for(c.run(), 30))
    runs = [p for p in conductor_task.LOG_DIR.iterdir() if p.is_dir() and not p.is_symlink()]
    assert len(runs) == 2


def test_a_finished_file_new_in_the_steps_folder_is_told_to_the_planner_once(tmp_path):
    import os

    from freefall.conductor.scheduler import FleetBrain

    b = FleetBrain.__new__(FleetBrain)
    b.feedback, b.downloads, b.downloads_before = [], tmp_path, {"old.mp4"}
    (tmp_path / "old.mp4").write_bytes(b"x")
    b._tell_new_files()
    assert b.feedback == []
    (tmp_path / "Little Hands.mp4.part").write_bytes(b"x")
    b._tell_new_files()
    assert b.feedback == []  # still being written
    (tmp_path / "Little Hands.mp4.part").rename(tmp_path / "Little Hands.mp4")
    os.utime(tmp_path / "Little Hands.mp4", (1, 1))  # quiet for a while: finished
    b._tell_new_files()
    b._tell_new_files()
    assert len(b.feedback) == 1 and "Little Hands.mp4" in b.feedback[0] and "finish" in b.feedback[0]


def _mp4(seconds: float, scale: int = 1000) -> bytes:
    def box(kind, body):
        return (8 + len(body)).to_bytes(4, "big") + kind + body

    mvhd = bytes(12) + scale.to_bytes(4, "big") + int(seconds * scale).to_bytes(4, "big") + bytes(80)
    return box(b"ftyp", b"isom" + bytes(4)) + box(b"mdat", bytes(50)) + box(b"moov", box(b"mvhd", mvhd))


def test_a_video_still_being_written_is_not_finished_and_a_finished_one_has_its_length(tmp_path):
    import os

    from freefall.conductor.scheduler import FleetBrain, media_seconds

    whole = _mp4(20.0)
    f = tmp_path / "Export.mp4"
    b = FleetBrain.__new__(FleetBrain)
    b.feedback, b.downloads, b.downloads_before = [], tmp_path, set()
    f.write_bytes(whole[:60])  # its header is not written yet
    os.utime(f, (1, 1))  # quiet for long, and still not whole
    assert media_seconds(f) == 0.0 and b._download_files() == ([], ["Export.mp4"])
    b._tell_new_files()
    assert b.feedback == []
    f.write_bytes(whole)
    assert b._download_files() == ([], ["Export.mp4"])  # touched this moment
    os.utime(f, (1, 1))
    b._tell_new_files()
    assert media_seconds(f) == 20.0 and "Export.mp4 (20.0 seconds long)" in b.feedback[0]
    (tmp_path / "notes.txt").write_text("not a video, longer than twelve bytes")
    assert media_seconds(tmp_path / "notes.txt") is None


def test_an_export_written_over_an_older_file_counts_as_new(tmp_path):
    import os

    from freefall.conductor.scheduler import FleetBrain

    f = tmp_path / "Export.mp4"
    f.write_bytes(_mp4(1.7))
    os.utime(f, (1, 1))
    b = FleetBrain.__new__(FleetBrain)
    b.feedback, b.downloads, b.downloads_before = [], tmp_path, {"Export.mp4"}
    b.downloads_stamps = {"Export.mp4": b._stamp(f)}
    assert b._new_files(["Export.mp4"]) == []
    f.write_bytes(_mp4(20.0))
    os.utime(f, (2, 2))
    b._tell_new_files()
    assert "Export.mp4 (20.0 seconds long)" in b.feedback[0]


def test_an_app_windows_done_check_reads_the_goal_and_what_was_done_not_the_briefing():
    from freefall.conductor.scheduler import FleetBrain, did_lines

    log = [
        "12:00:44 cmd 2.1  click 686 457",
        "12:00:44 cmd 2.2  wait 2000",
        "12:00:48 CapCut opened a new window (CapCut): following it",
        "12:01:10 cmd 7.1  drag 148 139 100 630",
        '12:01:30 cmd 10.1  done "all in place"',
    ]
    assert did_lines(log) == [
        "click 686 457",
        "CapCut opened a new window (CapCut): following it",
        "drag 148 139 100 630",
    ]
    b = FleetBrain.__new__(FleetBrain)
    b.task, b.goal, b.kind, b.did = (
        "import it (note: the old window's text)",
        "import it",
        "app",
        lambda: did_lines(log),
    )
    text = b._judged_task()
    assert text.startswith("import it\n") and "drag 148 139 100 630" in text and "old window" not in text
    b.kind = "chrome"
    assert b._judged_task() == b.task


def test_an_app_windows_done_check_sees_every_named_control_not_the_first_40():
    from freefall.conductor.scheduler import FleetBrain
    from freefall.elements import ElementStore
    from freefall.types import Frame

    b = FleetBrain.__new__(FleetBrain)
    b.kind, b.elements = "app", ElementStore()
    els = [{"n": i, "role": "AXStaticText", "label": f"menu {i}", "x": 5, "y": 5, "w": 9, "h": 9} for i in range(1, 80)]
    els += [
        {"n": 80 + i, "role": "AXStaticText", "label": "Stacking_cups.mp4", "x": 5, "y": 5, "w": 9, "h": 9}
        for i in (0, 1)
    ]
    b.elements.receive({"table": "t3", "frame_seq": 3, "frame": [100, 100], "elements": els})
    frame = Frame(jpeg=b"", width=100, height=100, t=0, changed=True, diff=0, label="")
    frame.seq = 3
    state = run(b._app_state(frame))
    assert "menu 79" in state and state.count("Stacking_cups.mp4") == 1
    frame.seq = 4  # the controls are older than the picture: they may contradict it
    assert run(b._app_state(frame)) == ""


def test_an_unsure_report_does_not_undo_an_export_that_is_on_disk(tmp_path, monkeypatch):
    import os

    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    asked = []

    async def decide(self, questions, *, text, images=()):
        asked.append(questions[0].name)
        choice = {"summary_complete": "incomplete", "downloads_complete": "all"}.get(questions[0].name)
        return [type("A", (), {"choice": choice, "probability": None})()]

    async def looks_done(self, summary, *a):
        return 0.12  # the app's window does not show the file

    monkeypatch.setattr(FleetBrain, "_decide", decide)
    monkeypatch.setattr(Brain, "_verify_done", looks_done)
    b = FleetBrain.__new__(FleetBrain)
    b.kind, b.goal, b.task, b.feedback, b.print = "app", "export it", "export it", [], lambda m: None
    b.downloads, b.downloads_before, b.ring = tmp_path, set(), type("R", (), {"newest": lambda self: None})()
    b.tasks, b.note_task_id = None, None
    b.cfg = type("C", (), {"done_threshold": 0.5})()
    assert run(b._verify_done("Exported; I could not open the folder to confirm.")) == 0.0  # nothing on disk
    assert asked == ["summary_complete"]
    f = tmp_path / "Export.mp4"
    f.write_bytes(_mp4(20.0))
    os.utime(f, (1, 1))
    assert run(b._verify_done("Exported; I could not open the folder to confirm.")) == 0.5
    assert "downloads_complete" in asked


def test_a_report_given_again_after_a_second_look_is_done(monkeypatch):
    from freefall.brain.loop import Brain
    from freefall.conductor.scheduler import FleetBrain

    says = {"report_given": "report_given"}

    async def decide(self, questions, *, text, images=()):
        choice = says.get(questions[0].name)
        return [type("A", (), {"choice": choice, "probability": None})()] if choice else None

    async def looks_undone(self, summary, *a):
        return 0.03

    class Page:
        async def page_text(self):
            return "Inbox"

    async def no(self):
        return False

    monkeypatch.setattr(FleetBrain, "_decide", decide)
    monkeypatch.setattr(FleetBrain, "_still_unsent", no)
    monkeypatch.setattr(FleetBrain, "_typed_and_sent", no)
    monkeypatch.setattr(Brain, "_verify_done", looks_undone)

    def brain():
        b = FleetBrain.__new__(FleetBrain)
        b.kind, b.goal, b.task, b.feedback, b.print = "chrome", "list my emails", "list my emails", [], lambda m: None
        b.surface, b.downloads, b.tasks, b.note_task_id = Page(), None, None, None
        b.cfg = type("C", (), {"done_threshold": 0.5})()
        return b

    b = brain()
    assert run(b._verify_done("- Reply to Ana")) == 0.03  # once: look again
    assert run(b._verify_done("- Reply to Ana")) == 0.5
    says["report_given"] = "asks_for_action"  # "archive it" is never done on the agent's word
    b = brain()
    assert [run(b._verify_done("Archived.")) for _ in range(3)] == [0.03] * 3


SENTENCE = "Make me a video about toddler play, plan the week, and put it in my reminders."


def test_a_fleet_waits_for_your_sentence_then_starts():
    from freefall.conductor.dashboard import Dashboard

    c, surfaces = make({"a": 'type "go"\ndone "ok"\n'}, start_on=SENTENCE)
    c.add(spec("a"))
    d = Dashboard(c, port=0)

    async def said(text):
        _, _, body = await d.say(
            {"x-conductor-token": d.token, "host": f"127.0.0.1:{d.port}"},
            json.dumps({"text": text, "spoken": True}).encode(),
        )
        return json.loads(body)

    async def go():
        await d.start()
        runner = asyncio.create_task(c.run())
        while "a" not in surfaces:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        assert c.tasks["a"].status == T.PENDING and surfaces["a"].ran == []  # its window is open; it waits
        assert not c.start_heard("what a nice day for a video")
        out = await said("make me a video about toddler play plan the week and put it into my reminder")
        assert out.get("started"), out
        assert not c.start_heard(SENTENCE)  # once
        async with asyncio.timeout(10):
            await runner
        await d.stop()

    run(go())
    assert surfaces["a"].ran == ['type "go"'] and c.tasks["a"].status == T.DONE


def _waiting_fleet(sentence):
    """A fleet that waits, and what live mode's open mic says to it; no sentence may reach the model
    until the fleet has started and the talk around it is over."""
    from freefall.conductor.dashboard import Dashboard
    from freefall.conductor.livemind import Mind

    c, surfaces = make({"a": 'type "go"\ndone "ok"\n'}, start_on=sentence)
    c.add(spec("a"))
    asked = []

    async def mind(said, *a, **k):
        asked.append(said)
        return Mind(False)

    c.live_mind = mind
    d = Dashboard(c, port=0)

    async def said(text):
        _, _, body = await d.say(
            {"x-conductor-token": d.token, "host": f"127.0.0.1:{d.port}"},
            json.dumps({"text": text, "live": True}).encode(),
        )
        return json.loads(body)

    return c, surfaces, d, said, asked


@pytest.mark.parametrize(
    "parts",
    [
        # a pause after every sentence; the third is still being said when the first two are enough
        [
            "Research what kids one to five should learn and save it in notes",
            "Make a short video about toddler play",
            "And put a week of activities and story books in my reminders",
        ],
        # pauses in the wrong places, and words misheard
        [
            "research what kids 1 to 5 should learn",
            "and save it in notes make a short video",
            "about toddler play and put a weak",
            "of activities and storybooks in my reminders",
        ],
        # one breath, with the line before it
        [
            "Okay my hands are full watch this research what kids one to five should learn and save it in notes make a "
            "short video about toddler play and put a week of activities and story books in my reminders"
        ],
    ],
)
def test_live_mode_starts_a_fleet_that_waits(parts):
    import tomllib
    from pathlib import Path

    demo = Path(__file__).parents[1] / "examples/conductor/demo.toml"
    c, surfaces, d, said, asked = _waiting_fleet(tomllib.loads(demo.read_text(encoding="utf-8"))["start_on"])

    async def go():
        await d.start()
        runner = asyncio.create_task(c.run())
        while "a" not in surfaces:
            await asyncio.sleep(0.01)
        assert (await said("Okay, my hands are full. Watch this.")).get("ignored")
        assert not c._started.is_set()
        outs = [await said(p) for p in parts]
        assert sum(bool(o.get("started")) for o in outs) == 1, outs
        assert (await said("Okay, let's go play!")).get("ignored")
        assert asked == []  # none of it was taken as a command
        async with asyncio.timeout(10):
            await runner
        c._start_at -= 60
        await said("what a nice day")
        assert asked == ["what a nice day"]  # live mode as usual again
        await d.stop()

    run(go())
    assert surfaces["a"].ran == ['type "go"'] and c.tasks["a"].status == T.DONE


def test_live_mode_starts_nothing_on_other_talk_or_an_old_half():
    c, _, d, said, asked = _waiting_fleet(SENTENCE)
    for text in ["what a nice day for a video", "put it in the kitchen", "let's plan the week", "okay let's go play"]:
        assert run(said(text)).get("ignored")
    assert not c._started.is_set() and asked == []
    c._start_parts.clear()
    assert c.start_live("make me a video about toddler play", now=100.0) == "waiting"
    assert c.start_live("plan the week and put it in my reminders", now=200.0) == "waiting"  # too long after
    assert c.start_live("make me a video about toddler play", now=205.0) == "started"


def test_stopping_a_fleet_that_waits_runs_nothing():
    c, surfaces = make({"a": 'type "go"\ndone "ok"\n'}, start_on=SENTENCE)
    c.add(spec("a"))

    async def go():
        runner = asyncio.create_task(c.run())
        await asyncio.sleep(0.2)
        c.stop()
        async with asyncio.timeout(10):
            await runner

    run(go())
    assert surfaces["a"].ran == []
