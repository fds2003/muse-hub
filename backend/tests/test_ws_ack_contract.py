"""WebSocket subscription ACK contract for reconnect-safe catch-up."""

from app.core.security import create_access_token


def _general_channel(client, admin_headers):
    response = client.get("/api/channels?page=1&page_size=10", headers=admin_headers)
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    return items[0]["id"]


def test_subscribe_ack_echoes_connection_and_request_ids(client, admin_headers):
    token = create_access_token("1", "admin")
    channel_id = _general_channel(client, admin_headers)
    with client.websocket_connect(f"/api/ws?token={token}") as first:
        first.send_json({"type": "subscribe", "channel_id": channel_id, "req_id": "req-1"})
        ack = first.receive_json()
        assert ack["type"] == "ack" and ack["action"] == "subscribe"
        assert ack["channel_id"] == channel_id and ack["req_id"] == "req-1"
        assert len(ack["conn_id"]) == 32
        with client.websocket_connect(f"/api/ws?token={token}") as second:
            second.send_json({"type": "subscribe", "channel_id": channel_id})
            other = second.receive_json()
            assert other["conn_id"] and other["conn_id"] != ack["conn_id"]
            assert "req_id" not in other


def test_missing_channel_error_keeps_connection_id(client, admin_headers):
    token = create_access_token("1", "admin")
    with client.websocket_connect(f"/api/ws?token={token}") as ws:
        ws.send_json({"type": "subscribe", "channel_id": 999999, "req_id": "r-bad"})
        error = ws.receive_json()
        assert error["type"] == "error" and error["req_id"] == "r-bad"
        assert len(error["conn_id"]) == 32
