"""Observability contract: request correlation and body-free stage metrics."""

from app.core import observability


def test_request_id_is_echoed_and_generated(client):
    echoed = client.get("/api/health", headers={"X-Request-ID": "obs-test-123"})
    assert echoed.status_code == 200
    assert echoed.headers["X-Request-ID"] == "obs-test-123"
    generated = client.get("/api/health")
    assert generated.headers.get("X-Request-ID")


def test_ready_reports_isolated_stage_metrics_without_payloads(client):
    observability.record("test.stage", 0.012)
    observability.record("test.stage", 0.02, result="error", run_id=9)
    response = client.get("/api/health/ready")
    assert response.status_code == 200
    data = response.json()["data"]
    assert "stages" in data and "test.stage" in data["stages"]
    stage = data["stages"]["test.stage"]
    assert stage["count"] >= 2
    assert stage["errors"] >= 1
    assert stage["p95_seconds"] > 0
    assert "content" not in response.text and "api_key" not in response.text.lower()


def test_message_post_records_commit_and_notify_stages(client, admin_headers):
    slug = "obs-stage-channel"
    channel = client.post(
        "/api/channels",
        json={"slug": slug, "name": "Obs", "topic": "observability", "max_hops": 2},
        headers=admin_headers,
    )
    if channel.status_code == 409:
        channel_id = client.get(
            "/api/channels?page=1&page_size=100", headers=admin_headers
        ).json()["data"]["items"][0]["id"]
    else:
        channel_id = channel.json()["data"]["id"]
    posted = client.post(
        f"/api/channels/{channel_id}/messages",
        json={"content": "observability probe", "dispatch_mode": "chat"},
        headers={**admin_headers, "X-Request-ID": "obs-msg-1"},
    )
    assert posted.status_code == 201, posted.text
    data = client.get("/api/health/ready").json()["data"]["stages"]
    assert "message.commit" in data and "message.notify" in data
    assert data["message.commit"]["count"] >= 1
    assert data["message.notify"]["count"] >= 1
