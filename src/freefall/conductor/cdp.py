"""A small Chrome DevTools Protocol client: one websocket per target."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


class CdpError(RuntimeError):
    pass


def http_json(port: int, path: str, method: str = "GET", timeout: float = 5.0) -> Any:
    """GET/PUT a DevTools HTTP endpoint on localhost. Some endpoints answer
    plain text ("Target is closing"); those come back as the string."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body.decode("utf-8", "replace")


class CdpSession:
    """Request/response over one target's websocket; events go to listeners."""

    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self._ws = None
        self._n = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._listeners: list = []
        self._closed = False
        self.reconnects = 0
        # Called after a reconnect, to set the session up again (e.g. focus
        # emulation, which Chrome keeps per connection).
        self.on_reconnect = None

    async def open(self) -> "CdpSession":
        self._ws = await connect(self.ws_url, max_size=None)
        self._reader = asyncio.create_task(self._read())
        return self

    async def _reconnect(self) -> None:
        if self._reader:
            self._reader.cancel()
        await self.open()
        self.reconnects += 1
        if self.on_reconnect is not None:
            await self.on_reconnect()

    async def close(self) -> None:
        self._closed = True
        if self._reader:
            self._reader.cancel()
        if self._ws is not None:
            await self._ws.close()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CdpError("session closed"))
        self._pending.clear()

    def on_event(self, fn) -> None:
        self._listeners.append(fn)

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                else:
                    for fn in list(self._listeners):
                        fn(msg.get("method"), msg.get("params", {}))
        except Exception as exc:  # connection dropped: fail everything waiting
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CdpError(f"connection lost: {exc}"))
            self._pending.clear()

    async def call(self, method: str, timeout: float = 20.0, **params) -> dict:
        """One request. A dropped connection (Chrome closes a page's socket
        now and then, e.g. around a navigation) is reopened to the same
        target once and the request sent again."""
        try:
            return await self._call(method, timeout, params)
        except (ConnectionClosed, CdpError) as exc:
            if self._closed or (isinstance(exc, CdpError) and "connection lost" not in str(exc)):
                raise
        try:
            await self._reconnect()
        except Exception as exc:
            raise CdpError(f"{method}: connection lost and could not reconnect: {exc}") from None
        try:
            return await self._call(method, timeout, params)
        except ConnectionClosed as exc:
            raise CdpError(f"{method}: connection lost: {exc}") from None

    async def _call(self, method: str, timeout: float, params: dict) -> dict:
        if self._ws is None:
            raise CdpError("session not open")
        self._n += 1
        n = self._n
        fut = asyncio.get_running_loop().create_future()
        self._pending[n] = fut
        await self._ws.send(json.dumps({"id": n, "method": method, "params": params}))
        try:
            async with asyncio.timeout(timeout):  # not wait_for: see tests/test_no_wait_for.py
                msg = await fut
        finally:
            self._pending.pop(n, None)
        if "error" in msg:
            raise CdpError(f"{method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result", {})

    async def eval(self, expression: str, timeout: float = 20.0) -> Any:
        r = await self.call(
            "Runtime.evaluate", timeout=timeout, expression=expression, returnByValue=True, awaitPromise=True
        )
        if r.get("exceptionDetails"):
            raise CdpError(f"page script failed: {r['exceptionDetails'].get('text', '')}")
        return r.get("result", {}).get("value")
