import asyncio
import csv
import html
import io
import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Dict, List, Optional

from src.core.models import ExecutionLogDTO, IncidentDTO, MonitorDTO, ProbeResult
from src.core.ssrf import redact_url, sanitize_csv_cell
from src.storage.protocol import StorageRepository

logger = logging.getLogger(__name__)
AlertSender = Callable[[int, str], Awaitable[None]]


class AlertStormBatcher:
    """Coalesces burst alerts per chat and handles TelegramRetryAfter."""

    def __init__(
        self,
        sender: Optional[AlertSender] = None,
        window_sec: float = 2.0,
    ) -> None:
        self._sender = sender
        self._window_sec = window_sec
        self._buffers: Dict[int, List[str]] = {}
        self._tasks: Dict[int, asyncio.Task[None]] = {}

    async def enqueue(self, chat_id: int, text: str) -> None:
        self._buffers.setdefault(chat_id, []).append(text)
        if chat_id not in self._tasks or self._tasks[chat_id].done():
            self._tasks[chat_id] = asyncio.create_task(self._flush_later(chat_id))

    async def _flush_later(self, chat_id: int) -> None:
        await asyncio.sleep(self._window_sec)
        await self.flush_chat(chat_id)

    async def flush_chat(self, chat_id: int) -> None:
        msgs = self._buffers.pop(chat_id, [])
        if not msgs or self._sender is None:
            return
        body = (
            msgs[0]
            if len(msgs) == 1
            else f"⚡️ <b>Пакет алертов ({len(msgs)})</b>\n\n" + "\n\n".join(msgs[:10])
        )
        await self._send_with_retry(chat_id, body)

    async def _send_with_retry(self, chat_id: int, text: str) -> None:
        if self._sender is None:
            return
        for attempt in range(2):
            try:
                await self._sender(chat_id, text)
                return
            except Exception as exc:
                retry_after = getattr(exc, "retry_after", None)
                if retry_after is not None and attempt == 0:
                    await asyncio.sleep(min(float(retry_after), 30.0))
                    continue
                logger.warning("Alert send failed for %s: %s", chat_id, exc)
                return

    async def drain(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        for chat_id in list(self._buffers.keys()):
            await self.flush_chat(chat_id)
        self._tasks.clear()


class IncidentEngine:
    """Manages incident lifecycle, deduplication, escalations, and CSV."""

    def __init__(
        self,
        repo: StorageRepository,
        batcher: Optional[AlertStormBatcher] = None,
        escalation_interval_sec: int = 900,
    ) -> None:
        self.repo = repo
        self.batcher = batcher or AlertStormBatcher()
        self.escalation_interval_sec = escalation_interval_sec

    async def process_probe_outcome(
        self,
        monitor: MonitorDTO,
        result: ProbeResult,
        latency_ms: float,
        *,
        suppressed_by: Optional[int] = None,
    ) -> Optional[IncidentDTO]:
        if monitor.id is None:
            return None
        fp = f"monitor:{monitor.id}"
        if result.ok:
            return await self._handle_recovery(monitor, fp, latency_ms)
        if suppressed_by is not None:
            # Предок уже упал и уже кричит: потомок даёт только строку лога.
            return None
        if monitor.consecutive_failures < max(1, monitor.alert_threshold):
            return None
        safe_url = redact_url(monitor.target_endpoint)
        inc, created = await self.repo.upsert_open_incident(
            workspace_id=monitor.effective_workspace_id(),
            user_id=monitor.user_id,
            title=redact_url(f"{monitor.title} недоступен"),
            source="probe",
            severity="P1" if monitor.priority >= 3 else "P2",
            monitor_id=monitor.id,
            external_fingerprint=fp,
            details=f"{safe_url} | {redact_url(result.details)}",
        )
        logger.info(
            "Incident #%s %s for monitor #%s",
            inc.id,
            "opened" if created else "bumped",
            monitor.id,
        )
        if monitor.pending_alert != "incident":
            return inc
        if await self._muted_by_maintenance(monitor):
            return inc
        safe_details = html.escape(redact_url(result.details))
        await self.batcher.enqueue(
            monitor.effective_workspace_id(),
            f"🔴 <b>Инцидент #{inc.id}</b>: {html.escape(redact_url(inc.title))}\n"
            f"<code>{safe_details}</code> ({latency_ms:.0f} ms)",
        )
        await self.repo.clear_pending_alert(monitor.id, monitor.user_id, "incident")
        return inc

    async def _muted_by_maintenance(self, monitor: MonitorDTO) -> bool:
        """Окно maintenance глушит письмо, но не сигнал: pending_alert остаётся
        и уйдёт, когда окно закроется."""
        try:
            until = await self.repo.get_active_maintenance_until(
                monitor.id, monitor.user_id
            )
        except Exception:
            logger.exception(
                "Failed to read maintenance window for monitor #%s", monitor.id
            )
            return False
        return until is not None

    async def _handle_recovery(
        self, monitor: MonitorDTO, fingerprint: str, latency_ms: float
    ) -> Optional[IncidentDTO]:
        resolved = await self.repo.resolve_incident_by_fingerprint(
            monitor.effective_workspace_id(), fingerprint
        )
        if resolved is None or monitor.pending_alert != "recovery":
            return resolved
        if await self._muted_by_maintenance(monitor):
            return resolved
        await self.batcher.enqueue(
            monitor.effective_workspace_id(),
            f"🟢 <b>Восстановлен #{resolved.id}</b>: "
            f"{html.escape(redact_url(monitor.title))} ({latency_ms:.0f} ms)",
        )
        await self.repo.clear_pending_alert(monitor.id, monitor.user_id, "recovery")
        return resolved

    async def ingest_external_alert(
        self,
        *,
        workspace_id: int,
        user_id: int,
        source: str,
        title: str,
        fingerprint: str,
        details: str,
        severity: str = "P2",
        resolved: bool = False,
    ) -> Optional[IncidentDTO]:
        if resolved:
            inc = await self.repo.resolve_incident_by_fingerprint(
                workspace_id, fingerprint
            )
            if inc is not None:
                await self.batcher.enqueue(
                    workspace_id,
                    f"🟢 <b>Авто-закрыт #{inc.id}</b> "
                    f"({html.escape(source)}): {html.escape(redact_url(inc.title))}",
                )
            return inc

        inc, created = await self.repo.upsert_open_incident(
            workspace_id=workspace_id,
            user_id=user_id,
            title=redact_url(title)[:160],
            source=source,
            severity=severity,
            monitor_id=None,
            external_fingerprint=fingerprint,
            details=redact_url(details)[:500],
        )
        if created:
            await self.batcher.enqueue(
                workspace_id,
                f"🔴 <b>{html.escape(source)} #{inc.id}</b> "
                f"[{html.escape(severity)}]: {html.escape(redact_url(inc.title))}",
            )
        return inc

    async def run_escalations(self) -> int:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=self.escalation_interval_sec)
        ).isoformat()
        due = await self.repo.list_unacknowledged_for_escalation(cutoff)
        count = 0
        for inc in due:
            if inc.id is None:
                continue
            await self.repo.bump_incident_escalation(inc.id)
            await self.batcher.enqueue(
                inc.workspace_id,
                f"⚠️ <b>Эскалация #{inc.id}</b> "
                f"(#{inc.escalation_count + 1}): {html.escape(redact_url(inc.title))}",
            )
            count += 1
        return count

    async def export_monitors_csv(self, user_id: int) -> str:
        monitors = await self.repo.get_user_monitors(user_id, limit=1000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "title",
                "category",
                "endpoint",
                "status",
                "interval_sec",
                "enabled",
                "is_public",
                "managed_by",
            ]
        )
        for m in monitors:
            writer.writerow(
                [
                    m.id,
                    sanitize_csv_cell(redact_url(m.title)),
                    sanitize_csv_cell(m.category),
                    sanitize_csv_cell(redact_url(m.target_endpoint)),
                    m.status,
                    m.check_interval_sec,
                    int(m.enabled),
                    int(m.is_public),
                    m.managed_by,
                ]
            )
        return buf.getvalue()

    async def export_logs_csv(self, monitor_id: int, user_id: int) -> Optional[str]:
        mon = await self.repo.get_monitor_by_id(monitor_id, user_id=user_id)
        if mon is None:
            return None
        logs: List[ExecutionLogDTO] = await self.repo.get_monitor_logs(
            monitor_id, user_id=user_id, limit=500
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "monitor_id",
                "status",
                "latency_ms",
                "status_code",
                "ssl_days_left",
                "details",
                "executed_at",
            ]
        )
        for row in logs:
            writer.writerow(
                [
                    row.id,
                    row.monitor_id,
                    row.result_status,
                    row.latency_ms,
                    row.status_code,
                    row.ssl_days_left,
                    sanitize_csv_cell(redact_url(row.details)),
                    row.executed_at,
                ]
            )
        return buf.getvalue()
