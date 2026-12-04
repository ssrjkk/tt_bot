import hashlib
import hmac
import json
import time
from typing import Any, Dict, List
from urllib.parse import parse_qsl


def validate_telegram_init_data(
    init_data: str, bot_token: str, *, max_age_sec: int = 86400
) -> Dict[str, Any]:
    if not init_data or not bot_token:
        raise ValueError("Missing initData or bot_token")
    pairs = dict(parse_qsl(init_data, strict_parsing=True))
    provided_hash = pairs.pop("hash", "")
    if not provided_hash:
        raise ValueError("Missing hash in initData")

    auth_date = int(pairs.get("auth_date", "0"))
    if auth_date <= 0 or abs(time.time() - auth_date) > max_age_sec:
        raise ValueError("Expired initData auth_date")

    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    expected_hash = hmac.new(
        secret_key, data_check.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, provided_hash):
        raise ValueError("Invalid initData HMAC signature")

    user = json.loads(pairs.get("user", "{}"))
    if not isinstance(user, dict) or "id" not in user:
        raise ValueError("Missing user.id in initData")
    return user


class RateLimiter:
    """In-memory sliding-window per-IP HTTP rate limiter."""

    def __init__(
        self,
        max_requests: int = 120,
        window_sec: float = 60.0,
        max_entries: int = 4096,
    ) -> None:
        self.max_requests = max_requests
        self.window_sec = window_sec
        self.max_entries = max_entries
        self._hits: Dict[str, List[float]] = {}
        self._last_cleanup = 0.0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        self._hits = {
            key: hits for key, hits in self._hits.items() if hits and hits[-1] >= cutoff
        }

    def allow(self, client_key: str) -> bool:
        now = time.monotonic()
        if now - self._last_cleanup >= self.window_sec:
            self._prune(now)
            self._last_cleanup = now
        bucket = [
            ts for ts in self._hits.get(client_key, []) if ts >= now - self.window_sec
        ]
        if len(bucket) >= self.max_requests:
            self._hits[client_key] = bucket
            return False
        if client_key not in self._hits and len(self._hits) >= self.max_entries:
            oldest = min(self._hits, key=lambda key: self._hits[key][-1])
            del self._hits[oldest]
        bucket.append(now)
        self._hits[client_key] = bucket
        return True
