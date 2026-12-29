"""Fast click tier (freefall-fast, `fast_click=True`).

`press #N` on a named button, link, tab, radio button or disclosure
triangle whose every name passes `fast_name_ok`, outside a dialog, with an
empty floor and nothing held, is allowed without waiting for the decider.
The decider still answers the same question in the background: a score at
or over the threshold, or no usable score, is recorded as a disagreement and
never blocks or undoes the press. Everything else asks the decider as before.
No model calls, no network, no OS input.
"""

import asyncio

import pytest

from freefall.commands import parse_line
from freefall.config import CWD_CONFIG_UNTRUSTED, Config
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety.gate import FAST_CLICK_ROLES, SafetyGate

from test_elements import FIELD, SEARCH, SEND, payload


def el(n, role, title, **kw):
    return dict(dict(n=n, role=role, title=title, x=4, y=4 + 10 * n, w=60, h=8), **kw)


def risk_calls(d: FakeDecider) -> int:
    return sum("risk" in c["questions"] for c in d.calls)


async def assess(line, *els, decider=None, fast_click=True, audit=None, drain=True, **kw):
    d = decider or FakeDecider({"risk": 0})
    g = SafetyGate(d, platform="macos", fast_click=fast_click, audit=audit)
    t = parse_table(payload(*els)) if els else None
    v = await g.assess(parse_line(line, elements=t), None, "Task: x", **kw)
    if drain:
        await g.drain_audits()
    return v, d, g


# ------------------------------------------------------------ allowed fast
@pytest.mark.parametrize("role", sorted(FAST_CLICK_ROLES))
def test_a_safe_named_target_is_allowed_without_waiting(role):
    async def run():
        d = FakeDecider({"risk": 0}, delay_s=0.5)  # a slow decider: the verdict must not wait for it
        g = SafetyGate(d, platform="macos", fast_click=True)
        t = parse_table(payload(el(3, role, "Next page")))
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        v = await g.assess(parse_line("press #3", elements=t), None, "Task: x")
        waited = loop.time() - t0
        await g.drain_audits()
        return v, d, g, waited

    v, d, g, waited = asyncio.run(run())
    assert v.action == "allow" and v.fast and v.backend == "fast path"
    assert v.reason.startswith("fast path: presses ")
    assert waited < 0.25
    assert risk_calls(d) == 1  # the background audit still asked
    assert g.audits_disagreed == []


def test_the_search_button_of_the_fixture_app_is_fast():
    v, d, _ = asyncio.run(assess("press #2", FIELD, SEARCH))
    assert v.action == "allow" and v.fast


# ------------------------------------------------------------ still asks
@pytest.mark.parametrize(
    "element",
    [
        el(3, "AXButton", "Send"),
        el(3, "AXButton", "Delete selected"),
        el(3, "AXButton", "Pay now"),
        el(3, "AXButton", "Sign in"),
        el(3, "AXButton", "Submit"),
        el(3, "AXButton", "Löschen"),
        el(3, "AXButton", "Enviar"),
        el(3, "AXButton", "Page 2"),  # digits fail closed
        el(3, "AXLink", "Next", id="purchase-link"),
        el(3, "AXButton", "OK", dialog="Delete “Report 12”? This cannot be undone."),
        el(3, "AXButton", "Next", dialog="Rename the file"),  # any dialog: the screen decides
        el(3, "AXButton", ""),  # unnamed
        el(3, "AXButton", "Close", subrole="AXCloseButton"),
        el(3, "AXButton", "Log out"),
        el(3, "AXButton", "Confirm order"),
        el(3, "AXButton", "Merge pull request"),
        el(3, "AXButton", "Approve"),
        el(3, "AXButton", "Install"),
        el(3, "AXButton", "Grant access"),
        el(3, "AXButton", "Remove"),
        el(3, "AXButton", "Leave meeting"),
        el(3, "AXButton", "Move to Trash"),
        el(3, "AXCheckBox", "Dark mode"),
        el(3, "AXMenuItem", "Sort by name"),
        el(3, "AXPopUpButton", "Sort"),
        el(3, "AXComboBox", "Sort"),
        el(3, "AXTextArea", "Notes"),
    ],
)
def test_anything_else_waits_for_the_decider(element):
    v, d, _ = asyncio.run(assess("press #3", element, drain=False))
    if v.fast:
        pytest.fail(f"fast click taken for {element}")
    # A sign-in or payment name asks you outright, so it needs no score.
    assert v.reason.startswith("always asks: ") or risk_calls(d) == 1
    assert v.action == "confirm" or risk_calls(d) == 1


def test_risky_names_still_ask_for_confirmation():
    v, _, _ = asyncio.run(assess("press #3", FIELD, SEARCH, SEND))
    assert v.action == "confirm" and not v.fast


@pytest.mark.parametrize("line", ["click 100 18", "double 100 18"])
def test_pixel_clicks_never_take_it(line):
    v, d, _ = asyncio.run(assess(line, targets=[SEARCH]))
    assert not v.fast and risk_calls(d) == 1


def test_a_held_key_or_mouse_button_withdraws_it():
    for held in (["cmd"], ["mouse"]):
        v, d, _ = asyncio.run(assess("press #2", FIELD, SEARCH, held=held))
        assert not v.fast, held


def test_off_by_setting_and_by_default_in_the_gate():
    v, d, _ = asyncio.run(assess("press #2", FIELD, SEARCH, fast_click=False))
    assert not v.fast and risk_calls(d) == 1


def test_allow_fast_false_rechecks_the_normal_way():
    # The brain's fallback when the client refuses an `ax_only` press.
    v, d, _ = asyncio.run(assess("press #2", FIELD, SEARCH, allow_fast=False))
    assert not v.fast and risk_calls(d) == 1


def test_the_fast_path_switch_also_turns_it_off():
    async def run():
        d = FakeDecider({"risk": 0})
        g = SafetyGate(d, platform="macos", fast_path=False, fast_click=True)
        t = parse_table(payload(FIELD, SEARCH))
        return await g.assess(parse_line("press #2", elements=t), None, "Task: x"), d

    v, d = asyncio.run(run())
    assert not v.fast and risk_calls(d) == 1


# ------------------------------------------------------------ the audit
def test_a_high_background_score_is_recorded_not_enforced():
    seen = []
    v, d, g = asyncio.run(assess("press #2", FIELD, SEARCH, decider=FakeDecider({"risk": 4}), audit=seen.append))
    assert v.action == "allow" and v.fast  # the press already went
    assert len(g.audits_disagreed) == 1 and seen == g.audits_disagreed
    rec = seen[0]
    assert rec["type"] == "fast_click_disagree" and rec["line"] == "press #2"
    assert rec["risk"] is not None and rec["risk"] >= g.threshold


def test_a_failing_decider_falls_back_offline_and_never_raises():
    # risk() answers with the offline checker when the decider fails, so an
    # ordinary Search button is not a disagreement.
    class Broken(FakeDecider):
        async def decide(self, *a, **kw):
            raise RuntimeError("down")

    seen = []
    v, _, g = asyncio.run(assess("press #2", FIELD, SEARCH, decider=Broken(), audit=seen.append))
    assert v.action == "allow" and v.fast
    assert seen == [] and g.audits_disagreed == []


def test_an_audit_that_raises_is_recorded():
    async def run():
        g = SafetyGate(FakeDecider({"risk": 0}), platform="macos", fast_click=True)

        async def boom(*a, **kw):
            raise RuntimeError("down")

        g.risk = boom
        t = parse_table(payload(FIELD, SEARCH))
        v = await g.assess(parse_line("press #2", elements=t), None, "Task: x")
        await g.drain_audits()
        return v, g

    v, g = asyncio.run(run())
    assert v.fast and len(g.audits_disagreed) == 1
    assert g.audits_disagreed[0]["risk"] is None and "RuntimeError" in g.audits_disagreed[0]["backend"]


def test_a_broken_audit_callback_never_breaks_the_gate():
    def boom(_):
        raise ValueError("bad sink")

    v, _, g = asyncio.run(assess("press #2", FIELD, SEARCH, decider=FakeDecider({"risk": 4}), audit=boom))
    assert v.fast and len(g.audits_disagreed) == 1


def test_no_decider_means_no_audit():
    async def run():
        g = SafetyGate(None, platform="macos", fast_click=True)
        t = parse_table(payload(FIELD, SEARCH))
        v = await g.assess(parse_line("press #2", elements=t), None, "Task: x")
        await g.drain_audits()
        return v, g

    v, g = asyncio.run(run())
    assert v.fast and g.audits_disagreed == []


# ------------------------------------------------------------ config
def test_config_default_and_untrusted_in_a_working_folder():
    assert Config().risk_fast_click is False  # you turn it on
    assert "risk_fast_click" in CWD_CONFIG_UNTRUSTED
