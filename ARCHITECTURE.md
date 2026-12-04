# Architecture (v3.0 — Modular Control Plane)

Один Python/asyncio процесс объединяет доменное ядро и 4 транспортных адаптера:
- `src/core/`: `config.py`, `models.py`, `ssrf.py`, `crypto.py`, `ai_triage.py`, `incident_engine.py`, `scheduler.py`
- `src/probes/`: `contract.py`, `engine.py`
- `src/storage/`: `protocol.py` (`StorageRepository`), `sqlite_repo.py`, `yaml_sync.py`
- `src/ingest/`: `webhooks.py`, `opsgenie.py`
- `src/interfaces/`: `telegram/` (4 роутера + keyboards + formatters + middlewares + states), `web/` (`server.py`, `auth.py`, `miniapp.html`), `mcp/` (`server.py`), `cli.py`
- `src/main.py`: единая точка входа + авто-синк `MONITORS_YAML_PATH` + graceful `SIGTERM` drain.
