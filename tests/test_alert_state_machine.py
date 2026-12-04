"""Конвейер алертов: состояние живёт в БД, а не в памяти процесса.

Моков нет: настоящий SQLiteRepository, настоящий IncidentEngine, детерминированная
транспортная заглушка проверки и приёмник сообщений вместо Telegram.
"""

import asyncio
from typing import Dict, List, Optional, Tuple

import pytest

from src.core.incident_engine import IncidentEngine
from src.core.models import MonitorDTO, ProbeResult
from src.core.scheduler import MonitorScheduler
from src.probes.engine import ProbeEngine
from src.storage.sqlite_repo import SQLiteRepository

USER = 42


class _StubProber:
    def __init__(self) -> None:
        self.plan: Dict[int, List[Optional[bool]]] = {}
        self.calls: List[int] = []

    def queue(self, monitor_id: int, *outcomes: Optional[bool]) -> None:
        self.plan.setdefault(monitor_id, []).extend(outcomes)

    async def __call__(self, monitor: MonitorDTO) -> ProbeResult:
        self.calls.append(monitor.id)
        queued = self.plan.setdefault(monitor.id, [])
        outcome = queued.pop(0) if queued else None
        if outcome is None:
            return ProbeResult(ok=True, details="stub ok")
        return ProbeResult(
            ok=bool(outcome),
            details="HTTP 200" if outcome else "HTTP 503",
            status_code=200 if outcome else 503,
        )


class _RecordingBatcher:
    def __init__(self) -> None:
        self.sent: List[Tuple[int, str]] = []

    async def enqueue(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))

    async def drain(self) -> None:
        self.sent.append((-1, "drain"))


class _Harness:
    def __init__(self, repo: SQLiteRepository):
        self.repo = repo
        self.batcher = _RecordingBatcher()
        self.prober = _StubProber()
        self.engine = IncidentEngine(repo, self.batcher)
        self.scheduler = MonitorScheduler(
            repo=repo,
            prober=ProbeEngine(),
            incidents=self.engine,
            max_concurrent=4,
            probe_override=self.prober,
        )

    async def create(self, title: str, *, threshold: int = 1, **changes):
        payload = {
            "id": None,
            "user_id": USER,
            "title": title,
            "category": "backend",
            "target_endpoint": f"https://api.test/{title}",
            "alert_threshold": threshold,
        }
        payload.update(changes)
        monitor_id = await self.repo.create_monitor(MonitorDTO(**payload))
        self.prober.queue(monitor_id)
        return monitor_id

    async def run(self, monitor_id: int, *outcomes: Optional[bool]):
        self.prober.plan.setdefault(monitor_id, []).extend(outcomes)
        return await self.scheduler.execute_now(monitor_id, user_id=USER)

    async def settle(self) -> None:
        while self.scheduler.pending_cascades:
            await asyncio.gather(*list(self.scheduler.pending_cascades))

    async def state(self, monitor_id: int):
        await self.repo.flush_batch_queue()
        return await self.repo.get_monitor_by_id(monitor_id, user_id=USER)

    async def alerts(self) -> List[str]:
        return [text for _chat, text in self.batcher.sent]


async def _harness(tmp_path):
    repo = SQLiteRepository(
        str(tmp_path / "alerts.db"),
        batch_interval_sec=600.0,
    )
    await repo.init_db()
    return _Harness(repo)


@pytest.mark.asyncio
async def test_threshold_failure_alerts_once_and_never_repeats(tmp_path):
    h = await _harness(tmp_path)
    try:
        mid = await h.create("One", threshold=2)
        await h.run(mid, False)
        assert await h.alerts() == []
        assert await h.repo.list_incidents(USER) == []
        state = await h.state(mid)
        assert (state.incident_active, state.pending_alert) == (False, None)

        await h.run(mid, False)
        assert len(await h.alerts()) == 1
        assert any("Инцидент #" in text for text in await h.alerts())
        state = await h.state(mid)
        assert (state.incident_active, state.pending_alert) == (True, None)

        await h.run(mid, False)
        assert len(await h.alerts()) == 1
        assert len(await h.repo.list_incidents(USER)) == 1

        await h.run(mid, True)
        assert len(await h.alerts()) == 2
        assert (await h.state(mid)).pending_alert is None
    finally:
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_alert_state_survives_process_restart(tmp_path):
    path = str(tmp_path / "restart.db")
    repo = SQLiteRepository(path, batch_interval_sec=600.0)
    await repo.init_db()
    first = _Harness(repo)
    mid = await first.create("Survivor")
    await first.run(mid, False)
    assert len(await first.alerts()) == 1
    await repo.close()

    second_repo = SQLiteRepository(path, batch_interval_sec=600.0)
    await second_repo.init_db()
    second = _Harness(second_repo)
    try:
        revived = await second_repo.get_monitor_by_id(mid, user_id=USER)
        assert (revived.incident_active, revived.pending_alert) == (True, None)
        await second.run(mid, False)
        assert await second.alerts() == []
        assert len(await second_repo.list_incidents(USER)) == 1
    finally:
        await second.scheduler.stop()
        await second_repo.close()


@pytest.mark.asyncio
async def test_maintenance_window_mutes_alert_but_keeps_it_pending(tmp_path):
    from datetime import datetime, timedelta, timezone

    h = await _harness(tmp_path)
    try:
        mid = await h.create("Windowed")
        until = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        assert await h.repo.set_maintenance_window(mid, USER, until) == 1
        await h.run(mid, False)
        assert await h.alerts() == []
        assert len(await h.repo.list_incidents(USER)) == 1
        assert (await h.state(mid)).pending_alert == "incident"

        assert await h.repo.set_maintenance_window(mid, USER, None) == 1
        await h.run(mid, False)
        assert len(await h.alerts()) == 1
        assert (await h.state(mid)).pending_alert is None
    finally:
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_child_failure_is_suppressed_by_failed_parent(tmp_path):
    h = await _harness(tmp_path)
    try:
        parent = await h.create("Gateway")
        child = await h.create("Service", parent_id=parent)
        await h.run(parent, False)
        assert len(await h.alerts()) == 1

        await h.run(child, False)
        assert len(await h.alerts()) == 1
        assert len(await h.repo.list_incidents(USER)) == 1
        logs = await h.repo.get_monitor_logs(child, USER)
        assert [(log.suppressed, log.root_monitor_id) for log in logs] == [
            (True, parent)
        ]
        state = await h.state(child)
        # Симптом молчит и не заводит инцидент, но свой сигнал хранит —
        # ровно как в main: потомок сообщит о себе, когда предок починят.
        assert (state.incident_active, state.pending_alert) == (True, "incident")
    finally:
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_parent_recovery_cascades_one_level_and_clears_flag(tmp_path):
    h = await _harness(tmp_path)
    try:
        parent = await h.create("Gateway")
        child = await h.create("Service", parent_id=parent)
        other = await h.create("Unrelated")
        await h.run(parent, False)
        await h.run(child, False)
        assert (await h.state(parent)).incident_active is True

        await h.run(parent, True)
        await h.settle()
        assert child in h.prober.calls
        assert other not in h.prober.calls
        state = await h.state(parent)
        assert (state.incident_active, state.cascade_pending) == (False, False)
    finally:
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_recovery_notice_needs_a_previous_incident(tmp_path):
    h = await _harness(tmp_path)
    try:
        mid = await h.create("Healthy")
        await h.run(mid, True)
        assert await h.alerts() == []
        assert (await h.state(mid)).pending_alert is None
        assert (await h.repo.get_monitor_logs(mid, USER))[0].suppressed is False
    finally:
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_pending_alert_clears_only_the_signal_it_sent(tmp_path):
    """Compare-and-clear: между отправкой и снятием сигнал мог смениться."""
    from src.core.models import ExecutionLogDTO, ProbeAlertState

    repo = SQLiteRepository(str(tmp_path / "cas.db"), batch_interval_sec=600.0)
    await repo.init_db()
    try:
        mid = await repo.create_monitor(
            MonitorDTO(
                None, USER, "CAS", "backend", "https://api.test/cas", alert_threshold=1
            )
        )
        assert await repo.clear_pending_alert(mid, USER, "incident") is False
        await repo.record_probe_outcome(
            mid,
            False,
            ExecutionLogDTO(None, mid, "failed", 1.0, "HTTP 503"),
            ProbeAlertState(True, "incident", False),
        )
        assert (await repo.get_monitor_by_id(mid, user_id=USER)).pending_alert == (
            "incident"
        )
        assert await repo.clear_pending_alert(mid, 999, "incident") is False
        assert await repo.clear_pending_alert(mid, USER, "recovery") is False
        assert (await repo.get_monitor_by_id(mid, user_id=USER)).pending_alert == (
            "incident"
        )
        assert await repo.clear_pending_alert(mid, USER, "incident") is True
        assert (await repo.get_monitor_by_id(mid, user_id=USER)).pending_alert is None
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_recovery_cascade_skips_disabled_and_running_children(tmp_path):
    h = await _harness(tmp_path)
    held = asyncio.ensure_future(asyncio.sleep(30))
    try:
        parent = await h.create("Gateway")
        disabled = await h.create("Disabled", parent_id=parent, enabled=False)
        busy = await h.create("Busy", parent_id=parent)
        idle = await h.create("Idle", parent_id=parent)
        h.scheduler._runs[busy] = held
        assert await h.scheduler.run_monitor_children(parent, USER) == 1
        await h.settle()
        assert idle in h.prober.calls
        assert busy not in h.prober.calls
        assert disabled not in h.prober.calls
    finally:
        held.cancel()
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_stop_cancels_pending_recovery_cascades(tmp_path):
    """Останов планировщика не оставляет висящих каскадных проверок."""
    h = await _harness(tmp_path)
    release = asyncio.Event()

    parent_ok = False

    async def mixed(mon):
        if mon.id == parent and not parent_ok:
            return ProbeResult(False, "HTTP 503", status_code=503)
        if mon.id == child:
            await release.wait()
        return ProbeResult(True, "mixed")

    try:
        parent = await h.create("Gateway")
        child = await h.create("Service", parent_id=parent)
        h.scheduler._probe_override = mixed
        await h.scheduler.execute_now(parent, user_id=USER)
        parent_ok = True
        await h.scheduler.execute_now(parent, user_id=USER)
        assert h.scheduler.pending_cascades
        # Отмена обёртки каскада не отменяет сам прогон: он спрятан под shield.
        # Без явной отмены внутреннего таска проверка дописала бы монитор после
        # остановки планировщика.
        running = [t for t in h.scheduler._runs.values() if not t.done()]
        assert running
        await h.scheduler.stop()
        assert h.scheduler.pending_cascades == set()
        assert h.scheduler._runs == {}
        assert all(task.cancelled() for task in running)
        release.set()
        await asyncio.sleep(0)
        assert (await h.state(child)).status != "completed"
    finally:
        release.set()
        await h.repo.close()


@pytest.mark.asyncio
async def test_recovery_notice_respects_maintenance_window(tmp_path):
    from datetime import datetime, timedelta, timezone

    h = await _harness(tmp_path)
    try:
        mid = await h.create("Windowed", threshold=1)
        await h.run(mid, False)
        assert len(await h.alerts()) == 1
        until = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        assert await h.repo.set_maintenance_window(mid, USER, until) == 1
        await h.run(mid, True)
        assert len(await h.alerts()) == 1
        assert (await h.state(mid)).pending_alert == "recovery"
        assert len(await h.repo.list_incidents(USER)) == 0
    finally:
        await h.scheduler.stop()
        await h.repo.close()


@pytest.mark.asyncio
async def test_probe_does_not_claim_incident_of_another_source(tmp_path):
    """Внешний алерт с тем же отпечатком принадлежит вебхуку, не проверке."""
    h = await _harness(tmp_path)
    try:
        mid = await h.create("Shared", threshold=1)
        await h.engine.ingest_external_alert(
            workspace_id=USER,
            user_id=USER,
            source="alertmanager",
            title="Внешний",
            fingerprint=f"monitor:{mid}",
            details="node down",
        )
        assert len(await h.alerts()) == 1
        await h.run(mid, True)
        assert len(await h.alerts()) == 1
        assert len(await h.repo.list_incidents(USER)) == 0
    finally:
        await h.scheduler.stop()
        await h.repo.close()
