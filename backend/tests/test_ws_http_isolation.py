"""Blocked slow WS subscriber must not hold up HTTP message submission."""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import httpx

from app.main import app
from app.realtime.hub import manager


def test_http_message_post_not_blocked_by_slow_ws_connection(client, admin_headers):
    """POST /messages still completes promptly while a slow socket is blocked mid-send."""
    slug = f"slow-http-{uuid.uuid4().hex[:8]}"
    created = client.post(
        "/api/channels",
        json={"slug": slug, "name": "Slow HTTP", "topic": "isolation", "max_hops": 3},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    channel_id = created.json()["data"]["id"]

    async def body():
        gate = asyncio.Event()
        slow = MagicMock()
        slow.accept = AsyncMock()
        slow.send_json = AsyncMock(side_effect=gate.wait)
        await manager.connect(slow)
        await manager.subscribe(slow, channel_id)
        await asyncio.sleep(0.02)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            response = await asyncio.wait_for(
                http.post(
                    f"/api/channels/{channel_id}/messages",
                    json={"content": "fast http beside slow ws", "dispatch_mode": "chat"},
                    headers=admin_headers,
                ),
                timeout=2.0,
            )
        assert response.status_code == 201, response.text
        gate.set()
        await asyncio.sleep(0.02)
        manager.disconnect(slow)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(body())
    finally:
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()
