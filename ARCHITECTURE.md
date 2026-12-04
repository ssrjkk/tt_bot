# Architecture (v3.0 — Modular Control Plane)

Один Python/asyncio процесс объединяет доменное ядро и 4 транспортных адаптера:
- `src/core/`: `config.py`, `models.py`, `ssrf.py`, `crypto.py`, `ai_triage.py`, `incident_engine.py`, `scheduler.py`
- `src/probes/`: `contract.py`, `engine.py`
- `src/storage/`: `protocol.py` (`StorageRepository`), `sqlite_repo.py`, `yaml_sync.py`
- `src/ingest/`: `webhooks.py`, `opsgenie.py`
- `src/interfaces/`: `telegram/` (4 роутера + keyboards + formatters + middlewares + states), `web/` (`server.py`, `auth.py`, `miniapp.html`), `mcp/` (`server.py`), `cli.py`
- `src/main.py`: единая точка входа + авто-синк `MONITORS_YAML_PATH` + graceful `SIGTERM` drain.
- Контроль доступа в `src/interfaces/telegram/middlewares.py`: `AllowlistMiddleware`
  закрывает вход fail-closed — пустой `ALLOWED_USER_IDS` отклоняет каждое сообщение и
  callback до роутеров, открытый режим только по явному `ALLOW_ALL_USERS=1`. Поэтому
  `ALLOW_PRIVATE_ENDPOINTS=true` не запускается с открытым ботом (`src/core/config.py`).
  Порядок в `src/main.py`: allowlist на `message` и `callback_query`, затем `ThrottleMiddleware`.
