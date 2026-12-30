"""The findings of the 2026-12-29 review: Slack clicks, stop words, stops that came too early, routines."""

import asyncio
import json
import os

import pytest

from freefall.commands import Command
from freefall.conductor import handoff
from freefall.conductor import task as T
from freefall.conductor.dashboard import Dashboard
from freefall.conductor.livemind import Mind
from freefall.conductor.sendpolicy import decide
from freefall.conductor.spoken import handle, plan
from freefall.safety.gate import SafetyGate, spaced

from test_conductor import FakeSlack, _live_fleet, make, run, spec
from test_conductor_handoff import _session, state  # noqa: F401  (a fixture)
from test_routines import App, search

CLICK = Command("click", {"x": 5, "y": 5}, "click 5 5")
PAGE = {"kind": "chrome", "url": "about:blank"}


# 1: Slack asks about any click it does not know
@pytest.mark.parametrize(
    "name",
    [
        "Add to channel",
        "Pin to channel",
        "Edit message",
        "archive_channel",
        "share_message",
        "Send invite",
        "send_to_channel",
        "Dave",
        "Mark all as read",
        "Set status",
    ],
)
def test_slack_asks_about_every_click_it_does_not_know(name):
    assert run(decide(CLICK, FakeSlack(at=name), None, {"robin"}))[0] is False


@pytest.mark.parametrize(
    "name", ["Robin", "Robin (active)", "Message to Robin", "Home", "DMs", "Search Acme", "Jump to latest"]
)
def test_slack_still_opens_the_named_chat_and_moves_around(name):
    assert run(decide(CLICK, FakeSlack(at=name), None, {"robin"}))[0] is True
    if name.startswith("Robin"):  # live mode passes no pre-approved people, only who you named
        assert run(decide(CLICK, FakeSlack(at=name), None, set(), to="robin"))[0] is True
        assert run(decide(CLICK, FakeSlack(at=name), None, set()))[0] is False


def test_the_send_button_by_its_code_name_is_a_send():
    at = FakeSlack(at="texty_send_button", box_text="hi")
    assert run(decide(CLICK, at, None, {"robin"}))[0] is True  # a pre-approved DM
    assert run(decide(CLICK, at, None, set()))[0] is False


# 2: names written as code
@pytest.mark.parametrize(
    "name", ["close_button", "archiveButton", "sign-out", "btnConfirmOrder", "delete_row", "Close"]
)
def test_fast_click_reads_names_written_as_code(name):
    assert not SafetyGate.fast_click_target({"n": 1, "role": "AXButton", "title": name})


def test_spaced_names():
    assert spaced("closeButton") == "close Button" and spaced("HTMLExport_now") == "HTML Export now"
    assert spaced("Next page") == "Next page"
    assert SafetyGate.fast_click_target({"n": 1, "role": "AXButton", "title": "nextPage"})


# 4: a cost that is not an amount
# 5: stop words
@pytest.mark.parametrize("said", ["never mind", "Abort.", "freeze", "arrête", "cancel", "Cancel that.", "stop please"])
def test_every_stop_word_stops_everything_and_starts_nothing(said):
    t = T.Task(T.TaskSpec(id="web", goal="g", surface=PAGE))
    assert plan(said, {}, [], apps=()).kind == "none"
    a = plan(said, {"web": t}, [], apps=())
    assert a.kind == "stop" and a.stop == ["web"] and a.everything


def test_cancel_denies_the_one_question_waiting_and_otherwise_stops():
    from freefall.conductor.approvals import Approval

    t = T.Task(T.TaskSpec(id="web", goal="g", surface=PAGE))
    one, two = Approval(1, "web", "press return", ""), Approval(2, "web", "press return", "")
    a = plan("cancel", {"web": t}, [one], apps=())
    assert a.kind == "answer" and not a.yes and a.approval == 1
    assert plan("cancel", {"web": t}, [one, two], apps=()).kind == "stop"
    assert plan("never mind", {"web": t}, [one], apps=()).kind == "stop"  # not a no: a stop
    assert plan("no", {"web": t}, [], apps=()).kind == "none"


# 7 and 8: a window still opening
def _slow(c, surfaces, fail=None):
    """New windows wait for `go`, then open or fail."""
    go, made = asyncio.Event(), c.surface_factory

    async def factory(t, bounds):
        if t.id == "a":
            return await made(t, bounds)
        await go.wait()
        if fail:
            raise fail
        return await made(t, bounds)

    c.surface_factory = factory
    return go


async def _up(c, surfaces, *ids):
    runner = asyncio.create_task(c.run())
    while any(i not in surfaces for i in ids):
        await asyncio.sleep(0.01)
    return runner


@pytest.mark.parametrize("how", ["one", "said"])
def test_a_stop_while_the_window_opens_is_kept(how):
    c, surfaces = make(
        {"a": "wait 10\n", "chrome-1": 'type "x"\ndone "ran"\n', "b": 'type "x"\ndone "ran"\n'}, keep_open=True
    )
    c.add(spec("a"))

    async def body():
        go = _slow(c, surfaces)
        runner = await _up(c, surfaces, "a")
        add = asyncio.create_task(handle(c, "look up fjords", new=PAGE, spoken=True))
        while len(c.tasks) < 2:
            await asyncio.sleep(0.01)
        new = next(i for i in c.tasks if i != "a")
        if how == "one":
            c.stop(new)
        else:
            assert new in (await handle(c, "stop", spoken=True))["stopped"]
        go.set()
        out = await add
        await asyncio.sleep(0.1)
        assert not out["ok"] and "Stopped" in out["reply"]
        assert c.tasks[new].status == T.STOPPED and c._done[new].is_set() and new not in c._runners
        assert surfaces[new].ran == []
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(body())


def test_a_window_that_opens_after_the_fleet_ended_is_closed():
    c, surfaces = make({"a": "wait 10\n"}, keep_open=True)
    c.add(spec("a"))
    closed = []

    async def body():
        go = _slow(c, surfaces)
        runner = await _up(c, surfaces, "a")
        add = asyncio.create_task(c.add_live(spec("b")))
        await asyncio.sleep(0.05)
        c.stop()
        await asyncio.wait_for(runner, 10)
        go.set()
        t = await add
        assert t.status == T.STOPPED and t.surface is None and "b" not in c._runners

    from test_conductor import FakeSurface

    real = FakeSurface.stop

    async def stop(self):
        closed.append(self.task.id)
        await real(self)

    FakeSurface.stop = stop
    try:
        run(body())
    finally:
        FakeSurface.stop = real
    assert closed.count("b") == 1


def test_a_window_that_does_not_open_ends_its_task_and_gets_no_commands():
    c, surfaces = make({"a": "wait 10\n"}, keep_open=True)
    c.add(spec("a"))

    async def body():
        go = _slow(c, surfaces, RuntimeError("Chrome said no"))
        go.set()
        runner = await _up(c, surfaces, "a")
        out = await handle(c, "look up fjords", new={"kind": "chrome", "url": "https://chatgpt.com"}, spoken=True)
        assert not out["ok"] and "Chrome said no" in out["reply"]
        bad = out["task"]
        assert c.tasks[bad].status == T.FAILED and c._done[bad].is_set()
        assert plan("ask ChatGPT what a fjord is", c.tasks, [], c._window_of, apps=()).kind == "new"
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(body())


def test_a_stop_ends_the_rest_of_the_breath_and_a_sentence_still_being_read():
    c, _ = _live_fleet()
    d, ran = Dashboard(c, port=0), []

    async def add_live(s, on=None):
        ran.append(s.goal)
        await handle(c, "stop", spoken=True)  # said while this one was being started
        return T.Task(s)

    c.add_live = add_live
    body = json.dumps({"text": "Ask ChatGPT what a fjord is. Ask ChatGPT what a moor is.", "spoken": True}).encode()
    d._refused = lambda headers, token=True: None
    run(d.say({}, body))
    assert len(ran) == 1

    async def mind(said, windows, waiting, cfg, earlier=None):
        await d.live("stop")
        return Mind(True, ["ask ChatGPT what a fjord is"], "")

    c.live_mind = mind
    ran.clear()
    run(d.live("ask chat what a fjord is"))
    assert ran == []


def test_stop_then_a_new_command_in_one_breath_still_runs_it():
    c, _ = _live_fleet()
    d, ran = Dashboard(c, port=0), []

    async def add_live(s, on=None):
        ran.append(s.goal)
        return T.Task(s)

    c.add_live = add_live
    d._refused = lambda headers, token=True: None
    run(d.say({}, json.dumps({"text": "Stop everything. Ask ChatGPT what a moor is.", "spoken": True}).encode()))
    assert len(ran) == 1 and "moor" in ran[0]


def test_a_task_stopped_while_the_fleet_waits_for_your_sentence_never_starts():
    c, surfaces = make({"a": 'type "x"\ndone "ran"\n', "b": 'type "y"\ndone "ran"\n'}, start_on="start the demo")
    c.add(spec("a"))
    c.add(spec("b"))

    async def body():
        runner = await _up(c, surfaces, "a", "b")
        await asyncio.sleep(0.1)
        c.stop("a")
        assert c.start_heard("start the demo")
        await asyncio.wait_for(runner, 10)

    run(body())
    assert c.tasks["a"].status == T.STOPPED and surfaces["a"].ran == []
    assert c.tasks["b"].status == T.DONE


def _hold_second_line(c, surfaces):
    """Task a's second typed line waits for `go`: the task is still at work until then."""
    go, made = asyncio.Event(), c.surface_factory

    async def factory(t, bounds):
        s = await made(t, bounds)
        execute = s.executor.execute

        async def held(cmd, frame):
            if t.id == "a" and cmd.args.get("text") == "two":
                await go.wait()
            return await execute(cmd, frame)

        s.executor.execute = held
        return s

    c.surface_factory = factory
    return go


# 6: a queued follow-up shares the window of a task you did not stop
def test_stopping_a_queued_follow_up_leaves_the_running_task_alone():
    c, surfaces = make({"a": 'type "one"\ntype "two"\ndone "ok"\n', "a-1": 'type "never"\ndone "x"\n'}, keep_open=True)
    c.add(spec("a"))

    async def body():
        go = _hold_second_line(c, surfaces)
        runner = await _up(c, surfaces, "a")
        while not surfaces["a"].ran:
            await asyncio.sleep(0.01)
        await c.add_live(T.TaskSpec(id="a-1", goal="again", surface={}), on="a")
        switch, rates = surfaces["a"].executor.killswitch, list(surfaces["a"].rates)
        c.stop("a-1")  # before its runner's first step, too
        await asyncio.sleep(0.05)
        assert c.tasks["a-1"].status == T.STOPPED and c._done["a-1"].is_set()
        assert not switch.stopped and surfaces["a"].rates == rates
        go.set()
        while c.tasks["a"].status not in T.FINAL:
            await asyncio.sleep(0.02)
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(body())
    assert c.tasks["a"].status == T.DONE and surfaces["a"].ran == ['type "one"', 'type "two"']


def test_stopping_the_running_task_still_trips_its_switch():
    c, surfaces = make({"a": 'type "one"\ntype "two"\ndone "ok"\n'}, keep_open=True)
    c.add(spec("a"))

    async def body():
        _hold_second_line(c, surfaces)
        runner = await _up(c, surfaces, "a")
        while not surfaces["a"].ran:
            await asyncio.sleep(0.01)
        c.stop("a")
        assert surfaces["a"].executor.killswitch.stopped
        c.stop()
        await asyncio.wait_for(runner, 10)

    run(body())
    assert c.tasks["a"].status == T.STOPPED and surfaces["a"].ran == ['type "one"']


# 10: requests still on their way to the Conductor
@pytest.mark.parametrize("kw", [{}, {"spoken": True}, {"live": True}])
def test_a_stop_drops_the_requests_queued_before_it(state, monkeypatch, kw):  # noqa: F811
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1/", "token": "t"}))
    sent, slow = [], asyncio.Event()

    async def fake_say(text, st=None, live=False):
        sent.append(text)
        if text == "first":
            await slow.wait()
        return {"ok": True, "reply": "ok"}

    monkeypatch.setattr(handoff, "say", fake_say)
    s = _session()
    s._watch_conductor = lambda: None

    async def body():
        for text in ("first", "second", "third", "stop", "after"):
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": text, **kw}}))
            await asyncio.sleep(0.05)
        slow.set()
        await asyncio.sleep(0.1)
        assert sent == ["first", "stop", "after"]
        await s.close()

    asyncio.run(body())


# 9: your saved routines
@pytest.mark.parametrize("kw", [{}, {"routine_only": True}, {"spoken": True}])
def test_a_saved_routine_replays_here_while_a_conductor_runs(state, monkeypatch, tmp_path, kw):  # noqa: F811
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1/", "token": "t"}))
    sent = []

    async def fake_say(text, st=None, live=False):
        sent.append(text)
        return {"ok": True, "reply": "ok"}

    monkeypatch.setattr(handoff, "say", fake_say)

    async def body():
        app = App(tmp_path)
        s, started = app.session, []
        s._watch_conductor = lambda: None

        async def start(text, **k):
            started.append(text)

        s.start = start
        s.capabilities = ["routines"]
        await app.register(search().candidate("done").payload())
        for text in ("run weekly report", *([] if kw.get("routine_only") else ["run the numbers"])):
            await app.receive("input.text.append", text=text, **kw)
            await asyncio.sleep(0.05)
        await s.close()
        return started

    started = asyncio.run(body())
    assert started == ["run weekly report"] and sent == ([] if kw.get("routine_only") else ["run the numbers"])


def test_the_start_question_says_what_the_fleet_will_touch():
    from freefall.conductor.cli import where_it_acts

    web = T.TaskSpec(id="w", goal="g", surface=PAGE)
    notes = T.TaskSpec(id="n", goal="g", surface={"kind": "app", "app": "Notes"})
    slack = T.TaskSpec(id="s", goal="g", surface={"kind": "slack"})
    assert "Notes" in where_it_acts([web, notes]) and "Slack" not in where_it_acts([web, notes])
    assert "quit and reopened" in where_it_acts([slack])


# After Freefall 0.4.0: its Brain puts "Not finished: ..." over a claim no check confirmed


def test_an_answer_no_check_could_confirm_still_reaches_the_next_task():
    c, _surfaces = make({"list": 'done "Diana: reply. Gap: check the date."\n', "add": 'type "x"\ndone "added"\n'})
    c.add(spec("list"))
    c.add(spec("add", goal="add each of these: {list.output}", after=["list"], trusted=True))
    tasks = run(asyncio.wait_for(c.run(), 30))  # the offline checker cannot see the screen
    assert "Diana: reply" in tasks["list"].output and "Not finished" not in tasks["list"].output


def test_a_yes_to_the_apps_own_question_never_goes_to_the_conductor(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from freefall.server.session import Session

    sent, answered = [], []
    s = Session.__new__(Session)
    s.cfg, s.telemetry, s.routines = SimpleNamespace(stt="fake:"), None, []

    async def answers(text, by):
        answered.append((text, by))
        return True

    async def to_conductor(text):
        sent.append(text)
        return True

    s.answers_drive, s.to_conductor, s.conductor_up = answers, to_conductor, lambda: True
    run(s.heard("yes"))
    assert answered == [("yes", "voice")] and sent == []


def test_the_rules_read_your_goal_and_only_the_planner_reads_the_briefing():
    # Freefall's rules took the briefing's "send" and "go to" for the request, and its gate would
    # have taken a window's own text for it too.
    seen = []

    c, surfaces = make({"a": 'type "rain"\ndone "Rain at 5."\n'})
    c.add(spec("a", goal="find when it rains"))
    made = c._brain_for

    def brain_for(t):
        b = made(t)
        inner = b._planner_task
        b._planner_task = lambda: seen.append((b.task, b.gate, inner())) or inner()
        return b

    c._brain_for = brain_for
    run(asyncio.wait_for(c.run(), 30))
    task, gate, planner = seen[0]
    assert task == gate.request == "find when it rains"
    assert planner.startswith("find when it rains\n\n(") and len(planner) > 100


def test_a_page_that_looks_done_never_ends_a_task_before_its_answer(monkeypatch):
    from freefall.brain import Brain, BrainConfig
    from freefall.conductor.scheduler import FleetBrain

    async def looks_done(self):
        return 0.9

    monkeypatch.setattr(Brain, "_early_done", looks_done)
    b = FleetBrain.__new__(FleetBrain)
    b.cfg, b.surface = BrainConfig(), None
    b.owes_answer = True
    assert run(b._early_done()) < b.cfg.early_done_threshold
    b.owes_answer = False  # a question sent to a chat: the page's reply is the result
    assert run(b._early_done()) == 0.9


@pytest.mark.parametrize("text", ["stop", "Stop.", "stop everything"])
def test_a_typed_stop_stops_like_a_spoken_one(text):
    c, _surfaces = make({"a": 'done "x"\n'})
    c.add(spec("a"))
    act = plan(text, c.tasks, [], spoken=False)
    assert act.kind == "stop" and act.stop == ["a"] and act.everything
    assert plan("stop at the first result", c.tasks, [], spoken=False).kind != "stop"  # words for a task
