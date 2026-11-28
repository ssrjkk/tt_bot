from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message, User

from src.middlewares import AllowlistMiddleware, ThrottleMiddleware


@pytest.mark.asyncio
async def test_throttle_blocks_rapid_callback_and_allows_after_reset():
    mw = ThrottleMiddleware(rate_limit_sec=1.0)
    handler = AsyncMock(return_value="ok")

    call = MagicMock(spec=CallbackQuery)
    call.from_user = User(id=77, is_bot=False, first_name="U")
    call.answer = AsyncMock()

    res1 = await mw(handler, call, {})
    assert res1 == "ok"
    assert handler.await_count == 1

    res2 = await mw(handler, call, {})
    assert res2 is None
    assert handler.await_count == 1
    call.answer.assert_awaited_once()

    # Different user is not throttled
    msg = MagicMock(spec=Message)
    msg.from_user = User(id=88, is_bot=False, first_name="U2")
    res3 = await mw(handler, msg, {})
    assert res3 == "ok"
    assert handler.await_count == 2


@pytest.mark.asyncio
async def test_allowlist_blocks_foreign_users_and_passes_members():
    mw = AllowlistMiddleware(frozenset({77}))
    handler = AsyncMock(return_value="ok")
    allowed = MagicMock(spec=Message)
    allowed.from_user = User(id=77, is_bot=False, first_name="Allowed")
    allowed.answer = AsyncMock()
    assert await mw(handler, allowed, {}) == "ok"

    denied = MagicMock(spec=CallbackQuery)
    denied.from_user = User(id=88, is_bot=False, first_name="Denied")
    denied.answer = AsyncMock()
    assert await mw(handler, denied, {}) is None
    denied.answer.assert_awaited_once_with("Доступ запрещён", show_alert=True)
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_empty_allowlist_keeps_public_mode():
    mw = AllowlistMiddleware()
    handler = AsyncMock(return_value="ok")
    event = MagicMock(spec=Message)
    event.from_user = User(id=88, is_bot=False, first_name="Any")
    assert await mw(handler, event, {}) == "ok"


@pytest.mark.asyncio
async def test_throttle_disabled_and_no_user_passthrough():
    mw_zero = ThrottleMiddleware(rate_limit_sec=0.0)
    handler = AsyncMock(return_value="pass")
    ev = MagicMock()
    ev.from_user = None
    assert await mw_zero(handler, ev, {}) == "pass"

    mw_on = ThrottleMiddleware(rate_limit_sec=0.5)
    assert await mw_on(handler, ev, {}) == "pass"
