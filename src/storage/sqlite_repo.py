import asyncio
import logging
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite

from src.core.crypto import SecretBox
from src.core.models import (
    AuditLogDTO,
    ExecutionLogDTO,
    HeartbeatDTO,
    IncidentDTO,
    MonitorDTO,
    ProbeAlertState,
    UserDTO,
)
from src.core.ssrf import redact_url

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 4

# В батче живёт только строка журнала: она массовая. Строку монитора пишем
# сразу — из неё читают статус атрибуция первопричины и планировщик.
QueuedProbe = Tuple[int, ExecutionLogDTO]

# Глубина цепи `parent_id`, которую движок ещё считает деревом, а не циклом.
MAX_TREE_DEPTH = 12

# Очередь записей конечна: писатель встал — и протечка памяти дороже одной строки лога.
QUEUE_PUT_TIMEOUT_SEC = 5.0

_ALLOWED_MONITOR_UPDATE_COLS = {
    "title",
    "category",
    "target_endpoint",
    "priority",
    "status",
    "check_interval_sec",
    "expected_status",
    "expected_text",
    "json_contract",
    "headers_encrypted",
    "ssl_min_days",
    "verify_ssl",
    "enabled",
    "is_public",
    "managed_by",
    "alert_threshold",
    "parent_id",
    "maintenance_until",
}

_MONITOR_MIGRATIONS = (
    # parent_id сознательно без FOREIGN KEY: ALTER TABLE не умеет добавлять
    # ограничения, а самосвязь проверяется в set_monitor_parent.
    ("parent_id", "INTEGER"),
    ("maintenance_until", "TEXT"),
    # Состояние алерта живёт в строке монитора: рестарт процесса не должен
    # ни порождать второй инцидент, ни терять недоотправленное уведомление.
    ("incident_active", "INTEGER NOT NULL DEFAULT 0"),
    ("pending_alert", "TEXT"),
    ("cascade_pending", "INTEGER NOT NULL DEFAULT 0"),
)

_EXECUTION_LOG_MIGRATIONS = (
    ("rolled_up", "INTEGER NOT NULL DEFAULT 0"),
    ("suppressed", "INTEGER NOT NULL DEFAULT 0"),
    ("root_monitor_id", "INTEGER"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_future_iso(value: Optional[str]) -> Optional[datetime]:
    """Будущий момент из ISO-строки; мусор и просрочка возвращают None."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment if moment > datetime.now(timezone.utc) else None


def _row_to_monitor(row: aiosqlite.Row) -> MonitorDTO:
    return MonitorDTO(
        id=row["id"],
        workspace_id=row["workspace_id"],
        user_id=row["user_id"],
        title=row["title"],
        category=row["category"],
        target_endpoint=row["target_endpoint"],
        priority=row["priority"],
        status=row["status"],
        check_interval_sec=row["check_interval_sec"],
        expected_status=row["expected_status"],
        expected_text=row["expected_text"] or "",
        json_contract=row["json_contract"] or "",
        headers_encrypted=row["headers_encrypted"] or "",
        ssl_min_days=row["ssl_min_days"],
        verify_ssl=bool(row["verify_ssl"]),
        enabled=bool(row["enabled"]),
        is_public=bool(row["is_public"]),
        managed_by=row["managed_by"] or "ui",
        consecutive_failures=row["consecutive_failures"],
        alert_threshold=row["alert_threshold"],
        last_checked_at=row["last_checked_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row["deleted_at"],
        parent_id=row["parent_id"],
        maintenance_until=row["maintenance_until"],
        incident_active=bool(row["incident_active"]),
        pending_alert=row["pending_alert"],
        cascade_pending=bool(row["cascade_pending"]),
    )


def _row_to_incident(row: aiosqlite.Row) -> IncidentDTO:
    return IncidentDTO(
        id=row["id"],
        workspace_id=row["workspace_id"],
        user_id=row["user_id"],
        title=row["title"],
        source=row["source"],
        status=row["status"],
        severity=row["severity"],
        monitor_id=row["monitor_id"],
        external_fingerprint=row["external_fingerprint"] or "",
        details=row["details"] or "",
        escalation_count=row["escalation_count"],
        silenced_until=row["silenced_until"],
        opened_at=row["opened_at"],
        updated_at=row["updated_at"],
        resolved_at=row["resolved_at"],
    )


def _row_to_heartbeat(row: aiosqlite.Row) -> HeartbeatDTO:
    return HeartbeatDTO(
        id=row["id"],
        workspace_id=row["workspace_id"],
        user_id=row["user_id"],
        name=row["name"],
        token=row["token"],
        expected_interval_sec=row["expected_interval_sec"],
        grace_sec=row["grace_sec"],
        status=row["status"],
        enabled=bool(row["enabled"]),
        last_ping_at=row["last_ping_at"],
        created_at=row["created_at"],
    )


def _compute_p95(values: List[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - 1))
    return round(ordered[idx], 2)


class MonitorQuotaExceeded(RuntimeError):
    pass


class SQLiteRepository:
    """SQLite WAL repository with BEGIN IMMEDIATE and Single-Writer queue."""

    def __init__(
        self,
        db_path: str,
        *,
        batch_interval_sec: float = 0.5,
        max_tasks_per_user: int = 100,
        max_queue_size: int = 1000,
    ) -> None:
        self.db_path = db_path
        self.batch_interval_sec = batch_interval_sec
        self.max_tasks_per_user = max(1, int(max_tasks_per_user))
        self._conn: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()
        self._batch_queue: asyncio.Queue[QueuedProbe] = asyncio.Queue(
            maxsize=max(1, int(max_queue_size))
        )
        self._writer_task: Optional[asyncio.Task[None]] = None
        self._stop_writer = asyncio.Event()

    def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Repository is not initialized")
        return self._conn

    async def init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._apply_pragmas()
        await self._create_tables()
        await self._ensure_schema_columns()
        await self._migrate_v1_v2()
        await self._create_indexes()
        await self._db().execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._stop_writer.clear()
        self._writer_task = asyncio.create_task(self._batch_writer_loop())

    async def _apply_pragmas(self) -> None:
        db = self._db()
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("PRAGMA busy_timeout = 5000")
        await db.execute("PRAGMA auto_vacuum = INCREMENTAL")
        cur = await db.execute("PRAGMA integrity_check")
        row = await cur.fetchone()
        if row and str(row[0]).lower() != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {row[0]}")

    async def _create_tables(self) -> None:
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await self._ddl_core(db)
                await self._ddl_ops(db)
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def _ddl_core(self, db: aiosqlite.Connection) -> None:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                full_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL
            )
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS workspace_members (
                workspace_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'owner',
                created_at TEXT NOT NULL,
                PRIMARY KEY (workspace_id, user_id)
            )
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS monitors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                target_endpoint TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 2,
                status TEXT NOT NULL DEFAULT 'pending',
                check_interval_sec INTEGER NOT NULL DEFAULT 0,
                expected_status INTEGER NOT NULL DEFAULT 200,
                expected_text TEXT NOT NULL DEFAULT '',
                json_contract TEXT NOT NULL DEFAULT '',
                headers_encrypted TEXT NOT NULL DEFAULT '',
                ssl_min_days INTEGER NOT NULL DEFAULT 14,
                verify_ssl INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                is_public INTEGER NOT NULL DEFAULT 0,
                managed_by TEXT NOT NULL DEFAULT 'ui',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                alert_threshold INTEGER NOT NULL DEFAULT 2,
                last_checked_at TEXT,
                parent_id INTEGER,
                maintenance_until TEXT,
                incident_active INTEGER NOT NULL DEFAULT 0,
                pending_alert TEXT,
                cascade_pending INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                deleted_at TEXT
            )
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS execution_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                monitor_id INTEGER NOT NULL,
                result_status TEXT NOT NULL,
                latency_ms REAL NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                status_code INTEGER,
                ssl_days_left INTEGER,
                suppressed INTEGER NOT NULL DEFAULT 0,
                root_monitor_id INTEGER,
                executed_at TEXT NOT NULL,
                rolled_up INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (monitor_id) REFERENCES monitors(id)
                    ON DELETE CASCADE
            )
            """)

    async def _ddl_ops(self, db: aiosqlite.Connection) -> None:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS probe_rollups_1h (
                monitor_id INTEGER NOT NULL,
                hour_bucket TEXT NOT NULL,
                total_checks INTEGER NOT NULL,
                ok_checks INTEGER NOT NULL,
                avg_latency_ms REAL NOT NULL,
                max_latency_ms REAL NOT NULL,
                PRIMARY KEY (monitor_id, hour_bucket)
            )
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                monitor_id INTEGER,
                title TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                severity TEXT NOT NULL DEFAULT 'P2',
                external_fingerprint TEXT NOT NULL DEFAULT '',
                details TEXT NOT NULL DEFAULT '',
                escalation_count INTEGER NOT NULL DEFAULT 0,
                silenced_until TEXT,
                opened_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT
            )
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS heartbeats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                token TEXT NOT NULL UNIQUE,
                expected_interval_sec INTEGER NOT NULL DEFAULT 3600,
                grace_sec INTEGER NOT NULL DEFAULT 300,
                status TEXT NOT NULL DEFAULT 'pending',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_ping_at TEXT,
                created_at TEXT NOT NULL
            )
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                interface TEXT NOT NULL,
                action TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """)

    async def _migrate_v1_v2(self) -> None:
        db = self._db()
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'"
        )
        if await cur.fetchone() is None:
            return
        cur_cnt = await db.execute("SELECT COUNT(*) FROM monitors")
        row = await cur_cnt.fetchone()
        if row and int(row[0]) > 0:
            return
        async with self._write_lock:
            await db.execute("BEGIN IMMEDIATE")
            try:
                await self._copy_legacy_tasks(db)
                await self._copy_legacy_logs(db)
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def _copy_legacy_tasks(self, db: aiosqlite.Connection) -> None:
        cols_cur = await db.execute("PRAGMA table_info(tasks)")
        cols = {r[1] for r in await cols_cur.fetchall()}
        cur = await db.execute("SELECT * FROM tasks")
        rows = await cur.fetchall()
        now = _now_iso()
        for r in rows:
            d = dict(r)
            iv = d.get("check_interval_sec", 0) if "check_interval_sec" in cols else 0
            await db.execute(
                """
                INSERT OR IGNORE INTO monitors (
                    id, workspace_id, user_id, title, category,
                    target_endpoint, priority, status, check_interval_sec,
                    expected_status, expected_text, ssl_min_days, enabled,
                    consecutive_failures, alert_threshold, last_checked_at,
                    created_at, updated_at, parent_id, maintenance_until
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    d["id"],
                    d["user_id"],
                    d["user_id"],
                    d.get("title", "Legacy monitor"),
                    d.get("category", "general"),
                    d.get("target_endpoint", ""),
                    d.get("priority", 2),
                    d.get("status", "pending"),
                    iv,
                    d.get("expected_status", 200),
                    d.get("expected_text", "") or "",
                    d.get("ssl_min_days", 14),
                    int(d.get("enabled", 1)),
                    d.get("consecutive_failures", 0),
                    d.get("alert_threshold", 2),
                    d.get("last_checked_at"),
                    d.get("created_at") or now,
                    d.get("updated_at") or now,
                    d.get("parent_id") if "parent_id" in cols else None,
                    d.get("maintenance_until") if "maintenance_until" in cols else None,
                ),
            )

    async def _copy_legacy_logs(self, db: aiosqlite.Connection) -> None:
        cols_cur = await db.execute("PRAGMA table_info(execution_logs)")
        cols = {r[1] for r in await cols_cur.fetchall()}
        if "task_id" in cols and "monitor_id" not in cols:
            await db.execute("ALTER TABLE execution_logs ADD COLUMN monitor_id INTEGER")
            await db.execute(
                "UPDATE execution_logs SET monitor_id = task_id "
                "WHERE monitor_id IS NULL"
            )

    async def _ensure_schema_columns(self) -> None:
        await self._ensure_columns("monitors", _MONITOR_MIGRATIONS)
        await self._ensure_columns("execution_logs", _EXECUTION_LOG_MIGRATIONS)

    async def _ensure_columns(
        self, table: str, migrations: Tuple[Tuple[str, str], ...]
    ) -> None:
        db = self._db()
        cur = await db.execute(f"PRAGMA table_info({table})")
        columns = {row[1] for row in await cur.fetchall()}
        for name, ddl in migrations:
            if name not in columns:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    async def _create_indexes(self) -> None:
        db = self._db()
        stmts = [
            "CREATE INDEX IF NOT EXISTS idx_mon_user "
            "ON monitors(user_id, deleted_at)",
            "CREATE INDEX IF NOT EXISTS idx_mon_ws "
            "ON monitors(workspace_id, deleted_at)",
            "CREATE INDEX IF NOT EXISTS idx_mon_parent "
            "ON monitors(parent_id, deleted_at)",
            "CREATE INDEX IF NOT EXISTS idx_logs_mon_ts "
            "ON execution_logs(monitor_id, executed_at)",
            "CREATE INDEX IF NOT EXISTS idx_inc_ws_fp "
            "ON incidents(workspace_id, external_fingerprint, status)",
            "CREATE INDEX IF NOT EXISTS idx_hb_user ON heartbeats(user_id)",
        ]
        for sql in stmts:
            await db.execute(sql)

    async def close(self) -> None:
        self._stop_writer.set()
        if self._writer_task is not None:
            try:
                await asyncio.wait_for(self._writer_task, timeout=5.0)
            except Exception:
                self._writer_task.cancel()
            self._writer_task = None
        await self.flush_batch_queue()
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _batch_writer_loop(self) -> None:
        while not self._stop_writer.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_writer.wait(), timeout=self.batch_interval_sec
                )
            except asyncio.TimeoutError:
                pass
            try:
                await self.flush_batch_queue()
            except Exception:
                logger.exception("Probe batch flush failed; retaining queued outcomes")
                try:
                    await asyncio.wait_for(self._stop_writer.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass

    def _restore_batch(self, batch: List[QueuedProbe]) -> None:
        while not self._batch_queue.empty():
            batch.append(self._batch_queue.get_nowait())
        for item in batch:
            try:
                self._batch_queue.put_nowait(item)
            except asyncio.QueueFull:
                logger.error(
                    "Probe batch queue overflow: %d queued outcome(s) dropped",
                    len(batch),
                )
                break

    async def flush_batch_queue(self) -> int:
        if self._conn is None:
            return 0
        async with self._write_lock:
            batch: List[QueuedProbe] = []
            while not self._batch_queue.empty():
                batch.append(self._batch_queue.get_nowait())
            if not batch:
                return 0
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                for mon_id, log_dto in batch:
                    await self._apply_probe_write(db, mon_id, log_dto)
                await db.execute("COMMIT")
            except Exception:
                try:
                    await db.execute("ROLLBACK")
                finally:
                    self._restore_batch(batch)
                raise
        return len(batch)

    async def _apply_monitor_state(
        self,
        monitor_id: int,
        ok: bool,
        alert_state: Optional[ProbeAlertState],
        now: str,
    ) -> None:
        """Состояние монитора после проверки — вне очереди батча."""
        new_status = "completed" if ok else "failed"
        fail_expr = "0" if ok else "consecutive_failures + 1"
        sql = f"""
            UPDATE monitors
            SET status = ?, consecutive_failures = {fail_expr},
                last_checked_at = ?, updated_at = ?
            """
        params: List[Any] = [new_status, now, now]
        if alert_state is not None:
            sql += ", incident_active = ?, pending_alert = ?, cascade_pending = ?"
            params += [
                int(alert_state.incident_active),
                alert_state.pending_alert,
                int(alert_state.cascade_pending),
            ]
        sql += " WHERE id = ?"
        params.append(monitor_id)
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(sql, tuple(params))
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def _apply_probe_write(
        self,
        db: aiosqlite.Connection,
        monitor_id: int,
        log_dto: ExecutionLogDTO,
    ) -> None:
        now = log_dto.executed_at or _now_iso()
        await db.execute(
            """
            INSERT INTO execution_logs (
                monitor_id, result_status, latency_ms, details,
                status_code, ssl_days_left, suppressed, root_monitor_id,
                executed_at
            ) VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                monitor_id,
                log_dto.result_status,
                log_dto.latency_ms,
                redact_url(log_dto.details),
                log_dto.status_code,
                log_dto.ssl_days_left,
                int(log_dto.suppressed),
                log_dto.root_monitor_id,
                now,
            ),
        )

    async def upsert_user(self, user: UserDTO) -> UserDTO:
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """
                    INSERT INTO users (id, username, full_name, role, created_at)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET
                        username = excluded.username,
                        full_name = excluded.full_name
                    """,
                    (user.id, user.username, user.full_name, user.role, now),
                )
                await db.execute(
                    """
                    INSERT OR IGNORE INTO workspace_members
                        (workspace_id, user_id, role, created_at)
                    VALUES (?,?,?,?)
                    """,
                    (user.id, user.id, "owner", now),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise
        return user

    async def create_monitor(self, monitor: MonitorDTO) -> int:
        now = _now_iso()
        ws_id = monitor.effective_workspace_id()
        if monitor.parent_id is not None:
            await self.assert_parent_writable(monitor.parent_id, monitor.user_id)
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                if await self.count_user_monitors(monitor.user_id) >= (
                    self.max_tasks_per_user
                ):
                    raise MonitorQuotaExceeded(
                        f"Достигнут лимит {self.max_tasks_per_user} "
                        "мониторов на пользователя"
                    )
                cur = await db.execute(
                    """
                    INSERT INTO monitors (
                        workspace_id, user_id, title, category,
                        target_endpoint, priority, status, check_interval_sec,
                        expected_status, expected_text, json_contract,
                        headers_encrypted, ssl_min_days, verify_ssl, enabled,
                        is_public, managed_by, alert_threshold,
                        parent_id, maintenance_until, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        ws_id,
                        monitor.user_id,
                        monitor.title,
                        monitor.category,
                        monitor.target_endpoint,
                        monitor.priority,
                        monitor.status,
                        monitor.check_interval_sec,
                        monitor.expected_status,
                        monitor.expected_text,
                        monitor.json_contract,
                        monitor.headers_encrypted,
                        monitor.ssl_min_days,
                        int(monitor.verify_ssl),
                        int(monitor.enabled),
                        int(monitor.is_public),
                        monitor.managed_by,
                        monitor.alert_threshold,
                        monitor.parent_id,
                        monitor.maintenance_until,
                        now,
                        now,
                    ),
                )
                await db.execute("COMMIT")
                return int(cur.lastrowid)
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def get_monitor_by_id(
        self, monitor_id: int, user_id: Optional[int] = None
    ) -> Optional[MonitorDTO]:
        sql = "SELECT * FROM monitors WHERE id = ? AND deleted_at IS NULL"
        params: list[Any] = [monitor_id]
        if user_id is not None:
            sql += " AND (user_id = ? OR workspace_id = ?)"
            params.extend([user_id, user_id])
        cur = await self._db().execute(sql, tuple(params))
        row = await cur.fetchone()
        return _row_to_monitor(row) if row else None

    async def get_user_monitors(
        self,
        user_id: int,
        *,
        status_filter: str = "all",
        limit: Optional[int] = 50,
        offset: int = 0,
    ) -> List[MonitorDTO]:
        sql = (
            "SELECT * FROM monitors "
            "WHERE (user_id = ? OR workspace_id = ?) AND deleted_at IS NULL"
        )
        params: list[Any] = [user_id, user_id]
        if status_filter in {"completed", "failed", "pending"}:
            sql += " AND status = ?"
            params.append(status_filter)
        sql += " ORDER BY id DESC"
        # limit=None — весь реестр: дерево обязано показывать связи целиком,
        # иначе узел выглядит корнем, хотя его предок просто не попал в выборку.
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        cur = await self._db().execute(sql, tuple(params))
        return [_row_to_monitor(r) for r in await cur.fetchall()]

    async def get_public_monitors(self) -> List[MonitorDTO]:
        cur = await self._db().execute(
            "SELECT * FROM monitors "
            "WHERE is_public = 1 AND deleted_at IS NULL ORDER BY id ASC"
        )
        return [_row_to_monitor(r) for r in await cur.fetchall()]

    async def get_due_monitors(self) -> List[MonitorDTO]:
        cur = await self._db().execute(
            "SELECT * FROM monitors "
            "WHERE enabled = 1 AND check_interval_sec > 0 "
            "AND deleted_at IS NULL"
        )
        now = datetime.now(timezone.utc)
        due: List[MonitorDTO] = []
        for row in await cur.fetchall():
            mon = _row_to_monitor(row)
            if not mon.last_checked_at:
                due.append(mon)
                continue
            last_dt = datetime.fromisoformat(mon.last_checked_at)
            if (now - last_dt).total_seconds() >= mon.check_interval_sec:
                due.append(mon)
        return due

    async def update_monitor_fields(
        self, monitor_id: int, user_id: int, **fields: Any
    ) -> bool:
        safe = {k: v for k, v in fields.items() if k in _ALLOWED_MONITOR_UPDATE_COLS}
        if not safe:
            return False
        safe["updated_at"] = _now_iso()
        cols = ", ".join(f"{k} = ?" for k in safe)
        vals = [int(v) if isinstance(v, bool) else v for v in safe.values()]
        vals.extend([monitor_id, user_id, user_id])
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    f"UPDATE monitors SET {cols} "
                    "WHERE id = ? AND (user_id = ? OR workspace_id = ?) "
                    "AND deleted_at IS NULL",
                    tuple(vals),
                )
                await db.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def set_all_monitors_enabled(self, user_id: int, enabled: bool) -> int:
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE monitors SET enabled = ?, updated_at = ? "
                    "WHERE (user_id = ? OR workspace_id = ?) "
                    "AND deleted_at IS NULL",
                    (int(enabled), _now_iso(), user_id, user_id),
                )
                await db.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def soft_delete_monitor(self, monitor_id: int, user_id: int) -> bool:
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE monitors SET deleted_at = ?, enabled = 0, "
                    "updated_at = ? WHERE id = ? "
                    "AND (user_id = ? OR workspace_id = ?) "
                    "AND deleted_at IS NULL",
                    (now, now, monitor_id, user_id, user_id),
                )
                if cur.rowcount:
                    # Ребёнок удалённого монитора становится корнем: висячий
                    # parent_id спрятал бы ветку от /tree.
                    await db.execute(
                        "UPDATE monitors SET parent_id = NULL WHERE parent_id = ?",
                        (monitor_id,),
                    )
                await db.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def get_monitor_parent(self, monitor_id: int) -> Optional[MonitorDTO]:
        cur = await self._db().execute(
            "SELECT p.* FROM monitors p "
            "JOIN monitors c ON c.parent_id = p.id "
            "WHERE c.id = ? AND c.deleted_at IS NULL AND p.deleted_at IS NULL",
            (monitor_id,),
        )
        row = await cur.fetchone()
        return _row_to_monitor(row) if row else None

    async def get_monitor_ancestors(self, monitor_id: int) -> List[MonitorDTO]:
        """Предки вверх по parent_id. Замкнутая вручную цепь не зацикливает обход."""
        chain: List[MonitorDTO] = []
        seen = {monitor_id}
        current = monitor_id
        while len(chain) < MAX_TREE_DEPTH:
            parent = await self.get_monitor_parent(current)
            if parent is None or parent.id in seen:
                break
            current = int(parent.id)
            seen.add(current)
            chain.append(parent)
        return chain

    async def get_monitor_children(
        self, monitor_id: int, user_id: int
    ) -> List[MonitorDTO]:
        cur = await self._db().execute(
            "SELECT c.* FROM monitors c "
            "JOIN monitors p ON p.id = c.parent_id "
            "WHERE c.parent_id = ? AND c.deleted_at IS NULL "
            "AND p.deleted_at IS NULL "
            "AND (c.user_id = ? OR c.workspace_id = ?) "
            "AND (p.user_id = ? OR p.workspace_id = ?) "
            "ORDER BY c.priority DESC, c.id DESC",
            (monitor_id, user_id, user_id, user_id, user_id),
        )
        return [_row_to_monitor(r) for r in await cur.fetchall()]

    async def _subtree_cte(self, monitor_id: int, user_id: int) -> str:
        # path — уже пройденные узлы: на цикле, проложенном прямой правкой БД,
        # обход останавливается, а не разрастается до предела глубины.
        return f"""
            WITH RECURSIVE node(id, depth, path) AS (
                SELECT id, 0, ',' || id || ',' FROM monitors
                WHERE id = ? AND deleted_at IS NULL
                  AND (user_id = ? OR workspace_id = ?)
                UNION ALL
                SELECT m.id, node.depth + 1, node.path || m.id || ',' FROM monitors m
                JOIN node ON m.parent_id = node.id
                WHERE m.deleted_at IS NULL
                  AND (m.user_id = ? OR m.workspace_id = ?)
                  AND node.depth < {MAX_TREE_DEPTH}
                  AND INSTR(node.path, ',' || m.id || ',') = 0
            )
        """

    async def get_monitor_subtree(
        self, monitor_id: int, user_id: int
    ) -> List[MonitorDTO]:
        """Корень и потомки в BFS-порядке, в пределах одного пользователя."""
        sql = (await self._subtree_cte(monitor_id, user_id)) + """
            SELECT m.* FROM monitors m
            JOIN node ON node.id = m.id
            ORDER BY node.depth ASC, m.id ASC
        """
        cur = await self._db().execute(
            sql, (monitor_id, user_id, user_id, user_id, user_id)
        )
        return [_row_to_monitor(r) for r in await cur.fetchall()]

    async def _subtree_depth(self, monitor_id: int, user_id: int) -> int:
        sql = (await self._subtree_cte(monitor_id, user_id)) + (
            "SELECT MAX(depth) FROM node"
        )
        cur = await self._db().execute(
            sql, (monitor_id, user_id, user_id, user_id, user_id)
        )
        row = await cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    async def assert_parent_writable(
        self, parent_id: int, user_id: int
    ) -> Optional[MonitorDTO]:
        parent = await self.get_monitor_by_id(parent_id, user_id=user_id)
        if parent is None:
            raise ValueError(
                "Родительский монитор не найден или принадлежит " "другому пользователю"
            )
        return parent

    async def set_monitor_parent(
        self, monitor_id: int, parent_id: Optional[int], user_id: int
    ) -> bool:
        # Валидация под тем же замком, что и запись: иначе две встречные
        # ссылки A→B и B→A проходят проверки друг друга и замыкают цикл.
        async with self._write_lock:
            if parent_id is not None:
                await self._validate_parent_link(monitor_id, parent_id, user_id)
            now = _now_iso()
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE monitors SET parent_id = ?, updated_at = ? "
                    "WHERE id = ? AND (user_id = ? OR workspace_id = ?) "
                    "AND deleted_at IS NULL",
                    (parent_id, now, monitor_id, user_id, user_id),
                )
                await db.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def _validate_parent_link(
        self, monitor_id: int, parent_id: int, user_id: int
    ) -> None:
        if parent_id == monitor_id:
            raise ValueError("Монитор не может быть сам себе родителем")
        await self.assert_parent_writable(parent_id, user_id)
        chain = await self.get_monitor_ancestors(parent_id)
        if any(node.id == monitor_id for node in chain):
            raise ValueError("Такая связь замкнула бы цикл в дереве мониторов")
        height = await self._subtree_depth(monitor_id, user_id)
        if len(chain) + 1 + height > MAX_TREE_DEPTH:
            raise ValueError(f"Цепочка длиннее {MAX_TREE_DEPTH} мониторов")

    async def set_maintenance_window(
        self, monitor_id: int, user_id: int, until: Optional[str]
    ) -> int:
        subtree = await self.get_monitor_subtree(monitor_id, user_id)
        if not subtree:
            return 0
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    "UPDATE monitors SET maintenance_until = ?, updated_at = ? "
                    "WHERE id = ? AND (user_id = ? OR workspace_id = ?) "
                    "AND deleted_at IS NULL",
                    (until, now, monitor_id, user_id, user_id),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise
        return len(subtree)

    async def get_active_maintenance_until(
        self, monitor_id: int, user_id: int
    ) -> Optional[str]:
        """Окно монитора или любого предка: потомок наследует простой родителя."""
        node = await self.get_monitor_by_id(monitor_id, user_id=user_id)
        if node is None:
            return None
        active = []
        for item in [node, *await self.get_monitor_ancestors(monitor_id)]:
            until = _parse_future_iso(item.maintenance_until)
            if until is not None:
                active.append(until)
        return max(active).isoformat() if active else None

    async def find_root_cause(self, monitor_id: int) -> Optional[MonitorDTO]:
        """Верхний упавший предок: падение ребёнка — симптом, а не новый инцидент."""
        blocked_by: Optional[MonitorDTO] = None
        for ancestor in await self.get_monitor_ancestors(monitor_id):
            if ancestor.enabled and ancestor.status == "failed":
                blocked_by = ancestor
        return blocked_by

    async def count_user_monitors(self, user_id: int) -> int:
        cur = await self._db().execute(
            "SELECT COUNT(*) FROM monitors "
            "WHERE (user_id = ? OR workspace_id = ?) AND deleted_at IS NULL",
            (user_id, user_id),
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def clear_pending_alert(
        self, monitor_id: int, user_id: int, expected: str
    ) -> bool:
        """Снять сигнал только если не отправлен до сих пор тот же самый.

        Compare-and-clear нужен потому, что между сборкой уведомления и его
        отправкой новая проверка успевает выставить уже другой pending_alert;
        слепой NULL перечеркнул бы ещё не отправленный сигнал.
        """
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE monitors SET pending_alert = NULL, updated_at = ? "
                    "WHERE id = ? AND (user_id = ? OR workspace_id = ?) "
                    "AND pending_alert = ?",
                    (now, monitor_id, user_id, user_id, expected),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise
        return cur.rowcount > 0

    async def set_monitor_cascade_pending(
        self, monitor_id: int, user_id: int, value: bool
    ) -> bool:
        """Флаг «детьми ещё надо заняться»: переживает рестарт процесса."""
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "UPDATE monitors SET cascade_pending = ?, updated_at = ? "
                    "WHERE id = ? AND (user_id = ? OR workspace_id = ?) "
                    "AND deleted_at IS NULL",
                    (int(value), now, monitor_id, user_id, user_id),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise
        return cur.rowcount > 0

    async def record_probe_outcome(
        self,
        monitor_id: int,
        ok: bool,
        log_dto: ExecutionLogDTO,
        alert_state: Optional[ProbeAlertState] = None,
    ) -> None:
        # Строку монитора пишем сразу: атрибуция первопричины и окно
        # maintenance читают статус, и задержка батча сделала бы упавший
        # предок «живым» на время накопления очереди.
        await self._apply_monitor_state(
            monitor_id, ok, alert_state, log_dto.executed_at or _now_iso()
        )
        try:
            await asyncio.wait_for(
                self._batch_queue.put((monitor_id, log_dto)),
                QUEUE_PUT_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            logger.error(
                "Probe outcome queue saturated; log row for monitor %s dropped",
                monitor_id,
            )

    async def get_monitor_logs(
        self, monitor_id: int, user_id: int, limit: int = 20
    ) -> List[ExecutionLogDTO]:
        await self.flush_batch_queue()
        cur = await self._db().execute(
            "SELECT e.* FROM execution_logs e "
            "JOIN monitors m ON m.id = e.monitor_id "
            "WHERE e.monitor_id = ? "
            "AND (m.user_id = ? OR m.workspace_id = ?) "
            "AND m.deleted_at IS NULL "
            "ORDER BY e.id DESC LIMIT ?",
            (monitor_id, user_id, user_id, limit),
        )
        return [
            ExecutionLogDTO(
                id=r["id"],
                monitor_id=r["monitor_id"],
                result_status=r["result_status"],
                latency_ms=float(r["latency_ms"]),
                details=r["details"] or "",
                status_code=r["status_code"],
                ssl_days_left=r["ssl_days_left"],
                executed_at=r["executed_at"],
                suppressed=bool(r["suppressed"]),
                root_monitor_id=r["root_monitor_id"],
            )
            for r in await cur.fetchall()
        ]

    def _tally_monitors(self, monitors: List[MonitorDTO]) -> Dict[str, int]:
        counts = {"total": len(monitors), "up": 0, "down": 0, "pending": 0}
        for mon in monitors:
            if mon.status == "completed":
                counts["up"] += 1
            elif mon.status == "failed":
                counts["down"] += 1
            else:
                counts["pending"] += 1
        return counts

    async def get_user_stats(self, user_id: int) -> Dict[str, Any]:
        await self.flush_batch_queue()
        monitors = await self.get_user_monitors(user_id, limit=500)
        stats: Dict[str, Any] = dict(self._tally_monitors(monitors))
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        cur = await self._db().execute(
            """
            SELECT e.result_status, e.latency_ms, e.suppressed
            FROM execution_logs e
            JOIN monitors m ON m.id = e.monitor_id
            WHERE (m.user_id = ? OR m.workspace_id = ?)
              AND m.deleted_at IS NULL AND e.executed_at >= ?
            """,
            (user_id, user_id, since),
        )
        rows = await cur.fetchall()
        total_24h = len(rows)
        ok_24h = sum(1 for r in rows if r["result_status"] == "success")
        stats["checks_24h"] = total_24h
        stats["sla_24h"] = (
            round((ok_24h / total_24h) * 100.0, 2) if total_24h else 100.0
        )
        stats["p95_ms"] = _compute_p95([float(r["latency_ms"]) for r in rows])
        stats["suppressed_24h"] = sum(1 for r in rows if r["suppressed"])
        return stats

    async def _find_open_by_fp(
        self, db: aiosqlite.Connection, workspace_id: int, fp: str
    ) -> Optional[aiosqlite.Row]:
        if not fp:
            return None
        cur = await db.execute(
            "SELECT * FROM incidents WHERE workspace_id = ? "
            "AND external_fingerprint = ? "
            "AND status IN ('open','acknowledged') LIMIT 1",
            (workspace_id, fp),
        )
        return await cur.fetchone()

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
    ) -> Tuple[IncidentDTO, bool]:
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                existing = await self._find_open_by_fp(
                    db, workspace_id, external_fingerprint
                )
                if existing:
                    await db.execute(
                        "UPDATE incidents SET details = ?, updated_at = ? "
                        "WHERE id = ?",
                        (details, now, existing["id"]),
                    )
                    await db.execute("COMMIT")
                    inc = _row_to_incident(existing)
                    inc.details, inc.updated_at = details, now
                    return inc, False
                cur = await db.execute(
                    """
                    INSERT INTO incidents (
                        workspace_id, user_id, monitor_id, title, source,
                        status, severity, external_fingerprint, details,
                        opened_at, updated_at
                    ) VALUES (?,?,?,?,?,'open',?,?,?,?,?)
                    """,
                    (
                        workspace_id,
                        user_id,
                        monitor_id,
                        title,
                        source,
                        severity,
                        external_fingerprint,
                        details,
                        now,
                        now,
                    ),
                )
                inc_id = int(cur.lastrowid)
                await db.execute("COMMIT")
                return (
                    IncidentDTO(
                        id=inc_id,
                        workspace_id=workspace_id,
                        user_id=user_id,
                        monitor_id=monitor_id,
                        title=title,
                        source=source,
                        status="open",
                        severity=severity,
                        external_fingerprint=external_fingerprint,
                        details=details,
                        opened_at=now,
                        updated_at=now,
                    ),
                    True,
                )
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def resolve_incident_by_fingerprint(
        self, workspace_id: int, external_fingerprint: str
    ) -> Optional[IncidentDTO]:
        if not external_fingerprint:
            return None
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                row = await self._find_open_by_fp(
                    db, workspace_id, external_fingerprint
                )
                if row is None:
                    await db.execute("COMMIT")
                    return None
                await db.execute(
                    "UPDATE incidents SET status = 'resolved', "
                    "resolved_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, row["id"]),
                )
                await db.execute("COMMIT")
                inc = _row_to_incident(row)
                inc.status, inc.resolved_at, inc.updated_at = (
                    "resolved",
                    now,
                    now,
                )
                return inc
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def list_incidents(
        self, user_id: int, *, only_active: bool = True, limit: int = 50
    ) -> List[IncidentDTO]:
        sql = "SELECT * FROM incidents WHERE (user_id = ? OR workspace_id = ?)"
        if only_active:
            sql += " AND status IN ('open','acknowledged')"
        sql += " ORDER BY id DESC LIMIT ?"
        cur = await self._db().execute(sql, (user_id, user_id, limit))
        return [_row_to_incident(r) for r in await cur.fetchall()]

    async def get_incident_by_id(
        self, incident_id: int, user_id: int
    ) -> Optional[IncidentDTO]:
        cur = await self._db().execute(
            "SELECT * FROM incidents WHERE id = ? "
            "AND (user_id = ? OR workspace_id = ?)",
            (incident_id, user_id, user_id),
        )
        row = await cur.fetchone()
        return _row_to_incident(row) if row else None

    async def ack_incident(
        self, incident_id: int, user_id: int
    ) -> Optional[IncidentDTO]:
        return await self._set_incident_state(
            incident_id, user_id, status="acknowledged"
        )

    async def silence_incident(
        self, incident_id: int, user_id: int, minutes: int
    ) -> Optional[IncidentDTO]:
        until = (
            datetime.now(timezone.utc) + timedelta(minutes=max(1, minutes))
        ).isoformat()
        return await self._set_incident_state(
            incident_id, user_id, silenced_until=until
        )

    async def resolve_incident(
        self, incident_id: int, user_id: int
    ) -> Optional[IncidentDTO]:
        return await self._set_incident_state(
            incident_id, user_id, status="resolved", resolved_at=_now_iso()
        )

    async def _set_incident_state(
        self,
        incident_id: int,
        user_id: int,
        *,
        status: Optional[str] = None,
        silenced_until: Optional[str] = None,
        resolved_at: Optional[str] = None,
    ) -> Optional[IncidentDTO]:
        sets, vals = ["updated_at = ?"], [_now_iso()]
        for col, val in (
            ("status", status),
            ("silenced_until", silenced_until),
            ("resolved_at", resolved_at),
        ):
            if val is not None:
                sets.append(f"{col} = ?")
                vals.append(val)
        vals.extend([incident_id, user_id, user_id])
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    f"UPDATE incidents SET {', '.join(sets)} "
                    "WHERE id = ? AND (user_id = ? OR workspace_id = ?)",
                    tuple(vals),
                )
                await db.execute("COMMIT")
                if cur.rowcount == 0:
                    return None
            except Exception:
                await db.execute("ROLLBACK")
                raise
        return await self.get_incident_by_id(incident_id, user_id)

    async def list_unacknowledged_for_escalation(
        self, cutoff_iso: str
    ) -> List[IncidentDTO]:
        now = _now_iso()
        cur = await self._db().execute(
            """
            SELECT * FROM incidents
            WHERE status = 'open'
              AND updated_at <= ?
              AND (silenced_until IS NULL OR silenced_until <= ?)
              AND escalation_count < 5
            """,
            (cutoff_iso, now),
        )
        return [_row_to_incident(r) for r in await cur.fetchall()]

    async def bump_incident_escalation(self, incident_id: int) -> None:
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    "UPDATE incidents SET escalation_count = escalation_count + 1, "
                    "updated_at = ? WHERE id = ?",
                    (_now_iso(), incident_id),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def create_heartbeat(self, hb: HeartbeatDTO) -> int:
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    """
                    INSERT INTO heartbeats (
                        workspace_id, user_id, name, token,
                        expected_interval_sec, grace_sec, status, enabled,
                        created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        hb.workspace_id,
                        hb.user_id,
                        hb.name,
                        hb.token,
                        hb.expected_interval_sec,
                        hb.grace_sec,
                        hb.status,
                        int(hb.enabled),
                        now,
                    ),
                )
                await db.execute("COMMIT")
                return int(cur.lastrowid)
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def list_heartbeats(self, user_id: int) -> List[HeartbeatDTO]:
        cur = await self._db().execute(
            "SELECT * FROM heartbeats WHERE user_id = ? OR workspace_id = ? "
            "ORDER BY id DESC",
            (user_id, user_id),
        )
        return [_row_to_heartbeat(r) for r in await cur.fetchall()]

    async def delete_heartbeat(self, heartbeat_id: int, user_id: int) -> bool:
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "DELETE FROM heartbeats WHERE id = ? "
                    "AND (user_id = ? OR workspace_id = ?)",
                    (heartbeat_id, user_id, user_id),
                )
                await db.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def ping_heartbeat(self, token: str) -> Optional[HeartbeatDTO]:
        now = _now_iso()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "SELECT * FROM heartbeats WHERE token = ? LIMIT 1",
                    (token,),
                )
                row = await cur.fetchone()
                if row is None:
                    await db.execute("COMMIT")
                    return None
                await db.execute(
                    "UPDATE heartbeats SET status = 'ok', last_ping_at = ? "
                    "WHERE id = ?",
                    (now, row["id"]),
                )
                await db.execute("COMMIT")
                hb = _row_to_heartbeat(row)
                hb.status, hb.last_ping_at = "ok", now
                return hb
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def get_overdue_heartbeats(self) -> List[HeartbeatDTO]:
        cur = await self._db().execute(
            "SELECT * FROM heartbeats WHERE enabled = 1 AND status != 'overdue'"
        )
        now = datetime.now(timezone.utc)
        overdue: List[HeartbeatDTO] = []
        for row in await cur.fetchall():
            hb = _row_to_heartbeat(row)
            ref = hb.last_ping_at or hb.created_at
            if not ref:
                continue
            elapsed = (now - datetime.fromisoformat(ref)).total_seconds()
            if elapsed > hb.expected_interval_sec + hb.grace_sec:
                overdue.append(hb)
        return overdue

    async def mark_heartbeat_overdue(self, heartbeat_id: int) -> None:
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    "UPDATE heartbeats SET status = 'overdue' WHERE id = ?",
                    (heartbeat_id,),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def add_audit_log(self, entry: AuditLogDTO) -> None:
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """
                    INSERT INTO audit_logs (
                        workspace_id, actor_id, interface, action,
                        target_type, target_id, details, created_at
                    ) VALUES (?,?,?,?,?,?,?,?)
                    """,
                    (
                        entry.workspace_id,
                        entry.actor_id,
                        entry.interface,
                        entry.action,
                        entry.target_type,
                        entry.target_id,
                        entry.details,
                        entry.created_at or _now_iso(),
                    ),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def compact_hourly_rollups(self) -> Tuple[int, int]:
        await self.flush_batch_queue()
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute("""
                    SELECT monitor_id, substr(executed_at, 1, 13) AS bucket,
                           COUNT(*) AS total,
                           SUM(CASE WHEN result_status='success'
                               THEN 1 ELSE 0 END) AS ok_cnt,
                           AVG(latency_ms) AS avg_ms,
                           MAX(latency_ms) AS max_ms
                    FROM execution_logs
                    WHERE rolled_up = 0
                    GROUP BY monitor_id, bucket
                    """)
                rows = await cur.fetchall()
                for r in rows:
                    await db.execute(
                        """
                        INSERT INTO probe_rollups_1h (
                            monitor_id, hour_bucket, total_checks, ok_checks,
                            avg_latency_ms, max_latency_ms
                        ) VALUES (?,?,?,?,?,?)
                        ON CONFLICT(monitor_id, hour_bucket) DO UPDATE SET
                            avg_latency_ms = (
                                (probe_rollups_1h.avg_latency_ms
                                    * probe_rollups_1h.total_checks)
                                + (excluded.avg_latency_ms * excluded.total_checks)
                            ) / MAX(1, probe_rollups_1h.total_checks
                                    + excluded.total_checks),
                            total_checks = probe_rollups_1h.total_checks
                                + excluded.total_checks,
                            ok_checks = probe_rollups_1h.ok_checks
                                + excluded.ok_checks,
                            max_latency_ms = MAX(
                                probe_rollups_1h.max_latency_ms,
                                excluded.max_latency_ms
                            )
                        """,
                        (
                            r["monitor_id"],
                            r["bucket"],
                            r["total"],
                            r["ok_cnt"],
                            round(float(r["avg_ms"] or 0.0), 2),
                            round(float(r["max_ms"] or 0.0), 2),
                        ),
                    )
                await db.execute(
                    "UPDATE execution_logs SET rolled_up = 1 WHERE rolled_up = 0"
                )
                await db.execute("COMMIT")
                return len(rows), 0
            except Exception:
                await db.execute("ROLLBACK")
                raise

    async def prune_old_data(self, log_days: int, rollup_days: int) -> Tuple[int, int]:
        log_cut = (datetime.now(timezone.utc) - timedelta(days=log_days)).isoformat()
        roll_cut = (
            datetime.now(timezone.utc) - timedelta(days=rollup_days)
        ).isoformat()[:13]
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                c1 = await db.execute(
                    "DELETE FROM execution_logs WHERE executed_at < ?",
                    (log_cut,),
                )
                c2 = await db.execute(
                    "DELETE FROM probe_rollups_1h WHERE hour_bucket < ?",
                    (roll_cut,),
                )
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise
        await self._db().execute("PRAGMA incremental_vacuum(64)")
        return int(c1.rowcount), int(c2.rowcount)

    async def reencrypt_all_secrets(self, secret_box: SecretBox) -> int:
        rotated = 0
        async with self._write_lock:
            db = self._db()
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "SELECT id, headers_encrypted FROM monitors "
                    "WHERE headers_encrypted != ''"
                )
                for row in await cur.fetchall():
                    tok = str(row["headers_encrypted"])
                    if secret_box.needs_rotation(tok):
                        new_tok = secret_box.reencrypt(tok)
                        await db.execute(
                            "UPDATE monitors SET headers_encrypted = ?, "
                            "updated_at = ? WHERE id = ?",
                            (new_tok, _now_iso(), row["id"]),
                        )
                        rotated += 1
                await db.execute("COMMIT")
            except Exception:
                await db.execute("ROLLBACK")
                raise
        return rotated

    async def backup_to(self, dest_path: str) -> None:
        await self.flush_batch_queue()
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp", delete=False
        ) as handle:
            temp_path = Path(handle.name)
        temp_path.unlink()
        try:
            escaped = str(temp_path).replace("'", "''")
            async with self._write_lock:
                await self._db().execute(f"VACUUM INTO '{escaped}'")
                temp_path.replace(dest)
        finally:
            temp_path.unlink(missing_ok=True)
