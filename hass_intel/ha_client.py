"""Home Assistant REST + WebSocket client."""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any, AsyncIterator

import aiohttp

log = logging.getLogger(__name__)


class HAError(Exception):
    pass


class HAClient:
    def __init__(self, url: str, token: str, session: aiohttp.ClientSession):
        self.url = url.rstrip("/")
        self.token = token
        self.session = session

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    async def get(self, path: str, params: dict | None = None) -> Any:
        async with self.session.get(
            f"{self.url}{path}", headers=self._headers, params=params,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as resp:
            if resp.status >= 400:
                raise HAError(f"GET {path} -> {resp.status}: {(await resp.text())[:300]}")
            return await resp.json()

    async def post(self, path: str, payload: dict | None = None) -> Any:
        async with self.session.post(
            f"{self.url}{path}", headers=self._headers, json=payload or {},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status >= 400:
                raise HAError(f"POST {path} -> {resp.status}: {(await resp.text())[:300]}")
            if resp.content_type == "application/json":
                return await resp.json()
            return await resp.text()

    async def call_service(self, domain: str, service: str, data: dict) -> Any:
        return await self.post(f"/api/services/{domain}/{service}", data)

    def websocket(self) -> "HAWebSocket":
        return HAWebSocket(self)


class HAWebSocket:
    """One authenticated WebSocket connection with command/response and event streaming."""

    def __init__(self, client: HAClient):
        self.client = client
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._events: asyncio.Queue = asyncio.Queue(maxsize=10000)
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None

    async def __aenter__(self) -> "HAWebSocket":
        url = self.client.url.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
        self._ws = await self.client.session.ws_connect(
            f"{url}/api/websocket", heartbeat=30, max_msg_size=64 * 1024 * 1024
        )
        msg = await self._ws.receive_json()
        if msg.get("type") != "auth_required":
            raise HAError(f"unexpected handshake: {msg}")
        await self._ws.send_json({"type": "auth", "access_token": self.client.token})
        msg = await self._ws.receive_json()
        if msg.get("type") != "auth_ok":
            raise HAError(f"authentication failed: {msg.get('message', msg)}")
        log.info("Connected to Home Assistant %s", msg.get("ha_version", ""))
        self._reader = asyncio.create_task(self._read_loop())
        return self

    async def __aexit__(self, *exc) -> None:
        if self._reader:
            self._reader.cancel()
        if self._ws and not self._ws.closed:
            await self._ws.close()

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                data = msg.json()
                # HA may batch several messages into one JSON array
                for item in data if isinstance(data, list) else [data]:
                    self._dispatch(item)
        finally:
            err = HAError("websocket closed")
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            await self._events.put(None)  # end-of-stream marker

    def _dispatch(self, item: dict) -> None:
        if item.get("type") == "event":
            try:
                self._events.put_nowait(item["event"])
            except asyncio.QueueFull:
                log.warning("event queue full; dropping event")
            return
        fut = self._pending.pop(item.get("id"), None)
        if fut and not fut.done():
            if item.get("success", True):
                fut.set_result(item.get("result"))
            else:
                fut.set_exception(HAError(str(item.get("error"))))

    async def command(self, type_: str, **payload: Any) -> Any:
        assert self._ws is not None
        msg_id = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        await self._ws.send_json({"id": msg_id, "type": type_, **payload})
        return await asyncio.wait_for(fut, timeout=60)

    async def events(self, event_type: str | None = None) -> AsyncIterator[dict]:
        """Subscribe to events (all types when event_type is None) and yield them."""
        payload = {"event_type": event_type} if event_type else {}
        await self.command("subscribe_events", **payload)
        while True:
            ev = await self._events.get()
            if ev is None:
                raise HAError("websocket closed")
            yield ev
