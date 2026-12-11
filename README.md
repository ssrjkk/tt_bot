# tt_bot

> **Languages:** [English](README.md) · [Русский](README.ru.md)

Self-hosted Telegram chat-ops monitor for HTTP/HTTPS, TLS certificates and TCP
services: probes, schedules, threshold alerts, per-monitor SLA history and CSV
export — all driven from the chat, no dashboard to keep open.
The full Russian documentation is in [README.ru.md](README.ru.md).

**Site:** https://ssrjkk.github.io/tt_bot/  
**Source:** https://github.com/ssrjkk/tt_bot

## Screenshot

![tt_bot](docs/screenshots/home.jpg)

## Features

- HTTP status and body checks, TLS expiry checks and TCP port probes.
- Anti-rebinding SSRF guard with redirects disabled by default.
- Background scheduler and bulk incident actions.
- Monitor dependency tree: `/link` wires services together, `/tree` renders it, `/impact ID`
  shows the dependent blast radius, and `/recheck ID` queues the whole subtree. `/maintenance ID 30`
  opens a 30-minute alert-silence window for the node and all descendants via inheritance
  while probes keep running; child-specific windows remain independent. A failure below a failed ancestor is stored as an attributed symptom (`suppressed`,
  `root_task_id`) instead of firing its own alert. When the top failed root recovers, its direct
  children are rechecked automatically; each recovered child continues the wave one level down.
- Probe writes are serialized and single-flight; incident/recovery delivery uses durable
  pending state, so suppressed edges and Telegram failures are retried without duplicate
  concurrent probes.
- Per-user Telegram isolation, anti-flood middleware and sanitized CSV export.
- SQLite WAL history, automatic migrations and structured JSON logs.
- Per-monitor SLA, P50/P95 latency and threshold alerts.

## Quick start

```bash
git clone https://github.com/ssrjkk/tt_bot.git
cd tt_bot
cp .env.example .env
docker compose up -d --build
```

Set `BOT_TOKEN` from BotFather. `ALLOW_PRIVATE_ENDPOINTS=true` is intended for a
controlled intranet stand, not a public deployment.

## Configuration

Key variables are `DB_PATH`, `WORKERS_COUNT`, `PROBE_TIMEOUT_SEC`,
`SCHEDULER_TICK_SEC`, `LOG_RETENTION_DAYS`, `THROTTLE_RATE_SEC` and `LOG_FORMAT`.
`ALLOWED_USER_IDS` restricts bot access and it is fail-closed: while the list is
empty the bot refuses every message and callback (`Доступ запрещён`) and logs a
warning at startup. Serving everyone takes an explicit `ALLOW_ALL_USERS=1`, which
overrides a non-empty list and is refused together with
`ALLOW_PRIVATE_ENDPOINTS=true`. `MAX_TASKS_PER_USER` (default 100) and
`MAX_QUEUE_SIZE` (default 1000) bound resource usage. See `.env.example` for the
complete list.

## Checks

```bash
pip install -r requirements-dev.txt
make lint
make test
make audit
```

## Documentation

- [Russian README](README.ru.md)
- [Architecture](ARCHITECTURE.md)
- [Security policy](SECURITY.md)

## License

MIT — see [LICENSE](LICENSE).

## Author

**Made by [ssrjkk](https://github.com/ssrjkk).**
