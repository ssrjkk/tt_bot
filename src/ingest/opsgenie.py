import json
import secrets
from typing import Dict

from src.core.models import HeartbeatDTO, MonitorDTO
from src.core.ssrf import normalize_endpoint
from src.storage.protocol import StorageRepository

_UNIT_MULT = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}


async def import_opsgenie_json(
    repo: StorageRepository, user_id: int, raw_json: str
) -> Dict[str, int]:
    doc = json.loads(raw_json)
    if not isinstance(doc, dict):
        raise ValueError("Opsgenie export должен быть JSON-объектом")

    hb_count = 0
    for item in doc.get("heartbeats", []):
        if not isinstance(item, dict) or not str(item.get("name", "")).strip():
            continue
        unit = str(item.get("intervalUnit", "minutes")).lower()
        interval_sec = max(60, int(item.get("interval", 10)) * _UNIT_MULT.get(unit, 60))
        await repo.create_heartbeat(
            HeartbeatDTO(
                id=None,
                workspace_id=user_id,
                user_id=user_id,
                name=str(item["name"]).strip(),
                token=secrets.token_urlsafe(18),
                expected_interval_sec=interval_sec,
                enabled=bool(item.get("enabled", True)),
            )
        )
        hb_count += 1

    mon_count = 0
    for item in doc.get("monitors", []):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url", "")).strip()
        title = str(item.get("name", "")).strip()
        if not url or not title:
            continue
        await repo.create_monitor(
            MonitorDTO(
                id=None,
                user_id=user_id,
                workspace_id=user_id,
                title=title,
                category="opsgenie",
                target_endpoint=normalize_endpoint(url),
                check_interval_sec=max(60, int(item.get("interval_sec", 60))),
            )
        )
        mon_count += 1

    return {"monitors": mon_count, "heartbeats": hb_count}
