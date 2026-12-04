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
- **Дерево зависимостей в хранилище.** `monitors.parent_id`, `maintenance_until`,
  `incident_active`, `pending_alert`, `cascade_pending`; рекурсивный CTE с защитой от
  цикла и потолком глубины (`MAX_TREE_DEPTH=12`), окно обслуживания предка действует на
  всё поддерево, квоты пользователя на число мониторов и heartbeats.
  `tests/test_storage_tree.py`.
- **Состояние алертов живёт в строке монитора, а не в памяти процесса.** Порог
  срабатывания, незакрытый алерт и признак каскада переживают рестарт; снятие сигнала
  идёт сравнением-и-обменом (`WHERE pending_alert = ?`), поэтому повторная проверка не
  гасит чужой сигнал. Строка монитора пишется синхронно, батчится только поток
  `execution_logs`. `tests/test_alert_state_machine.py`.
- **Командная поверхность дерева.** `/link`, `/tree`, `/impact`, `/recheck`,
  `/maintenance` и callback-кнопки тех же действий (`src/interfaces/telegram/routers/tree.py`,
  `formatters.render_tree_text`), рендер с обрезкой по глубине, циклам и бюджету символов.
  `get_user_monitors(limit=None)` отдаёт весь реестр: иначе узел, чей предок не попал на
  страницу, выглядит корнем. `/add` находит эндпоинт по схеме или точке, а не по позиции,
  поэтому многословные названия больше не съедают URL. `tests/test_telegram_tree.py`.
- **Гейт монохромности интерфейса.** `tests/test_ui_glyphs.py` сверяет каждый символ
  витрины и Telegram-клиента со свойством Emoji из Unicode `emoji-data.txt` (147
  диапазонов, 1435 кодовых точек) и отдельно запрещает U+FE0F и U+20E3. Обход
  рекурсивен (`src/**/*.py`, `src/**/*.html`) плюс страницы `docs/`: в модульной
  архитектуре плоский обход `src/*.py` не увидел бы ни одного подписчика. Таблица и
  список поверхностей проверяются собственными тестами, чтобы ослабление гейта ради
  зелёного CI было красным.
- **Гейт мобильной доступности обеих страниц.** `tests/test_ui_a11y.py` читает
  фактическую разметку `docs/index.html` и `docs/showcase/index.html`: цель нажатия не
  меньше 44px, поле ввода не мельче 16px (iOS иначе самовольно зумит страницу), у
  прокручиваемого `<pre>` есть `tabindex`, `role="region"` и имя через
  `aria-labelledby`, а командная палитра возвращает фокус элементу, который её открыл,
  — порядок строк в `closeCmdk` проверяется, поэтому возврат фокуса до проверки
  «палитра открыта» краснеет. Медиазапрос ищется по своей ширине (`900px`/`980px`):
  плоский поиск по `@media` съедал соседние блоки.
- **Источник социальной карточки и манифест рендеров.** `docs/og-card.html` (1200×630) —
  HTML, из которого рендерится `og:image`, один и тот же у лендинга и витрины; раньше в
  v3-дереве у `docs/og-card.png` не было исходника вовсе. `docs/proof-manifest.json`
  хранит git-blob хэш источника каждого PNG/JPEG и геометрию съёмки.
  `tests/test_docs_claims.py` сверяет хэш источника, читает заголовки самих картинок
  (PNG IHDR и JPEG SOF) и требует, чтобы заявленные `viewport` и `scale` совпадали с
  реальными пикселями, а манифест покрывал все бинарники в `docs/`.
- **Обещание о покрытии привязано к CI.** Ячейка «Инфра / CI» на витрине кричала
  «299 тестов · 98,90%» — числами чужой сборки; теперь там «CI ≥ 90% покрытия», и гейт
  сверяет это с `--cov-fail-under` из `.github/workflows/ci.yml` и `Makefile`, пороги в
  которых обязаны быть равны.
- **Паспорт переменных окружения под гейтом.** `.env.example` перечислял 30 переменных из
  32: `MAX_TASKS_PER_USER` и `MAX_QUEUE_SIZE` читались в `src/core/config.py`, ограничивали
  очередь в `SQLiteRepository`, но в примере их не было — развёртывание не знало ни о
  лимитах, ни о том, как их менять. `tests/test_config_contract.py` сверяет имена с полями
  `Settings` и требует совпадения каждого значения примера с дефолтом в коде — вместе с
  `ALLOW_ALL_USERS=false` и `ALLOW_PRIVATE_ENDPOINTS=false`, — а для обязательного
  `BOT_TOKEN` запрещает пустую строку вместо заглушки.
- **Список зависимостей равен списку импортов.** AST-обход `src/` собирает сторонние
  импорты, `importlib.metadata.packages_distributions()` переводит их в дистрибутивы, и
  `requirements.txt` обязан совпадать с этим множеством в обе стороны (сегодня: aiogram,
  aiohttp, aiosqlite, cryptography, PyYAML) и держать границу версии в каждой строке.
  `aiogram` поднят с `>=3.31.0` до `>=3.34.0`: набор тестов прогнан на 3.34.0 в обеих
  версиях матрицы CI, а старая граница разрешала образ на 3.31, который не запускал никто.
- **Билингвальная README вернулась.** `README.ru.md` из v2.5 живёт снова, но описывает
  v3-архитектуру — модульный `src/`, очередь одного писателя, дерево зависимостей с волной
  восстановления, MCP и Mini App, — а не плоский `src/probes.py`. `README.md` стал
  английским изданием: раньше под английским заголовком лежал русско-английский гибрид.
  Обе книги — самостоятельные поверхности гейта версии, а не копия друг друга.

### Changed
- **README больше не держит копию таблицы настроек.** В v2.5 русская README перечисляла 13
  переменных, и `LOG_RETENTION_DAYS` в таблице значился 30, тогда как `config.py` подставляет
  7 — расхождение, которое ничто не сверяло. Оба издания теперь отсылают к `.env.example`,
  а `tests/test_config_contract.py` держит пример в согласии с `Settings`.
- **Карточка и четыре скриншота перерендерены из v3-дерева.** `og-card.png` показывал
  владения прошлой архитектуры; новая карточка называет то, что в коде есть: `rpc://` —
  реальная схема Web3-пробы (`src/probes/engine.py`), `/link`+`/tree`, SafeResolver,
  AES-256-GCM, Alertmanager с HMAC, MCP HTTP и Mini App, Docker под `botuser`.
  sample-значения взяты с лендинга (38 мс, 64 мс, SSL 84д, SLA 100.0%), а не выдуманы.
  Замеры рендера: кириллица рисуется в Inter и JetBrains Mono, а не в Arial (ширины
  1185/1380 против 1134 px на эталонной строке), ни один элемент не выходит за вьюпорт,
  `#checklist` останавливается ровно на 330px от верха.
- **Один источник версии.** `BOT_VERSION` из `src/core/version.py` читают пять
  модулей интерфейсов — тексты Telegram (`render_home_text`, `/help`), CLI, `/healthz`,
  ответ `initialize` карточки MCP, — и девять статических поверхностей сверяются с ней
  гейтом; раньше версия была прописана литералами и в коде, и в `server.json`, и на
  страницах `docs/`. `tests/test_core_version.py` запрещает литералы `v3.0` и
  `"3.0.0"` в `src/**/*.py`, требует совпадения release-заголовка `## [X.Y.Z]` и
  отдельным тестом держит список поверхностей: вычеркнуть из него файл или паттерн —
  красный CI.
- **Витрина перестала вылезать за экран.** У grid-трека `.spread` действовал
  `min-width:auto`, поэтому таблица сравнения с минимальной шириной 346px растягивала
  страницу до 387px, а `overflow:hidden` резал правый столбец на 360px. Треки заданы
  через `minmax(0, …)`, `.page` получил `min-width:0`, обе таблицы лежат в
  `.table-scroll{overflow-x:auto}`: в Chrome на 360px и 390px ни один элемент не
  выходит за вьюпорт и документ не скроллится по горизонтали.
- **Палитра витрины закрывается одним путём.** Пять мест снимали класс `open` напрямую
  и теряли фокус на `<body>`; все шесть путей идут через `closeCmdk()`, который
  возвращает фокус кнопке-триггеру.
- **Витрина и клиент пересобраны в монохромную типографику.** Подписи кнопок, карточки
  мониторов, лента инцидентов, heartbeats и страницы `docs/` используют
  `✓ ✗ · ▸ ‖ → ← ↻ █ ░ ⇄ ↓ +` вместо цветных пиктограмм: клиент Telegram рисует символ со
  свойством Emoji=Yes цветным изображением, так что `🟢 UP` был картинкой, а не текстом.
  Тот же словарь держит и `docs/showcase/index.html`.
- **Срок TLS читается без привязки к локали и по принципу fail-closed.**
  `parse_cert_days_left()` разбирает RFC-2822 через `email.utils.parsedate_to_datetime`
  вместо `strptime("%b %d … %Z")`: OpenSSL дополняет однозначный день вторым пробелом, а
  `%b`/`%Z` зависят от активной локали и падали под не-английской. Если HTTPS-монитор с
  `verify_ssl` и `ssl_min_days > 0` не смог отдать срок, проба теперь падает с текстом
  «Срок SSL недоступен: <причина>» вместо молчаливого «OK».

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
