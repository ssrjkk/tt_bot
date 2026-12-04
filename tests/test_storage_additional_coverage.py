import asyncio
import csv
import io
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from src.core.crypto import (
    SecretBox,
    decode_headers_map,
    encode_headers_map,
    generate_master_key,
)
from src.core.incident_engine import IncidentEngine
from src.core.models import (
    AuditLogDTO,
    ExecutionLogDTO,
    HeartbeatDTO,
    MonitorDTO,
    UserDTO,
)
from src.storage import sqlite_repo
from src.storage.sqlite_repo import SQLiteRepository
from src.storage.yaml_sync import (
    expand_env_vars,
    load_monitors_yaml,
    sync_yaml_monitors,
)


def _monitor(**overrides):
    values = {
        "id": None,
        "user_id": 42,
        "title": "API",
        "category": "backend",
        "target_endpoint": "https://api.test",
    }
    values.update(overrides)
    return MonitorDTO(**values)


async def _create_monitor(repo, **overrides):
    return await repo.create_monitor(_monitor(**overrides))


async def _create_incident(repo, **overrides):
    values = {
        "workspace_id": 42,
        "user_id": 42,
        "title": "API down",
        "source": "probe",
        "severity": "P1",
        "monitor_id": None,
        "external_fingerprint": "fp:api",
        "details": "HTTP 503",
    }
    values.update(overrides)
    incident, _ = await repo.upsert_open_incident(**values)
    return incident


async def _pause_batch_writer(repo):
    repo._stop_writer.set()
    if repo._writer_task is not None:
        await repo._writer_task
        repo._writer_task = None


def test_uninitialized_repository_rejects_database_access(tmp_path):
    repository = SQLiteRepository(str(tmp_path / "unused.db"))

    with pytest.raises(RuntimeError, match="Repository is not initialized"):
        repository._db()

    assert not (tmp_path / "unused.db").exists()


@pytest.mark.asyncio
async def test_close_cleans_up_after_failed_writer(repo):
    await _pause_batch_writer(repo)

    async def failed_writer():
        raise RuntimeError("writer failed")

    failed_task = asyncio.create_task(failed_writer())
    with pytest.raises(RuntimeError, match="writer failed"):
        await failed_task
    repo._writer_task = failed_task

    await repo.close()
    assert repo._conn is None
    assert repo._writer_task is None
    await repo.close()


@pytest.mark.asyncio
async def test_integrity_check_failure_is_rejected():
    class IntegrityCursor:
        async def fetchone(self):
            return ("corrupt page",)

    class IntegrityConnection:
        def __init__(self):
            self.statements = []

        async def execute(self, statement):
            self.statements.append(statement)
            if statement == "PRAGMA integrity_check":
                return IntegrityCursor()
            return None

    repository = SQLiteRepository("unused.db")
    connection = IntegrityConnection()
    repository._conn = connection

    with pytest.raises(RuntimeError, match="SQLite integrity check failed"):
        await repository._apply_pragmas()

    assert connection.statements == [
        "PRAGMA journal_mode = WAL",
        "PRAGMA synchronous = NORMAL",
        "PRAGMA foreign_keys = ON",
        "PRAGMA busy_timeout = 5000",
        "PRAGMA auto_vacuum = INCREMENTAL",
        "PRAGMA integrity_check",
    ]


@pytest.mark.asyncio
async def test_init_db_rolls_back_core_tables_on_ddl_failure(tmp_path, monkeypatch):
    repository = SQLiteRepository(str(tmp_path / "ddl-failure.db"))

    async def fail_ops(_db):
        raise RuntimeError("ops DDL failed")

    monkeypatch.setattr(repository, "_ddl_ops", fail_ops)
    try:
        with pytest.raises(RuntimeError, match="ops DDL failed"):
            await repository.init_db()

        cur = await repository._db().execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('users', 'incidents') ORDER BY name"
        )
        assert [row[0] for row in await cur.fetchall()] == []
        assert repository._writer_task is None
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_legacy_v1_migration_adds_log_columns_and_defaults(tmp_path):
    db_path = tmp_path / "legacy-v1.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "title TEXT, target_endpoint TEXT, expected_text TEXT)"
        )
        conn.execute(
            "INSERT INTO tasks VALUES (7, 11, 'Legacy', " "'https://legacy.test', NULL)"
        )
        conn.execute(
            "CREATE TABLE execution_logs (id INTEGER PRIMARY KEY, "
            "task_id INTEGER, result_status TEXT, latency_ms REAL, "
            "details TEXT, status_code INTEGER, ssl_days_left INTEGER, "
            "executed_at TEXT)"
        )
        conn.execute(
            "INSERT INTO execution_logs VALUES (3, 7, 'success', 12.5, "
            "'ok', 200, 30, '2026-01-01T10:00:00+00:00')"
        )
        conn.commit()

    repository = SQLiteRepository(str(db_path))
    await repository.init_db()
    try:
        monitor = await repository.get_monitor_by_id(7, user_id=11)
        assert monitor is not None
        assert monitor.workspace_id == 11
        assert monitor.title == "Legacy"
        assert monitor.category == "general"
        assert monitor.check_interval_sec == 0
        assert monitor.expected_status == 200
        assert monitor.expected_text == ""
        assert monitor.created_at and monitor.updated_at

        cur = await repository._db().execute("PRAGMA table_info(execution_logs)")
        columns = {row[1] for row in await cur.fetchall()}
        assert {"monitor_id", "rolled_up"} <= columns
        logs = await repository.get_monitor_logs(7, user_id=11)
        assert len(logs) == 1
        assert logs[0].monitor_id == 7
        assert logs[0].latency_ms == 12.5
        cur = await repository._db().execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == sqlite_repo.SCHEMA_VERSION
        cur = await repository._db().execute("PRAGMA table_info(monitors)")
        monitor_columns = {row[1] for row in await cur.fetchall()}
        assert {"parent_id", "maintenance_until"} <= monitor_columns
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_legacy_migration_skips_tasks_when_monitors_exist(tmp_path):
    db_path = tmp_path / "legacy-skip.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "title TEXT, target_endpoint TEXT)"
        )
        conn.execute("INSERT INTO tasks VALUES (2, 7, 'Do not copy', 'x')")
        conn.execute(
            "CREATE TABLE monitors (id INTEGER PRIMARY KEY, "
            "workspace_id INTEGER, user_id INTEGER, title TEXT, "
            "category TEXT DEFAULT 'general', target_endpoint TEXT, "
            "priority INTEGER DEFAULT 2, status TEXT DEFAULT 'pending', "
            "check_interval_sec INTEGER DEFAULT 0, expected_status INTEGER "
            "DEFAULT 200, expected_text TEXT DEFAULT '', json_contract TEXT "
            "DEFAULT '', headers_encrypted TEXT DEFAULT '', ssl_min_days "
            "INTEGER DEFAULT 14, verify_ssl INTEGER DEFAULT 1, enabled "
            "INTEGER DEFAULT 1, is_public INTEGER DEFAULT 0, managed_by TEXT "
            "DEFAULT 'ui', consecutive_failures INTEGER DEFAULT 0, "
            "alert_threshold INTEGER DEFAULT 2, last_checked_at TEXT, "
            "created_at TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        conn.execute(
            "INSERT INTO monitors (id, workspace_id, user_id, title, "
            "target_endpoint, created_at, updated_at) VALUES "
            "(1, 7, 7, 'Current', 'https://current.test', 'now', 'now')"
        )
        conn.commit()

    repository = SQLiteRepository(str(db_path))
    await repository.init_db()
    try:
        assert [m.id for m in await repository.get_user_monitors(7)] == [1]
        assert await repository.get_monitor_by_id(2, user_id=7) is None
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_legacy_migration_rolls_back_task_copy_failure(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy-failure.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, user_id INTEGER, "
            "title TEXT, target_endpoint TEXT)"
        )
        conn.execute("INSERT INTO tasks VALUES (1, 7, 'Legacy', 'legacy.test')")
        conn.commit()

    repository = SQLiteRepository(str(db_path))

    async def fail_log_copy(_db):
        raise RuntimeError("legacy log copy failed")

    monkeypatch.setattr(repository, "_copy_legacy_logs", fail_log_copy)
    try:
        with pytest.raises(RuntimeError, match="legacy log copy failed"):
            await repository.init_db()
        cur = await repository._db().execute("SELECT COUNT(*) FROM monitors")
        assert (await cur.fetchone())[0] == 0
        cur = await repository._db().execute("SELECT COUNT(*) FROM tasks")
        assert (await cur.fetchone())[0] == 1
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_user_upsert_preserves_role_membership_and_rolls_back(repo):
    with pytest.raises(sqlite3.IntegrityError):
        await repo.upsert_user(UserDTO(42, None, "Invalid"))
    cur = await repo._db().execute("SELECT COUNT(*) FROM users")
    assert (await cur.fetchone())[0] == 0
    cur = await repo._db().execute("SELECT COUNT(*) FROM workspace_members")
    assert (await cur.fetchone())[0] == 0

    user = UserDTO(42, "alice", "Alice", role="admin")
    assert await repo.upsert_user(user) is user
    cur = await repo._db().execute("SELECT * FROM users WHERE id = 42")
    original = await cur.fetchone()
    await repo.upsert_user(UserDTO(42, "alice-new", "Alice Updated", role="user"))
    cur = await repo._db().execute("SELECT * FROM users WHERE id = 42")
    updated = await cur.fetchone()
    assert updated["username"] == "alice-new"
    assert updated["full_name"] == "Alice Updated"
    assert updated["role"] == "admin"
    assert updated["created_at"] == original["created_at"]
    cur = await repo._db().execute(
        "SELECT role FROM workspace_members WHERE workspace_id = 42 " "AND user_id = 42"
    )
    assert (await cur.fetchone())[0] == "owner"


@pytest.mark.asyncio
async def test_monitor_crud_workspace_guards_and_field_filtering(repo):
    workspace_monitor = await _create_monitor(
        repo,
        user_id=7,
        workspace_id=100,
        title="Workspace API",
        expected_text="ready",
        json_contract='{"ok": true}',
        headers_encrypted="ciphertext",
        verify_ssl=False,
        is_public=True,
        managed_by="yaml",
    )
    direct_monitor = await _create_monitor(repo, user_id=100, title="Direct API")
    foreign_monitor = await _create_monitor(
        repo, user_id=999, workspace_id=999, title="Foreign API"
    )

    monitor = await repo.get_monitor_by_id(workspace_monitor)
    assert monitor.user_id == 7 and monitor.workspace_id == 100
    assert monitor.expected_text == "ready"
    assert monitor.json_contract == '{"ok": true}'
    assert monitor.headers_encrypted == "ciphertext"
    assert monitor.verify_ssl is False and monitor.is_public is True
    assert monitor.managed_by == "yaml"
    assert await repo.get_monitor_by_id(workspace_monitor, user_id=7) is not None
    assert await repo.get_monitor_by_id(workspace_monitor, user_id=100) is not None
    assert await repo.get_monitor_by_id(workspace_monitor, user_id=999) is None
    assert await repo.get_monitor_by_id(999999, user_id=100) is None
    assert [m.id for m in await repo.get_user_monitors(100)] == [
        direct_monitor,
        workspace_monitor,
    ]

    assert (
        await repo.update_monitor_fields(
            workspace_monitor,
            100,
            **{
                "user_id = 999": 999,
                "workspace_id": 999,
                "deleted_at": "now",
            },
        )
        is False
    )
    assert (
        await repo.update_monitor_fields(
            workspace_monitor,
            100,
            title="Updated API",
            enabled=False,
            verify_ssl=True,
            is_public=False,
            managed_by="ui",
        )
        is True
    )
    monitor = await repo.get_monitor_by_id(workspace_monitor, user_id=7)
    assert monitor.title == "Updated API"
    assert monitor.enabled is False and monitor.verify_ssl is True
    assert monitor.is_public is False and monitor.managed_by == "ui"
    assert (
        await repo.update_monitor_fields(workspace_monitor, 999, title="IDOR") is False
    )
    assert (await repo.get_monitor_by_id(workspace_monitor)).title == "Updated API"
    assert await repo.set_all_monitors_enabled(999, False) == 1
    assert (await repo.get_monitor_by_id(foreign_monitor)).enabled is False
    assert await repo.set_all_monitors_enabled(999, True) == 1
    assert await repo.set_all_monitors_enabled(100, False) == 2
    assert (await repo.get_monitor_by_id(foreign_monitor)).enabled is True

    with pytest.raises(sqlite3.IntegrityError):
        await _create_monitor(repo, title="Invalid", target_endpoint=None)
    assert await repo.soft_delete_monitor(workspace_monitor, 999) is False
    assert await repo.soft_delete_monitor(workspace_monitor, 100) is True
    assert await repo.get_monitor_by_id(workspace_monitor) is None
    assert await repo.soft_delete_monitor(workspace_monitor, 100) is False
    assert [m.id for m in await repo.get_user_monitors(100)] == [direct_monitor]
    assert workspace_monitor not in [m.id for m in await repo.get_public_monitors()]


@pytest.mark.asyncio
async def test_monitor_mutations_roll_back_timestamp_failures(repo, monkeypatch):
    monitor_id = await _create_monitor(repo)
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_repo, "_now_iso", lambda: None)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.update_monitor_fields(monitor_id, 42, title="Not saved")
        with pytest.raises(sqlite3.IntegrityError):
            await repo.set_all_monitors_enabled(42, False)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.soft_delete_monitor(monitor_id, 42)

    monitor = await repo.get_monitor_by_id(monitor_id)
    assert monitor.title == "API"
    assert monitor.enabled is True
    assert monitor.deleted_at is None
    assert await repo.update_monitor_fields(monitor_id, 42, title="Saved") is True
    assert await repo.soft_delete_monitor(monitor_id, 42) is True


@pytest.mark.asyncio
async def test_due_monitors_respect_interval_enabled_and_deletion(repo):
    now = datetime.now(timezone.utc)
    never_checked = await _create_monitor(repo, title="Never", check_interval_sec=60)
    stale = await _create_monitor(repo, title="Stale", check_interval_sec=60)
    fresh = await _create_monitor(repo, title="Fresh", check_interval_sec=60)
    disabled = await _create_monitor(
        repo, title="Disabled", check_interval_sec=60, enabled=False
    )
    zero_interval = await _create_monitor(repo, title="Manual", check_interval_sec=0)
    deleted = await _create_monitor(repo, title="Deleted", check_interval_sec=60)
    await repo._db().execute(
        "UPDATE monitors SET last_checked_at = ? WHERE id = ?",
        ((now - timedelta(minutes=2)).isoformat(), stale),
    )
    await repo._db().execute(
        "UPDATE monitors SET last_checked_at = ? WHERE id = ?",
        (now.isoformat(), fresh),
    )
    await repo.soft_delete_monitor(deleted, 42)

    due_ids = {m.id for m in await repo.get_due_monitors()}
    assert due_ids == {never_checked, stale}
    assert fresh not in due_ids
    assert disabled not in due_ids
    assert zero_interval not in due_ids
    assert deleted not in due_ids


@pytest.mark.asyncio
async def test_monitor_list_status_filters_and_pagination(repo):
    completed = await _create_monitor(repo, title="Completed", status="completed")
    failed = await _create_monitor(repo, title="Failed", status="failed")
    pending = await _create_monitor(repo, title="Pending", status="pending")
    paused = await _create_monitor(repo, title="Paused", status="paused")
    deleted = await _create_monitor(repo, title="Deleted", status="failed")
    await _create_monitor(repo, user_id=999, title="Foreign", status="failed")
    await repo.soft_delete_monitor(deleted, 42)

    assert [m.id for m in await repo.get_user_monitors(42)] == [
        paused,
        pending,
        failed,
        completed,
    ]
    assert [
        m.id for m in await repo.get_user_monitors(42, status_filter="completed")
    ] == [completed]
    assert [m.id for m in await repo.get_user_monitors(42, status_filter="failed")] == [
        failed
    ]
    assert [
        m.id for m in await repo.get_user_monitors(42, status_filter="pending")
    ] == [pending]
    assert [
        m.id for m in await repo.get_user_monitors(42, status_filter="unknown")
    ] == [
        paused,
        pending,
        failed,
        completed,
    ]
    first_page = await repo.get_user_monitors(42, limit=2, offset=0)
    second_page = await repo.get_user_monitors(42, limit=2, offset=2)
    assert [m.id for m in first_page] == [paused, pending]
    assert [m.id for m in second_page] == [failed, completed]
    assert await repo.get_user_monitors(42, limit=2, offset=4) == []

    # Страница списка — это только список. Дереву нужен весь реестр: обрезанный
    # по лимиту набор превращает узел с предком на следующей странице в корень.
    for idx in range(55):
        await _create_monitor(repo, title=f"Bulk {idx}")
    assert len(await repo.get_user_monitors(42)) == 50
    full = await repo.get_user_monitors(42, limit=None)
    assert len(full) == 59
    assert [m.id for m in full] == sorted((m.id for m in full), reverse=True)


@pytest.mark.asyncio
async def test_probe_batch_atomicity_logs_and_user_stats(repo):
    await _pause_batch_writer(repo)
    assert await repo.get_user_stats(1000) == {
        "total": 0,
        "up": 0,
        "down": 0,
        "pending": 0,
        "checks_24h": 0,
        "sla_24h": 100.0,
        "p95_ms": 0.0,
        "suppressed_24h": 0,
    }

    monitor_id = await _create_monitor(repo, title="Completed", status="completed")
    await _create_monitor(repo, title="Failed", status="failed")
    await _create_monitor(repo, title="Pending", status="pending")
    await _create_monitor(repo, title="Paused", status="paused")
    foreign_id = await _create_monitor(repo, user_id=999, title="Foreign")
    deleted_id = await _create_monitor(repo, title="Deleted")
    await repo.record_probe_outcome(
        999999,
        True,
        ExecutionLogDTO(None, 999999, "success", 1.0, "invalid FK"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        await repo.flush_batch_queue()
    assert repo._batch_queue.qsize() == 1
    repo._batch_queue.get_nowait()
    cur = await repo._db().execute("SELECT COUNT(*) FROM execution_logs")
    assert (await cur.fetchone())[0] == 0

    now = datetime.now(timezone.utc)
    for idx, (ok, latency) in enumerate(
        [(True, 10.0), (False, 20.0), (True, 30.0), (True, 40.0)]
    ):
        await repo.record_probe_outcome(
            monitor_id,
            ok,
            ExecutionLogDTO(
                None,
                monitor_id,
                "success" if ok else "failed",
                latency,
                f"probe {idx}",
                200 if ok else 503,
                30 if ok else None,
                (now - timedelta(minutes=idx)).isoformat(),
                suppressed=idx == 1,
                root_monitor_id=monitor_id if idx == 1 else None,
            ),
        )
    assert await repo.flush_batch_queue() == 4
    await repo._db().execute(
        "INSERT INTO execution_logs (monitor_id, result_status, latency_ms, "
        "details, executed_at) VALUES (?, 'success', 1000, 'old', ?)",
        (monitor_id, (now - timedelta(days=2)).isoformat()),
    )
    for other_id in (foreign_id, deleted_id):
        await repo._db().execute(
            "INSERT INTO execution_logs (monitor_id, result_status, "
            "latency_ms, details, executed_at) VALUES "
            "(?, 'success', 999, 'other', ?)",
            (other_id, now.isoformat()),
        )
    await repo.soft_delete_monitor(deleted_id, 42)

    logs = await repo.get_monitor_logs(monitor_id, user_id=42, limit=2)
    assert [log.latency_ms for log in logs] == [1000.0, 40.0]
    assert [log.status_code for log in logs] == [None, 200]
    assert logs[0].executed_at is not None
    suppressed_logs = await repo.get_monitor_logs(monitor_id, user_id=42, limit=10)
    assert [log.suppressed for log in suppressed_logs] == [
        False,
        False,
        False,
        True,
        False,
    ]
    assert [log.root_monitor_id for log in suppressed_logs] == [
        None,
        None,
        None,
        monitor_id,
        None,
    ]
    assert await repo.get_monitor_logs(monitor_id, user_id=999) == []
    assert await repo.get_monitor_logs(deleted_id, user_id=42) == []
    assert await repo.get_user_stats(42) == {
        "total": 4,
        "up": 1,
        "down": 1,
        "pending": 2,
        "checks_24h": 4,
        "sla_24h": 75.0,
        "p95_ms": 30.0,
        "suppressed_24h": 1,
    }


@pytest.mark.asyncio
async def test_failed_probe_batch_is_restored_for_retry(repo, monkeypatch):
    await _pause_batch_writer(repo)
    monitor_id = await _create_monitor(repo)
    log = ExecutionLogDTO(None, monitor_id, "success", 4.0, "retry me", 200)
    await repo.record_probe_outcome(monitor_id, True, log)
    original_apply = repo._apply_probe_write

    async def fail_once(*args, **kwargs):
        monkeypatch.setattr(repo, "_apply_probe_write", original_apply)
        raise RuntimeError("transient write failure")

    monkeypatch.setattr(repo, "_apply_probe_write", fail_once)
    with pytest.raises(RuntimeError, match="transient write failure"):
        await repo.flush_batch_queue()

    assert repo._batch_queue.qsize() == 1
    assert await repo.flush_batch_queue() == 1
    logs = await repo.get_monitor_logs(monitor_id, user_id=42)
    assert len(logs) == 1 and logs[0].details == "retry me"


@pytest.mark.asyncio
async def test_incident_dedup_ack_silence_resolve_and_workspace_guards(repo):
    blank_one = await _create_incident(repo, external_fingerprint="")
    blank_two = await _create_incident(repo, external_fingerprint="")
    assert blank_one.id != blank_two.id
    assert await repo.resolve_incident_by_fingerprint(42, "") is None

    incident = await _create_incident(
        repo, workspace_id=100, user_id=7, external_fingerprint="fp:shared"
    )
    duplicate, created = await repo.upsert_open_incident(
        workspace_id=100,
        user_id=7,
        title="Different title",
        source="probe",
        severity="P2",
        monitor_id=None,
        external_fingerprint="fp:shared",
        details="updated details",
    )
    assert created is False and duplicate.id == incident.id
    assert duplicate.details == "updated details"
    assert duplicate.title == incident.title
    other_workspace = await _create_incident(
        repo, workspace_id=200, user_id=8, external_fingerprint="fp:shared"
    )
    assert other_workspace.id != incident.id

    assert [i.id for i in await repo.list_incidents(100)] == [incident.id]
    assert await repo.get_incident_by_id(incident.id, user_id=999) is None
    acknowledged = await repo.ack_incident(incident.id, user_id=100)
    assert acknowledged.status == "acknowledged"
    duplicate, created = await repo.upsert_open_incident(
        workspace_id=100,
        user_id=7,
        title="API down",
        source="probe",
        severity="P1",
        monitor_id=None,
        external_fingerprint="fp:shared",
        details="still acknowledged",
    )
    assert created is False and duplicate.status == "acknowledged"

    before = datetime.now(timezone.utc)
    silenced = await repo.silence_incident(incident.id, user_id=7, minutes=0)
    after = datetime.now(timezone.utc)
    until = datetime.fromisoformat(silenced.silenced_until)
    assert before + timedelta(minutes=1) <= until <= after + timedelta(minutes=1)
    assert silenced.status == "acknowledged"
    assert await repo.ack_incident(incident.id, user_id=999) is None
    assert await repo.silence_incident(incident.id, user_id=999, minutes=5) is None
    assert await repo.resolve_incident(incident.id, user_id=999) is None

    resolved = await repo.resolve_incident(incident.id, user_id=100)
    assert resolved.status == "resolved" and resolved.resolved_at is not None
    assert await repo.list_incidents(100) == []
    all_incidents = await repo.list_incidents(100, only_active=False, limit=1)
    assert [i.id for i in all_incidents] == [incident.id]


@pytest.mark.asyncio
async def test_incident_fingerprint_resolution_and_upsert_rollback(repo, monkeypatch):
    with pytest.raises(sqlite3.IntegrityError):
        await _create_incident(repo, severity=None)
    cur = await repo._db().execute("SELECT COUNT(*) FROM incidents")
    assert (await cur.fetchone())[0] == 0

    incident = await _create_incident(repo, external_fingerprint="fp:resolve")
    assert await repo.resolve_incident_by_fingerprint(42, "missing") is None
    resolved = await repo.resolve_incident_by_fingerprint(42, "fp:resolve")
    assert resolved.id == incident.id and resolved.status == "resolved"
    assert resolved.resolved_at is not None
    assert await repo.resolve_incident_by_fingerprint(42, "fp:resolve") is None
    reopened = await _create_incident(repo, external_fingerprint="fp:resolve")
    assert reopened.id != incident.id

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_repo, "_now_iso", lambda: None)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.resolve_incident_by_fingerprint(42, "fp:resolve")
    persisted = await repo.get_incident_by_id(reopened.id, user_id=42)
    assert persisted.status == "open" and persisted.resolved_at is None


@pytest.mark.asyncio
async def test_incident_state_update_rolls_back(repo, monkeypatch):
    incident = await _create_incident(repo)
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_repo, "_now_iso", lambda: None)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.ack_incident(incident.id, user_id=42)
    persisted = await repo.get_incident_by_id(incident.id, user_id=42)
    assert persisted.status == "open"
    acknowledged = await repo.ack_incident(incident.id, user_id=42)
    assert acknowledged.status == "acknowledged"

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_repo, "_now_iso", lambda: None)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.bump_incident_escalation(incident.id)
    persisted = await repo.get_incident_by_id(incident.id, user_id=42)
    assert persisted.escalation_count == 0
    await repo.bump_incident_escalation(incident.id)
    persisted = await repo.get_incident_by_id(incident.id, user_id=42)
    assert persisted.escalation_count == 1


@pytest.mark.asyncio
async def test_escalation_filters_silencing_ack_and_limit(repo):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=2)).isoformat()
    future = (now + timedelta(hours=1)).isoformat()
    expired = (now - timedelta(minutes=1)).isoformat()
    eligible = await _create_incident(repo, external_fingerprint="eligible")
    expired_silence = await _create_incident(repo, external_fingerprint="expired")
    future_silence = await _create_incident(repo, external_fingerprint="future")
    acknowledged = await _create_incident(repo, external_fingerprint="ack")
    resolved = await _create_incident(repo, external_fingerprint="resolved")
    recent_incident = await _create_incident(repo, external_fingerprint="recent")
    at_limit = await _create_incident(repo, external_fingerprint="limit")
    for incident in (
        eligible,
        expired_silence,
        future_silence,
        acknowledged,
        resolved,
        at_limit,
    ):
        await repo._db().execute(
            "UPDATE incidents SET updated_at = ? WHERE id = ?", (old, incident.id)
        )
    await repo._db().execute(
        "UPDATE incidents SET silenced_until = ? WHERE id = ?",
        (expired, expired_silence.id),
    )
    await repo._db().execute(
        "UPDATE incidents SET silenced_until = ? WHERE id = ?",
        (future, future_silence.id),
    )
    await repo._db().execute(
        "UPDATE incidents SET status = 'acknowledged' WHERE id = ?",
        (acknowledged.id,),
    )
    await repo._db().execute(
        "UPDATE incidents SET status = 'resolved' WHERE id = ?", (resolved.id,)
    )
    await repo._db().execute(
        "UPDATE incidents SET escalation_count = 5 WHERE id = ?", (at_limit.id,)
    )
    cutoff = (now - timedelta(minutes=30)).isoformat()
    due = await repo.list_unacknowledged_for_escalation(cutoff)
    assert {i.id for i in due} == {eligible.id, expired_silence.id}
    assert recent_incident.id not in {i.id for i in due}

    await repo.bump_incident_escalation(eligible.id)
    await repo.bump_incident_escalation(eligible.id)
    persisted = await repo.get_incident_by_id(eligible.id, user_id=42)
    assert persisted.escalation_count == 2
    assert datetime.fromisoformat(persisted.updated_at) > datetime.fromisoformat(old)
    assert {i.id for i in await repo.list_unacknowledged_for_escalation(cutoff)} == {
        expired_silence.id
    }


@pytest.mark.asyncio
async def test_heartbeat_crud_ping_and_workspace_ownership(repo):
    heartbeat_id = await repo.create_heartbeat(
        HeartbeatDTO(
            None,
            100,
            7,
            "Backup",
            "workspace-token",
            expected_interval_sec=60,
            grace_sec=30,
            enabled=False,
        )
    )
    direct_id = await repo.create_heartbeat(
        HeartbeatDTO(None, 100, 100, "Direct", "direct-token")
    )
    await repo.create_heartbeat(HeartbeatDTO(None, 999, 999, "Foreign", "foreign"))
    assert [hb.id for hb in await repo.list_heartbeats(100)] == [
        direct_id,
        heartbeat_id,
    ]
    assert [hb.id for hb in await repo.list_heartbeats(7)] == [heartbeat_id]
    assert await repo.list_heartbeats(888) == []
    heartbeat = await repo.list_heartbeats(7)
    assert heartbeat[0].enabled is False
    assert heartbeat[0].expected_interval_sec == 60
    assert heartbeat[0].grace_sec == 30

    assert await repo.ping_heartbeat("missing") is None
    pinged = await repo.ping_heartbeat("workspace-token")
    assert pinged.status == "ok" and pinged.last_ping_at is not None
    persisted = (await repo.list_heartbeats(7))[0]
    assert persisted.status == "ok" and persisted.last_ping_at == pinged.last_ping_at
    assert await repo.delete_heartbeat(heartbeat_id, user_id=999) is False
    assert await repo.delete_heartbeat(heartbeat_id, user_id=100) is True
    assert await repo.delete_heartbeat(heartbeat_id, user_id=100) is False
    assert [hb.id for hb in await repo.list_heartbeats(100)] == [direct_id]


@pytest.mark.asyncio
async def test_heartbeat_write_failures_roll_back(repo):
    heartbeat_id = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Backup", "unique-token")
    )
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create_heartbeat(
            HeartbeatDTO(None, 42, 42, "Duplicate", "unique-token")
        )
    assert [hb.id for hb in await repo.list_heartbeats(42)] == [heartbeat_id]

    await repo._db().execute(
        "CREATE TRIGGER block_heartbeat_update BEFORE UPDATE ON heartbeats "
        "BEGIN SELECT RAISE(ABORT, 'update blocked'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="update blocked"):
        await repo.ping_heartbeat("unique-token")
    with pytest.raises(sqlite3.IntegrityError, match="update blocked"):
        await repo.mark_heartbeat_overdue(heartbeat_id)
    persisted = (await repo.list_heartbeats(42))[0]
    assert persisted.status == "pending" and persisted.last_ping_at is None
    await repo._db().execute("DROP TRIGGER block_heartbeat_update")
    assert (await repo.ping_heartbeat("unique-token")).status == "ok"
    await repo.mark_heartbeat_overdue(heartbeat_id)
    assert (await repo.list_heartbeats(42))[0].status == "overdue"

    await repo._db().execute(
        "CREATE TRIGGER block_heartbeat_delete BEFORE DELETE ON heartbeats "
        "BEGIN SELECT RAISE(ABORT, 'delete blocked'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="delete blocked"):
        await repo.delete_heartbeat(heartbeat_id, user_id=42)
    assert [hb.id for hb in await repo.list_heartbeats(42)] == [heartbeat_id]
    await repo._db().execute("DROP TRIGGER block_heartbeat_delete")
    assert await repo.delete_heartbeat(heartbeat_id, user_id=42) is True


@pytest.mark.asyncio
async def test_overdue_heartbeats_use_ping_or_creation_time(repo):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=2)).isoformat()
    recent = now.isoformat()
    never_pinged = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Never", "never", 60, 30)
    )
    recently_pinged = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Recent", "recent", 60, 30)
    )
    stale_ping = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Stale", "stale", 60, 30)
    )
    disabled = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Disabled", "disabled", 60, 30, enabled=False)
    )
    already_overdue = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Overdue", "overdue", 60, 30, status="overdue")
    )
    for heartbeat_id in (
        never_pinged,
        recently_pinged,
        stale_ping,
        disabled,
        already_overdue,
    ):
        await repo._db().execute(
            "UPDATE heartbeats SET created_at = ? WHERE id = ?", (old, heartbeat_id)
        )
    await repo._db().execute(
        "UPDATE heartbeats SET last_ping_at = ? WHERE id = ?", (recent, recently_pinged)
    )
    await repo._db().execute(
        "UPDATE heartbeats SET last_ping_at = ? WHERE id = ?", (old, stale_ping)
    )

    overdue = await repo.get_overdue_heartbeats()
    assert {hb.id for hb in overdue} == {never_pinged, stale_ping}
    await repo.mark_heartbeat_overdue(never_pinged)
    assert {hb.id for hb in await repo.get_overdue_heartbeats()} == {stale_ping}


@pytest.mark.asyncio
async def test_audit_log_timestamps_and_rollback(repo):
    with pytest.raises(sqlite3.IntegrityError):
        await repo.add_audit_log(
            AuditLogDTO(None, 42, 42, "web", "create", "monitor", "1", details=None)
        )
    cur = await repo._db().execute("SELECT COUNT(*) FROM audit_logs")
    assert (await cur.fetchone())[0] == 0

    await repo.add_audit_log(
        AuditLogDTO(None, 42, 42, "web", "create", "monitor", "1", "created")
    )
    custom_time = "2026-01-02T03:04:05+00:00"
    await repo.add_audit_log(
        AuditLogDTO(
            None,
            100,
            7,
            "telegram",
            "delete",
            "heartbeat",
            "9",
            "removed",
            custom_time,
        )
    )
    cur = await repo._db().execute("SELECT * FROM audit_logs ORDER BY id")
    rows = await cur.fetchall()
    assert len(rows) == 2
    assert rows[0]["details"] == "created"
    assert datetime.fromisoformat(rows[0]["created_at"]).tzinfo is not None
    assert rows[1]["created_at"] == custom_time
    assert rows[1]["workspace_id"] == 100 and rows[1]["actor_id"] == 7


@pytest.mark.asyncio
async def test_hourly_rollups_merge_batches_and_roll_back(repo):
    await _pause_batch_writer(repo)
    monitor_id = await _create_monitor(repo)
    other_monitor = await _create_monitor(repo, title="Other")
    for monitor, status, latency, executed_at in (
        (monitor_id, "success", 10.0, "2026-01-01T10:00:00+00:00"),
        (monitor_id, "failed", 30.0, "2026-01-01T10:30:00+00:00"),
        (other_monitor, "success", 50.0, "2026-01-01T10:45:00+00:00"),
    ):
        await repo.record_probe_outcome(
            monitor,
            status == "success",
            ExecutionLogDTO(
                None, monitor, status, latency, status, 200, executed_at=executed_at
            ),
        )
    assert await repo.compact_hourly_rollups() == (2, 0)
    for status, latency, executed_at in (
        ("success", 50.0, "2026-01-01T10:50:00+00:00"),
        ("success", 70.0, "2026-01-01T11:05:00+00:00"),
    ):
        await repo.record_probe_outcome(
            monitor_id,
            True,
            ExecutionLogDTO(
                None, monitor_id, status, latency, status, 200, executed_at=executed_at
            ),
        )
    assert await repo.compact_hourly_rollups() == (2, 0)
    cur = await repo._db().execute(
        "SELECT * FROM probe_rollups_1h WHERE monitor_id = ? ORDER BY hour_bucket",
        (monitor_id,),
    )
    rows = await cur.fetchall()
    assert len(rows) == 2
    assert rows[0]["total_checks"] == 3 and rows[0]["ok_checks"] == 2
    assert rows[0]["avg_latency_ms"] == 30.0 and rows[0]["max_latency_ms"] == 50.0
    assert rows[1]["total_checks"] == 1 and rows[1]["avg_latency_ms"] == 70.0

    await repo.record_probe_outcome(
        monitor_id,
        True,
        ExecutionLogDTO(
            None,
            monitor_id,
            "success",
            90.0,
            "new bucket",
            200,
            executed_at="2026-01-01T12:00:00+00:00",
        ),
    )
    await repo._db().execute(
        "CREATE TRIGGER block_rollup BEFORE INSERT ON probe_rollups_1h "
        "WHEN NEW.hour_bucket = '2026-01-01T12' "
        "BEGIN SELECT RAISE(ABORT, 'rollup blocked'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="rollup blocked"):
        await repo.compact_hourly_rollups()
    cur = await repo._db().execute(
        "SELECT rolled_up FROM execution_logs WHERE executed_at LIKE '2026-01-01T12%'"
    )
    assert (await cur.fetchone())[0] == 0
    cur = await repo._db().execute(
        "SELECT COUNT(*) FROM probe_rollups_1h WHERE hour_bucket = '2026-01-01T12'"
    )
    assert (await cur.fetchone())[0] == 0
    await repo._db().execute("DROP TRIGGER block_rollup")
    assert await repo.compact_hourly_rollups() == (1, 0)


@pytest.mark.asyncio
async def test_prune_old_logs_and_rollups_and_roll_back(repo):
    monitor_id = await _create_monitor(repo)
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=40)).isoformat()
    recent = (now - timedelta(days=1)).isoformat()
    for executed_at in (old, recent):
        await repo._db().execute(
            "INSERT INTO execution_logs (monitor_id, result_status, "
            "latency_ms, details, executed_at) VALUES "
            "(?, 'success', 10, 'ok', ?)",
            (monitor_id, executed_at),
        )
    for bucket in (old[:13], recent[:13]):
        await repo._db().execute(
            "INSERT INTO probe_rollups_1h VALUES (?, ?, 1, 1, 10, 10)",
            (monitor_id, bucket),
        )

    await repo._db().execute(
        "CREATE TRIGGER block_log_delete BEFORE DELETE ON execution_logs "
        "BEGIN SELECT RAISE(ABORT, 'delete blocked'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="delete blocked"):
        await repo.prune_old_data(log_days=7, rollup_days=30)
    cur = await repo._db().execute("SELECT COUNT(*) FROM execution_logs")
    assert (await cur.fetchone())[0] == 2
    cur = await repo._db().execute("SELECT COUNT(*) FROM probe_rollups_1h")
    assert (await cur.fetchone())[0] == 2
    await repo._db().execute("DROP TRIGGER block_log_delete")

    assert await repo.prune_old_data(log_days=7, rollup_days=30) == (1, 1)
    cur = await repo._db().execute("SELECT executed_at FROM execution_logs")
    assert [row[0] for row in await cur.fetchall()] == [recent]
    cur = await repo._db().execute("SELECT hour_bucket FROM probe_rollups_1h")
    assert [row[0] for row in await cur.fetchall()] == [recent[:13]]


@pytest.mark.asyncio
async def test_secret_rotation_failure_rolls_back_all_updates(repo):
    old_key, new_key = generate_master_key(), generate_master_key()
    old_box = SecretBox(f"k1:{old_key}")
    new_box = SecretBox(f"k2:{new_key},k1:{old_key}")
    encrypted = encode_headers_map({"X-Key": "secret"}, old_box)
    valid_id = await _create_monitor(repo, title="Valid", headers_encrypted=encrypted)
    invalid_id = await _create_monitor(
        repo, title="Invalid", headers_encrypted="enc:v2:k1:YWJj"
    )

    with pytest.raises(ValueError, match="Повреждённый шифртекст"):
        await repo.reencrypt_all_secrets(new_box)
    cur = await repo._db().execute(
        "SELECT headers_encrypted FROM monitors WHERE id = ?", (valid_id,)
    )
    assert (await cur.fetchone())[0] == encrypted
    await repo.update_monitor_fields(invalid_id, 42, headers_encrypted="")
    assert await repo.reencrypt_all_secrets(new_box) == 1
    rotated = await repo.get_monitor_by_id(valid_id)
    assert rotated.headers_encrypted.startswith("enc:v2:k2:")
    assert decode_headers_map(rotated.headers_encrypted, new_box) == {"X-Key": "secret"}
    assert await repo.reencrypt_all_secrets(new_box) == 0


@pytest.mark.asyncio
async def test_backup_overwrites_destination_and_restores_pending_data(repo, tmp_path):
    await _pause_batch_writer(repo)
    monitor_id = await _create_monitor(repo, title="Backed up", is_public=True)
    await repo.record_probe_outcome(
        monitor_id,
        True,
        ExecutionLogDTO(
            None,
            monitor_id,
            "success",
            12.0,
            "pending backup log",
            200,
            executed_at="2026-01-01T10:00:00+00:00",
        ),
    )
    destination = tmp_path / "backup's directory" / "copy.db"
    destination.parent.mkdir()
    destination.write_bytes(b"old destination contents")

    await repo.backup_to(str(destination))
    assert destination.read_bytes().startswith(b"SQLite format 3\x00")
    restored = SQLiteRepository(str(destination))
    await restored.init_db()
    try:
        monitor = await restored.get_monitor_by_id(monitor_id, user_id=42)
        assert monitor.title == "Backed up" and monitor.is_public is True
        logs = await restored.get_monitor_logs(monitor_id, user_id=42)
        assert len(logs) == 1 and logs[0].details == "pending backup log"
        cur = await restored._db().execute("PRAGMA integrity_check")
        assert (await cur.fetchone())[0] == "ok"
    finally:
        await restored.close()
    assert len(await repo.get_monitor_logs(monitor_id, user_id=42)) == 1


@pytest.mark.asyncio
async def test_failed_backup_preserves_previous_file(repo, tmp_path, monkeypatch):
    await _pause_batch_writer(repo)
    destination = tmp_path / "backup.db"
    destination.write_bytes(b"last-known-good")
    original_db = repo._db

    class FailingConnection:
        async def execute(self, statement, *args, **kwargs):
            if statement.startswith("VACUUM INTO"):
                raise RuntimeError("vacuum failed")
            return await original_db().execute(statement, *args, **kwargs)

    monkeypatch.setattr(repo, "_db", lambda: FailingConnection())
    with pytest.raises(RuntimeError, match="vacuum failed"):
        await repo.backup_to(str(destination))

    assert destination.read_bytes() == b"last-known-good"
    assert list(tmp_path.glob(".backup.db.*.tmp")) == []


@pytest.mark.asyncio
async def test_csv_exports_use_visible_owned_monitor_data(repo):
    engine = IncidentEngine(repo)
    monitor_id = await _create_monitor(
        repo,
        title="=CMD()",
        category="@category",
        target_endpoint="https://api.test/health?token=SECRET123&mode=fast",
        status="completed",
        managed_by="yaml",
        is_public=True,
    )
    foreign_id = await _create_monitor(repo, user_id=999, title="Foreign")
    deleted_id = await _create_monitor(repo, title="Deleted")
    await repo.record_probe_outcome(
        monitor_id,
        True,
        ExecutionLogDTO(
            None,
            monitor_id,
            "success",
            12.5,
            "https://api.test?token=LOG_SECRET&mode=fast",
            200,
            30,
            "2026-01-01T10:00:00+00:00",
        ),
    )
    await repo.flush_batch_queue()

    monitor_rows = list(
        csv.DictReader(io.StringIO(await engine.export_monitors_csv(42)))
    )
    assert len(monitor_rows) == 2
    assert str(foreign_id) not in {row["id"] for row in monitor_rows}
    exported = monitor_rows[-1]
    assert exported["id"] == str(monitor_id)
    assert exported["title"] == "'=CMD()"
    assert exported["category"] == "'@category"
    assert "SECRET123" not in exported["endpoint"]
    assert "token=%2A%2A%2A&mode=fast" in exported["endpoint"]
    assert exported["managed_by"] == "yaml" and exported["is_public"] == "1"
    assert await engine.export_logs_csv(monitor_id, user_id=999) is None

    log_rows = list(
        csv.DictReader(
            io.StringIO(await engine.export_logs_csv(monitor_id, user_id=42))
        )
    )
    assert len(log_rows) == 1
    assert log_rows[0]["status"] == "success"
    assert log_rows[0]["latency_ms"] == "12.5"
    assert log_rows[0]["status_code"] == "200" and log_rows[0]["ssl_days_left"] == "30"
    assert "LOG_SECRET" not in log_rows[0]["details"]
    assert "token=%2A%2A%2A&mode=fast" in log_rows[0]["details"]
    await repo.soft_delete_monitor(deleted_id, 42)
    await repo.soft_delete_monitor(monitor_id, 42)
    remaining = list(csv.DictReader(io.StringIO(await engine.export_monitors_csv(42))))
    assert remaining == []
    assert await engine.export_logs_csv(monitor_id, user_id=42) is None


def test_yaml_environment_expansion_defaults_and_missing(monkeypatch):
    monkeypatch.setenv("PRESENT", "configured")
    monkeypatch.setenv("EMPTY", "")
    monkeypatch.delenv("MISSING", raising=False)

    assert expand_env_vars("${PRESENT}/${EMPTY:-fallback}/${MISSING:-default}") == (
        "configured/fallback/default"
    )
    assert expand_env_vars("${PRESENT:-ignored}") == "configured"
    assert expand_env_vars("plain text") == "plain text"
    with pytest.raises(ValueError, match="MISSING"):
        expand_env_vars("${MISSING}")


def test_yaml_loader_normalizes_and_clamps_values(tmp_path):
    path = tmp_path / "monitors.yaml"
    path.write_text(
        "monitors:\n"
        "  - title: '  API  '\n"
        "    endpoint: api.example.com/health\n"
        "    interval_sec: -5\n"
        "    expected_status: '204'\n"
        "    expected_text: 123\n"
        "    ssl_min_days: 0\n"
        "    verify_ssl: false\n"
        "    is_public: true\n"
        "    alert_threshold: 0\n"
        "  - title: Defaults\n"
        "    endpoint: tcp://worker.test:9000\n",
        encoding="utf-8",
    )

    assert load_monitors_yaml(str(path)) == [
        {
            "title": "API",
            "endpoint": "https://api.example.com/health",
            "category": "gitops",
            "interval_sec": 0,
            "expected_status": 204,
            "expected_text": "123",
            "ssl_min_days": 1,
            "verify_ssl": False,
            "is_public": True,
            "alert_threshold": 1,
        },
        {
            "title": "Defaults",
            "endpoint": "tcp://worker.test:9000",
            "category": "gitops",
            "interval_sec": 60,
            "expected_status": 200,
            "expected_text": "",
            "ssl_min_days": 14,
            "verify_ssl": True,
            "is_public": False,
            "alert_threshold": 2,
        },
    ]
    path.write_text("", encoding="utf-8")
    assert load_monitors_yaml(str(path)) == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("- not\n- an object\n", "должен быть YAML-объектом"),
        ("monitors: nope\n", "быть списком"),
        ("monitors:\n  - nope\n", "должен быть объектом"),
        ("monitors:\n  - endpoint: https://api.test\n", "требует title"),
        (
            "monitors:\n  - title: Bad\n    endpoint: 'bad url'\n",
            "Некорректный адрес",
        ),
    ],
)
def test_yaml_loader_rejects_invalid_documents(tmp_path, content, message):
    path = tmp_path / "invalid.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_monitors_yaml(str(path))


@pytest.mark.asyncio
async def test_yaml_sync_creates_updates_and_respects_ui_and_workspace(repo, tmp_path):
    ui_id = await _create_monitor(
        repo,
        user_id=7,
        workspace_id=100,
        title="Shared",
        target_endpoint="https://manual.test",
        category="ui",
        managed_by="ui",
    )
    foreign_id = await _create_monitor(
        repo,
        user_id=999,
        workspace_id=999,
        title="Shared",
        target_endpoint="https://foreign.test",
    )
    path = tmp_path / "sync.yaml"
    path.write_text(
        "monitors:\n"
        "  - title: Shared\n"
        "    endpoint: https://yaml.test/shared\n"
        "  - title: Created\n"
        "    endpoint: https://yaml.test/created\n",
        encoding="utf-8",
    )
    assert await sync_yaml_monitors(repo, 100, str(path)) == {
        "created": 1,
        "updated": 0,
        "skipped_ui": 1,
    }
    manual = await repo.get_monitor_by_id(ui_id)
    assert manual.target_endpoint == "https://manual.test"
    assert manual.category == "ui" and manual.managed_by == "ui"
    created = await repo.get_monitor_by_id(
        (await repo.get_user_monitors(100))[0].id, user_id=100
    )
    assert created.title == "Created" and created.managed_by == "yaml"
    assert created.user_id == 100 and created.workspace_id == 100

    path.write_text(
        "monitors:\n"
        "  - title: Shared\n"
        "    endpoint: https://yaml.test/shared\n"
        "  - title: Created\n"
        "    endpoint: created.example.com/health\n"
        "    category: worker\n"
        "    interval_sec: 120\n"
        "    expected_status: 204\n"
        "    expected_text: ready\n"
        "    ssl_min_days: 30\n"
        "    verify_ssl: false\n"
        "    is_public: true\n"
        "    alert_threshold: 4\n",
        encoding="utf-8",
    )
    assert await sync_yaml_monitors(repo, 100, str(path)) == {
        "created": 0,
        "updated": 1,
        "skipped_ui": 1,
    }
    updated = await repo.get_monitor_by_id(created.id, user_id=100)
    assert updated.target_endpoint == "https://created.example.com/health"
    assert updated.category == "worker" and updated.check_interval_sec == 120
    assert updated.expected_status == 204 and updated.expected_text == "ready"
    assert updated.ssl_min_days == 30 and updated.verify_ssl is False
    assert updated.is_public is True and updated.alert_threshold == 4
    assert (
        await repo.get_monitor_by_id(foreign_id)
    ).target_endpoint == "https://foreign.test"

    assert await sync_yaml_monitors(repo, 999, str(path)) == {
        "created": 1,
        "updated": 0,
        "skipped_ui": 1,
    }
    assert (
        await repo.get_monitor_by_id(foreign_id)
    ).target_endpoint == "https://foreign.test"
    path.write_text("monitors: []\n", encoding="utf-8")
    assert await sync_yaml_monitors(repo, 100, str(path)) == {
        "created": 0,
        "updated": 0,
        "skipped_ui": 0,
    }
    assert len(await repo.get_user_monitors(100)) == 2


@pytest.mark.asyncio
async def test_batch_flush_holds_the_write_lock_until_commit(repo, monkeypatch):
    """Многошаговая запись не отдаёт commit другой корутине посередине."""
    await _pause_batch_writer(repo)
    blocked = await _create_monitor(repo, title="Blocked")
    await repo.record_probe_outcome(
        blocked,
        False,
        ExecutionLogDTO(None, blocked, "failed", 12.0, "HTTP 503", 503),
    )

    insert_started = asyncio.Event()
    allow_insert = asyncio.Event()
    conn = repo._db()
    original_execute = conn.execute

    async def execute(sql, parameters=()):
        if "INSERT INTO execution_logs" in sql:
            insert_started.set()
            await allow_insert.wait()
            raise RuntimeError("injected insert failure")
        return await original_execute(sql, parameters)

    monkeypatch.setattr(conn, "execute", execute)

    flush = asyncio.create_task(repo.flush_batch_queue())
    await asyncio.wait_for(insert_started.wait(), 2.0)
    rival = asyncio.create_task(_create_monitor(repo, title="Rival"))
    await asyncio.sleep(0.05)
    assert rival.done() is False, "write lock released mid-transaction"

    allow_insert.set()
    results = await asyncio.gather(flush, rival, return_exceptions=True)
    assert isinstance(results[0], RuntimeError)
    assert isinstance(results[1], int)
    assert repo._batch_queue.qsize() == 1
    cur = await original_execute("SELECT COUNT(*) FROM execution_logs")
    assert (await cur.fetchone())[0] == 0
