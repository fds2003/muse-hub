"""First-message send receipt states: delivered, no executor and design non-trigger."""

from __future__ import annotations

import uuid

from app.core.db import SessionLocal
from app.models import Channel, Message


def _channel(client, headers, name="receipt"):
    slug = f"receipt-{uuid.uuid4().hex[:8]}"
    response = client.post(
        "/api/channels",
        json={"slug": slug, "name": name, "topic": "receipt test", "max_hops": 3},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _post(client, headers, channel_id, content="hello"):
    response = client.post(
        f"/api/channels/{channel_id}/messages",
        json={"content": content, "dispatch_mode": "chat"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def test_first_message_with_hosted_agent_is_dispatched(client, admin_headers, agent_factory):
    agent = agent_factory(transport="hosted")
    channel = _channel(client, admin_headers)
    member = client.post(
        f"/api/channels/{channel['id']}/members",
        json={"agent_id": agent["id"], "auto_reply": True},
        headers=admin_headers,
    )
    assert member.status_code == 201, member.text
    receipt = _post(client, admin_headers, channel["id"])
    assert receipt["triggered_agent_ids"] == [agent["id"]]
    assert receipt["routing_strategy"] in ("router", "mention", "discuss")
    assert receipt["hop_limit_reached"] is False


def test_first_message_without_available_agent_is_saved_but_undispatched(
    client, admin_headers, agent_factory
):
    # An external agent that has not completed its handshake is not available.
    agent = agent_factory(transport="external_mcp")
    channel = _channel(client, admin_headers)
    member = client.post(
        f"/api/channels/{channel['id']}/members",
        json={"agent_id": agent["id"], "auto_reply": True},
        headers=admin_headers,
    )
    assert member.status_code == 201, member.text
    receipt = _post(client, admin_headers, channel["id"])
    assert receipt["triggered_agent_ids"] == []
    assert receipt["routing_strategy"] == "router"
    assert receipt["hop_limit_reached"] is False


def test_first_message_in_muted_channel_is_saved_by_design(client, admin_headers):
    channel = _channel(client, admin_headers)
    muted = client.post(
        f"/api/channels/{channel['id']}/mute",
        json={"muted": True},
        headers=admin_headers,
    )
    assert muted.status_code == 200, muted.text
    receipt = _post(client, admin_headers, channel["id"])
    assert receipt["triggered_agent_ids"] == []
    assert receipt["routing_strategy"] == "muted"
    assert receipt["hop_limit_reached"] is False
    with SessionLocal() as db:
        saved = db.get(Message, receipt["id"])
        assert saved is not None and saved.channel_id == channel["id"]
        assert db.get(Channel, channel["id"]).is_muted is True
