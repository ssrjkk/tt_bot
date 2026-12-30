import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from src.models import ProbeResult, TaskDTO, UserDTO
from src.services import AsyncWorkerPool, MonitorScheduler, _sanitize_csv_cell


@pytest.mark.asyncio
async def test_worker_pool_run_all_dedup_and_exports(
    db_repo, worker_pool, report_service
):
    await db_repo.upsert_user(
        UserDTO(id=2001, username="ssrjkk", full_name="Sergey Sitnikov")
    )
    t1 = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2001,
            title="Good Node",
            category="rpc_node",
            target_endpoint="https://ok.node.example",
        )
    )
    await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2001,
            title="Bad Node",
            category="rpc_node",
            target_endpoint="https://fail.node.example",
        )
    )
    await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2001,
            title="Paused Node",
            category="rpc_node",
            target_endpoint="https://paused.example",
            enabled=False,
        )
    )

    queued = await worker_pool.run_all_user_tasks(2001)
    assert queued == 2
    await worker_pool.queue.join()

    summary = await db_repo.get_analytics_summary(2001)
    assert summary["total"] == 3
    assert summary["completed"] == 1
    assert summary["failed"] == 1
    assert summary["uptime_24h_pct"] == 50.0

    csv_text = await report_service.export_user_tasks_csv(2001)
    assert "Good Node" in csv_text

    logs_csv = await report_service.export_task_logs_csv(2001, t1)
    assert logs_csv is not None
    assert "SSL_Days" in logs_csv
    assert "84" in logs_csv
    assert await report_service.export_task_logs_csv(9999, t1) is None


@pytest.mark.asyncio
async def test_worker_pool_rechecks_only_enabled_nodes_in_subtree(db_repo):
    await db_repo.upsert_user(UserDTO(id=2007, username="sub", full_name="Sub"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2007,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2007,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
        )
    )
    leaf = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2007,
            title="Leaf",
            category="backend",
            target_endpoint="https://leaf.example",
        )
    )
    paused = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2007,
            title="Paused",
            category="backend",
            target_endpoint="https://paused.example",
            enabled=False,
        )
    )
    outsider = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2007,
            title="Outsider",
            category="backend",
            target_endpoint="https://outside.example",
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2007)
    await db_repo.set_task_parent(leaf, child, user_id=2007)
    await db_repo.set_task_parent(paused, root, user_id=2007)

    async def ok_probe(_ep):
        return True, "ok"

    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=ok_probe)
    assert await pool.run_task_subtree(root, 2007) == 3
    assert pool.queue.qsize() == 3
    assert await pool.run_task_subtree(root, 2007) == 0
    assert outsider not in pool._in_flight and paused not in pool._in_flight


@pytest.mark.asyncio
async def test_root_recovery_cascades_one_level_at_a_time(db_repo):
    state = {"fail": True}

    async def probe(_ep):
        return ProbeResult(ok=not state["fail"], details="probe")

    await db_repo.upsert_user(UserDTO(id=2008, username="wave", full_name="Wave"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2008,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
            alert_threshold=1,
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2008,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
            alert_threshold=1,
        )
    )
    leaf = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2008,
            title="Leaf",
            category="backend",
            target_endpoint="https://leaf.example",
            alert_threshold=1,
        )
    )
    paused = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2008,
            title="Paused",
            category="backend",
            target_endpoint="https://paused.example",
            enabled=False,
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2008)
    await db_repo.set_task_parent(leaf, child, user_id=2008)
    await db_repo.set_task_parent(paused, root, user_id=2008)

    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=probe)
    await pool.execute_task_immediately(root)
    assert pool.queue.qsize() == 0
    await pool.execute_task_immediately(child)
    assert (await db_repo.get_task_by_id(child)).incident_active is True

    state["fail"] = False
    await pool.execute_task_immediately(root)
    assert pool.queue.qsize() == 1
    assert child in pool._in_flight
    assert leaf not in pool._in_flight and paused not in pool._in_flight

    await pool.execute_task_immediately(child)
    assert leaf in pool._in_flight


@pytest.mark.asyncio
async def test_suppressed_recovery_does_not_cascade(db_repo):
    async def probe(_ep):
        return ProbeResult(ok=True, details="probe")

    await db_repo.upsert_user(UserDTO(id=2009, username="supp", full_name="Supp"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2009,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
            status="failed",
            alert_threshold=1,
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2009,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
            status="failed",
            consecutive_failures=1,
            incident_active=True,
            pending_alert="incident",
            alert_threshold=1,
        )
    )
    leaf = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2009,
            title="Leaf",
            category="backend",
            target_endpoint="https://leaf.example",
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2009)
    await db_repo.set_task_parent(leaf, child, user_id=2009)

    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=probe)
    log = await pool.execute_task_immediately(child)
    assert log.suppressed is True
    assert pool.queue.qsize() == 0
    state = await db_repo.get_task_by_id(child)
    assert state.pending_alert is None
    assert state.cascade_pending is True


@pytest.mark.asyncio
async def test_below_threshold_recovery_does_not_cascade(db_repo):
    async def probe(_ep):
        return ProbeResult(ok=True, details="probe")

    await db_repo.upsert_user(UserDTO(id=2012, username="edge", full_name="Edge"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2012,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
            status="failed",
            consecutive_failures=1,
            alert_threshold=2,
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2012,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2012)

    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=probe)
    await pool.execute_task_immediately(root)
    assert pool.queue.qsize() == 0
    assert (await db_repo.get_task_by_id(root)).cascade_pending is False


@pytest.mark.asyncio
async def test_recovery_cascade_failure_does_not_lose_the_result(db_repo, monkeypatch):
    async def probe(_ep):
        return ProbeResult(ok=True, details="probe")

    await db_repo.upsert_user(UserDTO(id=2013, username="err", full_name="Err"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2013,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
            status="failed",
            consecutive_failures=1,
            incident_active=True,
            alert_threshold=1,
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2013,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2013)

    async def broken(_task_id, _user_id):
        raise RuntimeError("queue failed")

    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=probe)
    monkeypatch.setattr(pool, "run_task_children", broken)
    log = await pool.execute_task_immediately(root)
    assert log.result_status == "completed"
    assert (await db_repo.get_task_by_id(root)).status == "completed"


@pytest.mark.asyncio
async def test_suppressed_incident_edge_is_delivered_after_root_recovers(db_repo):
    async def probe(_ep):
        return ProbeResult(ok=False, details="probe")

    events = []

    async def on_alert(task, log_dto, recovered):
        events.append((task.id, recovered))

    await db_repo.upsert_user(UserDTO(id=2016, username="edge", full_name="Edge"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2016,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
            status="failed",
            alert_threshold=1,
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2016,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
            alert_threshold=2,
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2016)
    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=probe, alert_callback=on_alert
    )

    await pool.execute_task_immediately(child)
    await pool.execute_task_immediately(child)
    assert events == []
    assert (await db_repo.get_task_by_id(child)).pending_alert == "incident"

    await db_repo.update_task_status(root, "completed")
    await pool.execute_task_immediately(child)
    assert events == [(child, False)]
    assert (await db_repo.get_task_by_id(child)).pending_alert is None


@pytest.mark.asyncio
async def test_suppressed_recovery_keeps_the_cascade_pending(db_repo):
    async def probe(_ep):
        return ProbeResult(ok=True, details="probe")

    await db_repo.upsert_user(UserDTO(id=2017, username="wave", full_name="Wave"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2017,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
            status="failed",
            consecutive_failures=1,
            incident_active=True,
            alert_threshold=1,
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2017,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
            status="completed",
            incident_active=True,
            pending_alert="incident",
            alert_threshold=1,
        )
    )
    leaf = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2017,
            title="Leaf",
            category="backend",
            target_endpoint="https://leaf.example",
            status="failed",
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2017)
    await db_repo.set_task_parent(leaf, child, user_id=2017)
    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=probe)

    await pool.execute_task_immediately(child)
    assert (await db_repo.get_task_by_id(child)).cascade_pending is True
    assert pool.queue.qsize() == 0

    await pool.execute_task_immediately(root)
    assert child in pool._in_flight
    await pool.execute_task_immediately(child)
    assert leaf in pool._in_flight


@pytest.mark.asyncio
async def test_pending_alert_survives_callback_failure(db_repo):
    async def probe(_ep):
        return ProbeResult(ok=False, details="probe")

    attempts = []

    async def on_alert(task, log_dto, recovered):
        attempts.append((task.id, recovered))
        if len(attempts) == 1:
            raise RuntimeError("telegram unavailable")

    await db_repo.upsert_user(UserDTO(id=2018, username="retry", full_name="Retry"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2018,
            title="Task",
            category="backend",
            target_endpoint="https://task.example",
            alert_threshold=1,
        )
    )
    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=probe, alert_callback=on_alert
    )
    await pool.execute_task_immediately(task_id)
    assert (await db_repo.get_task_by_id(task_id)).pending_alert == "incident"
    await pool.execute_task_immediately(task_id)
    assert attempts == [(task_id, False), (task_id, False)]
    assert (await db_repo.get_task_by_id(task_id)).pending_alert is None


@pytest.mark.asyncio
async def test_active_maintenance_suppresses_inherited_recovery_alert(db_repo):
    async def probe(_ep):
        return ProbeResult(ok=True, details="probe")

    events = []

    async def on_alert(task, log_dto, recovered):
        events.append((task.id, recovered))

    await db_repo.upsert_user(UserDTO(id=2014, username="mnt", full_name="Mnt"))
    root = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2014,
            title="Root",
            category="backend",
            target_endpoint="https://root.example",
        )
    )
    child = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2014,
            title="Child",
            category="backend",
            target_endpoint="https://child.example",
            status="failed",
            consecutive_failures=1,
            incident_active=True,
            pending_alert="incident",
            alert_threshold=1,
        )
    )
    await db_repo.set_task_parent(child, root, user_id=2014)
    until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    await db_repo.set_task_maintenance(root, 2014, until)

    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=probe, alert_callback=on_alert
    )
    log = await pool.execute_task_immediately(child)
    assert log.result_status == "completed"
    assert events == []

    await db_repo.set_task_maintenance(root, 2014, None)
    await pool.execute_task_immediately(child)
    assert events == [(child, True)]


@pytest.mark.asyncio
async def test_expired_or_unreadable_maintenance_does_not_suppress_alert(
    db_repo, monkeypatch
):
    async def probe(_ep):
        return ProbeResult(ok=False, details="probe")

    events = []

    async def on_alert(task, log_dto, recovered):
        events.append((task.id, recovered))

    await db_repo.upsert_user(UserDTO(id=2015, username="old", full_name="Old"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2015,
            title="Task",
            category="backend",
            target_endpoint="https://task.example",
            alert_threshold=1,
            maintenance_until=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        )
    )
    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=probe, alert_callback=on_alert
    )
    await pool.execute_task_immediately(task_id)
    assert events == [(task_id, False)]

    async def broken(_task_id, _user_id):
        raise RuntimeError("maintenance read failed")

    monkeypatch.setattr(db_repo, "get_active_maintenance_until", broken)
    await db_repo._db.execute(
        "UPDATE tasks SET consecutive_failures = 0, incident_active = 0, "
        "pending_alert = NULL WHERE id = ?",
        (task_id,),
    )
    await db_repo._db.commit()
    await pool.execute_task_immediately(task_id)
    assert events == [(task_id, False), (task_id, False)]


@pytest.mark.asyncio
async def test_concurrent_direct_execution_coalesces(db_repo):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_probe(_ep):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return ProbeResult(ok=False, details="probe")

    await db_repo.upsert_user(UserDTO(id=2000, username="once", full_name="Once"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2000,
            title="Task",
            category="backend",
            target_endpoint="https://task.example",
            alert_threshold=2,
        )
    )
    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=slow_probe)
    first = asyncio.create_task(pool.execute_task_immediately(task_id))
    await started.wait()
    second = asyncio.create_task(pool.execute_task_immediately(task_id))
    await asyncio.sleep(0.05)
    release.set()
    logs = await asyncio.gather(first, second)
    assert calls == 1
    assert logs[0].id == logs[1].id
    assert len(await db_repo.get_task_logs(task_id)) == 1
    assert (await db_repo.get_task_by_id(task_id)).consecutive_failures == 1


@pytest.mark.asyncio
async def test_inflight_result_stays_scoped_to_task_owner(db_repo):
    started = asyncio.Event()
    release = asyncio.Event()

    async def synthetic_probe(_endpoint):
        started.set()
        await release.wait()
        return ProbeResult(ok=True, details="synthetic")

    await db_repo.upsert_user(UserDTO(id=2021, username="owner", full_name="Owner"))
    await db_repo.upsert_user(UserDTO(id=2022, username="other", full_name="Other"))
    task_id = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2021,
            title="Fixture",
            category="backend",
            target_endpoint="https://fixture.invalid",
        )
    )
    pool = AsyncWorkerPool(repo=db_repo, probe_func=synthetic_probe)
    first = asyncio.create_task(pool.execute_task_immediately(task_id, user_id=2021))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(ValueError, match="не найдена"):
            await asyncio.wait_for(
                pool.execute_task_immediately(task_id, user_id=2022), timeout=2
            )
    finally:
        release.set()
        await first


@pytest.mark.asyncio
async def test_worker_pool_queue_is_bounded_without_inflight_leak(db_repo):
    await db_repo.upsert_user(UserDTO(id=2019, username="full", full_name="Full"))
    first = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2019,
            title="First",
            category="backend",
            target_endpoint="https://first.example",
        )
    )
    second = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2019,
            title="Second",
            category="backend",
            target_endpoint="https://second.example",
        )
    )
    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, queue_size=1)
    assert await pool.enqueue_task(first) is True
    assert await pool.enqueue_task(second) is False
    assert pool.queue.qsize() == 1
    assert pool._in_flight == {first}


@pytest.mark.asyncio
async def test_probe_exception_does_not_kill_worker(db_repo):
    async def crashing_probe(_endpoint: str):
        raise RuntimeError("socket exploded")

    await db_repo.upsert_user(UserDTO(id=2002, username="crash", full_name="Crash"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2002,
            title="Crash Task",
            category="backend",
            target_endpoint="https://boom.example",
        )
    )

    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=crashing_probe)
    await pool.start()
    try:
        await pool.enqueue_task(tid)
        await asyncio.wait_for(pool.queue.join(), timeout=2.0)

        task = await db_repo.get_task_by_id(tid)
        assert task.status == "failed"
        assert pool._workers[0].done() is False
    finally:
        await pool.stop(drain_timeout=2.0)


@pytest.mark.asyncio
async def test_worker_pool_stop_drain_timeout(db_repo):
    started = asyncio.Event()

    async def slow_probe(_ep: str):
        started.set()
        await asyncio.sleep(5.0)
        return True, "ok"

    await db_repo.upsert_user(UserDTO(id=2006, username="slow", full_name="Slow"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2006,
            title="Slow Task",
            category="backend",
            target_endpoint="https://slow.example",
        )
    )
    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=slow_probe)
    await pool.start()
    await pool.enqueue_task(tid)
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await pool.stop(drain_timeout=0.05)
    assert pool._workers == []


@pytest.mark.asyncio
async def test_timed_out_stop_releases_active_and_queued_checks(db_repo):
    started = asyncio.Event()

    async def slow_probe(_ep):
        started.set()
        await asyncio.Event().wait()

    await db_repo.upsert_user(UserDTO(id=2031, username="stop", full_name="Stop"))
    ids = [
        await db_repo.create_task(
            TaskDTO(
                id=None,
                user_id=2031,
                title=title,
                category="backend",
                target_endpoint="https://fixture.invalid",
                check_interval_sec=60,
            )
        )
        for title in ("Active", "Queued")
    ]
    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=slow_probe)
    await pool.start()
    await pool.enqueue_task(ids[0])
    await asyncio.wait_for(started.wait(), timeout=2)
    await pool.enqueue_task(ids[1])
    await pool.stop(drain_timeout=0.01)

    assert pool.queue.empty()
    await asyncio.wait_for(pool.queue.join(), timeout=1)
    assert not pool._in_flight
    assert not pool._runs
    assert {t.id for t in await db_repo.get_due_tasks()} >= set(ids)


@pytest.mark.asyncio
async def test_root_lookup_failure_restores_status_and_allows_retry(
    db_repo, monkeypatch
):
    async def ok_probe(_ep):
        return ProbeResult(ok=True, details="mock")

    await db_repo.upsert_user(UserDTO(id=2032, username="root", full_name="Root"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2032,
            title="Root lookup",
            category="backend",
            target_endpoint="https://fixture.invalid",
            check_interval_sec=60,
        )
    )
    original = db_repo.find_root_cause

    async def broken_read(_task_id):
        raise sqlite3.OperationalError("temporary read error")

    monkeypatch.setattr(db_repo, "find_root_cause", broken_read)
    pool = AsyncWorkerPool(repo=db_repo, probe_func=ok_probe)
    assert await pool.execute_task_immediately(tid) is None
    task = await db_repo.get_task_by_id(tid)
    assert task.status == "pending"
    assert task.last_checked_at is None
    assert tid in [t.id for t in await db_repo.get_due_tasks()]

    monkeypatch.setattr(db_repo, "find_root_cause", original)
    assert await pool.execute_task_immediately(tid) is not None
    assert (await db_repo.get_task_by_id(tid)).status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_log", "after_commit"])
async def test_cancelled_result_save_keeps_status_and_log_atomic(
    db_repo, monkeypatch, when
):
    await db_repo.upsert_user(UserDTO(id=2033, username="atomic", full_name="Atomic"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2033,
            title="Atomic check",
            category="backend",
            target_endpoint="https://fixture.invalid",
            check_interval_sec=60,
        )
    )
    entered = asyncio.Event()
    original_execute = db_repo._db.execute
    original_commit = db_repo._db.commit
    commits = 0

    async def delayed_execute(sql, *args, **kwargs):
        if when == "before_log" and "INSERT INTO execution_logs" in sql:
            entered.set()
            await asyncio.Event().wait()
        return await original_execute(sql, *args, **kwargs)

    async def delayed_commit():
        nonlocal commits
        await original_commit()
        commits += 1
        if when == "after_commit" and commits == 2:
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(db_repo._db, "execute", delayed_execute)
    monkeypatch.setattr(db_repo._db, "commit", delayed_commit)

    async def ok_probe(_ep):
        return ProbeResult(ok=True, details="synthetic")

    pool = AsyncWorkerPool(repo=db_repo, probe_func=ok_probe)
    pending = asyncio.create_task(pool.execute_task_immediately(tid))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        await pool.stop(drain_timeout=0.01)
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        await pool.stop(drain_timeout=0.01)
        await asyncio.gather(pending, return_exceptions=True)

    # A later unrelated write must never commit an incomplete check.
    await db_repo.upsert_user(UserDTO(id=2034, username="other", full_name="Other"))
    conn = sqlite3.connect(db_repo.db_path)
    try:
        status, checked = conn.execute(
            "SELECT status,last_checked_at FROM tasks WHERE id=?", (tid,)
        ).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) FROM execution_logs WHERE task_id=?", (tid,)
        ).fetchone()[0]
    finally:
        conn.close()
    if when == "before_log":
        assert (status, checked, count) == ("pending", None, 0)
        assert tid in [t.id for t in await db_repo.get_due_tasks()]
    else:
        assert status == "completed"
        assert checked is not None
        assert count == 1


@pytest.mark.asyncio
async def test_alert_threshold_and_recovery_notifications(db_repo):
    state = {"should_fail": True}
    events = []

    async def dynamic_probe(_ep: str) -> ProbeResult:
        if state["should_fail"]:
            return ProbeResult(ok=False, details="HTTP 502", status_code=502)
        return ProbeResult(ok=True, details="HTTP 200 OK", status_code=200)

    async def on_alert(task, log_dto, recovered: bool) -> None:
        events.append((task.id, recovered, log_dto.result_status))

    await db_repo.upsert_user(UserDTO(id=2003, username="al", full_name="Alert User"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2003,
            title="Critical API",
            category="backend",
            target_endpoint="https://crit.example",
            alert_threshold=2,
        )
    )

    pool = AsyncWorkerPool(
        repo=db_repo,
        workers_count=1,
        probe_func=dynamic_probe,
        alert_callback=on_alert,
    )
    await pool.execute_task_immediately(tid)
    assert events == []

    await pool.execute_task_immediately(tid)
    assert events == [(tid, False, "failed")]

    await pool.execute_task_immediately(tid)
    assert len(events) == 1

    state["should_fail"] = False
    await pool.execute_task_immediately(tid)
    assert events == [(tid, False, "failed"), (tid, True, "completed")]


@pytest.mark.asyncio
async def test_failed_write_restores_status_and_keeps_task_schedulable(
    db_repo, monkeypatch
):
    async def ok_probe(_ep: str) -> ProbeResult:
        return ProbeResult(ok=True, details="HTTP 200 OK", status_code=200)

    await db_repo.upsert_user(UserDTO(id=2007, username="wr", full_name="Write Fail"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2007,
            title="Flaky Storage",
            category="backend",
            target_endpoint="https://ok.example",
            check_interval_sec=60,
        )
    )
    assert (await db_repo.get_task_by_id(tid)).status == "pending"

    async def broken_write(**_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db_repo, "record_check_result", broken_write)
    pool = AsyncWorkerPool(repo=db_repo, workers_count=1, probe_func=ok_probe)

    assert await pool.execute_task_immediately(tid) is None

    task = await db_repo.get_task_by_id(tid)
    assert task.status == "pending"
    assert task.last_checked_at is None
    assert tid in [t.id for t in await db_repo.get_due_tasks()]


@pytest.mark.asyncio
async def test_monitor_deleted_mid_check_returns_none_without_orphan_log(db_repo):
    await db_repo.upsert_user(UserDTO(id=2008, username="gone", full_name="Gone"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2008,
            title="Deleted Mid Check",
            category="backend",
            target_endpoint="https://race.example",
            check_interval_sec=60,
        )
    )

    async def delete_during_probe(_ep: str) -> ProbeResult:
        assert await db_repo.delete_task(tid, user_id=2008) is True
        return ProbeResult(ok=False, details="HTTP 503", status_code=503)

    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=delete_during_probe
    )
    assert await pool.execute_task_immediately(tid) is None
    assert await db_repo.get_task_by_id(tid) is None
    assert await db_repo.get_task_logs(tid) == []
    assert await db_repo.get_due_tasks() == []


@pytest.mark.asyncio
async def test_scheduler_start_stop(db_repo, worker_pool):
    await db_repo.upsert_user(UserDTO(id=2004, username="sch", full_name="Sched"))
    tid = await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2004,
            title="Scheduled API",
            category="backend",
            target_endpoint="https://ok.sched.example",
            check_interval_sec=60,
        )
    )
    scheduler = MonitorScheduler(repo=db_repo, worker_pool=worker_pool, tick_sec=60.0)
    await scheduler.start()
    await asyncio.sleep(0.05)
    await scheduler.stop()
    await asyncio.wait_for(worker_pool.queue.join(), timeout=2.0)

    task = await db_repo.get_task_by_id(tid)
    assert task.status == "completed"


@pytest.mark.asyncio
async def test_csv_formula_injection_sanitization(db_repo, report_service):
    assert _sanitize_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert _sanitize_csv_cell("+cmd") == "'+cmd"
    assert _sanitize_csv_cell("-1+1") == "'-1+1"
    assert _sanitize_csv_cell("@evil") == "'@evil"
    assert _sanitize_csv_cell("  =1+1") == "'=1+1"
    assert _sanitize_csv_cell("Normal Title") == "Normal Title"

    await db_repo.upsert_user(UserDTO(id=2005, username="csv", full_name="CSV"))
    await db_repo.create_task(
        TaskDTO(
            id=None,
            user_id=2005,
            title='=HYPERLINK("http://evil.example","CLICK")',
            category="devops",
            target_endpoint="https://vps.example",
        )
    )
    csv_text = await report_service.export_user_tasks_csv(2005)
    assert "'=HYPERLINK" in csv_text


def _tree_task(user_id: int, title: str, endpoint: str) -> TaskDTO:
    return TaskDTO(
        id=None,
        user_id=user_id,
        title=title,
        category="backend",
        target_endpoint=endpoint,
        alert_threshold=2,
    )


def test_alert_event_fires_only_on_threshold_edges():
    task = TaskDTO(
        id=None,
        user_id=1,
        title="t",
        category="backend",
        target_endpoint="https://t.example",
        alert_threshold=2,
    )
    assert AsyncWorkerPool._alert_event(task, 0, 1) is None
    assert AsyncWorkerPool._alert_event(task, 1, 2) is False
    assert AsyncWorkerPool._alert_event(task, 2, 3) is None
    assert AsyncWorkerPool._alert_event(task, 3, 0) is True
    assert AsyncWorkerPool._alert_event(task, 1, 0) is None


@pytest.mark.asyncio
async def test_dependency_tree_keeps_one_alert_per_root_cause(db_repo):
    state = {"proxy": False, "api": False}
    events = []

    async def probe(endpoint: str) -> ProbeResult:
        key = "proxy" if "proxy" in endpoint else "api"
        ok = state[key]
        return ProbeResult(
            ok=ok,
            details="HTTP 200 OK" if ok else "HTTP 503 Unavailable",
            status_code=200 if ok else 503,
        )

    async def on_alert(task, log_dto, recovered: bool) -> None:
        events.append((task.id, recovered, log_dto.suppressed))

    await db_repo.upsert_user(UserDTO(id=2010, username="tree", full_name="Tree"))
    proxy = await db_repo.create_task(
        _tree_task(2010, "Edge proxy", "https://proxy.example")
    )
    api = await db_repo.create_task(_tree_task(2010, "Pay API", "https://api.example"))
    assert await db_repo.set_task_parent(api, proxy, user_id=2010) is True

    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=probe, alert_callback=on_alert
    )
    for _ in range(2):
        await pool.execute_task_immediately(proxy)
    assert events == [(proxy, False, False)]

    for _ in range(2):
        await pool.execute_task_immediately(api)
    assert events == [(proxy, False, False)]

    symptom_log = (await db_repo.get_task_logs(api))[0]
    assert symptom_log.suppressed is True
    assert symptom_log.root_task_id == proxy
    assert (await db_repo.get_analytics_summary(2010))["suppressed_24h"] == 1

    # Ребёнок починился, причина ещё лежит — «восстановлено» не шлём.
    state["api"] = True
    await pool.execute_task_immediately(api)
    assert events == [(proxy, False, False)]
    assert (await db_repo.get_task_by_id(api)).status == "completed"

    state["proxy"] = True
    await pool.execute_task_immediately(proxy)
    assert [(tid, rec) for tid, rec, _ in events] == [
        (proxy, False),
        (proxy, True),
    ]

    # Ниже здоровой причины падение снова объявляется как отдельный инцидент.
    state["api"] = False
    for _ in range(2):
        await pool.execute_task_immediately(api)
    assert len(events) == 3
    assert events[2] == (api, False, False)


@pytest.mark.asyncio
async def test_symptom_without_parent_still_alerts(db_repo):
    events = []

    async def failing_probe(_ep: str) -> ProbeResult:
        return ProbeResult(ok=False, details="HTTP 500", status_code=500)

    async def on_alert(task, log_dto, recovered: bool) -> None:
        events.append((task.id, recovered, log_dto.suppressed))

    await db_repo.upsert_user(UserDTO(id=2011, username="solo", full_name="Solo"))
    solo = await db_repo.create_task(
        _tree_task(2011, "Solo API", "https://fail.example")
    )
    pool = AsyncWorkerPool(
        repo=db_repo, workers_count=1, probe_func=failing_probe, alert_callback=on_alert
    )
    for _ in range(2):
        await pool.execute_task_immediately(solo)
    assert events == [(solo, False, False)]
    assert (await db_repo.get_analytics_summary(2011))["suppressed_24h"] == 0
