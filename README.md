# tt_bot v3.0 — Self-Hosted Telegram ChatOps & MCP Control Plane

Единый асинхронный self-hosted ChatOps-контроллер для мониторинга HTTP/HTTPS, TLS-сертификатов, TCP-сервисов, Web3 JSON-RPC, JSON-контрактов и dead-man's switch heartbeats.

**Сайт-блокнот и витрина (Блокнот / Чертёж + `⌘K`):**
- Лендинг: https://ssrjkk.github.io/tt_bot/
- Витрина: https://ssrjkk.github.io/tt_bot/showcase/

## Ключевые возможности v3.0.0
- **Модульная архитектура (`src/`)**: `core/`, `probes/`, `storage/`, `ingest/`, `interfaces/{telegram,web,mcp,cli}`.
- **SQLite WAL + Single-Writer Batch Queue**: `isolation_level=None` + `BEGIN IMMEDIATE`, взвешенные `probe_rollups_1h`, онлайн-бэкап `VACUUM INTO`, soft-delete, `audit_logs`, автомиграция v1/v2 (`tasks` → `monitors`).
- **Zero-Trust безопасность**: `SafeResolver` (`ttl_dns_cache=0`, CGNAT `100.64/10`, 6to4, Teredo, IPv4-mapped), многохоповые редиректы со срезом `Authorization`/`Cookie` на cross-origin и `POST -> GET`, `SecretBox` AES-256-GCM с ротацией `kid` (`reencrypt-secrets`), `redact_url()`, `sanitize_csv_cell()`; срок TLS-сертификата читается из живого соединения без привязки к локали, и нечитаемый срок считает пробу упавшей.
- **Монохромный интерфейс.** Подписи кнопок, карточки, алерты и страницы витрины собраны
  из текстовых глифов (`✓ ✗ · ▸ ‖ → ← ↻ █ ░ ⇄`): символ со свойством Emoji=Yes клиент
  Telegram рисует цветной картинкой, поэтому `tests/test_ui_glyphs.py` сверяет каждый знак
  с таблицей Unicode `emoji-data.txt` и запрещает вариационные селекторы.
- **Дерево зависимостей**: `monitors.parent_id` и команды `/link`, `/tree`, `/impact`, `/recheck`, `/maintenance`. Окно обслуживания предка глушит алерты всего поддерева, возврат родителя каскадом перепроверяет детей, а порог срабатывания, незакрытый алерт и признак каскада лежат в строке монитора и переживают рестарт процесса.
- **Инциденты и интеграции**: Alertmanager (Bearer + cap 100 + дедупликация `fingerprint` + автозакрытие), GitHub Actions (`ping` + HMAC + `ReplayGuard`), `cppload-workflow`, `/ping/{token}`, BYOK AI-триаж (OWASP LLM01), GitOps `monitors.yaml` (`${VAR:-default}` + `managed_by`), импорт Opsgenie, Mini App (`/miniapp`) и нативный MCP Streamable HTTP (`2026-07-28`, `/mcp`).

## Быстрый старт и оффлайн CI
```bash
cp .env.example .env
python -m src.interfaces.cli gen-key
pip install -r requirements-dev.txt
make lint && make test && make audit
```

## Контроль доступа

`ALLOWED_USER_IDS=42,7` — единственный способ пустить людей в бота, и он работает
fail-closed: пока список пуст, `AllowlistMiddleware` отклоняет каждое сообщение и
callback (`Доступ запрещён`) и пишет предупреждение в лог при старте. Ссылки на
лендинг и витрину не меняют это поведение — доступ задаёт только переменная окружения.

Открытый режим включается исключительно явным `ALLOW_ALL_USERS=1`: он перекрывает
непустой `ALLOWED_USER_IDS` (пересечение попадает в лог предупреждением) и запрещён
вместе с `ALLOW_PRIVATE_ENDPOINTS=true` — бот, который опрашивает intranet, не может
быть доступен всем.
