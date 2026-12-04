# Security Policy

## Supported Versions

Only the latest release is supported with security updates.

## Deployment Security

- The SSRF guard allows only globally routable IPs and validates DNS inside the
  connector; redirects are disabled.
- Telegram access is fail-closed: while `ALLOWED_USER_IDS` is empty the bot refuses
  every message and callback (`Доступ запрещён`), including events without a
  `from_user`, and logs a warning at startup. There is no implicit public mode.
- Open mode is opt-in only: `ALLOW_ALL_USERS=1` overrides a non-empty
  `ALLOWED_USER_IDS` (the intersection is logged) and is refused together with
  `ALLOW_PRIVATE_ENDPOINTS=true` — a bot that probes an intranet cannot serve anyone.
- `AllowlistMiddleware` is registered on `message` and `callback_query` before
  `ThrottleMiddleware` and before the router is included, so a foreign user never
  reaches a handler.
- `MAX_TASKS_PER_USER` and `MAX_QUEUE_SIZE` bound per-user and process-wide resource
  usage. Keep `BOT_TOKEN` in the environment/secret store, never in the repository.

## Reporting a Vulnerability

If you discover a security vulnerability, please report it through GitHub **Private vulnerability reporting** (Security tab → Report a vulnerability) or by emailing ray013lefe@gmail.com.

**Do NOT open a public issue.**

Use GitHub private vulnerability reporting or email the maintainer.

Include:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

## Response Timeline

- Initial response: within 48 hours
- Vulnerability assessment: within 7 days
- Fix deployment: depends on severity
