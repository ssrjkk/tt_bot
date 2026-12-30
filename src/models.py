import math
from dataclasses import dataclass
from typing import Optional


def report_latency(value: object) -> Optional[float]:
    """A stored measurement is usable in reports only if finite and nonnegative."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


@dataclass
class UserDTO:
    id: int
    username: str
    full_name: str
    role: str = "user"
    created_at: Optional[str] = None


@dataclass
class TaskDTO:
    id: Optional[int]
    user_id: int
    title: str
    category: str
    target_endpoint: str
    priority: int = 2
    status: str = "pending"
    check_interval_sec: int = 0
    expected_status: int = 200
    expected_text: str = ""
    ssl_min_days: int = 14
    enabled: bool = True
    consecutive_failures: int = 0
    alert_threshold: int = 2
    incident_active: bool = False
    pending_alert: Optional[str] = None
    cascade_pending: bool = False
    parent_id: Optional[int] = None
    maintenance_until: Optional[str] = None
    last_checked_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


@dataclass
class ExecutionLogDTO:
    id: Optional[int]
    task_id: int
    result_status: str
    latency_ms: float
    details: str
    status_code: Optional[int] = None
    ssl_days_left: Optional[int] = None
    suppressed: bool = False
    root_task_id: Optional[int] = None
    executed_at: Optional[str] = None


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    details: str
    status_code: Optional[int] = None
    ssl_days_left: Optional[int] = None
