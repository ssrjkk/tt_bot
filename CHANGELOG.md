# Changelog

Все заметные изменения проекта. Формат — [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Added
- **Fail-closed allowlist для Telegram.** `AllowlistMiddleware`
  (`src/interfaces/telegram/middlewares.py`) зарегистрирован на `message` и
  `callback_query` до троттлинга: пустой `ALLOWED_USER_IDS` отклоняет каждое сообщение
  и callback, событие без `from_user` тоже, и при старте пишется предупреждение.
  Открытый режим включается только явным `ALLOW_ALL_USERS=1`, которое перекрывает
  непустой список и попадает в лог.
- `ALLOW_PRIVATE_ENDPOINTS=true` отказывает в старте, если `ALLOWED_USER_IDS` пуст или
  `ALLOW_ALL_USERS` выставлен — опрос intranet недоступен открытому боту.
- `tests/test_telegram_middlewares.py` проверяет доступ на реальных объектах aiogram
  (`Message`, `CallbackQuery`, `Dispatcher.feed_update`); подменён только сетевой
  транспорт, поэтому проверяемый код выполняется без заглушек.

## [3.0.0] — 2026-11-23

### Added
- Полная модульная архитектура (`src/core/`, `src/probes/`, `src/storage/`, `src/ingest/`, `src/interfaces/`).
- `SQLiteRepository` (`isolation_level=None` + `BEGIN IMMEDIATE`, Single-Writer Batch Queue, взвешенные `probe_rollups_1h` с `MAX(1, ...)`, `PRAGMA incremental_vacuum`, `VACUUM INTO`, soft-delete, `audit_logs`, `workspace_members`, миграция v1/v2 `tasks -> monitors`).
- `MonitorScheduler` (`asyncio.Semaphore(30)`, RAM `_in_flight`, джиттер, overdue heartbeats, эскалации по `updated_at <= cutoff`).
- `ProbeEngine`: многохоповые редиректы (до 5) со срезом `Authorization`/`Cookie` на cross-origin и `POST -> GET`, одноконнектный TLS, `verify_ssl`, JSON-контракты, TCP multi-IP fallback и Web3 JSON-RPC (`rpc://`).
- `SecretBox` Key Ring (AES-256-GCM с ротацией `kid` и `reencrypt-secrets`), `/header` с автоудалением сообщения и запретом smuggling, `redact_url()`.
- `WebControlPlane`: `/healthz`, `/metrics`, `/status` (только `is_public=1`), `/ping/{token}`, fail-closed вебхуки Alertmanager/GitHub/cppload + `ReplayGuard`, `/miniapp` (`initData` HMAC-SHA256), CSP + `nosniff` + `Cache-Control: no-store` + rate-limit + `client_max_size=1MB`.
- Нативный MCP Streamable HTTP (`2026-07-28`) на `/mcp`: `Origin` 403 до парсинга JSON, `GET /mcp -> 405`, `sanitize_session_id` (CR/LF до `.strip()`), `notifications/* -> 202`, owner-bound токен.
- `AITriageService` (BYOK + кеш + OWASP LLM01), GitOps `monitors.yaml` (`${VAR:-default}` + `managed_by`), импортёр Opsgenie, `deploy/coolify-compose.yml`, `deploy/railway.toml`, `.github/workflows/release.yml`, `server.json`.

## [2.3.0] — 2026-11-22

### Added
- **Telegram Bot Ops UI/UX**:
  - ASCII-спарклайн задержки (`▁▂▃▄▅▆▇█`) и шкала SLA (`█████████░`) в карточке монитора и в `/stats`.
  - Команда `/expect ID строка|-` для настройки проверки подстроки в HTTP-ответе прямо из чата (с IDOR-защитой и отображением в карточке).
  - Режим обслуживания прямо в списке мониторов: `⏸ Пауза всех` (`menu:pause_all`) и `▶️ Запустить всех` (`menu:resume_all`).
- **Жёсткий UI/UX сайта-блокнота (`docs/index.html`, `docs/showcase/index.html`, `docs/og-card.png`)**:
  - Верхняя телеметрическая линейка (`SYS: NOMINAL/DEGRADED`, счётчик узлов, SLA, режим, кнопка `? HOTKEYS`).
  - Анимированная SVG-шина данных под 5 узлами архитектуры + быстрые клавиши `1–5` для инспекции узлов и `?` для шпаргалки горячих клавиш.
  - Фильтры чек-листа (`ALL / UP / DOWN / HTTPS / TCP`) и кнопка реального скачивания **sanitized CSV** прямо с главной страницы.
  - В витрине: полная поддержка `/expect`, `Пауза всех / Запустить всех`, спарклайн задержки, шкала SLA и фильтрация по уровню (`ALL / INFO / WARN / ERROR`) + копирование в **JSON Logs**.

## [2.2.0] — 2026-11-22

### Added
- **Telegram UX v2.2**: живая сводка (`UP / DOWN / SLA 24ч`) прямо в главном меню, per-monitor SLA 24ч и P95 в карточке монитора, кнопка **`🔔 Порог 1..3`** (`task:thr`), кнопка **`🔁 Перепроверить упавшие`** (`menu:run_failed`) в `/incidents`, индикация шагов FSM (`Шаг 1/5 .. 5/5`) и умный `fallback_message` без тупиков (сырой URL в чате сразу предлагает готовую команду `/add`).
- **Жёсткий инженерный UI/UX сайта-блокнота (`docs/index.html`, `docs/showcase/index.html`, `docs/og-card.png`)**:
  - Командная палитра **`⌘K` / `Ctrl+K`** и тактильные тосты на обеих страницах.
  - Физические индекс-закладки справа, нумерация строк на полях, жёсткие `2px` контуры и `tabular-nums`.
  - Кликабельная диагностика каждой строки чек-листа (10-слотовая шкала, статус SSRF/TLS, ручной сбой/восстановление узла) и график latency с линией SLA `100 мс` и P50/P95.
  - В витрине: чат-фид с исходящими сообщениями, модалка `show_alert=True` для теста **IDOR-атаки (`user_id=9999`)**, 3-вкладочный инспектор (**Execution Trace** / **SQLite WAL** / **JSON Logs**) и сравнительная таблица `v1.0 → v2.2`.
- **`AGENT_PROMPT.md`** — готовый промпт для кодинг-агента в пару к `AGENT_UPDATE_INSTRUCTIONS.md`.

## [2.1.0] — 2026-11-22
- Проверка срока SSL/TLS-сертификатов и подстроки тела ответа, anti-rebinding `_SafeResolver`, `ThrottleMiddleware`, `/add`, `/incidents`, `🔄 Проверить все`, визуальная шкала `🟩🟩🟥🟩🟩`, JSON-логи и режим Блокнот ↔ Чертёж.

## [2.0.0] — 2026-11-22
- Реальные HTTP/TCP пробы, SSRF guard, `MonitorScheduler`, алерты, SLA 24ч / P95, IDOR/HTML/CSV защита, `docker-compose.yml`, `Makefile` и hardened `Dockerfile`/`systemd`.

## [1.1.0] — 2026-11-16
- Исправлена systemd-инструкция, добавлены `--cov-fail-under=90` и OG/SEO-метаданные.

## [1.0.0] — 2026-10
- Начальная версия бота.
