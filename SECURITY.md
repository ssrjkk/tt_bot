# Security Policy

## Supported Versions

Only the latest release is supported with security updates.

## Deployment Security

- The SSRF guard allows only globally routable IPs and validates DNS inside the
  connector; redirects are disabled.
- `ALLOW_PRIVATE_ENDPOINTS=true` requires `ALLOWED_USER_IDS` and refuses to start
  without it. Use a non-empty allowlist for any deployment exposed to untrusted
  Telegram users.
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
