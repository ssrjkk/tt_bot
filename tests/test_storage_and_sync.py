import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from src.core.crypto import SecretBox, encode_headers_map, generate_master_key
from src.core.models import ExecutionLogDTO, HeartbeatDTO, MonitorDTO, UserDTO
from src.ingest.opsgenie import import_opsgenie_json
from src.storage.sqlite_repo import SQLiteRepository
from src.storage.yaml_sync import sync_yaml_monitors


@pytest.mark.asyncio
async def test_sqlite_batch_rollups_backup_and_rotation(repo, tmp_path):
    await repo.upsert_user(UserDTO(42, "ssrjkk", "Sergey"))
    k1, k2 = generate_master_key(), generate_master_key()
    b1 = SecretBox(f"k1:{k1}")
    mid = await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=42,
            title="Core API",
            category="backend",
            target_endpoint="https://api.example.com",
            headers_encrypted=encode_headers_map({"X-Key": "1"}, b1),
            is_public=True,
        )
    )
    for idx in range(60):
        await repo.record_probe_outcome(
            mid,
            idx % 2 == 0,
            ExecutionLogDTO(
                id=None,
                monitor_id=mid,
                result_status="success" if idx % 2 == 0 else "failed",
                latency_ms=10.0 + idx,
                details="ok",
                status_code=200,
            ),
        )
    assert len(await repo.get_monitor_logs(mid, user_id=42, limit=100)) == 60
    assert await repo.get_monitor_logs(mid, user_id=999, limit=100) == []
    upserted, _ = await repo.compact_hourly_rollups()
    assert upserted == 1
    assert await repo.compact_hourly_rollups() == (0, 0)
    cur = await repo._db().execute(
        "SELECT total_checks FROM probe_rollups_1h WHERE monitor_id = ?",
        (mid,),
    )
    assert (await cur.fetchone())[0] == 60

    b2 = SecretBox(f"k2:{k2},k1:{k1}")
    assert await repo.reencrypt_all_secrets(b2) == 1
    assert await repo.reencrypt_all_secrets(b2) == 0

    bak = tmp_path / "backup.db"
    await repo.backup_to(str(bak))
    assert bak.exists()
    assert len(await repo.get_public_monitors()) == 1
    assert await repo.get_monitor_by_id(mid, user_id=999) is None
    assert await repo.soft_delete_monitor(mid, user_id=999) is False
    assert await repo.soft_delete_monitor(mid, user_id=42) is True


@pytest.mark.asyncio
async def test_legacy_v2_migration(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT,
            category TEXT, target_endpoint TEXT, priority INTEGER,
            status TEXT, check_interval_sec INTEGER, enabled INTEGER
        )
        """)
    conn.execute(
        "INSERT INTO tasks VALUES (1, 7, 'OldSvc', 'web', "
        "'https://old.test', 2, 'completed', 60, 1)"
    )
    conn.commit()
    conn.close()

    repo = SQLiteRepository(str(db_path))
    await repo.init_db()
    try:
        mon = await repo.get_monitor_by_id(1, user_id=7)
        assert mon is not None and mon.title == "OldSvc"
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_yaml_sync_managed_by_and_opsgenie(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("API_HOST", "sync.example.com")
    yml = tmp_path / "monitors.yaml"
    yml.write_text(
        "monitors:\n"
        "  - title: GitOpsSvc\n"
        "    endpoint: https://${API_HOST}/health\n"
        "  - title: ManualSvc\n"
        "    endpoint: https://override.example.com\n",
        encoding="utf-8",
    )
    await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=10,
            title="ManualSvc",
            category="ui",
            target_endpoint="https://manual.example.com",
            managed_by="ui",
        )
    )
    assert await sync_yaml_monitors(repo, 10, str(yml)) == {
        "created": 1,
        "updated": 0,
        "skipped_ui": 1,
    }
    assert await sync_yaml_monitors(repo, 10, str(yml)) == {
        "created": 0,
        "updated": 1,
        "skipped_ui": 1,
    }

    ops = await import_opsgenie_json(
        repo,
        10,
        json.dumps(
            {
                "heartbeats": [
                    {"name": "Cron", "interval": 1, "intervalUnit": "hours"}
                ],
                "monitors": [{"name": "API", "url": "https://a.test"}],
            }
        ),
    )
    assert ops == {"monitors": 1, "heartbeats": 1}
    assert (
        await repo.create_heartbeat(
            HeartbeatDTO(None, 10, 10, "HB", "tok123", expected_interval_sec=60)
        )
        > 0
    )
    assert (await repo.ping_heartbeat("tok123")).status == "ok"


@pytest.mark.asyncio
async def test_escalation_spacing(repo):
    inc, created = await repo.upsert_open_incident(
        workspace_id=1,
        user_id=1,
        title="Down",
        source="probe",
        severity="P1",
        monitor_id=None,
        external_fingerprint="fp:esc",
        details="503",
    )
    assert created is True
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await repo._db().execute(
        "UPDATE incidents SET updated_at = ? WHERE id = ?", (past, inc.id)
    )
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    assert len(await repo.list_unacknowledged_for_escalation(cutoff)) == 1
    await repo.bump_incident_escalation(inc.id)
    assert len(await repo.list_unacknowledged_for_escalation(cutoff)) == 0
