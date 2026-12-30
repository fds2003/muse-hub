"""Hosted agent runner: consume queued runs and call the wb2api chat endpoint."""

import asyncio
import base64
import json
import logging
import secrets
import time
from types import SimpleNamespace

import httpx
from sqlalchemy import or_, select, update

from app.core.config import settings
from app.core.db import SessionLocal
from app.core.exceptions import ConflictError, ForbiddenError
from app.core import observability
from app.models import Agent, AgentRun, AgentRunStep, ChannelMember, Message, Task
from app.models.base import utcnow
from app.realtime.hub import manager
from app.schemas.bridge import AgentMessageIn, TaskCompleteIn
from app.services import (
    bridge_service, channel_service, context_service, discussion_service,
    error_text, llm_connectivity_service, media_service, task_service,
)

logger = logging.getLogger("muse.hosted_runner")
HOSTED_IMAGE_MAX_BYTES = 4 * 1024 * 1024
HOSTED_IMAGE_MAX_COUNT = 4


def _hosted_agents(db) -> list[Agent]:
    """Return hosted agents eligible for queued work."""
    statement = select(Agent).where(Agent.transport == "hosted", Agent.status.in_(("idle", "thinking")))
    return list(db.scalars(statement).all())


def _next_queued_run(db, agent_id: int) -> AgentRun | None:
    """Find a queued run that is a pending task or a plain chat mention."""
    statement = (
        select(AgentRun)
        .outerjoin(Task, Task.id == AgentRun.task_id)
        .where(
            AgentRun.agent_id == agent_id,
            AgentRun.status == "queued",
            or_(AgentRun.task_id.is_(None), Task.status == "pending"),
        )
        .order_by(AgentRun.id.asc())
        .limit(1)
    )
    run = db.scalar(statement)
    if run is not None and not discussion_service.discussion_turn_ready(db, run):
        return None
    return run


def _ensure_member(db, channel_id: int, agent_id: int) -> None:
    """Add the hosted agent to the channel only when it is missing."""
    exists = db.scalar(
        select(ChannelMember.id).where(
            ChannelMember.channel_id == channel_id, ChannelMember.agent_id == agent_id
        )
    )
    if exists is None:
        db.add(ChannelMember(channel_id=channel_id, agent_id=agent_id, auto_reply=True))
        db.flush()


def _add_step(db, run_id: int, kind: str, detail: dict) -> None:
    """Append one ordered step to a run."""
    current = db.execute(
        select(AgentRunStep.step_no).where(AgentRunStep.run_id == run_id).order_by(AgentRunStep.step_no.desc())
    ).scalar()
    db.add(AgentRunStep(run_id=run_id, step_no=int(current or 0) + 1, kind=kind,
                        detail_json=json.dumps(detail, ensure_ascii=False, default=str)))


def _resolve_llm_config(agent: Agent) -> tuple[str, str]:
    """Resolve one agent's endpoint and key through the shared credential rules."""
    config = llm_connectivity_service.resolve_llm_config(agent)
    return config.chat_url, config.api_key


def _clip_text(value: object, limit: int) -> str:
    """Collapse whitespace and truncate one prompt line."""
    return " ".join(str(value or "").split())[:limit]


def _history_messages(agent: Agent, context: dict, trigger_id: int | None = None) -> list[dict]:
    """Convert the latest non-system tier3 messages into chat history."""
    messages: list[dict] = []
    for item in (context.get("tier3") or [])[-8:]:
        if trigger_id is not None and item.get("id") == trigger_id:
            continue
        if item.get("msg_type") in ("system", "secret_receipt") or item.get("sender_type") == "system":
            continue
        content = _clip_text(item.get("content"), 800)
        if not content:
            continue
        if item.get("sender_type") == "agent" and item.get("sender_id") == agent.id:
            messages.append({"role": "assistant", "content": content})
        else:
            name = item.get("sender_name") or item.get("sender_id") or "user"
            messages.append({"role": "user", "content": f"{name}: {content}"})
    return messages


def _system_prompt(agent: Agent, context: dict) -> str:
    """Build a compact system prompt from persona, rules and memory."""
    parts = [agent.system_prompt or f"你是 Muse Hub 的智能体 @{agent.handle}，请简洁回答问题。"]
    rules = [_clip_text(item.get("content"), 120) for item in (context.get("tier1") or [])[:5]]
    if rules:
        parts.append("【长期规则】\n" + "\n".join(f"- {rule}" for rule in rules if rule))
    memories = [_clip_text(item.get("content"), 120) for item in (context.get("personal_memory") or [])[:8]]
    if memories:
        parts.append("【个人记忆】\n" + "\n".join(f"- {memory}" for memory in memories if memory))
    return "\n\n".join(parts)


def _build_messages(agent: Agent, task: Task, context: dict, discussion: str = "") -> list[dict]:
    """Compose a compact chat prompt from the three-tier context."""
    if getattr(task, "id", None) is not None:
        current = f"【任务 #{task.id}】{task.title}\n要求：{task.instruction}"
    else:
        current = str(getattr(task, "instruction", "") or "")
    if discussion:
        current = f"{current}\n\n{discussion}"
    trigger_id = context.get("trigger_message_id")
    return [
        {"role": "system", "content": _system_prompt(agent, context)},
        *_history_messages(agent, context, trigger_id),
        {"role": "user", "content": _user_message_content(current, context)},
    ]


def _image_data_url(attachment: dict) -> str | None:
    """Return a bounded data URL for a local image attachment, or None when unusable."""
    if not isinstance(attachment, dict) or attachment.get("kind") != "image":
        return None
    try:
        path, metadata = media_service.get_file_path(str(attachment.get("file_id") or ""))
        mime = str(metadata.get("mime") or "")
        if not mime.startswith("image/") or path.stat().st_size > HOSTED_IMAGE_MAX_BYTES:
            return None
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"
    except Exception:  # noqa: BLE001
        return None


def _user_message_content(text: str, context: dict) -> str | list[dict]:
    """Build OpenAI multimodal user content when the trigger message has usable images."""
    images = []
    for attachment in (context.get("trigger_attachments") or [])[:HOSTED_IMAGE_MAX_COUNT]:
        url = _image_data_url(attachment)
        if url:
            images.append({"type": "image_url", "image_url": {"url": url}})
    if not images:
        return text[:20000]
    return [{"type": "text", "text": text[:20000]}, *images]


def _llm_error_for_status(status_code: int) -> str:
    """Translate an upstream status without exposing request secrets."""
    if status_code in (401, 402):
        return "API Key 无效或余额不足 (HTTP 401/402)"
    if status_code == 429:
        return "上游触发限流 (HTTP 429)"
    if status_code >= 500:
        return f"上游服务错误 (HTTP {status_code})"
    return f"上游请求失败 (HTTP {status_code})"


def _reply_text(payload: dict) -> str:
    """Extract assistant text from an OpenAI-compatible response."""
    choices = payload.get("choices") or []
    if not choices:
        raise ValueError("wb2api response has no choices")
    content = (choices[0].get("message") or {}).get("content", "")
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content).strip()


async def _call_wb2api(agent: Agent, task: Task, context: dict) -> str:
    """Call the agent's OpenAI-compatible chat-completions endpoint."""
    config = llm_connectivity_service.resolve_llm_config(agent)
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    discussion = str(context.get("discussion_turn") or "")
    body = {"model": config.model, "messages": _build_messages(agent, task, context, discussion)}
    client_kwargs: dict = {"timeout": settings.wb2api_timeout_seconds}
    if config.proxy:
        client_kwargs["proxy"] = config.proxy
    async with httpx.AsyncClient(**client_kwargs) as client:
        response = await client.post(config.chat_url, json=body, headers=headers)
    if response.status_code >= 400:
        raise RuntimeError(_llm_error_for_status(response.status_code))
    return _reply_text(response.json())


def _claim_run_row(db, run: AgentRun, agent_id: int, attempt_token: str) -> bool:
    """Claim a queued run row with a status guard and fresh attempt identity."""
    conditions = [AgentRun.id == run.id, AgentRun.status == "queued"]
    if run.task_id is not None:
        conditions.extend([AgentRun.agent_id == agent_id, AgentRun.task_id == run.task_id])
    result = db.execute(
        update(AgentRun).where(*conditions).values(
            status="running", started_at=utcnow(), attempt_token=attempt_token,
        )
    )
    if result.rowcount:
        return True
    db.rollback()
    return False


def _prepare_run(db, run: AgentRun, agent: Agent) -> tuple[Task, str, dict] | None:
    """Claim a task (when present), mark the run running and snapshot context."""
    db.rollback()
    db.refresh(run)
    if run.status != "queued":
        return None
    trigger = db.get(Message, run.trigger_message_id)
    attempt_token = secrets.token_urlsafe(24)
    if run.task_id is None:
        task = SimpleNamespace(
            id=None,
            title="回复频道消息",
            instruction=trigger.content if trigger is not None else "",
        )
        lease_token = ""
    else:
        try:
            task, lease_token = task_service.claim_task(db, run.task_id, agent.id, commit=False)
        except (ConflictError, ForbiddenError):
            db.rollback()
            task_service.cancel_run_after_claim_loss(db, run.id, agent.id)
            return None
    try:
        if not _claim_run_row(db, run, agent.id, attempt_token):
            return None
        # Persist the claim before building context so a later prepare failure
        # is attributed to this concrete attempt (and failed), not re-queued.
        db.commit()
        db.refresh(run)
        _ensure_member(db, run.channel_id, agent.id)
        agent.status = "working"
        agent.current_task_id = task.id
        agent.current_step = "构建上下文"
        agent.progress = 5
        thread_id = trigger.thread_id if trigger is not None else None
        context = context_service.get_context(db, run.channel_id, thread_id)
        context["trigger_message_id"] = run.trigger_message_id
        context["trigger_attachments"] = list((trigger.meta or {}).get("attachments") or []) if trigger else []
        if run.trigger_type == "discuss":
            context["discussion_turn"] = discussion_service.build_turn_block(db, run, trigger)
        _add_step(db, run.id, "context", {
            "channel_id": run.channel_id, "tier1": len(context["tier1"]),
            "tier2": len(context["tier2"]), "tier3": len(context["tier3"]),
        })
        db.commit()
        db.refresh(run)
    except Exception:
        db.rollback()
        raise
    return task, lease_token, context


async def _safe_broadcast(coro) -> None:
    """Best-effort realtime broadcast after a committed transition."""
    try:
        await coro
    except Exception:  # noqa: BLE001 - websocket failures must not undo committed state
        logger.warning("hosted broadcast failed", exc_info=True)


async def _broadcast_status(db, agent: Agent, task: Task, run: AgentRun) -> None:
    """Broadcast task and agent status after a runner transition."""
    if task.id is not None:
        await manager.broadcast(run.channel_id, "task.updated", task_service.task_to_dict(task))
    await manager.broadcast(run.channel_id, "agent.status", {
        "agent_id": agent.id, "handle": agent.handle, "status": agent.status,
        "current_task_id": agent.current_task_id, "current_step": agent.current_step,
        "progress": agent.progress,
    })
    await manager.broadcast(run.channel_id, "agent.run", task_service.run_to_dict(run))


def _validate_finish(db, run: AgentRun, task: Task, lease_token: str, attempt_token: str | None) -> None:
    """Verify the attempt identity and unexpired task lease before writing a reply."""
    db.rollback()
    db.refresh(run)
    if attempt_token is None or run.status != "running" or run.attempt_token != attempt_token:
        raise ConflictError("run attempt is stale")
    if task.id is None:
        return
    valid = db.scalar(select(Task.id).where(
        Task.id == task.id, Task.status == "running", Task.lease_token == lease_token,
        Task.lease_expires_at.is_not(None), Task.lease_expires_at > utcnow(),
    ))
    if valid is None:
        raise ConflictError("task lease expired or invalid")


def _commit_success(
    db, run: AgentRun, agent: Agent, task: Task, lease_token: str, reply: str,
    attempt_token: str | None,
) -> tuple[Message, dict, dict | None]:
    """Persist reply, run, task, agent state and downstream wake in one transaction."""
    try:
        _validate_finish(db, run, task, lease_token, attempt_token)
        if task.id is not None:
            task.progress = 80
            task.current_step = "正在发布回复"
        agent.progress = 80
        agent.current_step = "正在发布回复"
        _add_step(db, run.id, "progress", {"progress": 80, "current_step": "正在发布回复"})
        message, result = bridge_service.post_message(
            db, agent, run.channel_id, AgentMessageIn(content=reply, task_id=task.id),
            run_id=run.id, commit=False, attempt_token=attempt_token,
        )
        completed = None
        if task.id is not None:
            payload = TaskCompleteIn(lease_token=lease_token, status="done", result_summary=reply[:2000])
            completed = bridge_service.complete_task(
                db, task.id, agent, payload, commit=False, run_id=run.id, attempt_token=attempt_token,
            )
        else:
            agent.status = "idle"
            agent.current_task_id = None
            agent.current_step = "回复完成"
            agent.progress = 100
        _add_step(db, run.id, "message", {"message_id": message.id})
        db.commit()
        db.refresh(run)
        if task.id is not None:
            db.refresh(task)
        return message, result, completed
    except Exception:
        db.rollback()
        raise


async def _finish_success(
    db, run: AgentRun, agent: Agent, task: Task, lease_token: str, reply: str,
    attempt_token: str | None = None,
):
    """Post the agent reply and close the task, broadcasting only after commit."""
    message, result, completed = _commit_success(
        db, run, agent, task, lease_token, reply, attempt_token
    )
    await _safe_broadcast(bridge_service.broadcast_message_result(db, message, result))
    await _safe_broadcast(_broadcast_status(db, agent, task, run))
    return completed


async def _fail_run_fresh(
    run_id: int, agent_id: int, detail: str, *,
    attempt_token: str | None = None, lease_token: str | None = None,
) -> None:
    """Fail a run from a fresh session, recovering attempt identity when needed."""
    with SessionLocal() as db:
        if attempt_token is None:
            run = db.get(AgentRun, run_id)
            if run is not None and run.status == "running" and run.attempt_token:
                attempt_token = run.attempt_token
                if run.task_id is not None:
                    task_row = db.get(Task, run.task_id)
                    if task_row is not None:
                        lease_token = task_row.lease_token
        if attempt_token is not None:
            await _fail_run(
                db, run_id, agent_id, detail,
                attempt_token=attempt_token, lease_token=lease_token,
            )


def _prepare_hosted_stage(run_id: int, agent_id: int):
    """阶段 1: 短 session 完成 claim 与上下文构建，随后立即归还连接。"""
    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        agent = db.get(Agent, agent_id)
        if run is None or agent is None or run.status != "queued":
            return None
        prepared = _prepare_run(db, run, agent)
        if prepared is None:
            return None
        task, lease_token, context = prepared
        attempt_token = run.attempt_token
        trigger = db.get(Message, run.trigger_message_id)
        discussion = discussion_service.build_turn_block(db, run, trigger)
        if discussion:
            context = {**context, "discussion_turn": discussion}
    return task, lease_token, context, attempt_token, agent


async def _commit_hosted_stage(run_id: int, agent_id: int, task, lease_token: str, reply: str, attempt_token: str | None) -> None:
    """阶段 3: 新短 session 发布回复并关闭 run/task。"""
    with SessionLocal() as db:
        run = db.get(AgentRun, run_id)
        agent = db.get(Agent, agent_id)
        if run is None or agent is None:
            return
        if task.id is not None:
            task = db.get(Task, task.id)
            if task is None:
                return
        await _finish_success(db, run, agent, task, lease_token, reply, attempt_token)


async def process_run(run_id: int, agent_id: int) -> None:
    """Process one queued hosted run without holding a DB connection during the LLM call.

    The WB2API round-trip can block for tens of seconds; pinning a connection
    across it exhausts the QueuePool under concurrent hosted agents. Three
    stages each hold a short-lived session only while touching the database.
    """
    started_at = time.perf_counter()
    outcome = "ok"
    try:
        prepared = _prepare_hosted_stage(run_id, agent_id)
    except Exception as error:
        outcome = "error"
        logger.exception("hosted run %s prepare failed: %s", run_id, error)
        await _fail_run_fresh(run_id, agent_id, str(error))
        observability.record("run.total", time.perf_counter() - started_at, result=outcome, run_id=run_id)
        return
    if prepared is None:
        observability.record("run.total", time.perf_counter() - started_at, result=outcome, run_id=run_id)
        return
    task, lease_token, context, attempt_token, agent = prepared
    upstream_started = time.perf_counter()
    try:
        reply = await _call_wb2api(agent, task, context)
    except Exception as error:
        outcome = "error"
        observability.record("hosted.upstream", time.perf_counter() - upstream_started, result="error", run_id=run_id)
        logger.exception("hosted run %s failed: %s", run_id, error)
        await _fail_run_fresh(
            run_id, agent_id, str(error),
            attempt_token=attempt_token, lease_token=lease_token,
        )
        observability.record("run.total", time.perf_counter() - started_at, result=outcome, run_id=run_id)
        return
    observability.record("hosted.upstream", time.perf_counter() - upstream_started, run_id=run_id)
    try:
        await _commit_hosted_stage(run_id, agent_id, task, lease_token, reply, attempt_token)
    except Exception as error:
        outcome = "error"
        logger.exception("hosted run %s finish failed: %s", run_id, error)
        await _fail_run_fresh(
            run_id, agent_id, str(error),
            attempt_token=attempt_token, lease_token=lease_token,
        )
    finally:
        observability.record("run.total", time.perf_counter() - started_at, result=outcome, run_id=run_id)


async def _post_failure_notice(db, run: AgentRun, agent: Agent, detail: str) -> None:
    """Post a friendly retryable system notice so chat failures never go silent."""
    safe = error_text.safe_user_error(detail) or "模型调用失败，请稍后重试"
    meta = {"retry_message_id": run.trigger_message_id, "failed_agent_id": agent.id}
    notice = Message(
        channel_id=run.channel_id,
        sender_type="system",
        sender_id=None,
        sender_name="system",
        msg_type="system",
        content=f"⚠️ @{agent.handle} 回复失败：{safe}",
        mentions_json="[]",
        meta_json=json.dumps(meta, ensure_ascii=False),
        hop_count=run.hop_count,
    )
    db.add(notice)
    db.commit()
    db.refresh(notice)
    await _safe_broadcast(manager.broadcast(run.channel_id, "message.created", {
        "id": notice.id, "channel_id": notice.channel_id, "sender_type": "system",
        "sender_id": None, "sender_name": "system", "msg_type": "system",
        "content": notice.content, "mentions": [], "meta": meta,
        "hop_count": notice.hop_count, "created_at": notice.created_at.isoformat(),
    }))


def _fail_task_if_owned(db, run: AgentRun, lease_token: str | None, detail: str) -> Task | None:
    """Fail the linked task only when this attempt still owns its lease."""
    if not run.task_id:
        return None
    task = db.get(Task, run.task_id)
    if task is None or task.status != "running":
        return task
    if lease_token is not None and task.lease_token != lease_token:
        return task
    conditions = [Task.id == task.id, Task.status == "running"]
    if lease_token is not None:
        conditions.append(Task.lease_token == lease_token)
    result = db.execute(
        update(Task).where(*conditions).values(
            status="failed", error_detail=detail[:2000], lease_token=None,
            lease_expires_at=None, updated_at=utcnow(),
        ).execution_options(synchronize_session=False)
    )
    if result.rowcount:
        db.refresh(task)
    return task


async def _broadcast_failure(db, run: AgentRun, agent: Agent, task: Task | None) -> None:
    """Broadcast failure state best-effort after the failure transaction commits."""
    if task is not None:
        await _safe_broadcast(
            manager.broadcast(task.channel_id, "task.updated", task_service.task_to_dict(task))
        )
    await _safe_broadcast(manager.broadcast(run.channel_id, "agent.status", {
        "agent_id": agent.id, "handle": agent.handle, "status": agent.status,
        "current_task_id": agent.current_task_id, "current_step": agent.current_step,
        "progress": agent.progress,
    }))
    await _safe_broadcast(manager.broadcast(run.channel_id, "agent.run", task_service.run_to_dict(run)))


async def _fail_run(
    db, run_id: int, agent_id: int, detail: str, *,
    attempt_token: str | None = None, lease_token: str | None = None,
) -> None:
    """Mark only this attempt failed, then broadcast and notify after commit."""
    run = db.get(AgentRun, run_id)
    agent = db.get(Agent, agent_id)
    if run is None or agent is None:
        return
    conditions = [AgentRun.id == run.id, AgentRun.status == "running"]
    if attempt_token is not None:
        conditions.append(AgentRun.attempt_token == attempt_token)
    result = db.execute(
        update(AgentRun).where(*conditions).values(
            status="failed", finished_at=utcnow(), error_detail=detail[:2000],
            attempt_token=None,
        )
    )
    if result.rowcount == 0:
        db.rollback()
        return
    task = _fail_task_if_owned(db, run, lease_token, detail)
    if agent.current_task_id in (None, run.task_id):
        agent.status = "idle"
        agent.current_task_id = None
        agent.current_step = "执行失败"
        agent.progress = 0
    db.commit()
    db.refresh(run)
    await _broadcast_failure(db, run, agent, task)
    await _post_failure_notice(db, run, agent, detail)


async def _drain_agent(agent_id: int, limit: int) -> int:
    """Drain up to limit queued runs sequentially for one hosted agent."""
    count = 0
    for _ in range(limit):
        with SessionLocal() as db:
            run = _next_queued_run(db, agent_id)
        if run is None:
            break
        await process_run(run.id, agent_id)
        count += 1
    return count


async def run_once(limit_per_agent: int = 3) -> int:
    """Process queued runs concurrently across distinct hosted agents."""
    with SessionLocal() as db:
        agent_ids = [agent.id for agent in _hosted_agents(db)]
    if not agent_ids:
        return 0
    counts = await asyncio.gather(*(_drain_agent(aid, limit_per_agent) for aid in agent_ids))
    return sum(counts)


async def hosted_runner_loop(interval_seconds: float = 2.0) -> None:
    """Background loop that continuously drains hosted work."""
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception("hosted runner loop error: %s", error)
        await asyncio.sleep(interval_seconds)
