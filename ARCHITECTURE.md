# Architecture (v2.5)

Карта системы `tt_bot`. Исходный код: `src/`, хранилище: SQLite WAL (в Docker — volume `/data`).

## Поток данных

```text
Telegram Bot API (/start, /add, /status, /incidents, /stats, /export, /help, /cancel,
                   /link, /tree, /impact, /recheck, /maintenance)
       │
       ▼
src/middlewares.py (AllowlistMiddleware — fail-closed доступ; ThrottleMiddleware — anti-flood per user_id)
       │
       ▼
src/handlers.py (aiogram 3 Router + states.py + keyboards.py)
  • IDOR Guard: все SQL-операции ограничены user_id
  • Весь ввод экранируется через html.escape
  • Zero-dead-end fallback_message (умная подсказка для URL)
       │
       ├── ручной запуск / Проверить все / Перепроверить упавшие ──► AsyncWorkerPool
       │
MonitorScheduler (тик каждые SCHEDULER_TICK_SEC)
  • get_due_tasks() ───────────────────────────────────────────────► AsyncWorkerPool
  • prune_old_logs() (раз в час)                                           │
                                                                           ▼
                                                                   EndpointProber (src/probes.py)
                                                                   • _SafeResolver (anti-rebinding SSRF)
                                                                   • HTTP/HTTPS (allow_redirects=False + body 64KB)
                                                                   • TLS/SSL cert expiry check
                                                                   • TCP (direct validated IP)
                                                                           │
                                                                           ▼
                                                                   DatabaseRepository (src/database.py)
                                                                   • SQLite WAL + busy_timeout=5000
                                                                   • Авто-миграция v1.x -> v2.5
                                                                   • Дерево: tasks.parent_id, logs.root_task_id/suppressed
                                                                   • get_task_subtree(): BFS descendants с user_id/cycle/depth guard
                                                                   • Recovery cascade: root recovery -> direct children -> next level
                                                                   • Maintenance: tasks.maintenance_until, inherited alert silence
                                                                   • Per-monitor SLA 24ч, история 10, /incidents, P95
                                                                           │
                                                                           ▼
                                                                   build_alert_sender (src/main.py)
                                                                   • Инцидент при consecutive_failures == alert_threshold
                                                                   • Восстановление при возврате в OK
                                                                   • Симптом молчит, если выше упал предок (find_root_cause)
```

## Инварианты

- Ни один обработчик или экспорт не обходит проверку владельца `user_id` (IDOR).
- Все write-методы `DatabaseRepository` сериализованы одним `asyncio.Lock`; многошаговые
  операции (`record_check_result`, `set_task_parent`, `set_task_maintenance`, `delete_task`)
  не отдают commit другой корутине посередине.
- Любой запуск пробы проходит через single-flight `AsyncWorkerPool`: очередь не добавляет
  повторный `task_id`, а конкурентные прямые вызовы объединяются в один run task.
- `_SafeResolver` валидирует IP прямо внутри `aiohttp.TCPConnector` (`ttl_dns_cache=0`),
  а TCP-пробы коннектятся к уже проверенному IP. Запрещён любой адрес с
  `ip.is_global == False`, включая CGNAT `100.64.0.0/10` и IPv4-mapped варианты.
- `AllowlistMiddleware` fail-closed: пустой `ALLOWED_USER_IDS` отклоняет каждое сообщение
  и callback (событие без `from_user` тоже) до троттлинга и обработчиков, а при старте
  пишется предупреждение. Открытый режим — только явный `ALLOW_ALL_USERS=1`, который
  перекрывает непустой список. Поэтому `ALLOW_PRIVATE_ENDPOINTS=true` не запускается
  с пустым `ALLOWED_USER_IDS` или с `ALLOW_ALL_USERS`. Создание мониторов
  ограничено `MAX_TASKS_PER_USER`, очередь — `MAX_QUEUE_SIZE`.
- Каждая кнопка в `src/keyboards.py` имеет обработчик в `src/handlers.py`.
- Инцидент принадлежит верхнему упавшему предку: `find_root_cause()` поднимается по
  `parent_id` до самого дальнего `failed` монитора, а все алерты ниже по цепи пишутся с
  `suppressed=1` и `root_task_id` — один сбой базы не превращается в десять уведомлений.
- Связь в дереве проходит проверки «не сам себе», «тот же `user_id`», «без цикла» и
  «длина ≤ `MAX_TREE_DEPTH`»; при переносе учитывается высота всего перемещаемого
  поддерева. Валидация и `UPDATE` идут под одним write-lock; при удалении монитора дети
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
- Incident/recovery state хранится в `incident_active` и `pending_alert`, а не выводится из
  равенства `consecutive_failures == threshold`: suppressed crossing не теряется, ошибка
  отправки оставляет уведомление pending, а следующая успешная проба повторяет доставку.
- `/maintenance ID MINUTES|-` пишет `maintenance_until` только указанному корню; окно
  наследуется предками поддерева, поэтому независимые окна детей не затираются. Активное
  окно подавляет incident/recovery уведомления, но не останавливает пробы; просроченное
  или нечитаемое значение не глушит алерты. Card/tree/impact используют эффективное окно.
- `ThrottleMiddleware` защищает бота от флуда нажатиями.
- Все тесты проходят строго оффлайн (`--allow-hosts=127.0.0.1,::1 --allow-unix-socket`).
