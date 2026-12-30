"""P0-3 hosted run claim, completion, fault injection and restart recovery."""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Agent, AgentRun, Message, Task
from app.models.base import utcnow
from app.services import bootstrap, hosted_runner, task_service


def _channel(client, headers):
    slug = f"p03-{uuid.uuid4().hex[:8]}"
    response = client.post("/api/channels", json={"slug": slug, "name": slug}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _member(client, headers, channel_id, agent_id):
    response = client.post(
        f"/api/channels/{channel_id}/members", json={"agent_id": agent_id}, headers=headers
    )
    assert response.status_code == 201, response.text


def _create_task(client, headers, channel_id, assignee_id=None, review_mode="auto", depends_on=None):
    payload = {
        "channel_id": channel_id, "title": f"t-{uuid.uuid4().hex[:6]}",
        "instruction": "finish work", "assignee_agent_id": assignee_id,
        "required_tags": [], "priority": "normal", "review_mode": review_mode,
        "depends_on_task_id": depends_on,
    }
    response = client.post("/api/tasks", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _run_for_task(client, headers, agent_id):
    with SessionLocal() as db:
        run = db.scalar(
            select(AgentRun).where(AgentRun.agent_id == agent_id, AgentRun.task_id.is_not(None))
            .order_by(AgentRun.id.desc())
        )
        assert run is not None
        return run.id


def _plain_run(client, headers, agent_factory, **agent_kw):
    agent = agent_factory(transport="hosted", model_id="mock-model", **agent_kw)
    channel = _channel(client, headers)
    _member(client, headers, channel["id"], agent["id"])
    response = client.post(
        f"/api/channels/{channel['id']}/messages",
        json={"content": f"@{agent['handle']} hello"}, headers=headers,
    )
    assert response.status_code == 201, response.text
    with SessionLocal() as db:
        run = db.scalar(
            select(AgentRun).where(AgentRun.agent_id == agent["id"]).order_by(AgentRun.id.desc())
        )
        return agent, channel, run.id


def _task_run(client, headers, agent_factory, review_mode="auto", depends_on=None):
    agent = agent_factory(transport="hosted", model_id="mock-model")
    channel = _channel(client, headers)
    _member(client, headers, channel["id"], agent["id"])
    task = _create_task(client, headers, channel["id"], agent["id"], review_mode, depends_on)
    return agent, channel, task["id"], _run_for_task(client, headers, agent["id"])


def _prepare(run_id, agent_id):
    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        prepared = hosted_runner._prepare_run(db, run, db.get(Agent, agent_id))
        assert prepared is not None
        return prepared[1], run.attempt_token


def _count_messages(channel_id, sender_type=None):
    with SessionLocal() as db:
        statement = select(Message).where(Message.channel_id == channel_id)
        if sender_type:
            statement = statement.where(Message.sender_type == sender_type)
        return list(db.scalars(statement).all())


def _finish(run_id, agent_id, task_id, lease_token, reply, attempt_token):
    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        task = db.get(Task, task_id) if task_id is not None else SimpleNamespace(id=None)
        return asyncio.run(hosted_runner._finish_success(
            db, run, db.get(Agent, agent_id), task, lease_token, reply, attempt_token
        ))


def test_plain_run_claim_race_keeps_winner_state(client, admin_headers, agent_factory):
    agent, _channel_data, run_id = _plain_run(client, admin_headers, agent_factory)
    with SessionLocal() as stale:
        stale_run = stale.get(AgentRun, run_id)
        with SessionLocal() as winner:
            prepared = hosted_runner._prepare_run(
                winner, winner.get(AgentRun, run_id), winner.get(Agent, agent["id"])
            )
            assert prepared is not None
        assert hosted_runner._prepare_run(stale, stale_run, stale.get(Agent, agent["id"])) is None
    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        assert run.status == "running" and run.attempt_token
        assert db.get(Agent, agent["id"]).status == "working"


def test_task_run_claim_race_keeps_winner_state(client, admin_headers, agent_factory):
    agent, _channel_data, task_id, run_id = _task_run(client, admin_headers, agent_factory)
    with SessionLocal() as stale:
        stale_run = stale.get(AgentRun, run_id)
        with SessionLocal() as winner:
            prepared = hosted_runner._prepare_run(
                winner, winner.get(AgentRun, run_id), winner.get(Agent, agent["id"])
            )
            assert prepared is not None
        assert hosted_runner._prepare_run(stale, stale_run, stale.get(Agent, agent["id"])) is None
    with SessionLocal() as db:
        assert db.get(AgentRun, run_id).status == "running"
        task = db.get(Task, task_id)
        assert task.status == "running" and task.lease_token


def test_claim_fault_mid_transaction_fails_run_and_task(client, admin_headers, agent_factory, monkeypatch):
    """A fault after claim fails the run and task atomically instead of re-queueing."""
    agent, _channel_data, task_id, run_id = _task_run(client, admin_headers, agent_factory)

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected claim fault")

    monkeypatch.setattr(hosted_runner, "_add_step", boom)
    asyncio.run(hosted_runner.process_run(run_id, agent["id"]))
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        run = db.get(AgentRun, run_id)
        assert task.status == "failed" and task.lease_token is None
        assert run.status == "failed" and run.error_detail == "injected claim fault"
        assert db.get(Agent, agent["id"]).status == "idle"


def test_completion_fault_rolls_back_reply_and_downstream(client, admin_headers, agent_factory, monkeypatch):
    agent, channel, task_id, run_id = _task_run(client, admin_headers, agent_factory)
    child = _create_task(client, admin_headers, channel["id"], agent["id"], depends_on=task_id)
    lease_token, attempt_token = _prepare(run_id, agent["id"])
    original = task_service.wake_downstream_tasks

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected wake fault")

    monkeypatch.setattr(task_service, "wake_downstream_tasks", boom)
    with pytest.raises(RuntimeError):
        _finish(run_id, agent["id"], task_id, lease_token, "reply-1", attempt_token)
    with SessionLocal() as db:
        assert not _count_messages(channel["id"], "agent")
        assert db.get(Task, task_id).status == "running"
        assert db.get(AgentRun, run_id).status == "running"
        child_runs = db.scalars(select(AgentRun).where(AgentRun.task_id == child["id"])).all()
        assert list(child_runs) == []
    monkeypatch.setattr(task_service, "wake_downstream_tasks", original)
    _finish(run_id, agent["id"], task_id, lease_token, "reply-1", attempt_token)
    with SessionLocal() as db:
        assert db.get(Task, task_id).status == "done"
        assert db.get(AgentRun, run_id).status == "done"
        child_runs = list(db.scalars(select(AgentRun).where(AgentRun.task_id == child["id"])).all())
        assert [run.status for run in child_runs] == ["queued"]
        replies = [item for item in _count_messages(channel["id"], "agent") if item.content == "reply-1"]
        assert len(replies) == 1


def test_broadcast_failure_keeps_committed_plain_success(client, admin_headers, agent_factory, monkeypatch):
    agent, channel, run_id = _plain_run(client, admin_headers, agent_factory)

    async def fake_wb2api(_agent, _task, _context):
        return "committed reply"

    async def broken_broadcast(*_args, **_kwargs):
        raise RuntimeError("ws down")

    monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)
    monkeypatch.setattr(hosted_runner.manager, "broadcast", broken_broadcast)
    asyncio.run(hosted_runner.process_run(run_id, agent["id"]))
    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        assert run.status == "done" and run.error_detail is None
        assert db.get(Agent, agent["id"]).status == "idle"
        messages = _count_messages(channel["id"])
        assert [m.content for m in messages if m.content == "committed reply"] == ["committed reply"]
        assert [m.content for m in messages if m.sender_type == "system"] == []


def test_broadcast_failure_keeps_committed_task_success(client, admin_headers, agent_factory, monkeypatch):
    agent, channel, task_id, run_id = _task_run(client, admin_headers, agent_factory)

    async def fake_wb2api(_agent, _task, _context):
        return "task reply"

    async def broken_broadcast(*_args, **_kwargs):
        raise RuntimeError("ws down")

    monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)
    monkeypatch.setattr(hosted_runner.manager, "broadcast", broken_broadcast)
    asyncio.run(hosted_runner.process_run(run_id, agent["id"]))
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        run = db.get(AgentRun, run_id)
        assert task.status == "done" and task.result_summary == "task reply"
        assert run.status == "done"
        messages = _count_messages(channel["id"])
        assert [m.content for m in messages if m.content == "task reply"] == ["task reply"]
        assert [m.content for m in messages if m.sender_type == "system"] == []


def test_human_review_completion_waits_then_wakes_downstream(client, admin_headers, agent_factory, monkeypatch):
    agent, channel, task_id, run_id = _task_run(
        client, admin_headers, agent_factory, review_mode="human"
    )
    child = _create_task(client, admin_headers, channel["id"], agent["id"], depends_on=task_id)

    async def fake_wb2api(_agent, _task, _context):
        return "review me"

    monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)
    asyncio.run(hosted_runner.process_run(run_id, agent["id"]))
    with SessionLocal() as db:
        task, run, stored_agent = db.get(Task, task_id), db.get(AgentRun, run_id), db.get(Agent, agent["id"])
        assert task.status == "waiting_human" and task.result_summary == "review me"
        assert run.status == "waiting_approval" and run.finished_at is None
        assert stored_agent.status == "waiting_human" and stored_agent.current_task_id == task_id
        assert list(db.scalars(select(AgentRun).where(AgentRun.task_id == child["id"])).all()) == []
    response = client.post(
        f"/api/tasks/{task_id}/review", json={"action": "approve"}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    with SessionLocal() as db:
        assert db.get(Task, task_id).status == "done"
        child_runs = list(db.scalars(select(AgentRun).where(AgentRun.task_id == child["id"])).all())
        assert [run.status for run in child_runs] == ["queued"]


def test_expired_lease_rejected_before_reaper_and_reaper_closes_run(client, admin_headers, agent_factory):
    agent, channel, task_id, run_id = _task_run(client, admin_headers, agent_factory)
    lease_token, attempt_token = _prepare(run_id, agent["id"])
    with SessionLocal() as db:
        task = db.get(Task, task_id)
        task.lease_expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    with pytest.raises(Exception):
        _finish(run_id, agent["id"], task_id, lease_token, "late reply", attempt_token)
    with SessionLocal() as db:
        assert db.get(Task, task_id).status == "running"
        assert not [m for m in _count_messages(channel["id"], "agent") if m.content == "late reply"]
        assert task_service.expire_stale_leases(db) == 1
    with SessionLocal() as db:
        task, run, stored_agent = db.get(Task, task_id), db.get(AgentRun, run_id), db.get(Agent, agent["id"])
        assert task.status == "failed" and task.error_detail == "lease_expired"
        assert run.status == "failed" and run.error_detail == "lease_expired"
        assert stored_agent.status == "idle" and stored_agent.current_task_id is None
    asyncio.run(hosted_runner._fail_run(
        SessionLocal(), run_id, agent["id"], "old failure",
        attempt_token=attempt_token, lease_token=lease_token,
    ))
    with SessionLocal() as db:
        assert db.get(Task, task_id).status == "failed"
        assert not [m for m in _count_messages(channel["id"], "system") if "old failure" in m.content]


def test_cancel_then_requeue_blocks_old_attempt_success_and_failure(client, admin_headers, agent_factory, monkeypatch):
    agent, channel, task_id, run_id = _task_run(client, admin_headers, agent_factory)
    lease_token, attempt_token = _prepare(run_id, agent["id"])
    cancelled = client.patch(f"/api/tasks/{task_id}", json={"status": "cancelled"}, headers=admin_headers)
    assert cancelled.status_code == 200, cancelled.text
    with SessionLocal() as db:
        assert db.get(AgentRun, run_id).status == "cancelled"
        assert db.get(Agent, agent["id"]).status == "idle"
    requeued = client.post(f"/api/tasks/{task_id}/requeue", json={}, headers=admin_headers)
    assert requeued.status_code == 200, requeued.text
    with pytest.raises(Exception):
        _finish(run_id, agent["id"], task_id, lease_token, "old reply", attempt_token)
    with SessionLocal() as db:
        asyncio.run(hosted_runner._fail_run(
            db, run_id, agent["id"], "old failure",
            attempt_token=attempt_token, lease_token=lease_token,
        ))
    with SessionLocal() as db:
        assert db.get(Task, task_id).status == "pending"
        assert db.get(AgentRun, run_id).status == "queued"
        assert not _count_messages(channel["id"], "agent")
        assert not [m for m in _count_messages(channel["id"], "system") if "old failure" in m.content]

    async def fake_wb2api(_agent, _task, _context):
        return "new reply"

    monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)
    asyncio.run(hosted_runner.run_once(limit_per_agent=3))
    with SessionLocal() as db:
        assert db.get(Task, task_id).status == "done"
        replies = [m.content for m in _count_messages(channel["id"], "agent")]
        assert replies.count("new reply") == 1 and "old reply" not in replies
    with pytest.raises(Exception):
        _finish(run_id, agent["id"], task_id, lease_token, "old reply again", attempt_token)
    assert [m.content for m in _count_messages(channel["id"], "agent")].count("new reply") == 1


def test_recovery_only_touches_local_runner_state(client, admin_headers, agent_factory, monkeypatch):
    hosted = agent_factory(transport="hosted", model_id="mock-model")
    external = agent_factory(transport="external_poll", model_id="mock-model")
    channel = _channel(client, admin_headers)
    _member(client, admin_headers, channel["id"], hosted["id"])
    _member(client, admin_headers, channel["id"], external["id"])
    hosted_task = _create_task(client, admin_headers, channel["id"], hosted["id"])
    external_task = _create_task(client, admin_headers, channel["id"], external["id"])
    _prepare(_run_for_task(client, admin_headers, hosted["id"]), hosted["id"])
    with SessionLocal() as db:
        ext_run = db.scalar(select(AgentRun).where(AgentRun.task_id == external_task["id"]))
        ext_task = db.get(Task, external_task["id"])
        ext_task.status, ext_task.lease_token = "running", "external-lease"
        ext_task.lease_expires_at = utcnow() + timedelta(minutes=5)
        ext_run.status = "running"
        ext_agent = db.get(Agent, external["id"])
        ext_agent.status = "working"
        db.commit()
    with SessionLocal() as db:
        assert bootstrap.recover_orphaned_runs(db) >= 1
        assert db.get(AgentRun, _run_for_task(client, admin_headers, hosted["id"])).status == "failed"
        assert db.get(Task, hosted_task["id"]).status == "failed"
        assert db.get(Agent, hosted["id"]).status == "idle"
        assert db.get(AgentRun, ext_run.id).status == "running"
        stored_task = db.get(Task, external_task["id"])
        assert stored_task.status == "running" and stored_task.lease_token == "external-lease"
        assert db.get(Agent, external["id"]).status == "working"
    calls = []

    async def fake_wb2api(agent_obj, _task, _context):
        calls.append(agent_obj.id)
        return "should not replay"

    monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)
    asyncio.run(hosted_runner.run_once(limit_per_agent=3))
    assert hosted["id"] not in calls and external["id"] not in calls


def test_persistent_claim_fault_fails_run_instead_of_requeueing(client, admin_headers, agent_factory, monkeypatch):
    """A prepare-stage failure must fail the run, not re-queue it forever."""
    agent, _channel_data, run_id = _plain_run(client, admin_headers, agent_factory)

    def boom(*_args, **_kwargs):
        raise RuntimeError("persistent prepare fault")

    monkeypatch.setattr(hosted_runner, "_add_step", boom)
    asyncio.run(hosted_runner.process_run(run_id, agent["id"]))

    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        assert run.status == "failed"
        assert run.error_detail == "persistent prepare fault"
        assert db.get(Agent, agent["id"]).status == "idle"
