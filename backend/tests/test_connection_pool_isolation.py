"""P0: direct Muse runs must not hold a DB connection during network I/O.

Regression guard for the QueuePool exhaustion seen in production: process_run
used a single ``with SessionLocal() as db`` wrapping the whole Meta round-trip,
so every in-flight direct agent pinned one connection for the full wait. With
the default 5+10 pool that exhausts under a handful of concurrent agents and
every other DB call (health checks included) then times out.
"""

import asyncio
import threading
import uuid

from sqlalchemy import select

from app.core.db import SessionLocal, engine
from app.models import AgentRun
from app.services import hosted_runner, muse_direct_client
from app.services.muse_direct_runtime import runs as runs_module


def _data(response):
    assert response.status_code < 400, response.text
    body = response.json()
    assert set(body) == {"data"}, response.text
    return body["data"]


def _create_channel(client, headers, name):
    slug = f"{name}-{uuid.uuid4().hex[:8]}"
    return _data(client.post(
        "/api/channels", json={"slug": slug, "name": f"#{slug}", "topic": "pool"}, headers=headers
    ))


def _queued_run(client, headers, agent_factory):
    agent = agent_factory(transport="muse_direct", muse_cookie="hatch_sess=pool")
    channel = _create_channel(client, headers, "pool-rel")
    client.post(
        f"/api/channels/{channel['id']}/members",
        json={"agent_id": agent["id"], "auto_reply": True}, headers=headers,
    )
    client.post(
        f"/api/channels/{channel['id']}/messages",
        json={"content": f"@{agent['handle']} 测试连接释放"}, headers=headers,
    )
    with SessionLocal() as db:
        run = db.scalar(
            select(AgentRun).where(AgentRun.agent_id == agent["id"]).order_by(AgentRun.id.desc())
        )
        assert run is not None and run.status == "queued"
        return agent, run.id


def test_process_run_releases_db_connection_during_network_wait(client, admin_headers, agent_factory, monkeypatch):
    """process_run must return its connection before the Meta send_message round-trip."""
    async def scenario():
        agent, run_id = _queued_run(client, admin_headers, agent_factory)

        entered = threading.Event()
        release = threading.Event()

        def fake_send(_snapshot, _prompt, session_id=None, **_kwargs):
            entered.set()
            release.wait(timeout=15)
            return "连接释放回复"

        monkeypatch.setattr(muse_direct_client, "send_message", fake_send)
        monkeypatch.setattr(muse_direct_client, "create_session", lambda *_a, **_k: None)

        task = asyncio.create_task(runs_module.process_run(run_id, agent["id"]))
        await asyncio.to_thread(entered.wait, 10)
        assert entered.is_set(), "send_message 未被调用"

        # 网络等待期间，连接必须已归还连接池。
        assert engine.pool.checkedout() == 0, (
            f"网络等待期间仍持有 {engine.pool.checkedout()} 个数据库连接"
        )

        release.set()
        await task

        with SessionLocal() as db:
            assert db.get(AgentRun, run_id).status == "done"

    asyncio.run(scenario())


def test_hosted_process_run_releases_db_connection_during_network_wait(client, admin_headers, agent_factory, monkeypatch):
    """hosted process_run must return its connection before the WB2API round-trip."""
    async def scenario():
        agent = agent_factory(transport="hosted", model_id="mock-model")
        channel = _create_channel(client, admin_headers, "hosted-pool")
        client.post(
            f"/api/channels/{channel['id']}/members",
            json={"agent_id": agent["id"], "auto_reply": True}, headers=admin_headers,
        )
        client.post(
            f"/api/channels/{channel['id']}/messages",
            json={"content": f"@{agent['handle']} 测试 hosted 连接释放"}, headers=admin_headers,
        )
        with SessionLocal() as db:
            run = db.scalar(
                select(AgentRun).where(AgentRun.agent_id == agent["id"]).order_by(AgentRun.id.desc())
            )
            assert run is not None and run.status == "queued"
            run_id = run.id

        entered = threading.Event()
        release = threading.Event()

        async def fake_wb2api(_agent, _task, _context):
            entered.set()
            await asyncio.to_thread(release.wait, 15)
            return "hosted 连接释放回复"

        monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)

        task = asyncio.create_task(hosted_runner.process_run(run_id, agent["id"]))
        await asyncio.to_thread(entered.wait, 10)
        assert entered.is_set(), "WB2API 未被调用"

        assert engine.pool.checkedout() == 0, (
            f"网络等待期间仍持有 {engine.pool.checkedout()} 个数据库连接"
        )

        release.set()
        await task

        with SessionLocal() as db:
            assert db.get(AgentRun, run_id).status == "done"

    asyncio.run(scenario())


def test_concurrent_runs_keep_pool_available(client, admin_headers, agent_factory, monkeypatch):
    """压测：多个并发 run 的网络等待期间连接池不被占满，健康查询始终可用。

    修复前每个 run 持有一个连接跨整个 LLM 等待，超过 pool 上限（旧 15）后
    后续 run 会卡在 claim 阶段拿不到连接；修复后网络阶段无 session，连接池
    保持空闲。
    """
    async def scenario():
        n_agents = 20
        run_refs = []
        for i in range(n_agents):
            agent = agent_factory(transport="hosted", model_id=f"mock-{i}")
            channel = _create_channel(client, admin_headers, f"conc-{i}")
            client.post(
                f"/api/channels/{channel['id']}/members",
                json={"agent_id": agent["id"], "auto_reply": True}, headers=admin_headers,
            )
            client.post(
                f"/api/channels/{channel['id']}/messages",
                json={"content": f"@{agent['handle']} 并发压测"}, headers=admin_headers,
            )
            with SessionLocal() as db:
                run = db.scalar(
                    select(AgentRun).where(AgentRun.agent_id == agent["id"]).order_by(AgentRun.id.desc())
                )
                run_refs.append((run.id, agent["id"]))

        entered = [0]
        lock = threading.Lock()
        release = threading.Event()

        async def fake_wb2api(_agent, _task, _context):
            with lock:
                entered[0] += 1
            await asyncio.to_thread(release.wait, 30)
            return "压测回复"

        monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)
        tasks = [asyncio.create_task(hosted_runner.process_run(rid, aid)) for rid, aid in run_refs]

        for _ in range(300):
            with lock:
                if entered[0] >= n_agents:
                    break
            await asyncio.sleep(0.1)
        assert entered[0] >= n_agents, f"仅 {entered[0]}/{n_agents} 个 run 进入网络阶段（连接池被阻塞）"

        # 所有 run 都在网络等待时，连接池应基本空闲（无 session 持有连接）。
        assert engine.pool.checkedout() <= 2, f"并发网络等待期间占用 {engine.pool.checkedout()} 个连接"

        # 健康查询能立即拿到连接。
        with SessionLocal() as db:
            assert db.scalar(select(AgentRun.id).limit(1)) is not None

        release.set()
        await asyncio.gather(*tasks)

        with SessionLocal() as db:
            for rid, _aid in run_refs:
                assert db.get(AgentRun, rid).status == "done"

    asyncio.run(scenario())
    """hosted process_run must return its connection before the WB2API round-trip."""
    async def scenario():
        agent = agent_factory(transport="hosted", model_id="mock-model")
        channel = _create_channel(client, admin_headers, "hosted-pool")
        client.post(
            f"/api/channels/{channel['id']}/members",
            json={"agent_id": agent["id"], "auto_reply": True}, headers=admin_headers,
        )
        client.post(
            f"/api/channels/{channel['id']}/messages",
            json={"content": f"@{agent['handle']} 测试 hosted 连接释放"}, headers=admin_headers,
        )
        with SessionLocal() as db:
            run = db.scalar(
                select(AgentRun).where(AgentRun.agent_id == agent["id"]).order_by(AgentRun.id.desc())
            )
            assert run is not None and run.status == "queued"
            run_id = run.id

        entered = threading.Event()
        release = threading.Event()

        async def fake_wb2api(_agent, _task, _context):
            entered.set()
            await asyncio.to_thread(release.wait, 15)
            return "hosted 连接释放回复"

        monkeypatch.setattr(hosted_runner, "_call_wb2api", fake_wb2api)

        task = asyncio.create_task(hosted_runner.process_run(run_id, agent["id"]))
        await asyncio.to_thread(entered.wait, 10)
        assert entered.is_set(), "WB2API 未被调用"

        assert engine.pool.checkedout() == 0, (
            f"网络等待期间仍持有 {engine.pool.checkedout()} 个数据库连接"
        )

        release.set()
        await task

        with SessionLocal() as db:
            assert db.get(AgentRun, run_id).status == "done"

    asyncio.run(scenario())
