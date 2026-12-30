"""Startup bootstrap: default admin account and #general channel."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import hash_password
from app.models.base import utcnow
from app.models import Agent, AgentRun, Channel, Task, User

LOCAL_RUNNER_TRANSPORTS = ("hosted", "muse_direct")


def ensure_default_admin(db: Session) -> None:
    """Create the configured admin account when it does not exist yet."""
    existing = db.scalar(select(User.id).where(User.username == settings.admin_username))
    if existing is not None:
        return
    db.add(
        User(
            username=settings.admin_username,
            password_hash=hash_password(settings.admin_password),
            role="admin",
        )
    )
    db.commit()


def ensure_general_channel(db: Session) -> None:
    """Create the default #general channel when it does not exist yet."""
    existing = db.scalar(select(Channel.id).where(Channel.slug == "general"))
    if existing is not None:
        return
    db.add(Channel(slug="general", name="#general", topic="默认频道"))
    db.commit()


def _fail_orphaned_task(db: Session, run: AgentRun, now) -> None:
    """Fail a local task left running by the previous process."""
    if run.task_id is None:
        return
    task = db.get(Task, run.task_id)
    if task is None or task.status != "running":
        return
    task.status = "failed"
    task.error_detail = "server_restarted"
    task.lease_token = None
    task.lease_expires_at = None
    task.updated_at = now


def recover_orphaned_runs(db: Session) -> int:
    """Fail only local runner state left behind by a restart."""
    now = utcnow()
    runs = list(db.scalars(
        select(AgentRun)
        .join(Agent, Agent.id == AgentRun.agent_id)
        .where(
            AgentRun.status == "running",
            Agent.transport.in_(LOCAL_RUNNER_TRANSPORTS),
        )
    ).all())
    for run in runs:
        run.status = "failed"
        run.finished_at = now
        run.error_detail = "server_restarted"
        run.attempt_token = None
        _fail_orphaned_task(db, run, now)
    agents = list(db.scalars(
        select(Agent).where(
            Agent.transport.in_(LOCAL_RUNNER_TRANSPORTS),
            Agent.status.in_(("working", "thinking")),
        )
    ).all())
    for agent in agents:
        agent.status = "idle"
        agent.current_task_id = None
        agent.current_step = "服务重启后已恢复"
    db.commit()
    return len(runs)


def bootstrap_defaults(db: Session) -> None:
    """Idempotently seed data required for a usable installation."""
    ensure_default_admin(db)
    ensure_general_channel(db)
