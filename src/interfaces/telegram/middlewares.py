import time
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject


class ThrottleMiddleware(BaseMiddleware):
    """Per-user anti-flood rate limiter for Telegram messages & callbacks."""

    def __init__(self, rate_limit_sec: float = 0.4, max_users: int = 4096) -> None:
        super().__init__()
        self.rate_limit_sec = rate_limit_sec
        self.max_users = max_users
        self.retention_sec = max(60.0, rate_limit_sec * 10)
        self._last_seen: Dict[int, float] = {}
        self._last_cleanup = 0.0

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or self.rate_limit_sec <= 0:
            return await handler(event, data)

        now = time.monotonic()
        if (
            now - self._last_cleanup >= self.retention_sec
            or len(self._last_seen) >= self.max_users
        ):
            cutoff = now - self.retention_sec
            self._last_seen = {
                uid: ts for uid, ts in self._last_seen.items() if ts >= cutoff
            }
            self._last_cleanup = now
            if (
                user.id not in self._last_seen
                and len(self._last_seen) >= self.max_users
            ):
                oldest = min(self._last_seen, key=lambda uid: self._last_seen[uid])
                del self._last_seen[oldest]
        prev = self._last_seen.get(user.id)
        if prev is not None and now - prev < self.rate_limit_sec:
            if isinstance(event, CallbackQuery):
                await event.answer("Слишком часто, подождите секунду")
            elif isinstance(event, Message):
                return None
            return None

        self._last_seen[user.id] = now
        return await handler(event, data)
