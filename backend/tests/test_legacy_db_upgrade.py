"""Synthetic legacy database upgrade, rerun and backup/restore checks."""

import shutil
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.core.db import init_db
from app.models import Agent, AgentRun, ChannelMember, Message, ScheduledJob, Task

LEGACY_DDL = """
CREATE TABLE agents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, handle VARCHAR(32) NOT NULL UNIQUE,
  display_name VARCHAR(64) NOT NULL, role VARCHAR(32) NOT NULL DEFAULT 'member',
  system_prompt TEXT NOT NULL DEFAULT '', transport VARCHAR(24) NOT NULL DEFAULT 'hosted',
  model_id VARCHAR(128), llm_base_url VARCHAR(512), llm_api_key_enc TEXT,
  capabilities_json TEXT NOT NULL DEFAULT '[]', token_hash VARCHAR(64) NOT NULL UNIQUE,
  muse_cookie_enc TEXT, muse_proxy_url VARCHAR(512), muse_session_id VARCHAR(128),
  approval_policy VARCHAR(16) NOT NULL DEFAULT 'manual', status VARCHAR(24) NOT NULL DEFAULT 'idle',
  handshaked_at DATETIME, client_meta_json TEXT NOT NULL DEFAULT '{}',
  current_task_id INTEGER, current_step VARCHAR(255), progress INTEGER NOT NULL DEFAULT 0,
  last_heartbeat_at DATETIME, created_at DATETIME NOT NULL
);
CREATE TABLE channels (
  id INTEGER PRIMARY KEY AUTOINCREMENT, slug VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(128) NOT NULL, topic TEXT NOT NULL DEFAULT '',
  channel_type VARCHAR(16) NOT NULL DEFAULT 'group', dm_agent_id INTEGER UNIQUE,
  is_muted BOOLEAN NOT NULL DEFAULT 0, max_hops INTEGER NOT NULL DEFAULT 6,
  created_at DATETIME NOT NULL
);
CREATE TABLE channel_members (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
  agent_id INTEGER NOT NULL, auto_reply BOOLEAN NOT NULL DEFAULT 1,
  joined_at DATETIME NOT NULL, UNIQUE (channel_id, agent_id)
);
CREATE TABLE tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
  parent_task_id INTEGER, title VARCHAR(200) NOT NULL, instruction TEXT NOT NULL,
  required_tags_json TEXT NOT NULL DEFAULT '[]', assignee_agent_id INTEGER,
  status VARCHAR(24) NOT NULL DEFAULT 'pending', priority VARCHAR(16) NOT NULL DEFAULT 'normal',
  progress INTEGER NOT NULL DEFAULT 0, current_step VARCHAR(255), result_summary TEXT,
  error_detail TEXT, lease_token VARCHAR(64), lease_expires_at DATETIME,
  created_by VARCHAR(64) NOT NULL DEFAULT 'system', updated_at DATETIME NOT NULL,
  created_at DATETIME NOT NULL
);
CREATE INDEX ix_tasks_channel_id_status ON tasks (channel_id, status);
CREATE TABLE messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
  thread_id INTEGER, sender_type VARCHAR(16) NOT NULL, sender_id INTEGER,
  sender_name VARCHAR(64) NOT NULL, msg_type VARCHAR(16) NOT NULL DEFAULT 'chat',
  content TEXT NOT NULL, mentions_json TEXT NOT NULL DEFAULT '[]', task_id INTEGER,
  hop_count INTEGER NOT NULL DEFAULT 0, created_at DATETIME NOT NULL,
  CONSTRAINT ck_messages_sender_type CHECK (sender_type IN ('human', 'agent', 'system')),
  CONSTRAINT ck_messages_msg_type CHECK (msg_type IN ('chat', 'task_card', 'progress', 'approval', 'system'))
);
CREATE INDEX ix_messages_channel_id_id ON messages (channel_id, id);
CREATE INDEX ix_messages_thread_id ON messages (thread_id);
CREATE TABLE agent_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
  trigger_message_id INTEGER NOT NULL, task_id INTEGER, agent_id INTEGER NOT NULL,
  trigger_type VARCHAR(16) NOT NULL, status VARCHAR(24) NOT NULL DEFAULT 'queued',
  hop_count INTEGER NOT NULL DEFAULT 0, error_detail TEXT, started_at DATETIME,
  finished_at DATETIME, created_at DATETIME NOT NULL,
  UNIQUE (trigger_message_id, agent_id)
);
CREATE TABLE scheduled_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
  target_agent_id INTEGER, title VARCHAR(120) NOT NULL, prompt TEXT NOT NULL,
  schedule_type VARCHAR(16) NOT NULL DEFAULT 'once', run_at DATETIME,
  interval_seconds INTEGER, daily_time VARCHAR(8),
  timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Shanghai',
  enabled BOOLEAN NOT NULL DEFAULT 1, next_run_at DATETIME, last_run_at DATETIME,
  last_status VARCHAR(8), created_at DATETIME NOT NULL
);
INSERT INTO agents (id, handle, display_name, llm_base_url, llm_api_key_enc, token_hash, created_at)
  VALUES (1, 'legacy-agent', 'Legacy Agent', 'https://legacy.example/v1', 'fake-cipher', 'hash-1', '2025-01-01 00:00:00');
INSERT INTO channels (id, slug, name, topic, channel_type, is_muted, max_hops, created_at)
  VALUES (1, 'legacy-room', 'Legacy Room', 'old', 'group', 0, 3, '2025-01-01 00:00:00');
INSERT INTO channel_members (id, channel_id, agent_id, auto_reply, joined_at)
  VALUES (1, 1, 1, 1, '2025-01-01 00:00:00');
INSERT INTO tasks (id, channel_id, title, instruction, status, priority, progress, created_by, updated_at, created_at)
  VALUES (1, 1, 'Legacy task', 'Keep old work', 'pending', 'normal', 0, 'system',
          '2025-01-01 00:00:00', '2025-01-01 00:00:00');
INSERT INTO messages (id, channel_id, sender_type, sender_name, msg_type, content, mentions_json, hop_count, created_at)
  VALUES (1, 1, 'human', 'Owner', 'chat', 'Legacy message', '[]', 0, '2025-01-01 00:00:00');
INSERT INTO agent_runs (id, channel_id, trigger_message_id, agent_id, trigger_type, status, hop_count, created_at)
  VALUES (1, 1, 1, 1, 'mention', 'done', 0, '2025-01-01 00:00:00');
INSERT INTO scheduled_jobs (id, channel_id, title, prompt, schedule_type, timezone, enabled, created_at)
  VALUES (1, 1, 'Legacy job', 'Ping', 'once', 'Asia/Shanghai', 1, '2025-01-01 00:00:00');
"""


def _create_legacy(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.executescript(LEGACY_DDL)
    connection.commit()
    return connection


def _snapshot(path: Path, backup: Path) -> None:
    with sqlite3.connect(path) as source, sqlite3.connect(backup) as target:
        source.backup(target)


def _scalar(path: Path, sql: str):
    with sqlite3.connect(path) as connection:
        row = connection.execute(sql).fetchone()
        return row[0] if row else None


def _table_sql(path: Path, table: str) -> str:
    return str(_scalar(path, f"SELECT sql FROM sqlite_master WHERE type='table' AND name='{table}'") or "")


def _index_names(path: Path, table: str) -> set[str]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(f"PRAGMA index_list({table})").fetchall()
        return {str(row[1]) for row in rows}


def _explicit_indexes(path: Path) -> dict[str, set[str]]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT tbl_name, name FROM sqlite_master "
            "WHERE type='index' AND sql IS NOT NULL ORDER BY tbl_name, name"
        ).fetchall()
    result: dict[str, set[str]] = {}
    for table, name in rows:
        result.setdefault(str(table), set()).add(str(name))
    return result


def _table_rows(path: Path, table: str) -> tuple[list[str], list[tuple]]:
    with sqlite3.connect(path) as connection:
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
        rows = connection.execute(
            f"SELECT {', '.join(columns)} FROM {table} ORDER BY id"
        ).fetchall()
    return columns, rows


def _data_snapshot(path: Path) -> dict[str, tuple[list[str], list[tuple]]]:
    tables = ("agents", "channels", "channel_members", "tasks", "messages",
              "agent_runs", "scheduled_jobs")
    return {table: _table_rows(path, table) for table in tables}


def _assert_preserved(path: Path, before: dict, indexes: dict[str, set[str]]) -> None:
    for table, (old_columns, old_rows) in before.items():
        after_columns, after_rows = _table_rows(path, table)
        id_index = after_columns.index("id")
        current = {row[id_index]: row for row in after_rows}
        for old_row in old_rows:
            row = current[old_row[old_columns.index("id")]]
            for position, column in enumerate(old_columns):
                assert row[after_columns.index(column)] == old_row[position], (
                    f"{table}.{column} changed during upgrade"
                )
        assert len(after_columns) >= len(old_columns)
    after_indexes = _explicit_indexes(path)
    for table, names in indexes.items():
        assert names <= after_indexes.get(table, set()), f"lost indexes on {table}"


def _assert_upgraded(path: Path, engine) -> None:
    with sqlite3.connect(path) as connection:
        checks = connection.execute("PRAGMA foreign_key_check").fetchall()
    assert checks == []
    assert _scalar(path, "SELECT COUNT(*) FROM messages") == 1
    assert _scalar(path, "SELECT COUNT(*) FROM agent_runs") == 1
    assert "secret_receipt" in _table_sql(path, "messages")
    assert "meta_json" in _table_sql(path, "messages")
    assert "muse_node" in _table_sql(path, "agents")
    assert {"ix_messages_channel_id_id", "ix_messages_thread_id"} <= _index_names(path, "messages")
    assert "ux_tasks_idempotency" in _index_names(path, "tasks")
    assert "ix_tasks_channel_id_status" in _index_names(path, "tasks")
    Session = sessionmaker(bind=engine)
    with Session() as db:
        agent = db.get(Agent, 1)
        assert agent.llm_api_key_base_url == "https://legacy.example/v1"
        assert agent.session_mode == "side_chat"
        assert db.get(ChannelMember, 1).last_read_message_id == 0
        assert db.get(Message, 1).content == "Legacy message"
        assert db.get(Message, 1).meta_json == "{}"
        assert db.get(Task, 1).review_mode == "auto"
        assert db.get(AgentRun, 1).attempt_token is None
        assert db.get(ScheduledJob, 1).destination_type == "main"


def _assert_new_relations_work(path: Path, engine) -> None:
    Session = sessionmaker(bind=engine)
    with Session() as db:
        first = Task(channel_id=1, title="Idem A", instruction="a", created_by="tester",
                     idempotency_key="same-key")
        db.add(first)
        db.commit()
    with Session() as db:
        duplicate = Task(channel_id=1, title="Idem B", instruction="b", created_by="tester",
                         idempotency_key="same-key")
        db.add(duplicate)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO messages (channel_id, sender_type, sender_name, msg_type, content, "
            "mentions_json, meta_json, hop_count, created_at) "
            "VALUES (1, 'system', 'smoke', 'secret_receipt', 'receipt', '[]', '{}', 0, "
            "'2025-01-02 00:00:00')"
        )
        connection.execute(
            "INSERT INTO tasks (channel_id, depends_on_task_id, title, instruction, created_by, "
            "updated_at, created_at) VALUES (1, 1, 'Child', 'depends', 'tester', "
            "'2025-01-02 00:00:00', '2025-01-02 00:00:00')"
        )
        connection.commit()
        rows = connection.execute(
            "SELECT t.id, p.title FROM tasks t JOIN tasks p ON p.id = t.depends_on_task_id"
        ).fetchall()
    assert rows == [(3, "Legacy task")]


def test_legacy_database_upgrades_idempotently_and_preserves_data(tmp_path):
    path = tmp_path / "legacy.db"
    _create_legacy(path).close()
    before = _data_snapshot(path)
    indexes = _explicit_indexes(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}", connect_args={"check_same_thread": False})
    try:
        init_db(target_engine=engine)
        init_db(target_engine=engine)
        _assert_upgraded(path, engine)
        _assert_preserved(path, before, indexes)
        _assert_new_relations_work(path, engine)
    finally:
        engine.dispose()


def test_legacy_backup_can_be_restored_and_upgraded_again(tmp_path):
    original = tmp_path / "legacy.db"
    backup = tmp_path / "legacy.backup.db"
    restored = tmp_path / "restored.db"
    _create_legacy(original).close()
    before = _data_snapshot(original)
    indexes = _explicit_indexes(original)
    _snapshot(original, backup)
    engine = create_engine(f"sqlite:///{original.as_posix()}", connect_args={"check_same_thread": False})
    try:
        init_db(target_engine=engine)
        _assert_upgraded(original, engine)
        _assert_preserved(original, before, indexes)
    finally:
        engine.dispose()
    shutil.copy2(backup, restored)
    assert "secret_receipt" not in _table_sql(restored, "messages")
    assert _scalar(restored, "SELECT COUNT(*) FROM messages") == 1
    restored_engine = create_engine(
        f"sqlite:///{restored.as_posix()}", connect_args={"check_same_thread": False}
    )
    try:
        init_db(target_engine=restored_engine)
        _assert_upgraded(restored, restored_engine)
        _assert_preserved(restored, before, indexes)
        assert _scalar(restored, "SELECT COUNT(*) FROM scheduled_jobs") == 1
    finally:
        restored_engine.dispose()
