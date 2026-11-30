"""Tests for the relay's session lifecycle, with fake browser and OpenAI sockets.

The relay is driven directly rather than through TestClient, which cancels the
handler as soon as the client closes and so cannot observe teardown.
"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from app import main


class FakeOpenAI:
    """Stands in for the Realtime socket. recv() blocks the way a quiet live
    session does, but gives up after `hold` seconds so a regression fails the
    test instead of hanging it."""

    def __init__(self, hold: float = 3.0):
        self.hold = hold
        self.sent: list[dict] = []
        self.recv_cancelled = False
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def send(self, data: str):
        self.sent.append(json.loads(data))

    async def recv(self):
        try:
            await asyncio.sleep(self.hold)
        except asyncio.CancelledError:
            self.recv_cancelled = True
            raise
        raise RuntimeError("recv was never cancelled")


class FakeBrowser:
    """A browser that connects and leaves after `stay` seconds."""

    def __init__(self, query: dict, stay: float = 0.05):
        self.query_params = query
        self.stay = stay
        self.sent: list[str] = []

    async def accept(self):
        pass

    async def receive_text(self):
        await asyncio.sleep(self.stay)
        raise WebSocketDisconnect(1000)

    async def send_text(self, text: str):
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str | None = None):
        pass


@pytest.fixture
def fake_openai(monkeypatch):
    fake = FakeOpenAI()
    monkeypatch.setattr(main.websockets, "connect", lambda *a, **k: fake)
    monkeypatch.setattr(main.crud, "get_or_create_user", AsyncMock())
    return fake


async def _run(browser):
    await asyncio.wait_for(main.websocket_relay(browser), timeout=2)


@pytest.mark.asyncio
async def test_browser_disconnect_closes_the_openai_session(fake_openai):
    await _run(FakeBrowser({"user_id": "u1", "name": "Test"}))

    assert fake_openai.recv_cancelled
    assert fake_openai.closed


@pytest.mark.asyncio
async def test_session_is_configured_for_the_server_side_gate(fake_openai):
    """create_response must be off, or OpenAI answers before the gate runs."""
    await _run(FakeBrowser({"user_id": "u1", "name": "Test"}))

    session = next(e for e in fake_openai.sent if e["type"] == "session.update")
    assert session["session"]["audio"]["input"]["turn_detection"]["create_response"] is False
