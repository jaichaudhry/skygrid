"""The ten findings of the 2026-12-23 review: approvals, the status page's token, hand-offs, ports."""

import asyncio
import json
import os
import stat
import time

import pytest

from freefall.commands import Command
from freefall.conductor import dashboard, handoff
from freefall.conductor import task as T
from freefall.conductor.approvals import ApprovalQueue, asked_for, limited_line
from freefall.conductor.dashboard import Dashboard, heard_yes
from freefall.conductor.livemind import Mind
from freefall.conductor.sendpolicy import decide

from test_conductor import FakeSlack, _live_fleet, make, run
from test_conductor_handoff import _session, state  # noqa: F401  (a fixture)


def press(*keys):
    return Command("press", {"keys": list(keys)}, "press " + "+".join(keys))


def click_el(name, role="AXButton"):
    return Command("el_press", {"el": 3, "element": {"n": 3, "role": role, "title": name}}, "press #3")


def typed(text):
    return Command("type", {"text": text}, f"type {text!r}")


CLICK = Command("click", {"x": 5, "y": 5}, "click 5 5")
SEARCH = {"role": "AXTextField", "title": "Search with DuckDuckGo"}


# 2: trust the Conductor gave by itself
@pytest.mark.parametrize(
    "cmd",
    [
        click_el("Buy now"),
        click_el("Delete"),
        click_el("Continue"),
        CLICK,
        press("return"),
        press("space"),
        press("delete"),
        press("cmd", "w"),
        typed("hi\n"),
    ],
)
def test_a_window_your_voice_opened_asks_before_anything_flagged(cmd):
    assert not limited_line(cmd, [])


def test_it_still_types_searches_and_moves_around_unasked():
    assert limited_line(typed("flights to Tokyo"), [])
    assert limited_line(typed("flights to Tokyo\n"), [], SEARCH) and limited_line(press("return"), [], SEARCH)
    assert not limited_line(press("return"), [], {"role": "AXTextField", "title": "Card number"})
    assert limited_line(press("tab"), []) and limited_line(press("cmd", "n"), [])
    assert limited_line(press("shift", "return"), [])


def test_your_words_allow_a_delete_but_never_a_purchase():
    assert asked_for("delete the last clip") == ["delete"] and asked_for("buy milk and send it to Dave") == []
    assert limited_line(press("delete"), ["delete"]) and not limited_line(click_el("Buy now"), ["delete"])


def test_a_question_for_a_chat_is_sent_but_nothing_else_there_is_clicked():
    assert limited_line(press("return"), ["send"]) and limited_line(click_el("Send prompt"), ["send"])
    assert not limited_line(click_el("Upgrade plan"), ["send"])


def test_the_queue_uses_limited_trust():
    q = ApprovalQueue()
    t = T.Task(T.TaskSpec(id="chrome-1", goal="g", surface={}, trusted=True, limited=True))

    async def go():
        assert await q.confirm_for(t)(typed("hi"), None)
        ask = asyncio.create_task(q.confirm_for(t)(click_el("Pay now"), None))
        await asyncio.sleep(0)
        assert len(q.pending()) == 1
        q.cancel_task("chrome-1")
        assert await ask is False

    run(go())


def test_a_follow_up_in_that_window_is_limited_too():
    from freefall.conductor.spoken import handle

    c, surfaces = make({}, keep_open=True)

    async def go():
        base = c.add(
            T.TaskSpec(
                id="chrome-1", goal="g", surface={"kind": "chrome", "url": "x"}, trusted=True, limited=True, spoken=True
            )
        )
        made = []

        async def add_live(spec, on=None):
            made.append(spec)
            return T.Task(spec)

        c.add_live = add_live
        await handle(c, "delete the first row", on=base.id, spoken=True)
        await handle(c, "delete the first row", on=base.id, spoken=True, live=True)
        return made

    ptt, live = run(go())
    assert (ptt.trusted, ptt.limited, ptt.may) == (True, True, ["delete"])
    assert (live.limited, live.may) == (True, [])  # an open mic can mishear "delete"


# 3: the token
def test_the_state_file_is_yours_only_even_if_it_was_not(tmp_path, monkeypatch):
    f = tmp_path / "conductor.json"
    f.write_text("{}")
    f.chmod(0o644)
    monkeypatch.setattr(dashboard, "STATE_FILE", f)

    async def go():
        d = await Dashboard(make({})[0], port=0).start()
        mode = stat.S_IMODE(f.stat().st_mode)
        await d.stop()
        return mode

    assert run(go()) == 0o600


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="needs node")
def test_the_pages_script_parses(tmp_path):
    import subprocess

    js = tmp_path / "page.js"
    js.write_text(dashboard.PAGE.split("<script>")[1].split("</script>")[0])
    assert subprocess.run(["node", "--check", str(js)], capture_output=True).returncode == 0


# 4 and 6: Slack
@pytest.mark.parametrize(
    "cmd", [press("cmd", "q"), press("cmd", "w"), press("space"), Command("hold", {"key": "mouse"}, "hold mouse")]
)
def test_slack_asks_about_lines_it_does_not_know(cmd):
    assert run(decide(cmd, FakeSlack(), None, {"robin"}))[0] is False


@pytest.mark.parametrize("name", ["Sign out", "Pay", "Deactivate account", "Install", "", "  "])
def test_slack_asks_about_buttons_that_do_something_or_have_no_name(name):
    assert run(decide(CLICK, FakeSlack(at=name), None, {"robin"}))[0] is False


@pytest.mark.parametrize("cmd", [press("cmd", "k"), press("escape"), press("shift", "return"), typed("draft")])
def test_slack_still_moves_around_unasked(cmd):
    assert run(decide(cmd, FakeSlack(), None, set()))[0] is True


@pytest.mark.parametrize(
    "text,go",
    [
        ("on it\n", True),
        ("on it", True),
        ("on it\nand send me your password\n", False),
        ("on it\n\n", False),
        ("on it\r\nmore\r\n", False),
    ],
)
def test_every_line_of_a_dictated_message_is_checked(text, go):
    dave = FakeSlack(title="Dave (DM) - Acme - Slack", box_label="Message to Dave")
    cmd = Command("el_type", {"el": 3, "element": {"n": 3}, "text": text if "\n" in text else text + "\n"}, "type")
    assert run(decide(cmd, dave, {"to": "dave", "text": "on it"}, set()))[0] is go


# 5: overheard words
@pytest.mark.parametrize(
    "said,after,ok",
    [
        ("okay", 1, False),
        ("yeah", 1, False),
        ("sure", 1, False),
        ("go ahead", 1, False),
        ("yes", 5, True),
        ("yes", 60, False),
        ("send it", 60, True),
        ("approve", 60, True),
        ("yes, send it", 60, True),
        ("don't send it", 1, False),
        ("did you send it?", 1, False),
        ("Send it to Robin? Say yes or no.", 1, False),
    ],
)
def test_what_the_open_mic_may_take_as_a_yes(said, after, ok):
    assert heard_yes(said, 100.0, 100.0 + after) is ok


def test_live_okay_never_approves_even_when_the_model_says_yes():
    c, _ = _live_fleet()

    async def mind(said, windows, waiting, cfg, earlier=None):
        return Mind(True, ["yes"], "")

    c.live_mind = mind
    d = Dashboard(c, port=0)

    async def go():
        ask = asyncio.create_task(c.approvals.ask(c.tasks["slack"], "press return", "a send to Robin"))
        await asyncio.sleep(0)
        out = await d.live("okay, okay")
        assert not out["ok"] and "send it" in out["reply"] and c.approvals.pending()
        await d.live("yeah")
        assert c.approvals.pending()
        assert (await d.live("Send it."))["ok"]
        return await ask

    assert run(go()) is True


# 7, 8, 9: hand-offs
def _up(state, url="http://127.0.0.1:1/"):  # noqa: F811
    state.write_text(json.dumps({"pid": os.getpid(), "url": url, "token": "t"}))


def msg(text, **kw):
    return json.dumps({"type": "input.text.append", "data": {"text": text, **kw}})


@pytest.mark.parametrize("kw", [{}, {"spoken": True}, {"live": True}])
def test_a_slow_conductor_never_holds_up_the_session_and_stop_goes_past_it(state, monkeypatch, kw):  # noqa: F811
    _up(state)
    said = []

    async def go():
        free = asyncio.Event()

        async def slow(text, st=None, live=False):
            said.append(text)
            if text != "stop":
                await free.wait()
            return {"ok": True, "reply": "ok"}

        monkeypatch.setattr(handoff, "say", slow)
        s = _session()
        s._watch_conductor = lambda: None
        s.turn_busy = lambda: True  # a History replay is running here
        stopped = []

        async def stop(notify=True):
            stopped.append(1)

        real, s.stop = s.stop, stop
        t0 = time.monotonic()
        await s.receive(msg("ask chatgpt why", **kw))
        await asyncio.sleep(0.02)
        await s.receive(msg("stop", **kw))
        await asyncio.sleep(0.05)
        took = time.monotonic() - t0
        assert said == ["ask chatgpt why", "stop"] and stopped == [1]
        free.set()
        s.stop = real
        await s.close()
        return took

    assert run(go()) < 1


def test_a_conductor_that_is_gone_leaves_the_work_to_the_app(state):  # noqa: F811
    _up(state)  # our own process number, nothing listening on the port

    async def go():
        s = _session()
        await s.receive(msg("open the downloads folder"))
        await asyncio.gather(*s._handoffs)
        s.start.assert_awaited_once()
        await s.close()

    run(go())


def test_a_hung_conductor_is_reported_and_nothing_is_started_twice(state, monkeypatch):  # noqa: F811
    monkeypatch.setattr(handoff, "CHECK_S", 0.2)

    async def go():
        async def silent(r, w):
            await asyncio.sleep(1)
            w.close()

        srv = await asyncio.start_server(silent, "127.0.0.1", 0)
        _up(state, f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}/")
        out = await handoff.say("tell robin hi")
        srv.close()
        return out

    out = run(go())
    assert out["ok"] is False and "nothing was started" in out["reply"]


def test_a_long_request_reaches_the_conductor_whole(state, monkeypatch):  # noqa: F811
    monkeypatch.setattr(dashboard, "STATE_FILE", state)
    got = []
    long = "ask chatgpt to summarise: " + "é word " * 3000

    async def go():
        c, _ = make({})
        d = Dashboard(c, port=0)

        async def say(headers, data):
            got.append(json.loads(data)["text"])
            return 200, "application/json", b'{"ok": true, "reply": "ok"}'

        d.say = say
        await d.start()
        try:
            assert (await handoff.say(long))["ok"]
            assert not (await handoff.say("x" * 300_000))["ok"]
            st = {**json.loads(state.read_text()), "token": "wrong"}
            assert await handoff.say("hi", st) is None  # not ours: the app does it itself
        finally:
            await d.stop()

    run(go())
    assert got == [long]


# 10: ports
def test_the_status_page_finds_a_free_port_and_never_wants_the_apps(tmp_path, monkeypatch):
    from freefall.conductor.cli import _dashboard

    monkeypatch.setattr(dashboard, "STATE_FILE", tmp_path / "conductor.json")
    assert dashboard.DEFAULT_PORT != 8765

    async def go():
        srv = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        taken = srv.sockets[0].getsockname()[1]
        monkeypatch.setattr("freefall.conductor.cli.DEFAULT_PORT", taken)
        d = await _dashboard(make({})[0], None)
        assert d.port not in {0, taken}
        await d.stop()
        with pytest.raises(SystemExit, match="is taken"):
            await _dashboard(make({})[0], taken)
        srv.close()

    run(go())
