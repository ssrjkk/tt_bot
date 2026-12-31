import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest

from src.database import DatabaseRepository, TaskQuotaExceeded
from src.models import ExecutionLogDTO, TaskDTO, UserDTO


@pytest.mark.asyncio
async def test_user_upsert_and_task_crud(db_repo):
    user = UserDTO(id=1001, username="ssrjkk", full_name="Sergey Sitnikov")
    await db_repo.upsert_user(user)

    task = TaskDTO(
        id=None,
        user_id=1001,
        title="Проверка RPC узла",
        category="rpc_node",
        target_endpoint="https://rpc.example.com/health",
        priority=3,
        check_interval_sec=60,
        expected_text="ok",
    )
    task_id = await db_repo.create_task(task)
    assert task_id == 1

    fetched = await db_repo.get_task_by_id(task_id, user_id=1001)
    assert fetched is not None
    assert fetched.expected_text == "ok"
    assert fetched.ssl_min_days == 14

    assert await db_repo.get_task_by_id(task_id, user_id=9999) is None
    assert await db_repo.update_task_priority(task_id, 1, user_id=9999) is False
    assert await db_repo.update_task_interval(task_id, 300, user_id=9999) is False
    assert await db_repo.delete_task(task_id, user_id=9999) is False

    assert await db_repo.update_task_interval(task_id, 300, user_id=1001) is True
    assert (await db_repo.get_task_by_id(task_id)).check_interval_sec == 300

    assert await db_repo.update_task_status(task_id, "completed") is True
    assert await db_repo.toggle_task_enabled(task_id, user_id=1001) is False
    assert await db_repo.toggle_task_enabled(task_id, user_id=9999) is None

    assert await db_repo.delete_task(task_id, user_id=1001) is True
    assert await db_repo.get_task_by_id(task_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_cancelled_generic_write_does_not_leak_into_next_commit(
    db_repo, monkeypatch, after_commit
):
    await db_repo.upsert_user(UserDTO(id=9101, username="fixture", full_name="Fixture"))
    entered = asyncio.Event()
    original_commit = db_repo._db.commit

    async def delayed_commit():
        if after_commit:
            await original_commit()
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(db_repo._db, "commit", delayed_commit)
    pending = asyncio.create_task(
        db_repo.create_task(
            TaskDTO(
                id=None,
                user_id=9101,
                title="Local cancellation fixture",
                category="backend",
                target_endpoint="https://fixture.invalid",
            )
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        monkeypatch.setattr(db_repo._db, "commit", original_commit)
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    # A subsequent unrelated write must not commit an abandoned insert.
    await db_repo.upsert_user(UserDTO(id=9102, username="next", full_name="Next"))
    with sqlite3.connect(db_repo.db_path) as connection:
        task_count = connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE user_id=?", (9101,)
        ).fetchone()[0]
        assert task_count == int(after_commit)
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM users WHERE id=?", (9102,)
            ).fetchone()[0]
            == 1
        )


@pytest.mark.asyncio
async def test_summary_does_not_see_partial_check_transaction(db_repo, monkeypatch):
    await db_repo.upsert_user(UserDTO(id=9103, username="summary", full_name="Summary"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=9103,
            title="Local report fixture",
            category="backend",
            target_endpoint="https://fixture.invalid",
        )
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    original_execute = db_repo._db.execute

    async def delayed_execute(sql, *args, **kwargs):
        if "INSERT INTO execution_logs" in sql:
            entered.set()
            await release.wait()
        return await original_execute(sql, *args, **kwargs)

    monkeypatch.setattr(db_repo._db, "execute", delayed_execute)
    writer = asyncio.create_task(
        db_repo.record_check_result(task_id, "failed", 5.0, "synthetic", 503, 1)
    )
    reader = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        reader = asyncio.create_task(db_repo.get_analytics_summary(9103))
        # A summary on the shared connection would otherwise see the new
        # task status before its corresponding log row is written.
        await asyncio.sleep(0.05)
        read_before_commit = reader.done()
    finally:
        release.set()
        await writer
    summary = await reader
    assert not read_before_commit
    assert summary["failed"] == 1
    assert summary["checks_24h"] == 1


@pytest.mark.asyncio
async def test_invalid_priority_and_interval_raise_error(db_repo):
    await db_repo.upsert_user(UserDTO(id=1002, username="u2", full_name="User 2"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=1002,
            title="Task",
            category="qa_test",
            target_endpoint="https://service.example/health",
        )
    )
    with pytest.raises(ValueError):
        await db_repo.update_task_priority(task_id, 5)
    with pytest.raises(ValueError):
        await db_repo.update_task_interval(task_id, -10)
    with pytest.raises(ValueError):
        await db_repo.update_task_threshold(task_id, 9)


@pytest.mark.asyncio
async def test_incidents_and_cascade_delete_logs(db_repo):
    await db_repo.upsert_user(UserDTO(id=1003, username="u3", full_name="User 3"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=1003,
            title="API Check",
            category="backend",
            target_endpoint="https://api.example/health",
        )
    )
    await db_repo.record_check_result(
        task_id=tid,
        result_status="failed",
        latency_ms=500.0,
        details="HTTP 503",
        status_code=503,
        consecutive_failures=1,
        ssl_days_left=5,
    )
    incidents = await db_repo.get_recent_incidents(1003)
    assert len(incidents) == 1
    assert incidents[0]["title"] == "API Check"
    assert await db_repo.get_recent_incidents(9999) == []

    logs = await db_repo.get_task_logs(tid, user_id=1003)
    assert len(logs) == 1
    assert logs[0].ssl_days_left == 5

    await db_repo.delete_task(tid, user_id=1003)
    assert len(await db_repo.get_task_logs(tid)) == 0


@pytest.mark.asyncio
async def test_pagination_analytics_due_and_prune(db_repo):
    await db_repo.upsert_user(UserDTO(id=1005, username="u5", full_name="User 5"))
    empty = await db_repo.get_analytics_summary(1005)
    assert empty["uptime_24h_pct"] == 100.0

    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=1005,
            title="SLA API",
            category="backend",
            target_endpoint="https://sla.example",
            check_interval_sec=60,
            last_checked_at=old_ts,
        )
    )
    assert len(await db_repo.get_due_tasks()) == 1

    await db_repo.update_task_status(tid, "running")
    assert await db_repo.reset_stuck_running_tasks() == 1

    for lat in (10.0, 20.0, 30.0, 100.0):
        await db_repo.record_check_result(tid, "completed", lat, "200 OK", 200, 0)
    await db_repo.record_check_result(tid, "failed", 200.0, "500", 500, 1)

    summary = await db_repo.get_analytics_summary(1005)
    assert summary["uptime_24h_pct"] == 80.0
    assert summary["p95_latency_ms"] == 200.0

    very_old = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    await db_repo.add_execution_log(
        ExecutionLogDTO(
            id=None,
            task_id=tid,
            result_status="completed",
            latency_ms=10.0,
            details="old",
            executed_at=very_old,
        )
    )
    assert await db_repo.prune_old_logs(retention_days=30) == 1


@pytest.mark.asyncio
async def test_due_tasks_handles_legacy_damaged_and_future_timestamps(db_repo):
    await db_repo.upsert_user(UserDTO(id=1041, username="clock", full_name="Clock"))
    now = datetime.now(timezone.utc)
    stamps = {
        "never": None,
        "malformed": "not-a-date",
        "legacy_old": (now - timedelta(minutes=5)).replace(tzinfo=None).isoformat(),
        "legacy_recent": (now - timedelta(seconds=5)).replace(tzinfo=None).isoformat(),
        "future": (now + timedelta(days=1)).isoformat(),
        "recent": (now - timedelta(seconds=5)).isoformat(),
        "offset_old": (now - timedelta(minutes=5))
        .astimezone(timezone(timedelta(hours=3)))
        .isoformat(),
    }
    for name, timestamp in stamps.items():
        await db_repo.create_task(
            TaskDTO(
                id=None,
                user_id=1041,
                title=name,
                category="backend",
                target_endpoint="https://fixture.invalid",
                check_interval_sec=60,
                last_checked_at=timestamp,
            )
        )
    assert {task.title for task in await db_repo.get_due_tasks()} == {
        "never",
        "malformed",
        "legacy_old",
        "future",
        "offset_old",
    }


@pytest.mark.asyncio
async def test_record_check_result_on_missing_task_returns_none(db_repo):
    await db_repo.upsert_user(UserDTO(id=1006, username="u6", full_name="User 6"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=1006,
            title="Gone API",
            category="backend",
            target_endpoint="https://gone.example",
        )
    )
    assert await db_repo.delete_task(tid, user_id=1006) is True

    assert (
        await db_repo.record_check_result(tid, "failed", 12.0, "HTTP 503", 503, 1)
        is None
    )
    assert await db_repo.get_task_logs(tid) == []

    surviving = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=1006,
            title="Still Here",
            category="backend",
            target_endpoint="https://alive.example",
        )
    )
    dto = await db_repo.record_check_result(surviving, "completed", 9.0, "200", 200, 0)
    assert dto is not None
    assert dto.id is not None
    assert dto.task_id == surviving
    assert len(await db_repo.get_task_logs(surviving)) == 1


@pytest.mark.asyncio
async def test_unwritable_result_rolls_back_without_half_written_state(db_repo):
    await db_repo.upsert_user(UserDTO(id=1007, username="u7", full_name="User 7"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=1007,
            title="Atomic API",
            category="backend",
            target_endpoint="https://atomic.example",
        )
    )

    with pytest.raises(sqlite3.Error):
        await db_repo.record_check_result(tid, "failed", object(), "HTTP 503", 503, 4)

    task = await db_repo.get_task_by_id(tid)
    assert task.status == "pending"
    assert task.consecutive_failures == 0
    assert await db_repo.get_task_logs(tid) == []


@pytest.mark.asyncio
async def test_task_quota_is_enforced_atomically_per_user(tmp_path):
    repo = DatabaseRepository(str(tmp_path / "quota.db"), max_tasks_per_user=1)
    await repo.init_db()
    try:
        await repo.upsert_user(UserDTO(id=1001, username="a", full_name="A"))
        await repo.upsert_user(UserDTO(id=1002, username="b", full_name="B"))
        await _mk(repo, 1001, "first")
        with pytest.raises(TaskQuotaExceeded, match="лимит 1"):
            await _mk(repo, 1001, "second")
        assert await repo.count_user_tasks(1001) == 1
        await _mk(repo, 1002, "other")
        assert await repo.count_user_tasks(1002) == 1
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_schema_migration_from_v1(tmp_path):
    legacy_db = tmp_path / "legacy_v1.db"
    async with aiosqlite.connect(str(legacy_db)) as conn:
        await conn.execute("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL
            );
            """)
        await conn.execute("""
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                target_endpoint TEXT NOT NULL DEFAULT '',
                priority INTEGER NOT NULL DEFAULT 2,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """)
        await conn.execute("""
            CREATE TABLE execution_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                result_status TEXT NOT NULL,
                latency_ms REAL NOT NULL,
                details TEXT NOT NULL,
                executed_at TEXT NOT NULL
            );
            """)
        await conn.execute(
            "INSERT INTO users VALUES (1, 'old', 'Old User', 'user', '2026-01-01')"
        )
        await conn.execute(
            "INSERT INTO tasks (user_id, title, category, target_endpoint, "
            "priority, status, created_at, updated_at) "
            "VALUES (1, 'Legacy Task', 'backend', 'https://old.example', "
            "2, 'pending', '2026-01-01', '2026-01-01')"
        )
        await conn.commit()

    repo = DatabaseRepository(str(legacy_db))
    await repo.init_db()
    try:
        cursor = await repo._db.execute("PRAGMA table_info(tasks)")
        columns = {row["name"] for row in await cursor.fetchall()}
        assert {"incident_active", "pending_alert", "cascade_pending"} <= columns
        task = await repo.get_task_by_id(1)
        assert task is not None
        assert task.expected_text == ""
        assert task.ssl_min_days == 14
        assert task.enabled is True
        assert task.parent_id is None
        assert task.maintenance_until is None
        assert task.incident_active is False
        assert task.pending_alert is None
        assert task.cascade_pending is False

        log = await repo.record_check_result(
            task_id=1,
            result_status="failed",
            latency_ms=11.0,
            details="HTTP 500",
            status_code=500,
            consecutive_failures=1,
            suppressed=True,
            root_task_id=None,
        )
        assert log.suppressed is True
        assert (await repo.get_task_logs(1))[-1].suppressed is True
        assert (await repo.get_analytics_summary(1))["suppressed_24h"] == 1
    finally:
        await repo.close()


async def _mk(db_repo, user_id: int, title: str, endpoint: str = "") -> int:
    return await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=user_id,
            title=title,
            category="backend",
            target_endpoint=endpoint or f"https://{title.lower()}.example",
        )
    )


@pytest.mark.asyncio
async def test_parent_link_rejects_self_foreign_user_and_cycle(db_repo):
    await db_repo.upsert_user(UserDTO(id=4101, username="a", full_name="A"))
    await db_repo.upsert_user(UserDTO(id=4102, username="b", full_name="B"))
    own = await _mk(db_repo, 4101, "own")
    other = await _mk(db_repo, 4102, "other")

    with pytest.raises(ValueError, match="сам себе"):
        await db_repo.set_task_parent(own, own, user_id=4101)
    with pytest.raises(ValueError, match="другому пользователю"):
        await db_repo.set_task_parent(own, other, user_id=4101)
    with pytest.raises(ValueError, match="другому пользователю"):
        await db_repo.set_task_parent(own, 99999, user_id=4101)

    # Чужой монитор нельзя перепривязать, даже зная его id.
    assert await db_repo.set_task_parent(other, own, user_id=4101) is False
    assert (await db_repo.get_task_by_id(other)).parent_id is None

    child = await _mk(db_repo, 4101, "child")
    assert await db_repo.set_task_parent(child, own, user_id=4101) is True
    assert (await db_repo.get_task_by_id(child)).parent_id == own
    with pytest.raises(ValueError, match="цикл"):
        await db_repo.set_task_parent(own, child, user_id=4101)
    assert (await db_repo.get_task_by_id(own)).parent_id is None

    assert await db_repo.set_task_parent(child, None, user_id=4101) is True
    assert (await db_repo.get_task_by_id(child)).parent_id is None


@pytest.mark.asyncio
async def test_link_chain_stops_at_max_tree_depth(db_repo):
    from src.database import MAX_TREE_DEPTH

    await db_repo.upsert_user(UserDTO(id=4103, username="d", full_name="D"))
    ids = [await _mk(db_repo, 4103, "root")]
    links = 0
    for idx in range(1, MAX_TREE_DEPTH + 5):
        tid = await _mk(db_repo, 4103, f"node{idx}")
        try:
            await db_repo.set_task_parent(tid, ids[-1], user_id=4103)
        except ValueError as exc:
            assert f"Цепочка длиннее {MAX_TREE_DEPTH}" in str(exc)
            break
        ids.append(tid)
        links += 1
    assert links == MAX_TREE_DEPTH


@pytest.mark.asyncio
async def test_task_subtree_is_user_scoped_breadth_first(db_repo):
    await db_repo.upsert_user(UserDTO(id=4201, username="sub", full_name="Sub"))
    await db_repo.upsert_user(UserDTO(id=4202, username="oth", full_name="Oth"))
    root = await _mk(db_repo, 4201, "root")
    left = await _mk(db_repo, 4201, "left")
    right = await _mk(db_repo, 4201, "right")
    leaf = await _mk(db_repo, 4201, "leaf")
    foreign = await _mk(db_repo, 4202, "foreign")
    foreign_leaf = await _mk(db_repo, 4202, "foreign leaf")
    await db_repo.set_task_parent(left, root, user_id=4201)
    await db_repo.set_task_parent(right, root, user_id=4201)
    await db_repo.set_task_parent(leaf, left, user_id=4201)
    await db_repo.set_task_parent(foreign_leaf, foreign, user_id=4202)

    subtree = await db_repo.get_task_subtree(root, 4201)
    ids = [task.id for task in subtree]
    assert ids[0] == root
    assert set(ids) == {root, left, right, leaf}
    assert ids.index(leaf) > ids.index(left)
    assert foreign not in ids and foreign_leaf not in ids
    assert await db_repo.get_task_subtree(foreign, 4201) == []
    assert await db_repo.get_task_subtree(99999, 4201) == []


@pytest.mark.asyncio
async def test_task_children_are_direct_and_user_scoped(db_repo):
    await db_repo.upsert_user(UserDTO(id=4204, username="kids", full_name="Kids"))
    await db_repo.upsert_user(UserDTO(id=4205, username="oth", full_name="Oth"))
    root = await _mk(db_repo, 4204, "root")
    child = await _mk(db_repo, 4204, "child")
    paused = await _mk(db_repo, 4204, "paused")
    leaf = await _mk(db_repo, 4204, "leaf")
    cross = await _mk(db_repo, 4204, "cross")
    foreign = await _mk(db_repo, 4205, "foreign")
    await db_repo.set_task_parent(child, root, user_id=4204)
    await db_repo.set_task_parent(paused, root, user_id=4204)
    await db_repo.set_task_parent(leaf, child, user_id=4204)
    await db_repo.toggle_task_enabled(paused, user_id=4204)
    await db_repo._db.execute(
        "UPDATE tasks SET parent_id = ? WHERE id = ?", (foreign, cross)
    )
    await db_repo._db.commit()

    children = await db_repo.get_task_children(root, 4204)
    assert {task.id for task in children} == {child, paused}
    assert next(task for task in children if task.id == child).enabled is True
    assert next(task for task in children if task.id == paused).enabled is False
    assert await db_repo.get_task_children(foreign, 4204) == []
    assert await db_repo.get_task_children(99999, 4204) == []


@pytest.mark.asyncio
async def test_task_maintenance_window_is_subtree_scoped_and_inherited(db_repo):
    await db_repo.upsert_user(UserDTO(id=4206, username="mnt", full_name="Mnt"))
    await db_repo.upsert_user(UserDTO(id=4207, username="oth", full_name="Oth"))
    root = await _mk(db_repo, 4206, "root")
    child = await _mk(db_repo, 4206, "child")
    leaf = await _mk(db_repo, 4206, "leaf")
    other = await _mk(db_repo, 4206, "other")
    cross = await _mk(db_repo, 4206, "cross")
    foreign = await _mk(db_repo, 4207, "foreign")
    await db_repo.set_task_parent(child, root, user_id=4206)
    await db_repo.set_task_parent(leaf, child, user_id=4206)
    await db_repo._db.execute(
        "UPDATE tasks SET parent_id = ? WHERE id = ?", (foreign, cross)
    )
    await db_repo._db.execute(
        "UPDATE tasks SET maintenance_until = ? WHERE id = ?",
        ((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), foreign),
    )
    await db_repo._db.commit()

    until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    assert await db_repo.set_task_maintenance(root, 4206, until) == 3
    assert await db_repo.get_active_maintenance_until(leaf, 4206) == until
    assert (await db_repo.get_task_by_id(child)).maintenance_until is None
    assert await db_repo.get_active_maintenance_until(other, 4206) is None
    assert await db_repo.get_active_maintenance_until(cross, 4206) is None
    assert await db_repo.get_active_maintenance_until(root, 4207) is None
    assert (await db_repo.get_task_by_id(foreign)).maintenance_until is not None

    child_until = (datetime.now(timezone.utc) + timedelta(minutes=60)).isoformat()
    await db_repo.set_task_maintenance(child, 4206, child_until)
    parent_until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    await db_repo.set_task_maintenance(root, 4206, parent_until)
    assert await db_repo.get_active_maintenance_until(child, 4206) == child_until
    assert (await db_repo.get_task_by_id(child)).maintenance_until == child_until
    assert await db_repo.set_task_maintenance(root, 4206, None) == 3
    assert await db_repo.get_active_maintenance_until(child, 4206) == child_until
    assert await db_repo.get_active_maintenance_until(leaf, 4206) == child_until
    await db_repo.set_task_maintenance(child, 4206, None)
    assert await db_repo.get_active_maintenance_until(leaf, 4206) is None
    assert await db_repo.set_task_maintenance(99999, 4206, until) == 0
    assert await db_repo.get_active_maintenance_until(99999, 4206) is None

    naive = (datetime.now(timezone.utc) + timedelta(minutes=5)).replace(tzinfo=None)
    await db_repo.set_task_maintenance(root, 4206, naive.isoformat())
    assert await db_repo.get_active_maintenance_until(root, 4206) is not None

    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    await db_repo.set_task_maintenance(root, 4206, expired)
    assert await db_repo.get_active_maintenance_until(root, 4206) is None
    await db_repo._db.execute(
        "UPDATE tasks SET maintenance_until = 'not-a-date' WHERE id = ?", (root,)
    )
    await db_repo._db.commit()
    assert await db_repo.get_active_maintenance_until(root, 4206) is None


@pytest.mark.asyncio
async def test_task_subtree_guards_cycles_and_max_depth(db_repo):
    from src.database import MAX_TREE_DEPTH

    await db_repo.upsert_user(UserDTO(id=4203, username="deep", full_name="Deep"))
    ids = [await _mk(db_repo, 4203, "root")]
    for idx in range(1, MAX_TREE_DEPTH + 3):
        ids.append(await _mk(db_repo, 4203, f"node{idx}"))
        await db_repo._db.execute(
            "UPDATE tasks SET parent_id = ? WHERE id = ?", (ids[-2], ids[-1])
        )
    await db_repo._db.commit()

    subtree = await db_repo.get_task_subtree(ids[0], 4203)
    assert [task.id for task in subtree] == ids[: MAX_TREE_DEPTH + 1]

    a = await _mk(db_repo, 4203, "cycle-a")
    b = await _mk(db_repo, 4203, "cycle-b")
    await db_repo.set_task_parent(b, a, user_id=4203)
    await db_repo._db.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (b, a))
    await db_repo._db.commit()
    cyclic = await db_repo.get_task_subtree(a, 4203)
    assert [task.id for task in cyclic] == [a, b]


@pytest.mark.asyncio
async def test_concurrent_reciprocal_links_cannot_create_a_cycle(db_repo):
    await db_repo.upsert_user(UserDTO(id=4108, username="race", full_name="Race"))
    a = await _mk(db_repo, 4108, "a")
    b = await _mk(db_repo, 4108, "b")

    results = await asyncio.gather(
        db_repo.set_task_parent(a, b, user_id=4108),
        db_repo.set_task_parent(b, a, user_id=4108),
        return_exceptions=True,
    )
    assert sum(result is True for result in results) == 1
    assert sum(isinstance(result, ValueError) for result in results) == 1
    first = await db_repo.get_task_by_id(a)
    second = await db_repo.get_task_by_id(b)
    assert not (first.parent_id == b and second.parent_id == a)


@pytest.mark.asyncio
async def test_moving_a_subtree_rejects_depth_overflow(db_repo):
    from src.database import MAX_TREE_DEPTH

    await db_repo.upsert_user(UserDTO(id=4109, username="move", full_name="Move"))
    parent = await _mk(db_repo, 4109, "parent")
    for idx in range(1, MAX_TREE_DEPTH):
        node = await _mk(db_repo, 4109, f"ancestor{idx}")
        await db_repo.set_task_parent(node, parent, user_id=4109)
        parent = node
    child = await _mk(db_repo, 4109, "child")
    leaf = await _mk(db_repo, 4109, "leaf")
    await db_repo.set_task_parent(leaf, child, user_id=4109)

    with pytest.raises(ValueError, match="длиннее"):
        await db_repo.set_task_parent(child, parent, user_id=4109)


@pytest.mark.asyncio
async def test_write_lock_prevents_interleaved_partial_commit(db_repo, monkeypatch):
    await db_repo.upsert_user(UserDTO(id=4110, username="tx", full_name="Tx"))
    a = await _mk(db_repo, 4110, "a")
    b = await _mk(db_repo, 4110, "b")
    insert_started = asyncio.Event()
    allow_insert = asyncio.Event()
    original_execute = db_repo._db.execute

    async def execute(sql, parameters=()):
        if "INSERT INTO execution_logs" in sql:
            insert_started.set()
            await allow_insert.wait()
            raise RuntimeError("injected insert failure")
        return await original_execute(sql, parameters)

    monkeypatch.setattr(db_repo._db, "execute", execute)
    write = asyncio.create_task(
        db_repo.record_check_result(a, "failed", 1.0, "x", None, 1)
    )
    await insert_started.wait()
    other = asyncio.create_task(db_repo.update_task_status(b, "completed"))
    await asyncio.sleep(0.05)
    assert other.done() is False
    allow_insert.set()
    results = await asyncio.gather(write, other, return_exceptions=True)
    assert isinstance(results[0], RuntimeError)
    assert results[1] is True
    assert (await db_repo.get_task_by_id(a)).status == "pending"
    assert await db_repo.get_task_logs(a) == []
    assert (await db_repo.get_task_by_id(b)).status == "completed"


@pytest.mark.asyncio
async def test_find_root_cause_picks_topmost_failed_ancestor(db_repo):
    await db_repo.upsert_user(UserDTO(id=4104, username="r", full_name="R"))
    top = await _mk(db_repo, 4104, "edge")
    mid = await _mk(db_repo, 4104, "api")
    leaf = await _mk(db_repo, 4104, "worker")
    await db_repo.set_task_parent(mid, top, user_id=4104)
    await db_repo.set_task_parent(leaf, mid, user_id=4104)

    assert await db_repo.find_root_cause(leaf) is None
    await db_repo.update_task_status(mid, "failed")
    assert (await db_repo.find_root_cause(leaf)).id == mid
    await db_repo.update_task_status(top, "failed")
    assert (await db_repo.find_root_cause(leaf)).id == top
    assert (await db_repo.find_root_cause(mid)).id == top
    assert await db_repo.find_root_cause(top) is None

    # Выключенный предок со статусом failed — устаревшие данные, не причина.
    await db_repo.toggle_task_enabled(top, user_id=4104)
    assert (await db_repo.find_root_cause(leaf)).id == mid


@pytest.mark.asyncio
async def test_hand_written_cycle_does_not_hang_ancestor_walk(db_repo):
    await db_repo.upsert_user(UserDTO(id=4105, username="c", full_name="C"))
    a = await _mk(db_repo, 4105, "a")
    b = await _mk(db_repo, 4105, "b")
    await db_repo.set_task_parent(b, a, user_id=4105)
    await db_repo._db.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (b, a))
    await db_repo._db.execute("UPDATE tasks SET status = 'failed'")
    await db_repo._db.commit()

    chain = await db_repo._ancestor_chain(a)
    assert [node.id for node in chain] == [b]
    assert (await db_repo.find_root_cause(a)).id == b


@pytest.mark.asyncio
async def test_delete_parent_detaches_children(db_repo):
    await db_repo.upsert_user(UserDTO(id=4106, username="p", full_name="P"))
    parent = await _mk(db_repo, 4106, "parent")
    child = await _mk(db_repo, 4106, "child")
    await db_repo.set_task_parent(child, parent, user_id=4106)

    assert await db_repo.delete_task(parent, user_id=4106) is True
    assert (await db_repo.get_task_by_id(child)).parent_id is None
    assert await db_repo.find_root_cause(child) is None


@pytest.mark.asyncio
async def test_suppression_is_persisted_and_surfaced(db_repo):
    await db_repo.upsert_user(UserDTO(id=4107, username="s", full_name="S"))
    root = await _mk(db_repo, 4107, "proxy", "https://proxy.example")
    symptom = await _mk(db_repo, 4107, "api", "https://api.example")
    await db_repo.set_task_parent(symptom, root, user_id=4107)

    log = await db_repo.record_check_result(
        task_id=symptom,
        result_status="failed",
        latency_ms=42.0,
        details="HTTP 502",
        status_code=502,
        consecutive_failures=2,
        suppressed=True,
        root_task_id=root,
    )
    assert log.suppressed is True
    assert log.root_task_id == root

    incidents = await db_repo.get_recent_incidents(4107, limit=5)
    assert incidents[0]["suppressed"] == 1
    assert incidents[0]["root_id"] == root
    assert incidents[0]["root_title"] == "proxy"

    summary = await db_repo.get_analytics_summary(4107)
    assert summary["suppressed_24h"] == 1

    plain = await db_repo.record_check_result(
        task_id=root,
        result_status="failed",
        latency_ms=10.0,
        details="HTTP 500",
        status_code=500,
        consecutive_failures=2,
    )
    assert plain.suppressed is False
    assert plain.root_task_id is None
    assert (await db_repo.get_analytics_summary(4107))["suppressed_24h"] == 1


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], 0.0),
        ([5.0], 5.0),
        ([90.0, 10.0], 90.0),
        (list(range(1, 21)), 19.0),
        (list(range(20, 0, -1)), 19.0),
        (list(range(1, 101)), 95.0),
    ],
)
def test_p95_nearest_rank_does_not_hide_slow_observation(values, expected):
    from src.database import _compute_p95

    assert _compute_p95(values) == expected


@pytest.mark.asyncio
async def test_reports_exclude_future_events_after_wall_clock_rollback(
    db_repo, monkeypatch
):
    from src import database as database_module

    now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    await db_repo.upsert_user(UserDTO(id=9201, username="fixture", full_name="Fixture"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=9201,
            title="Synthetic report",
            category="backend",
            target_endpoint="https://example.invalid",
        )
    )
    entries = (
        (now - timedelta(hours=24, seconds=1), "failed", 999.0),
        (now - timedelta(hours=24), "completed", 10.0),
        (now, "failed", 30.0),
        (now + timedelta(seconds=1), "failed", 999.0),
    )
    for stamp, result, latency in entries:
        await db_repo.add_execution_log(
            ExecutionLogDTO(
                id=None,
                task_id=task_id,
                result_status=result,
                latency_ms=latency,
                details="fixture",
                executed_at=stamp.isoformat(),
                suppressed=latency == 999.0,
            )
        )

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(database_module, "datetime", FrozenDatetime)
    for stats in (
        await db_repo.get_task_stats(task_id, 9201),
        await db_repo.get_analytics_summary(9201),
    ):
        assert stats["checks_24h"] == 2
        assert stats["uptime_24h_pct"] == 50.0
        assert stats["avg_latency_ms"] == 20.0
        assert stats["p95_latency_ms"] == 30.0
    assert (await db_repo.get_analytics_summary(9201))["suppressed_24h"] == 0


@pytest.mark.asyncio
async def test_latency_reports_separate_invalid_observations_from_valid_zero(db_repo):
    await db_repo.upsert_user(UserDTO(id=9202, username="fixture", full_name="Fixture"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=9202,
            title="Synthetic report",
            category="backend",
            target_endpoint="https://example.invalid",
        )
    )
    for latency in (0.0, 10.0, float("inf"), -1.0, "damaged"):
        await db_repo.add_execution_log(
            ExecutionLogDTO(
                id=None,
                task_id=task_id,
                result_status="completed",
                latency_ms=latency,
                details="fixture",
            )
        )
    for stats in (
        await db_repo.get_task_stats(task_id, 9202),
        await db_repo.get_analytics_summary(9202),
    ):
        assert stats["checks_24h"] == 5
        assert stats["latency_samples_24h"] == 2
        assert stats["uptime_24h_pct"] == 100.0
        assert stats["avg_latency_ms"] == 5.0
        assert stats["p95_latency_ms"] == 10.0


@pytest.mark.parametrize(
    "value", [None, True, "damaged", float("inf"), float("nan"), -1]
)
def test_invalid_latency_returns_no_measurement(value):
    from src.models import report_latency

    assert report_latency(value) is None


@pytest.mark.asyncio
async def test_offset_logs_use_instants_in_rolling_reports_and_retention(
    db_repo, monkeypatch
):
    from src import database as database_module

    now = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
    since = now - timedelta(days=1)
    tick = timedelta(microseconds=1)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(database_module, "datetime", FrozenDatetime)
    await db_repo.upsert_user(UserDTO(id=9210, username="fixture", full_name="Fixture"))
    task = TaskDTO(None, 9210, "Report", "local", "https://example.invalid")
    tid = await db_repo.create_task(task)
    stamps = (
        ("expired", since - tick, 5, 666),
        ("lower", since, -6, 10),
        ("upper", now, 5, 30),
        ("future", now + tick, -6, 444),
    )
    for label, instant, hours, latency in stamps:
        recorded = instant.astimezone(timezone(timedelta(hours=hours))).isoformat()
        await db_repo.add_execution_log(
            ExecutionLogDTO(
                None, tid, "completed", latency, label, executed_at=recorded
            )
        )
    # Legacy naive SQLite timestamps use UTC; damaged dates are not evidence
    # of either an observation inside the report or an expired record.
    for label, stamp in (
        ("naive", now.replace(tzinfo=None).isoformat(" ")),
        ("invalid", "not a date"),
    ):
        await db_repo.add_execution_log(
            ExecutionLogDTO(None, tid, "completed", 20, label, executed_at=stamp)
        )
    for report in (
        await db_repo.get_task_stats(tid, 9210),
        await db_repo.get_analytics_summary(9210),
    ):
        assert report["checks_24h"] == 3
        assert report["avg_latency_ms"] == 20.0
        assert report["p95_latency_ms"] == 30.0

    assert await db_repo.prune_old_logs(retention_days=1) == 1
    assert {log.details for log in await db_repo.get_task_logs(tid)} == {
        "lower",
        "upper",
        "future",
        "naive",
        "invalid",
    }


@pytest.mark.asyncio
async def test_history_reports_do_not_show_rolled_back_incidents(db_repo, monkeypatch):
    user_id = 9211
    await db_repo.upsert_user(UserDTO(user_id, "fixture", "Fixture"))
    task_id = await db_repo.create_task(
        TaskDTO(None, user_id, "Local fixture", "offline", "fixture.invalid")
    )
    before_commit = asyncio.Event()

    async def pause_commit():
        before_commit.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(db_repo._db, "commit", pause_commit)
    writer = asyncio.create_task(
        db_repo.add_execution_log(
            ExecutionLogDTO(None, task_id, "failed", 12, "rolled back fixture")
        )
    )
    started = [asyncio.Event(), asyncio.Event()]

    async def read(start, query):
        start.set()
        return await query

    readers = []
    try:
        await asyncio.wait_for(before_commit.wait(), 2)
        readers = [
            asyncio.create_task(
                read(started[0], db_repo.get_task_logs(task_id, user_id=user_id))
            ),
            asyncio.create_task(
                read(started[1], db_repo.get_recent_incidents(user_id))
            ),
        ]
        await asyncio.wait_for(asyncio.gather(*(s.wait() for s in started)), 2)
    finally:
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)
    history, incidents = await asyncio.wait_for(asyncio.gather(*readers), 2)
    assert history == []
    assert incidents == []
