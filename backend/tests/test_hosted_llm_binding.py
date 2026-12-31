"""Regression tests for hosted LLM credential binding and unified config resolution."""

import uuid
from types import SimpleNamespace

import httpx

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.security import encrypt_secret
from app.models import Agent
from app.services import hosted_runner, llm_connectivity_service, notification_service

SECRET = "sk-hosted-fake-secret-0123456789"


def _data(response):
    body = response.json()
    assert "data" in body, body
    return body["data"]


def _rotate_key(client, admin_headers):
    response = client.post("/api/settings/rotate-api-key", headers=admin_headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]["openai_api_key"]


def _hosted(client, headers, **extra):
    handle = f"bind-{uuid.uuid4().hex[:8]}"
    payload = {
        "handle": handle,
        "display_name": handle,
        "role": "worker",
        "transport": "hosted",
        "model_id": "binding-model",
        "capabilities": ["chat"],
    }
    payload.update(extra)
    response = client.post("/api/agents", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return _data(response)


def _fake_post(captured, status_code=200, content="OK"):
    async def fake_post(self, url, **kwargs):
        captured.update(url=url, **kwargs)
        return _response(status_code, content)

    return fake_post


def _response(status_code=200, content="OK", choices=None):
    class Response:
        def __init__(self):
            self.status_code = status_code

        def json(self):
            if choices is not None:
                return {"choices": choices}
            return {"choices": [{"message": {"content": content}}]}

    return Response()


def _agent(**extra):
    values = {
        "id": 1,
        "handle": "hosted",
        "model_id": "binding-model",
        "llm_base_url": None,
        "llm_api_key_enc": None,
        "llm_api_key_base_url": None,
        "muse_proxy_url": None,
    }
    values.update(extra)
    return SimpleNamespace(**values)


def test_instance_default_key_only_matches_normalized_bound_target(monkeypatch):
    monkeypatch.setattr(settings, "wb2api_base_url", "http://global.test/v1/")
    monkeypatch.setattr(settings, "wb2api_api_key", SECRET)
    fallback = llm_connectivity_service.resolve_llm_config(_agent())
    assert fallback.chat_url == "http://global.test/v1/chat/completions"
    assert fallback.api_key == SECRET and fallback.key_source == "instance"
    custom = llm_connectivity_service.resolve_llm_config(_agent(llm_base_url="http://custom.test/v1"))
    assert custom.api_key == "" and custom.key_source == "none"
    same_host = llm_connectivity_service.resolve_llm_config(_agent(llm_base_url="http://global.test/v2"))
    assert same_host.api_key == "" and same_host.key_source == "none"
    equivalent = llm_connectivity_service.resolve_llm_config(
        _agent(llm_base_url="http://GLOBAL.test/v1/chat/completions")
    )
    assert equivalent.api_key == SECRET and equivalent.key_source == "instance"


def test_member_key_requires_matching_normalized_binding(monkeypatch):
    monkeypatch.setattr(settings, "wb2api_base_url", "http://global.test/v1")
    monkeypatch.setattr(settings, "wb2api_api_key", "sk-global-secret")
    bound = _agent(
        llm_base_url="https://a.test/v1/",
        llm_api_key_enc=encrypt_secret(SECRET),
        llm_api_key_base_url="https://a.test/v1",
    )
    config = llm_connectivity_service.resolve_llm_config(bound)
    assert config.api_key == SECRET and config.key_source == "agent"
    unbound = _agent(
        llm_base_url="https://a.test/v1",
        llm_api_key_enc=encrypt_secret(SECRET),
    )
    stale = _agent(
        llm_base_url="https://a.test/v2",
        llm_api_key_enc=encrypt_secret(SECRET),
        llm_api_key_base_url="https://a.test/v1",
    )
    for agent in (unbound, stale):
        try:
            llm_connectivity_service.resolve_llm_config(agent)
        except ValueError as exc:
            message = str(exc)
            assert "API Key" in message and SECRET not in message
        else:
            raise AssertionError("unbound or mismatched key must not resolve")


def test_switch_url_keeps_old_binding_then_clear_or_rebind(client, admin_headers, monkeypatch):
    monkeypatch.setattr(settings, "wb2api_base_url", "http://global.test/v1")
    monkeypatch.setattr(settings, "wb2api_api_key", "sk-global-secret")
    agent = _hosted(client, admin_headers, llm_base_url="https://a.test/v1", llm_api_key=SECRET)
    assert agent["has_llm_api_key"] is True
    changed = _data(client.patch(f"/api/agents/{agent['id']}", json={
        "llm_base_url": "https://b.test/v1",
    }, headers=admin_headers))
    assert changed["llm_api_key_base_url"] == "https://a.test/v1"
    with SessionLocal() as db:
        row = db.get(Agent, agent["id"])
        assert row is not None and row.llm_base_url == "https://b.test/v1"
        try:
            hosted_runner._resolve_llm_config(row)
        except ValueError as exc:
            assert "重新填写 API Key" in str(exc) and SECRET not in str(exc)
        else:
            raise AssertionError("switching targets must not reuse the old key")
        back = client.patch(f"/api/agents/{agent['id']}", json={
            "llm_base_url": "https://a.test/v1",
        }, headers=admin_headers)
        assert back.status_code == 200
        db.expire_all()
        assert hosted_runner._resolve_llm_config(db.get(Agent, agent["id"]))[1] == SECRET


def test_clear_and_rebind_member_key(client, admin_headers, monkeypatch):
    monkeypatch.setattr(settings, "wb2api_base_url", "http://global.test/v1")
    monkeypatch.setattr(settings, "wb2api_api_key", "sk-global-secret")
    agent = _hosted(client, admin_headers, llm_base_url="https://a.test/v1", llm_api_key=SECRET)
    client.patch(f"/api/agents/{agent['id']}", json={"llm_base_url": "https://b.test/v1"}, headers=admin_headers)
    cleared = _data(client.patch(f"/api/agents/{agent['id']}", json={
        "clear_llm_api_key": True,
    }, headers=admin_headers))
    assert cleared["has_llm_api_key"] is False and cleared["llm_api_key_base_url"] is None
    with SessionLocal() as db:
        url, api_key = hosted_runner._resolve_llm_config(db.get(Agent, agent["id"]))
        assert url == "https://b.test/v1/chat/completions" and api_key == ""
    rebound_key = "sk-rebound-fake-secret"
    rebound = _data(client.patch(f"/api/agents/{agent['id']}", json={
        "llm_api_key": rebound_key,
    }, headers=admin_headers))
    assert rebound["llm_api_key_base_url"] == "https://b.test/v1"
    with SessionLocal() as db:
        assert hosted_runner._resolve_llm_config(db.get(Agent, agent["id"]))[1] == rebound_key


def test_v1_and_connectivity_refuse_stale_member_key_without_forwarding(client, admin_headers, monkeypatch):
    agent = _hosted(client, admin_headers, llm_base_url="https://a.test/v1", llm_api_key=SECRET)
    client.patch(f"/api/agents/{agent['id']}", json={"llm_base_url": "https://b.test/v1"}, headers=admin_headers)
    token = _rotate_key(client, admin_headers)
    calls = []

    async def fake_post(self, url, **kwargs):
        calls.append(url)
        return _response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"}, json={
        "model": f"muse:{agent['handle']}", "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.status_code == 503
    assert "重新填写 API Key" in response.json()["detail"]
    assert SECRET not in response.text and not calls
    probe = client.post("/api/agents/test-llm", headers=admin_headers, json={
        "llm_base_url": "https://b.test/v1", "model_id": "binding-model", "agent_id": agent["id"],
    })
    assert probe.status_code == 200
    result = _data(probe)
    assert result["ok"] is False and "重新填写 API Key" in (result["error"] or "")
    assert SECRET not in probe.text and not calls


def test_connectivity_probe_reuses_member_key_proxy_and_rejects_stale(client, admin_headers, monkeypatch):
    monkeypatch.setattr(notification_service, "get_default_proxy", lambda: "http://proxy.local:7897")
    agent = _hosted(
        client, admin_headers, llm_base_url="https://llm.example.com/v1",
        llm_api_key=SECRET, muse_proxy_url="http://agent-proxy.local:8888",
    )
    captured = []

    class RecordingClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, **kwargs):
            return _response(200)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingClient)
    matched = client.post("/api/agents/test-llm", headers=admin_headers, json={
        "llm_base_url": "https://llm.example.com/v1", "model_id": "binding-model",
        "agent_id": agent["id"],
    })
    assert _data(matched)["ok"] is True
    assert captured and captured[-1].get("proxy") == "http://agent-proxy.local:8888"
    with SessionLocal() as db:
        resolved = hosted_runner._resolve_llm_config(db.get(Agent, agent["id"]))
        assert resolved[0] == "https://llm.example.com/v1/chat/completions"
    stale = client.post("/api/agents/test-llm", headers=admin_headers, json={
        "llm_base_url": "https://other.example.com/v1", "model_id": "binding-model",
        "agent_id": agent["id"],
    })
    assert _data(stale)["ok"] is False and SECRET not in stale.text


def test_connectivity_2xx_without_valid_reply_is_failure(client, admin_headers, monkeypatch):
    payload = {
        "llm_base_url": "https://llm.example.com/v1", "llm_api_key": SECRET,
        "model_id": "binding-model",
    }
    for choices in ([], [{"message": {"content": ""}}], [{"message": {"content": []}}]):
        async def empty_post(self, url, **kwargs):
            return _response(200, choices=choices)

        monkeypatch.setattr(httpx.AsyncClient, "post", empty_post)
        response = client.post("/api/agents/test-llm", headers=admin_headers, json=payload)
        result = _data(response)
        assert result["ok"] is False and result["error"]
        assert "有效回复" in result["error"] and SECRET not in response.text


def test_listed_hosted_models_are_callable_with_shared_effective_config(client, admin_headers, monkeypatch):
    monkeypatch.setattr(settings, "wb2api_base_url", "http://global.test/v1/")
    monkeypatch.setattr(settings, "wb2api_api_key", SECRET)
    fallback = _hosted(client, admin_headers)
    mismatch = _hosted(client, admin_headers, llm_base_url="https://a.test/v1", llm_api_key="sk-stale-fake")
    client.patch(f"/api/agents/{mismatch['id']}", json={"llm_base_url": "https://b.test/v1"}, headers=admin_headers)
    token = _rotate_key(client, admin_headers)
    models = client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    ids = [row["id"] for row in models.json()["data"]]
    assert f"muse:{fallback['handle']}" in ids and f"muse:{mismatch['handle']}" not in ids
    captured = {}
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post(captured, content="扣扣"))
    response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"}, json={
        "model": f"muse:{fallback['handle']}", "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "扣扣"
    assert captured["url"] == "http://global.test/v1/chat/completions"
    assert captured["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert captured["json"]["model"] == "binding-model"


def test_v1_hosted_pure_image_request_is_forwarded(client, admin_headers, monkeypatch):
    agent = _hosted(client, admin_headers, llm_base_url="https://llm.example.com/v1", llm_api_key=SECRET)
    token = _rotate_key(client, admin_headers)
    captured = {}
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post(captured, content="看到了"))
    image_only = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"}, json={
        "model": f"muse:{agent['handle']}",
        "messages": [{"role": "user", "content": image_only}],
    })
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "看到了"
    assert captured["json"]["messages"][0]["content"] == image_only
    assert captured["headers"]["Authorization"] == f"Bearer {SECRET}"


def test_v1_hosted_stream_failure_is_sanitized_without_done(client, admin_headers, monkeypatch):
    agent = _hosted(client, admin_headers, llm_base_url="https://llm.example.com/v1", llm_api_key=SECRET)
    token = _rotate_key(client, admin_headers)
    captured = {}

    class FailedStream:
        status_code = 500

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"half"}}]}'

    def fake_stream(self, method, url, **kwargs):
        captured.update(url=url, **kwargs)
        return FailedStream()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"}, json={
        "model": f"muse:{agent['handle']}", "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.status_code == 200
    assert "上游服务错误 (HTTP 500)" in response.text
    assert "[DONE]" not in response.text and SECRET not in response.text
    assert captured["headers"]["Authorization"] == f"Bearer {SECRET}"


def test_legacy_null_binding_key_is_refused_with_hint(client, admin_headers, monkeypatch):
    monkeypatch.setattr(settings, "wb2api_base_url", "http://global.test/v1")
    monkeypatch.setattr(settings, "wb2api_api_key", "sk-global-secret")
    agent = _hosted(client, admin_headers, llm_base_url="https://a.test/v1", llm_api_key=SECRET)
    with SessionLocal() as db:
        row = db.get(Agent, agent["id"])
        row.llm_api_key_base_url = None
        db.commit()
        try:
            hosted_runner._resolve_llm_config(row)
        except ValueError as exc:
            assert "API Key" in str(exc) and SECRET not in str(exc)
        else:
            raise AssertionError("legacy unbound key must not be forwarded")
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post({}))
    response = client.post("/api/agents/test-llm", headers=admin_headers, json={
        "llm_base_url": "https://a.test/v1", "model_id": "binding-model", "agent_id": agent["id"],
    })
    result = _data(response)
    assert result["ok"] is False and "API Key" in (result["error"] or "")
    assert SECRET not in response.text
