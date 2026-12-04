import logging
import time
from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

logger = logging.getLogger(__name__)


class AllowlistMiddleware(BaseMiddleware):
    """Fail-closed: пустой allowlist отклоняет все запросы, открытый режим — только
    явный `allow_all_users` (событие без `from_user` тоже блокируется)."""

    def __init__(
        self,
        allowed_user_ids: frozenset[int] = frozenset(),
        allow_all_users: bool = False,
    ) -> None:
        super().__init__()
        self.allowed_user_ids = allowed_user_ids
        self.allow_all_users = allow_all_users
        if allow_all_users:
            ignored = (
                f"; {len(self.allowed_user_ids)} ALLOWED_USER_IDS ignored"
                if self.allowed_user_ids
                else ""
            )
            logger.warning(
                "Open mode: ALLOW_ALL_USERS is set, serving every user%s", ignored
            )
        elif not self.allowed_user_ids:
            logger.warning(
                "ALLOWED_USER_IDS is empty: refusing every request (fail-closed)"
            )

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if self.allow_all_users:
            return await handler(event, data)
        user = getattr(event, "from_user", None)
        if user is not None and user.id in self.allowed_user_ids:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer("Доступ запрещён", show_alert=True)
        elif isinstance(event, Message):
            await event.answer("Доступ запрещён")
        return None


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
