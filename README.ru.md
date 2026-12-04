# tt_bot v3.0 — Self-Hosted Telegram ChatOps & MCP Control Plane

> **Языки:** [English](README.md) · [Русский](README.ru.md)

Асинхронный self-hosted контрольный контур для проверок HTTP/HTTPS, срока TLS-сертификата,
TCP-портов, JSON-RPC и JSON-контрактов плюс dead-man's-switch heartbeats. Всем этим
управляют один чат в Telegram, HTTP-поверхность и MCP-сервер — дашборд, который нужно
держать открытым, не нужен.

**Лендинг:** https://ssrjkk.github.io/tt_bot/ · **Витрина:** https://ssrjkk.github.io/tt_bot/showcase/

## Скриншоты

Отрендерены из `docs/` этой же ветки headless Chromium по CDP. Git-blob хэш исходника и
геометрия съёмки каждого файла лежат в `docs/proof-manifest.json` и сверяются в CI, поэтому
скриншот не может незаметно разойтись со страницей, которую показывает.

| Главная | Разделы |
| --- | --- |
| <img src="docs/screenshots/home.jpg" width="420" alt="tt_bot — главная страница"> | <img src="docs/screenshots/content.jpg" width="420" alt="tt_bot — разделы сайта"> |

<p align="center"><img src="docs/screenshots/mobile.jpg" width="320" alt="tt_bot — мобильная вёрстка"></p>

## Возможности v3.0.0

- **Модульный `src/`** — `core/`, `probes/`, `storage/`, `ingest/` и
  `interfaces/{telegram,web,mcp,cli}`: один процесс asyncio, четыре транспортных адаптера.
- **SQLite WAL с очередью одного писателя** — `isolation_level=None` и `BEGIN IMMEDIATE`,
  взвешенные `probe_rollups_1h`, онлайн-бэкап `VACUUM INTO`, soft-delete, `audit_logs`,
  автоматическая миграция `tasks` → `monitors` с v1/v2.
- **Zero-trust пробы** — `SafeResolver` (`ttl_dns_cache=0`, CGNAT `100.64/10`, 6to4, Teredo,
  IPv4-mapped), переход по редиректам снимает `Authorization`/`Cookie` на cross-origin и на
  `POST → GET`, `SecretBox` AES-256-GCM с ротацией `kid` (`gen-key`, `reencrypt-secrets`),
  `redact_url()` и `sanitize_csv_cell()`; срок сертификата читается из живого соединения без
  привязки к локали, и нечитаемый срок считает пробу упавшей, а не пройденной.
- **Дерево зависимостей и атрибуция причины** — `monitors.parent_id` и команды `/link`,
  `/tree`, `/impact`, `/recheck`, `/maintenance`. Окно обслуживания предка глушит алерты
  всего поддерева, пробы при этом продолжаются; падение ниже уже упавшего предка пишется как
  симптом (`suppressed`, `root_task_id`) вместо второго алерта — один упавший прокси не
  превращается в десять уведомлений. Когда верхний упавший корень восстанавливается, его
  прямые дети перепроверяются автоматически, и каждый выздоровевший ребёнок продолжает волну
  на следующий уровень. Порог срабатывания, незакрытый алерт и признак каскада хранятся в
  строке монитора и переживают рестарт процесса.
- **Командная поверхность** — `/add`, `/expect`, `/contract`, `/header`, `/public`, `/link`,
  `/tree`, `/impact`, `/recheck`, `/maintenance`, `/incidents`, `/heartbeats`, `/hb_add`,
  `/status`, `/stats`, `/export`, `/cancel`.
- **Входящие интеграции** — Alertmanager (Bearer, потолок 100 событий, дедупликация по
  `fingerprint`, автозакрытие), GitHub Actions (`ping` + HMAC + защита от повтора),
  `cppload-workflow`, heartbeat-ссылки `/ping/{token}`, импорт Opsgenie, GitOps
  `monitors.yaml` с `${VAR:-default}` и `managed_by`, BYOK AI-триаж.
- **Интерфейсы** — Telegram-бот и Mini App (`/miniapp`), HTTP-контур (`/healthz`, `/status`,
  приёмные вебхуки), MCP Streamable HTTP (`/mcp`, протокол `2026-07-28`) и CLI
  (`python -m src.interfaces.cli`).
- **Монохромный интерфейс** — подписи кнопок, карточки инцидентов и страницы витрины собраны
  из текстовых глифов (`✓ ✗ · ▸ ‖ → ← ↻ █ ░ ⇄`): любой код-point со свойством `Emoji=Yes`
  клиент Telegram рисует цветной картинкой, поэтому `tests/test_ui_glyphs.py` сверяет каждый
  символ с таблицей Unicode `emoji-data.txt` и запрещает вариационные селекторы.
- **Одна версия, один список настроек, один файл доказательств** — `BOT_VERSION` из
  `src/core/version.py` единственный источник версии (тексты Telegram, карточка MCP,
  `/healthz`, CLI, `server.json`, страницы `docs/`); `.env.example` — единственный список
  переменных, сверяемый с `Settings`; `docs/proof-manifest.json` привязывает каждый
  скриншот к HTML, из которого он отрендерен.

## Быстрый старт

```bash
git clone https://github.com/ssrjkk/tt_bot.git
cd tt_bot
cp .env.example .env          # пропиши BOT_TOKEN от @BotFather
docker compose up -d --build
```

Без Docker:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
export BOT_TOKEN="replace_with_botfather_token"
python -m src.main
```

## Контроль доступа

`ALLOWED_USER_IDS=42,7` — единственный способ попасть в бота, и он работает fail-closed:
пока список пуст, `AllowlistMiddleware` отклоняет каждое сообщение и callback
(`Доступ запрещён`) и пишет предупреждение в лог при старте. Открытый режим включается
исключительно явным `ALLOW_ALL_USERS=1`: он перекрывает непустой список и запрещён вместе с
`ALLOW_PRIVATE_ENDPOINTS=true` — бот, который опрашивает intranet, не может быть доступен
всем.

## Переменные окружения

`.env.example` перечисляет каждую переменную рядом с тем значением по умолчанию, которое
подставляет код, а `tests/test_config_contract.py` краснеет при первом же расхождении —
поэтому таблица здесь не дублируется. На режим безопасности влияют `ALLOWED_USER_IDS`,
`ALLOW_ALL_USERS`, `ALLOW_PRIVATE_ENDPOINTS`, `ENCRYPTION_KEYS` и `MCP_API_TOKEN`.

## Проверки (оффлайн CI)

```bash
make lint   # flake8 --max-complexity=10 --max-line-length=120, black --check
make test   # pytest, --cov-fail-under=90, сокеты ограничены loopback
make audit  # pip-audit --strict
```

GitHub Actions прогоняет те же шаги на Python 3.11 и 3.12 в окружении без унаследованных
креденшелов: набор не дозванивается до реальных эндпоинтов и не читает токен, который не
был задан в самой job.

## Документация

- [English README](README.md)
- [Architecture](ARCHITECTURE.md)
- [Security policy](SECURITY.md)
- [Changelog](CHANGELOG.md)
- [Исходники лендинга и витрины](docs/)

## Лицензия

MIT — см. [LICENSE](LICENSE).
