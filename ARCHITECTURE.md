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

## Поток данных

```text
Telegram Bot API (/start, /add, /status, /incidents, /stats, /export, /help, /cancel,
                   /link, /tree, /impact, /recheck, /maintenance, /heartbeats,
                   /expect, /contract, /header)
       |
       v
src/interfaces/telegram/middlewares.py
  (AllowlistMiddleware — fail-closed доступ; ThrottleMiddleware — anti-flood per user_id)
       |
       v
src/interfaces/telegram/routers/ (common.py, monitors.py, incidents.py, tree.py,
                                 heartbeats.py + keyboards.py + formatters.py + states.py)
  * IDOR Guard: каждый вызов репозитория ограничен user_id
  * Весь вывод экранируется через html.escape
  * Zero-dead-end fallback_message (умная подсказка для URL)
       |
       +-- ручной запуск / Проверить все / Перепроверить упавшие --> MonitorScheduler._spawn_runs
       |
MonitorScheduler (src/core/scheduler.py, тик каждые SCHEDULER_TICK_SEC)
  * get_due_monitors() -------------------------------------------------------+
  * prune_old_data() раз в час (LOG_RETENTION_DAYS)                           |
  * _check_overdue_heartbeats() и внешние алерты через src/ingest/            |
                                                                              v
                                              ProbeEngine (src/probes/engine.py + contract.py)
                                              * SafeResolver (src/core/ssrf.py) — anti-rebinding SSRF
                                              * HTTP/HTTPS: allow_redirects=False, ручной шаг не глубже
                                                MAX_REDIRECT_HOPS, кросс-origin секреты снимаются,
                                                тело читается не больше MAX_BODY_INSPECT_BYTES
                                              * TLS: parse_cert_days_left; TCP — на валидированный IP
                                              * JSON-контракт ответа (src/probes/contract.py)
                                                                              |
                                                                              v
                                              SQLiteRepository (src/storage/sqlite_repo.py)
                                              * SQLite WAL + synchronous=NORMAL + busy_timeout=5000
                                              * BEGIN IMMEDIATE и один write-lock на многошаговую запись
                                              * Авто-миграции схемы с v1.x/v2.x на текущую
                                              * Дерево: monitors.parent_id, logs.suppressed/root_monitor_id
                                              * get_monitor_subtree(): BFS-потомки с user_id/cycle/depth guard
                                              * Recovery cascade: корень -> прямые дети -> следующий уровень
                                              * Maintenance: monitors.maintenance_until, унаследованное молчание
                                              * Per-monitor SLA 24ч, история 10, /incidents, P95
                                                                              |
                                                                              v
                                              IncidentEngine + AlertStormBatcher
                                              (src/core/incident_engine.py)
                                              * Инцидент на переходе consecutive_failures через alert_threshold
                                              * Восстановление на возврате в OK
                                              * Симптом молчит, если выше упал предок (find_root_cause)
                                              * Пакет в чат, ретраи и эскалация неуведомлённых
Внешний вход помимо Telegram: src/ingest/{webhooks,opsgenie}.py,
src/interfaces/web/server.py (auth.py, miniapp.html), src/interfaces/mcp/server.py,
src/interfaces/cli.py.
```

## Инварианты

- Ни один обработчик, адаптер или экспорт не обходит проверку владельца `user_id` (IDOR).
- `AllowlistMiddleware` fail-closed: пустой `ALLOWED_USER_IDS` отклоняет каждое сообщение
  и callback (событие без `from_user` тоже) до троттлинга и роутеров, а при старте
  пишется предупреждение. Открытый режим — только явный `ALLOW_ALL_USERS=1`, который
  перекрывает непустой список. Поэтому `ALLOW_PRIVATE_ENDPOINTS=true` не запускается
  с пустым `ALLOWED_USER_IDS` или с `ALLOW_ALL_USERS`. Создание мониторов ограничено
  `MAX_TASKS_PER_USER`, очередь результатов — `MAX_QUEUE_SIZE` (`maxsize` очереди в
  `src/storage/sqlite_repo.py`).
- Каждый write-метод `SQLiteRepository` сериализован одним `asyncio.Lock` вместе с
  `BEGIN IMMEDIATE`: многошаговые операции (`record_probe_outcome`, `set_monitor_parent`,
  `set_maintenance_window`, `soft_delete_monitor`) не отдают commit другой корутине
  посередине, а неудачная запись откатывается без полузаписанного состояния.
- Любая проба проходит через single-flight очередь `MonitorScheduler`: повторный
  `monitor_id` не добавляется в очередь, конкурентные прямые вызовы сливаются в один run.
- `SafeResolver` валидирует IP прямо внутри `aiohttp.TCPConnector` (`ttl_dns_cache=0`), а
  TCP-пробы коннектятся к уже проверенному IP. Заблокирован любой адрес, который
  `is_blocked_ip` считает непроходимым: private, loopback, link-local, multicast,
  reserved, unspecified, site-local, CGNAT `100.64.0.0/10`, 6to4 `2002::/16`, benchmark и
  Teredo — включая IPv4-mapped варианты.
- Редиректы шагает сам `ProbeEngine`: каждый следующий адрес проходит SSRF-проверку до
  запроса, при смене origin снимаются `Authorization` и `Cookie`, POST после 302
  становится GET без тела, глубина ограничена `MAX_REDIRECT_HOPS`.
- Каждая кнопка в `src/interfaces/telegram/keyboards.py` имеет обработчик в
  `src/interfaces/telegram/routers/`; инвариант закрепляет
  `test_every_keyboard_callback_is_routed`.
- Инцидент принадлежит верхнему упавшему предку: `find_root_cause()` поднимается по
  `parent_id` до самого дальнего `failed` монитора, а все алерты ниже по цепи пишутся с
  `suppressed=1` и `root_monitor_id` — один сбой базы не превращается в десять уведомлений.
- Связь в дереве проходит проверки «не сам себе», «тот же `user_id`», «без цикла» и
  «длина <= `MAX_TREE_DEPTH`»; при переносе учитывается высота всего перемещаемого
  поддерева. Валидация и `UPDATE` идут под одним write-lock; при мягком удалении дети
  отвязываются, а цепь, замкнутая вручную прямо в БД, не зацикливает обход.
- `/tree` всегда помещается в сообщение Telegram: рендер ограничивает вывод бюджетом
  `TREE_CHAR_BUDGET` по знакам, потому что `html.escape` раздувает заголовок после обрезки.
- `/impact ID` и `/recheck ID` работают только с поддеревом того же `user_id`; BFS-обход
  хранит `seen` и ограничен `MAX_TREE_DEPTH`, а очередь пропускает выключенные и уже
  выполняемые узлы.
- Восстановление верхнего упавшего корня запускает волну перепроверок: в очередь идут
  только прямые активные дети, каждый выздоровевший ребёнок продолжает на следующий
  уровень. Подавленное восстановление под ещё упавшим предком сохраняет
  `cascade_pending`, поэтому после восстановления корня волна продолжится; успех ниже
  порога каскад не запускает.
- Состояние инцидента хранится в `incident_active` и `pending_alert`, а не выводится из
  равенства `consecutive_failures == threshold`: suppressed crossing не теряется, ошибка
  отправки оставляет уведомление pending, а следующая успешная проба повторяет доставку.
- `/maintenance ID MINUTES|-` пишет `maintenance_until` только указанному корню; окно
  наследуется предками поддерева, поэтому независимые окна детей не затираются. Активное
  окно подавляет incident/recovery уведомления, но не останавливает пробы; просроченное
  или нечитаемое значение не глушит алерты. Card/tree/impact используют эффективное окно.
- Хранилище подключается через протокол `StorageRepository` (`src/storage/protocol.py`):
  Telegram, web, MCP и CLI работают с одним контрактом, а `src/storage/yaml_sync.py`
  синхронизирует `monitors.yaml` в ту же очередь без ручных правок БД.
- Секреты мониторов лежат в БД в упаковке `SecretBox` (`src/core/crypto.py`), а URL и
  значения redact-ятся (`redact_url`, `sanitize_csv_cell`) до того, как попасть в логи,
  детали пробы или CSV.
- `ThrottleMiddleware` защищает бота от флуда нажатиями.
- Все тесты проходят строго оффлайн (`--allow-hosts=127.0.0.1,::1 --allow-unix-socket`).
