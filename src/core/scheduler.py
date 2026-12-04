import asyncio
import logging
import random
import time
from typing import Awaitable, Callable, Optional, Set

from src.core.incident_engine import IncidentEngine
from src.core.models import ExecutionLogDTO, MonitorDTO, ProbeResult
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
        self._in_flight: Set[int] = set()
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
        await self.incidents.batcher.drain()

    async def execute_now(
        self, monitor_id: int, *, user_id: Optional[int] = None
    ) -> Optional[ProbeResult]:
        mon = await self.repo.get_monitor_by_id(monitor_id, user_id=user_id)
        if mon is None or mon.id is None:
            return None
        return await self._run_single(mon)

    async def _run_single(self, mon: MonitorDTO) -> ProbeResult:
        assert mon.id is not None
        if mon.id in self._in_flight:
            return ProbeResult(ok=True, details="Already in flight")
        self._in_flight.add(mon.id)
        try:
            async with self._sem:
                t0 = time.perf_counter()
                if self._probe_override is not None:
                    res = await self._probe_override(mon)
                else:
                    res = await self.prober.probe(mon)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.probes_total += 1
                if not res.ok:
                    self.probes_failed += 1
                log_dto = ExecutionLogDTO(
                    id=None,
                    monitor_id=mon.id,
                    result_status="success" if res.ok else "failed",
                    latency_ms=latency_ms,
                    details=redact_url(res.details),
                    status_code=res.status_code,
                    ssl_days_left=res.ssl_days_left,
                )
                await self.repo.record_probe_outcome(mon.id, res.ok, log_dto)
                await self.incidents.process_probe_outcome(mon, res, latency_ms)
                return res
        finally:
            self._in_flight.discard(mon.id)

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
        to_run = [m for m in due if m.id not in self._in_flight]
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
