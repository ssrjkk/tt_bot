# tt_bot v3.0 — Self-Hosted Telegram ChatOps & MCP Control Plane

> **Languages:** [English](README.md) · [Русский](README.ru.md)

Async, self-hosted control plane for HTTP/HTTPS, TLS-certificate, TCP, JSON-RPC and
JSON-contract checks plus dead-man's-switch heartbeats. Everything is driven from one
Telegram chat, an HTTP surface and an MCP server — no dashboard that has to stay open.

**Landing:** https://ssrjkk.github.io/tt_bot/ · **Showcase:** https://ssrjkk.github.io/tt_bot/showcase/

## Screenshots

Rendered from this branch's own `docs/` pages by headless Chromium over CDP. The source
blob and the capture geometry of every image are recorded in `docs/proof-manifest.json`
and re-checked in CI, so a screenshot cannot silently drift away from the page it shows.

| Home | Sections |
| --- | --- |
| <img src="docs/screenshots/home.jpg" width="420" alt="tt_bot — landing page"> | <img src="docs/screenshots/content.jpg" width="420" alt="tt_bot — site sections"> |

<p align="center"><img src="docs/screenshots/mobile.jpg" width="320" alt="tt_bot — mobile layout"></p>

## Key capabilities in v3.0.0

- **Modular `src/`** — `core/`, `probes/`, `storage/`, `ingest/` and
  `interfaces/{telegram,web,mcp,cli}`: one asyncio process, four transport adapters.
- **SQLite WAL with a single-writer batch queue** — `isolation_level=None` plus
  `BEGIN IMMEDIATE`, weighted `probe_rollups_1h`, online `VACUUM INTO` backup, soft-delete,
  `audit_logs`, automatic `tasks` → `monitors` migration from v1/v2.
- **Zero-trust probing** — `SafeResolver` (`ttl_dns_cache=0`, CGNAT `100.64/10`, 6to4,
  Teredo, IPv4-mapped), redirect hops that drop `Authorization`/`Cookie` on cross-origin
  and on `POST → GET`, `SecretBox` AES-256-GCM with `kid` rotation (`gen-key`,
  `reencrypt-secrets`), `redact_url()`, `sanitize_csv_cell()`, and a TLS expiry read from
  the live connection — an unreadable date fails the probe instead of passing it.
- **Dependency tree with cause attribution** — `monitors.parent_id` plus `/link`, `/tree`,
  `/impact`, `/recheck`, `/maintenance`. A parent maintenance window silences the whole
  subtree while probes keep running; a failure below an already failed ancestor is stored
  as an attributed symptom (`suppressed`, `root_task_id`) instead of a second alert; when
  the top failed root recovers, its direct children are rechecked and each recovered child
  continues the wave one level down. Threshold, open alert and cascade flag live in the
  monitor row, so they survive a restart.
- **Command surface** — `/add`, `/expect`, `/contract`, `/header`, `/public`, `/link`,
  `/tree`, `/impact`, `/recheck`, `/maintenance`, `/incidents`, `/heartbeats`, `/hb_add`,
  `/status`, `/stats`, `/export`, `/cancel`.
- **Inbound integrations** — Alertmanager (Bearer token, 100-event cap, `fingerprint`
  deduplication, auto-close), GitHub Actions (`ping` + HMAC + replay guard),
  `cppload-workflow`, heartbeat URLs `/ping/{token}`, Opsgenie import, GitOps
  `monitors.yaml` with `${VAR:-default}` and `managed_by`, and BYOK AI triage.
- **Interfaces** — Telegram bot and Mini App (`/miniapp`), HTTP control plane (`/healthz`,
  `/status`, ingest webhooks), MCP Streamable HTTP (`/mcp`, protocol `2026-07-28`) and a
  CLI (`python -m src.interfaces.cli`).
- **Monochrome interface** — button captions, incident cards and showcase pages are built
  from text glyphs (`✓ ✗ · ▸ ‖ → ← ↻ █ ░ ⇄`): Telegram draws any `Emoji=Yes` codepoint as
  a colour image, so `tests/test_ui_glyphs.py` checks every character against Unicode
  `emoji-data.txt` and bans variation selectors.
- **One version, one configuration list, one proof file** — `BOT_VERSION` in
  `src/core/version.py` is the only version source (Telegram texts, MCP card, `/healthz`,
  CLI, `server.json`, docs pages); `.env.example` is the only list of settings and is
  diffed against `Settings`; `docs/proof-manifest.json` binds every screenshot to the HTML
  blob it was rendered from.

## Quick start

```bash
git clone https://github.com/ssrjkk/tt_bot.git
cd tt_bot
cp .env.example .env          # set BOT_TOKEN from @BotFather
docker compose up -d --build
```

Without Docker:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
export BOT_TOKEN="replace_with_botfather_token"
python -m src.main
```

## Access control

`ALLOWED_USER_IDS=42,7` is the only way in, and it fails closed: while the list is empty
`AllowlistMiddleware` rejects every message and callback (`Доступ запрещён`) and logs a
warning at startup. Serving everyone takes an explicit `ALLOW_ALL_USERS=1`, which overrides
a non-empty list and is refused together with `ALLOW_PRIVATE_ENDPOINTS=true` — a bot that
polls an intranet cannot be open to the whole world.

## Configuration

`.env.example` lists every variable the bot reads next to the default the code applies, and
`tests/test_config_contract.py` turns red as soon as the two drift — so no table is
duplicated here. The variables that change the security posture are `ALLOWED_USER_IDS`,
`ALLOW_ALL_USERS`, `ALLOW_PRIVATE_ENDPOINTS`, `ENCRYPTION_KEYS` and `MCP_API_TOKEN`.

## Checks (offline CI)

```bash
make lint   # flake8 --max-complexity=10 --max-line-length=120, black --check
make test   # pytest, --cov-fail-under=90, sockets limited to loopback
make audit  # pip-audit --strict
```

GitHub Actions runs the same steps on Python 3.11 and 3.12 with an environment stripped of
inherited credentials, so the suite never reaches a real endpoint and never reads a token
that was not set for the job.

## Documentation

- [Русский README](README.ru.md)
- [Architecture](ARCHITECTURE.md)
- [Security policy](SECURITY.md)
- [Changelog](CHANGELOG.md)
- [Landing and showcase sources](docs/)

## License

MIT — see [LICENSE](LICENSE).
