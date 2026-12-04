from dataclasses import dataclass
from typing import Optional


@dataclass
class UserDTO:
    id: int
    username: str
    full_name: str
    role: str = "user"
    created_at: Optional[str] = None


@dataclass
class WorkspaceMemberDTO:
    workspace_id: int
    user_id: int
    role: str = "owner"
    created_at: Optional[str] = None


@dataclass
class MonitorDTO:
    id: Optional[int]
    user_id: int
    title: str
    category: str
    target_endpoint: str
    workspace_id: Optional[int] = None
    priority: int = 2
    status: str = "pending"
    check_interval_sec: int = 0
    expected_status: int = 200
    expected_text: str = ""
    json_contract: str = ""
    headers_encrypted: str = ""
    ssl_min_days: int = 14
    verify_ssl: bool = True
    enabled: bool = True
    is_public: bool = False
    managed_by: str = "ui"
    consecutive_failures: int = 0
    alert_threshold: int = 2
    last_checked_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    deleted_at: Optional[str] = None
    parent_id: Optional[int] = None
    maintenance_until: Optional[str] = None
    incident_active: bool = False
    pending_alert: Optional[str] = None
    cascade_pending: bool = False

    def effective_workspace_id(self) -> int:
        return self.workspace_id if self.workspace_id is not None else self.user_id


@dataclass(frozen=True)
class ProbeAlertState:
    """Состояние алерта после одной проверки.

    Передаётся целиком или не передаётся вовсе: отсутствия объекта достаточно,
    чтобы не трогать колонки, отдельного «не меняю» для pending_alert нет.
    """

    incident_active: bool = False
    pending_alert: Optional[str] = None
    cascade_pending: bool = False


@dataclass
class ExecutionLogDTO:
    id: Optional[int]
    monitor_id: int
    result_status: str
    latency_ms: float
    details: str
    status_code: Optional[int] = None
    ssl_days_left: Optional[int] = None
    executed_at: Optional[str] = None
    suppressed: bool = False
    root_monitor_id: Optional[int] = None


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    details: str
    status_code: Optional[int] = None
    ssl_days_left: Optional[int] = None


@dataclass
class IncidentDTO:
    id: Optional[int]
    workspace_id: int
    user_id: int
    title: str
    source: str
    status: str = "open"
    severity: str = "P2"
    monitor_id: Optional[int] = None
    external_fingerprint: str = ""
    details: str = ""
    escalation_count: int = 0
    silenced_until: Optional[str] = None
    opened_at: Optional[str] = None
    updated_at: Optional[str] = None
    resolved_at: Optional[str] = None


@dataclass
class HeartbeatDTO:
    id: Optional[int]
    workspace_id: int
    user_id: int
    name: str
    token: str
    expected_interval_sec: int = 3600
    grace_sec: int = 300
    status: str = "pending"
    enabled: bool = True
    last_ping_at: Optional[str] = None
    created_at: Optional[str] = None


@dataclass
class AuditLogDTO:
    id: Optional[int]
    workspace_id: int
    actor_id: int
    interface: str
    action: str
    target_type: str
    target_id: str
    details: str = ""
    created_at: Optional[str] = None
