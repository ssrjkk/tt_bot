# flake8: noqa: E301
from typing import Any, Dict, List, Optional, Protocol, Tuple

from src.core.models import (
    AuditLogDTO,
    ExecutionLogDTO,
    HeartbeatDTO,
    IncidentDTO,
    MonitorDTO,
    ProbeAlertState,
    UserDTO,
)


class StorageRepository(Protocol):
    async def init_db(self) -> None: ...

    async def close(self) -> None: ...

    async def upsert_user(self, user: UserDTO) -> UserDTO: ...

    async def create_monitor(self, monitor: MonitorDTO) -> int: ...

    async def get_monitor_by_id(
        self, monitor_id: int, user_id: Optional[int] = None
    ) -> Optional[MonitorDTO]: ...

    async def get_user_monitors(
        self,
        user_id: int,
        *,
        status_filter: str = "all",
        limit: Optional[int] = 50,
        offset: int = 0,
    ) -> List[MonitorDTO]: ...

    async def get_public_monitors(self) -> List[MonitorDTO]: ...

    async def get_due_monitors(self) -> List[MonitorDTO]: ...

    async def update_monitor_fields(
        self, monitor_id: int, user_id: int, **fields: Any
    ) -> bool: ...

    async def set_all_monitors_enabled(self, user_id: int, enabled: bool) -> int: ...

    async def soft_delete_monitor(self, monitor_id: int, user_id: int) -> bool: ...

    async def get_monitor_parent(self, monitor_id: int) -> Optional[MonitorDTO]: ...

    async def get_monitor_ancestors(self, monitor_id: int) -> List[MonitorDTO]: ...

    async def get_monitor_children(
        self, monitor_id: int, user_id: int
    ) -> List[MonitorDTO]: ...

    async def get_monitor_subtree(
        self, monitor_id: int, user_id: int
    ) -> List[MonitorDTO]: ...

    async def set_monitor_parent(
        self, monitor_id: int, parent_id: Optional[int], user_id: int
    ) -> bool: ...

    async def set_maintenance_window(
        self, monitor_id: int, user_id: int, until: Optional[str]
    ) -> int: ...

    async def get_active_maintenance_until(
        self, monitor_id: int, user_id: int
    ) -> Optional[str]: ...

    async def find_root_cause(self, monitor_id: int) -> Optional[MonitorDTO]: ...

    async def count_user_monitors(self, user_id: int) -> int: ...

    async def record_probe_outcome(
        self,
        monitor_id: int,
        ok: bool,
        log_dto: ExecutionLogDTO,
        alert_state: Optional[ProbeAlertState] = None,
    ) -> None: ...

    async def clear_pending_alert(
        self, monitor_id: int, user_id: int, expected: str
    ) -> bool: ...

    async def set_monitor_cascade_pending(
        self, monitor_id: int, user_id: int, value: bool
    ) -> bool: ...

    async def get_monitor_logs(
        self, monitor_id: int, user_id: int, limit: int = 20
    ) -> List[ExecutionLogDTO]: ...

    async def get_user_stats(self, user_id: int) -> Dict[str, Any]: ...

    async def upsert_open_incident(
        self,
        *,
        workspace_id: int,
        user_id: int,
        title: str,
        source: str,
        severity: str,
        monitor_id: Optional[int],
        external_fingerprint: str,
        details: str,
    ) -> Tuple[IncidentDTO, bool]: ...

    async def resolve_incident_by_fingerprint(
        self, workspace_id: int, external_fingerprint: str
    ) -> Optional[IncidentDTO]: ...

    async def list_incidents(
        self, user_id: int, *, only_active: bool = True, limit: int = 50
    ) -> List[IncidentDTO]: ...

    async def get_incident_by_id(
        self, incident_id: int, user_id: int
    ) -> Optional[IncidentDTO]: ...

    async def ack_incident(
        self, incident_id: int, user_id: int
    ) -> Optional[IncidentDTO]: ...

    async def silence_incident(
        self, incident_id: int, user_id: int, minutes: int
    ) -> Optional[IncidentDTO]: ...

    async def resolve_incident(
        self, incident_id: int, user_id: int
    ) -> Optional[IncidentDTO]: ...

    async def list_unacknowledged_for_escalation(
        self, cutoff_iso: str
    ) -> List[IncidentDTO]: ...

    async def bump_incident_escalation(self, incident_id: int) -> None: ...

    async def create_heartbeat(self, hb: HeartbeatDTO) -> int: ...

    async def list_heartbeats(self, user_id: int) -> List[HeartbeatDTO]: ...

    async def delete_heartbeat(self, heartbeat_id: int, user_id: int) -> bool: ...

    async def ping_heartbeat(self, token: str) -> Optional[HeartbeatDTO]: ...

    async def get_overdue_heartbeats(self) -> List[HeartbeatDTO]: ...

    async def mark_heartbeat_overdue(self, heartbeat_id: int) -> None: ...

    async def add_audit_log(self, entry: AuditLogDTO) -> None: ...

    async def compact_hourly_rollups(self) -> Tuple[int, int]: ...

    async def prune_old_data(
        self, log_days: int, rollup_days: int
    ) -> Tuple[int, int]: ...

    async def backup_to(self, dest_path: str) -> None: ...
