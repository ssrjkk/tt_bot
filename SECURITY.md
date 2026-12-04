# Security Policy

## Supported Versions

Only the latest release is supported with security updates.

## Deployment Security

- Telegram access is fail-closed: an empty `ALLOWED_USER_IDS` makes the bot refuse
  every message and callback and log a warning at startup. There is no implicit
  "public mode", and an event without `from_user` is refused too.
- Open mode is opt-in only: `ALLOW_ALL_USERS=1` overrides any non-empty
  `ALLOWED_USER_IDS`, so leave it unset unless the bot is meant to serve anyone.
- `ALLOW_PRIVATE_ENDPOINTS=true` refuses to start unless `ALLOWED_USER_IDS` is
  non-empty and `ALLOW_ALL_USERS` is unset — a private-network probe must never run
  behind an open bot.
- The allowlist runs on both `message` and `callback_query` channels before the
  throttle middleware, so a foreign user never reaches a router.
- MCP and webhook surfaces stay owner-scoped (`MCP_OWNER_USER_ID`, HMAC +
  `ReplayGuard`); the allowlist does not widen them.
- Keep `BOT_TOKEN` in the environment/secret store, never in the repository.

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
