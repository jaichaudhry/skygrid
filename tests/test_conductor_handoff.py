"""Freefall's push to talk and typing, handed to a running Conductor."""

import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.conductor import handoff
from freefall.server.session import Session


@pytest.fixture
def state(tmp_path, monkeypatch):
    f = tmp_path / "conductor.json"
    monkeypatch.setattr(handoff, "STATE_FILE", f)
    monkeypatch.delenv("FREEFALL_CONDUCTOR", raising=False)
    return f


def test_running_needs_a_live_local_conductor(state, monkeypatch):
    assert handoff.running() is None  # no file
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:8765/", "token": "t"}))
    assert handoff.running()["token"] == "t"
    monkeypatch.setenv("FREEFALL_CONDUCTOR", "off")
    assert handoff.running() is None
    monkeypatch.delenv("FREEFALL_CONDUCTOR")
    state.write_text(json.dumps({"pid": 999999, "url": "http://127.0.0.1:8765/", "token": "t"}))
    assert handoff.running() is None  # left behind by one that crashed
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://example.com/", "token": "t"}))
    assert handoff.running() is None  # never anywhere but this Mac


def _session(stt="apple"):
    s = Session(Config(stt=stt))
    s.emit = AsyncMock()
    s.start = AsyncMock()
    return s


def test_speech_goes_to_the_conductor_when_one_runs(state, monkeypatch):
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1/", "token": "t"}))
    said = []

    async def fake_say(text, st=None):
        said.append(text)
        return {"ok": True, "reply": "→ slack: tell robin hi"}

    monkeypatch.setattr(handoff, "say", fake_say)
    s = _session()
    try:
        asyncio.run(s.listen(b"", transcript="tell robin hi"))
        assert said == ["tell robin hi"] and not s.start.called
        kinds = [(c.args[0], c.kwargs.get("role"), c.kwargs.get("text")) for c in s.emit.call_args_list]
        assert ("live.transcript", "agent", "→ slack: tell robin hi") in kinds
    finally:
        asyncio.run(s.close())


def test_without_a_conductor_speech_starts_freefalls_own_task(state):
    s = _session()
    try:
        asyncio.run(s.listen(b"", transcript="open the downloads folder"))
        s.start.assert_awaited_once()
    finally:
        asyncio.run(s.close())


def test_apple_speech_lets_the_app_transcribe(state):
    s = _session()
    try:
        asyncio.run(s.listen(b"\x00\x10" * 4000))
        name, kw = s.emit.call_args.args[0], s.emit.call_args.kwargs
        assert name == "error" and kw["speech_fallback"] is True and kw["code"] == "audio"
        assert not s.start.called
    finally:
        asyncio.run(s.close())


def test_live_sentences_go_to_the_conductor_and_its_reply_is_spoken(state, monkeypatch):
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1/", "token": "t"}))
    sent = []

    async def fake_say(text, st=None, live=False):
        sent.append((text, live))
        return {"ignored": True} if "dinner" in text else {"ok": True, "reply": "Volume 30"}

    monkeypatch.setattr(handoff, "say", fake_say)
    s = _session()
    try:
        asyncio.run(
            s.receive(json.dumps({"type": "input.text.append", "data": {"text": "what's for dinner", "live": True}}))
        )
        assert s.emit.call_count == 0  # not for us: nothing shown, nothing said
        asyncio.run(
            s.receive(json.dumps({"type": "input.text.append", "data": {"text": "spotify volume 30", "live": True}}))
        )
        assert sent == [("what's for dinner", True), ("spotify volume 30", True)]
        assert ("say",) == s.emit.call_args.args and s.emit.call_args.kwargs == {"text": "Volume 30"}
        assert not s.start.called
    finally:
        asyncio.run(s.close())


def test_each_question_the_conductor_waits_on_is_said_once(state, monkeypatch):
    state.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1/", "token": "t"}))
    polls = []

    async def fake_asking(st=None):
        polls.append(1)
        if len(polls) >= 3:
            state.unlink()  # the Conductor ended: the watch stops
        return [{"id": 4, "task": "slack-7", "say": "Send 'hi' to robin? Say yes or no."}]

    monkeypatch.setattr(handoff, "asking", fake_asking)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    s = _session()
    try:
        asyncio.run(s._asking_loop())
        says = [c for c in s.emit.call_args_list if c.args == ("say",)]
        assert len(says) == 1 and says[0].kwargs["text"].startswith("Send 'hi' to robin?")
    finally:
        s.emit = AsyncMock()
        asyncio.run(s.close())


def test_on_windows_no_conductor_is_looked_for(monkeypatch, tmp_path):
    """os.kill(pid, 0) only looks on macOS; on Windows it sends Ctrl+C."""
    state = tmp_path / "conductor.json"
    state.write_text(json.dumps({"url": "http://127.0.0.1:1", "token": "t", "pid": os.getpid()}))
    monkeypatch.setattr(handoff, "STATE_FILE", state)
    monkeypatch.delenv("FREEFALL_CONDUCTOR", raising=False)
    assert handoff.running() is not None
    monkeypatch.setattr(handoff.os, "kill", lambda *a: pytest.fail("signalled"))
    monkeypatch.setattr(handoff.sys, "platform", "win32")
    assert handoff.running() is None
