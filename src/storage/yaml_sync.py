import os
import re
from pathlib import Path
from typing import Any, Dict, List

import yaml

from src.core.models import MonitorDTO
from src.core.ssrf import normalize_endpoint
from src.storage.protocol import StorageRepository

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env_vars(raw: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        val = os.getenv(name)
        if val is not None and val != "":
            return val
        if default is not None:
            return default
        raise ValueError(f"Переменная окружения {name} не задана")

    return _ENV_VAR_RE.sub(_sub, raw)


def load_monitors_yaml(path: str) -> List[Dict[str, Any]]:
    expanded = expand_env_vars(Path(path).read_text(encoding="utf-8"))
    doc = yaml.safe_load(expanded) or {}
    if not isinstance(doc, dict):
        raise ValueError("monitors.yaml должен быть YAML-объектом")
    items = doc.get("monitors", [])
    if not isinstance(items, list):
        raise ValueError("Поле monitors должно быть списком")
    validated: List[Dict[str, Any]] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"Элемент monitors[{idx}] должен быть объектом")
        title = str(entry.get("title", "")).strip()
        endpoint = normalize_endpoint(str(entry.get("endpoint", "")))
        if not title:
            raise ValueError(f"monitors[{idx}] требует title")
        validated.append(
            {
                "title": title,
                "endpoint": endpoint,
                "category": str(entry.get("category", "gitops")),
                "interval_sec": max(0, int(entry.get("interval_sec", 60))),
                "expected_status": int(entry.get("expected_status", 200)),
                "expected_text": str(entry.get("expected_text", "")),
                "ssl_min_days": max(1, int(entry.get("ssl_min_days", 14))),
                "verify_ssl": bool(entry.get("verify_ssl", True)),
                "is_public": bool(entry.get("is_public", False)),
                "alert_threshold": max(1, int(entry.get("alert_threshold", 2))),
            }
        )
    return validated


async def sync_yaml_monitors(
    repo: StorageRepository, user_id: int, yaml_path: str
) -> Dict[str, int]:
    specs = load_monitors_yaml(yaml_path)
    existing = await repo.get_user_monitors(user_id, limit=1000)
    by_title = {m.title: m for m in existing}
    created, updated, skipped_ui = 0, 0, 0

    for spec in specs:
        cur = by_title.get(spec["title"])
        if cur is None:
            await repo.create_monitor(
                MonitorDTO(
                    id=None,
                    user_id=user_id,
                    workspace_id=user_id,
                    title=spec["title"],
                    category=spec["category"],
                    target_endpoint=spec["endpoint"],
                    check_interval_sec=spec["interval_sec"],
                    expected_status=spec["expected_status"],
                    expected_text=spec["expected_text"],
                    ssl_min_days=spec["ssl_min_days"],
                    verify_ssl=spec["verify_ssl"],
                    is_public=spec["is_public"],
                    managed_by="yaml",
                    alert_threshold=spec["alert_threshold"],
                )
            )
            created += 1
        elif cur.managed_by != "yaml":
            skipped_ui += 1
        elif cur.id is not None:
            await repo.update_monitor_fields(
                cur.id,
                user_id,
                target_endpoint=spec["endpoint"],
                category=spec["category"],
                check_interval_sec=spec["interval_sec"],
                expected_status=spec["expected_status"],
                expected_text=spec["expected_text"],
                ssl_min_days=spec["ssl_min_days"],
                verify_ssl=spec["verify_ssl"],
                is_public=spec["is_public"],
                alert_threshold=spec["alert_threshold"],
            )
            updated += 1

    return {"created": created, "updated": updated, "skipped_ui": skipped_ui}
