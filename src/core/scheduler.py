import asyncio
import logging
import random
import time
from typing import Awaitable, Callable, Dict, List, Optional, Set, Tuple

from src.core.incident_engine import IncidentEngine
from src.core.models import (
    ExecutionLogDTO,
    MonitorDTO,
    ProbeAlertState,
    ProbeResult,
)
from src.core.ssrf import redact_url
from src.probes.engine import ProbeEngine
from src.storage.protocol import StorageRepository

logger = logging.getLogger(__name__)
ProbeOverride = Callable[[MonitorDTO], Awaitable[ProbeResult]]


class MonitorScheduler:
    """Async semaphore-bounded probe scheduler with jitter and heartbeats."""

    def __init__(
        self,
        repo: StorageRepository,
        prober: ProbeEngine,
        incidents: IncidentEngine,
        *,
        tick_sec: float = 15.0,
        max_concurrent: int = 30,
        log_retention_days: int = 7,
        rollup_retention_days: int = 365,
        probe_override: Optional[ProbeOverride] = None,
    ) -> None:
        self.repo = repo
        self.prober = prober
        self.incidents = incidents
        self.tick_sec = tick_sec
        self.log_retention_days = log_retention_days
        self.rollup_retention_days = rollup_retention_days
        self._sem = asyncio.Semaphore(max_concurrent)
        self._runs: Dict[int, asyncio.Task[ProbeResult]] = {}
        self.pending_runs: Set[asyncio.Task[ProbeResult]] = set()
        self._probe_override = probe_override
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._last_maintenance_ts = 0.0
        self.probes_total = 0
        self.probes_failed = 0

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # Каскадная обёртка ждёт свой прогон под shield, поэтому отменять надо
        # оба списка: иначе проверка дописала бы строку монитора уже после
        # остановки планировщика.
        runs = list(self.pending_runs) + list(self._runs.values())
        for run in runs:
            run.cancel()
        if runs:
            await asyncio.gather(*runs, return_exceptions=True)
        self.pending_runs.clear()
        self._runs.clear()
        await self.incidents.batcher.drain()

    async def execute_now(
        self, monitor_id: int, *, user_id: Optional[int] = None
    ) -> Optional[ProbeResult]:
        running = self._runs.get(monitor_id)
        if running is not None and not running.done():
            return await asyncio.shield(running)
        mon = await self.repo.get_monitor_by_id(monitor_id, user_id=user_id)
        if mon is None or mon.id is None:
            return None
        return await self._run_single(mon)

    async def _run_single(self, mon: MonitorDTO) -> ProbeResult:
        assert mon.id is not None
        running = self._runs.get(mon.id)
        if running is not None and not running.done():
            # Повторная заявка на тот же монитор ждёт настоящий результат
            # идущей проверки, а не получает синтетическое «всё хорошо».
            return await asyncio.shield(running)
        run = asyncio.create_task(self._probe_and_record(mon))
        self._runs[mon.id] = run
        run.add_done_callback(
            lambda finished: (
                self._runs.pop(mon.id, None)
                if self._runs.get(mon.id) is finished
                else None
            )
        )
        return await asyncio.shield(run)

    @staticmethod
    def _next_probe_state(
        mon: MonitorDTO, ok: bool, new_failures: int, blocked_by_root: bool
    ) -> Tuple[bool, Optional[str], bool]:
        """(incident_active, pending_alert, cascade_pending) после одной проверки."""
        threshold_reached = new_failures >= max(1, mon.alert_threshold)
        if ok:
            pending = (
                (None if blocked_by_root else "recovery")
                if (mon.incident_active or mon.pending_alert == "incident")
                else mon.pending_alert
            )
            return False, pending, mon.incident_active or mon.cascade_pending
        pending = None if mon.pending_alert == "recovery" else mon.pending_alert
        if threshold_reached and not mon.incident_active:
            pending = "incident"
        return mon.incident_active or threshold_reached, pending, mon.cascade_pending

    async def _probe_and_record(self, mon: MonitorDTO) -> ProbeResult:
        assert mon.id is not None
        async with self._sem:
            prev_failures = mon.consecutive_failures
            was_incident = mon.incident_active
            previous_cascade = mon.cascade_pending
            t0 = time.perf_counter()
            if self._probe_override is not None:
                res = await self._probe_override(mon)
            else:
                res = await self.prober.probe(mon)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.probes_total += 1
            if not res.ok:
                self.probes_failed += 1
            new_failures = 0 if res.ok else prev_failures + 1
            threshold_reached = new_failures >= max(1, mon.alert_threshold)
            root = await self.repo.find_root_cause(mon.id)
            incident_active, pending_alert, cascade_pending = self._next_probe_state(
                mon, res.ok, new_failures, root is not None
            )
            # Падение при живом упавшем предке — симптом: порог уже перекрыт
            # где-то выше по дереву, и отдельное письмо о нём не нужно.
            suppressed = bool(
                root and (was_incident or threshold_reached or pending_alert)
            )
            log_dto = ExecutionLogDTO(
                id=None,
                monitor_id=mon.id,
                result_status="success" if res.ok else "failed",
                latency_ms=latency_ms,
                details=redact_url(res.details),
                status_code=res.status_code,
                ssl_days_left=res.ssl_days_left,
                suppressed=suppressed,
                root_monitor_id=root.id if root else None,
            )
            await self.repo.record_probe_outcome(
                mon.id,
                res.ok,
                log_dto,
                ProbeAlertState(incident_active, pending_alert, cascade_pending),
            )
            mon.consecutive_failures = new_failures
            mon.incident_active = incident_active
            mon.pending_alert = pending_alert
            mon.cascade_pending = cascade_pending
            await self.incidents.process_probe_outcome(
                mon,
                res,
                latency_ms,
                suppressed_by=root.id if root else None,
            )
            cascade_due = res.ok and root is None and (was_incident or previous_cascade)
            if cascade_due:
                try:
                    await self.run_monitor_children(mon.id, mon.user_id)
                    await self.repo.set_monitor_cascade_pending(
                        mon.id, mon.user_id, False
                    )
                    mon.cascade_pending = False
                except Exception:
                    logger.exception(
                        "Failed to queue recovery cascade for monitor #%s", mon.id
                    )
            return res

    async def run_monitor_children(self, monitor_id: int, user_id: int) -> int:
        """Один уровень вниз: потомки вернувшегося родителя."""
        children = await self.repo.get_monitor_children(monitor_id, user_id)
        return self._spawn_runs(children)

    async def run_monitor_subtree(self, monitor_id: int, user_id: int) -> int:
        """Всё поддерево узла: ручной /recheck идёт тем же огнём, что и каскад."""
        subtree = await self.repo.get_monitor_subtree(monitor_id, user_id)
        return self._spawn_runs(subtree)

    def _spawn_runs(self, monitors: List[MonitorDTO]) -> int:
        """Заводит прогоны и не ждёт их.

        Ожидание дочерних слотов внутри родительского взаимоблокировало бы пул
        на глубоком дереве при малом MAX_CONCURRENT_PROBES: родитель держит свой
        слот, пока дети стоят в очереди за свободными.
        """
        queued = 0
        for mon in monitors:
            if mon.id is None or not mon.enabled or mon.id in self._runs:
                continue
            run = asyncio.create_task(self._run_single(mon))
            self.pending_runs.add(run)
            run.add_done_callback(self._drain_run)
            queued += 1
        return queued

    def _drain_run(self, finished: "asyncio.Task[ProbeResult]") -> None:
        self.pending_runs.discard(finished)
        if finished.cancelled():
            return
        exc = finished.exception()
        if exc is not None:
            logger.warning("Detached probe failed: %s", exc)

    async def run_all_user_monitors(
        self, user_id: int, *, only_failed: bool = False
    ) -> int:
        status = "failed" if only_failed else "all"
        monitors = await self.repo.get_user_monitors(
            user_id, status_filter=status, limit=200
        )
        active = [m for m in monitors if m.enabled and m.id is not None]
        if not active:
            return 0
        await asyncio.gather(*(self._run_single(m) for m in active))
        return len(active)

    async def tick_once(self) -> int:
        due = await self.repo.get_due_monitors()
        to_run = [m for m in due if m.id not in self._runs]
        if to_run:
            await asyncio.gather(*(self._run_with_jitter(m) for m in to_run))
        await self._check_overdue_heartbeats()
        await self.incidents.run_escalations()
        await self._maybe_maintenance()
        return len(to_run)

    async def _run_with_jitter(self, mon: MonitorDTO) -> None:
        await asyncio.sleep(random.uniform(0.0, 0.25))
        await self._run_single(mon)

    async def _check_overdue_heartbeats(self) -> None:
        overdue = await self.repo.get_overdue_heartbeats()
        for hb in overdue:
            if hb.id is None:
                continue
            await self.repo.mark_heartbeat_overdue(hb.id)
            await self.incidents.ingest_external_alert(
                workspace_id=hb.workspace_id,
                user_id=hb.user_id,
                source="heartbeat",
                title=f"Пропущен heartbeat: {hb.name}",
                fingerprint=f"heartbeat:{hb.id}",
                details=(
                    f"Ожидался пинг каждые {hb.expected_interval_sec}s "
                    f"(+grace {hb.grace_sec}s)"
                ),
                severity="P1",
            )

    async def _maybe_maintenance(self) -> None:
        now = time.monotonic()
        if now - self._last_maintenance_ts < 3600.0:
            return
        self._last_maintenance_ts = now
        await self.repo.compact_hourly_rollups()
        await self.repo.prune_old_data(
            self.log_retention_days, self.rollup_retention_days
        )

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception as exc:
                logger.exception("Scheduler tick error: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_sec)
            except asyncio.TimeoutError:
                continue
