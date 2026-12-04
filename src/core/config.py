import os
from dataclasses import dataclass


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv_tuple(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    return max(minimum, value)


def _env_float(name: str, default: float, minimum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    return max(minimum, value)


def _env_ids(name: str) -> frozenset[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return frozenset()
    try:
        return frozenset(int(part.strip()) for part in raw.split(",") if part.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be comma-separated integers") from exc


def _resolve_port() -> int:
    raw = os.getenv("HTTP_PORT") or os.getenv("PORT") or "8080"
    return max(1, min(65535, int(raw)))


@dataclass(frozen=True)
class Settings:
    bot_token: str
    db_path: str = "data/tt_bot.db"
    http_host: str = "0.0.0.0"
    http_port: int = 8080
    workers_count: int = 3
    max_concurrent_probes: int = 30
    probe_timeout_sec: float = 10.0
    scheduler_tick_sec: float = 15.0
    allow_private_endpoints: bool = False
    allowed_user_ids: frozenset[int] = frozenset()
    allow_all_users: bool = False
    force_ipv4: bool = False
    log_retention_days: int = 7
    rollup_retention_days: int = 365
    throttle_rate_sec: float = 0.4
    max_tasks_per_user: int = 100
    max_queue_size: int = 1000
    log_format: str = "text"
    encryption_keys: str = ""
    mcp_api_token: str = ""
    mcp_owner_user_id: int = 0
    mcp_allowed_origins: tuple[str, ...] = ()
    alertmanager_bearer_token: str = ""
    github_webhook_secret: str = ""
    cppload_webhook_secret: str = ""
    monitors_yaml_path: str = ""
    ai_api_url: str = ""
    ai_api_key: str = ""
    ai_model: str = "gpt-4o-mini"
    escalation_interval_sec: int = 900
    alert_batch_window_sec: float = 2.0
    rate_limit_rpm: int = 120


def load_settings(*, require_token: bool = True) -> Settings:
    token = os.getenv("BOT_TOKEN", "").strip()
    if require_token and not token:
        raise RuntimeError(
            "BOT_TOKEN is required. Set it via environment variable or .env."
        )

    log_fmt = os.getenv("LOG_FORMAT", "text").strip().lower()
    if log_fmt not in {"text", "json"}:
        log_fmt = "text"

    allow_private = _parse_bool(os.getenv("ALLOW_PRIVATE_ENDPOINTS", "false"))
    allowed_user_ids = _env_ids("ALLOWED_USER_IDS")
    allow_all_users = _parse_bool(os.getenv("ALLOW_ALL_USERS", "false"))
    if allow_private and (allow_all_users or not allowed_user_ids):
        raise RuntimeError(
            "ALLOW_PRIVATE_ENDPOINTS=true requires a non-empty ALLOWED_USER_IDS "
            "and an unset ALLOW_ALL_USERS"
        )

    return Settings(
        bot_token=token,
        db_path=os.getenv("DB_PATH", "data/tt_bot.db"),
        http_host=os.getenv("HTTP_HOST", "0.0.0.0").strip() or "0.0.0.0",
        http_port=_resolve_port(),
        workers_count=_env_int("WORKERS_COUNT", 3, 1),
        max_concurrent_probes=_env_int("MAX_CONCURRENT_PROBES", 30, 1),
        probe_timeout_sec=_env_float("PROBE_TIMEOUT_SEC", 10.0, 1.0),
        scheduler_tick_sec=_env_float("SCHEDULER_TICK_SEC", 15.0, 5.0),
        allow_private_endpoints=allow_private,
        allowed_user_ids=allowed_user_ids,
        allow_all_users=allow_all_users,
        force_ipv4=_parse_bool(os.getenv("FORCE_IPV4", "false")),
        log_retention_days=_env_int("LOG_RETENTION_DAYS", 7, 1),
        rollup_retention_days=_env_int("ROLLUP_RETENTION_DAYS", 365, 30),
        throttle_rate_sec=_env_float("THROTTLE_RATE_SEC", 0.4, 0.0),
        max_tasks_per_user=_env_int("MAX_TASKS_PER_USER", 100, 1),
        max_queue_size=_env_int("MAX_QUEUE_SIZE", 1000, 1),
        log_format=log_fmt,
        encryption_keys=os.getenv("ENCRYPTION_KEYS", "").strip(),
        mcp_api_token=os.getenv("MCP_API_TOKEN", "").strip(),
        mcp_owner_user_id=_env_int("MCP_OWNER_USER_ID", 0, 0),
        mcp_allowed_origins=_parse_csv_tuple(os.getenv("MCP_ALLOWED_ORIGINS", "")),
        alertmanager_bearer_token=os.getenv("ALERTMANAGER_BEARER_TOKEN", "").strip(),
        github_webhook_secret=os.getenv("GITHUB_WEBHOOK_SECRET", "").strip(),
        cppload_webhook_secret=os.getenv("CPPLOAD_WEBHOOK_SECRET", "").strip(),
        monitors_yaml_path=os.getenv("MONITORS_YAML_PATH", "").strip(),
        ai_api_url=os.getenv("AI_API_URL", "").strip(),
        ai_api_key=os.getenv("AI_API_KEY", "").strip(),
        ai_model=os.getenv("AI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
        escalation_interval_sec=_env_int("ESCALATION_INTERVAL_SEC", 900, 30),
        alert_batch_window_sec=_env_float("ALERT_BATCH_WINDOW_SEC", 2.0, 0.1),
        rate_limit_rpm=_env_int("RATE_LIMIT_RPM", 120, 10),
    )
