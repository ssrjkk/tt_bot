"""Fail-closed allowlist: реальные объекты aiogram и настоящая цепочка Dispatcher.

Подменён только сетевой транспорт (RecordingSession) — сам проверяемый код
(`AllowlistMiddleware`, `Message.answer`, `CallbackQuery.answer`, роутинг aiogram)
выполняется без заглушек.
"""

from datetime import datetime, timezone
import inspect
import logging
import re
from types import SimpleNamespace

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
import pytest

from src import main as main_module
from src.interfaces.telegram import middlewares as middleware_module
from src.interfaces.telegram.middlewares import AllowlistMiddleware, ThrottleMiddleware

DENIAL_TEXT = "Доступ запрещён"
CHAT_ID = 42


class RecordingSession(BaseSession):
    """Граница сети: пишет исходящие методы вместо звонка в Telegram API."""

    def __init__(self) -> None:
        super().__init__()
        self.methods: list = []

    async def make_request(self, bot, method, timeout=None):
        self.methods.append(method)
        return True

    async def stream_content(
        self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True
    ):
        yield b""

    async def close(self) -> None:
        return None


@pytest.fixture
def session() -> RecordingSession:
    return RecordingSession()


@pytest.fixture
def bot(session: RecordingSession) -> Bot:
    return Bot(token="42:TEST-TOKEN-NO-NETWORK", session=session)


def _user(user_id):
    return None if user_id is None else User(id=user_id, is_bot=False, first_name="U")


def _message(bot: Bot, user_id=None) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=CHAT_ID, type="private"),
        from_user=_user(user_id),
        text="hi",
    ).as_(bot)


def _callback(bot: Bot, user_id=None) -> CallbackQuery:
    return CallbackQuery(
        id="cq-1",
        from_user=_user(user_id),
        chat_instance="chat-instance",
        message=_message(bot, user_id),
        data="btn",
    ).as_(bot)


def _recording_handler():
    calls: list = []

    async def handler(event, data):
        calls.append(event)
        return "ok"

    return handler, calls


async def test_empty_allowlist_blocks_every_request(bot, session):
    handler, calls = _recording_handler()
    middleware = AllowlistMiddleware()

    assert await middleware(handler, _message(bot, 42), {}) is None
    assert await middleware(handler, _callback(bot, 42), {}) is None
    assert calls == []

    denial = session.methods[0]
    assert isinstance(denial, SendMessage)
    assert (denial.chat_id, denial.text) == (CHAT_ID, DENIAL_TEXT)
    alert = session.methods[1]
    assert isinstance(alert, AnswerCallbackQuery)
    assert (alert.callback_query_id, alert.text, alert.show_alert) == (
        "cq-1",
        DENIAL_TEXT,
        True,
    )


async def test_non_empty_allowlist_passes_only_listed_users(bot, session):
    handler, calls = _recording_handler()
    middleware = AllowlistMiddleware(frozenset({42}))

    assert await middleware(handler, _message(bot, 42), {}) == "ok"
    assert await middleware(handler, _callback(bot, 7), {}) is None
    assert len(calls) == 1
    assert [type(m).__name__ for m in session.methods] == ["AnswerCallbackQuery"]
    assert session.methods[0].show_alert is True


async def test_event_without_user_is_denied(bot, session):
    handler, calls = _recording_handler()
    middleware = AllowlistMiddleware(frozenset({42}))

    assert await middleware(handler, _message(bot, None), {}) is None
    # Событие, у которого атрибута `from_user` нет вовсе.
    anonymous = SimpleNamespace(chat=Chat(id=CHAT_ID, type="private"))
    assert await middleware(handler, anonymous, {}) is None
    assert calls == []
    assert [type(m).__name__ for m in session.methods] == ["SendMessage"]


async def test_open_mode_serves_every_user(bot, session, caplog):
    with caplog.at_level(logging.WARNING, logger=middleware_module.__name__):
        middleware = AllowlistMiddleware(frozenset(), allow_all_users=True)

    handler, calls = _recording_handler()
    assert await middleware(handler, _message(bot, 7), {}) == "ok"
    assert await middleware(handler, _callback(bot, 9), {}) == "ok"
    assert len(calls) == 2
    assert session.methods == []
    assert "Open mode" in caplog.text


def test_open_mode_overriding_an_allowlist_is_warned(caplog):
    with caplog.at_level(logging.WARNING, logger=middleware_module.__name__):
        AllowlistMiddleware(frozenset({42, 7}), allow_all_users=True)

    assert "2 ALLOWED_USER_IDS ignored" in caplog.text


def test_empty_allowlist_warns_about_fail_closed_startup(caplog):
    with caplog.at_level(logging.WARNING, logger=middleware_module.__name__):
        AllowlistMiddleware()

    assert "fail-closed" in caplog.text


def test_listed_users_do_not_trigger_startup_warnings(caplog):
    with caplog.at_level(logging.WARNING, logger=middleware_module.__name__):
        AllowlistMiddleware(frozenset({42}))

    assert caplog.records == []


def _update(update_id: int, *, user_id: int, text: str = "hi") -> Update:
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=CHAT_ID + user_id, type="private"),
            from_user=User(id=user_id, is_bot=False, first_name="U"),
            text=text,
        ),
    )


async def _wired_dispatcher(bot: Bot):
    """Та же цепочка, что и в src/main.py: allowlist -> throttle -> роутеры."""
    dp = Dispatcher()
    allowlist = AllowlistMiddleware(frozenset({42}))
    dp.message.middleware(allowlist)
    dp.callback_query.middleware(allowlist)
    throttle = ThrottleMiddleware(rate_limit_sec=0.4)
    dp.message.middleware(throttle)
    dp.callback_query.middleware(throttle)

    reached: list[int] = []

    @dp.message(F.text == "hi")
    async def ping(message: Message) -> None:
        reached.append(message.from_user.id)

    return dp, reached


async def test_dispatcher_denies_a_foreign_user_before_the_router(bot, session):
    dp, reached = await _wired_dispatcher(bot)

    await dp.feed_update(bot, _update(1, user_id=7))
    assert reached == []
    assert [m.chat_id for m in session.methods if isinstance(m, SendMessage)] == [49]

    await dp.feed_update(bot, _update(2, user_id=42))
    assert reached == [42]
    assert [m.chat_id for m in session.methods if isinstance(m, SendMessage)] == [49]


async def test_dispatcher_denies_everyone_when_the_allowlist_is_empty(bot, session):
    dp = Dispatcher()
    dp.message.middleware(AllowlistMiddleware())

    reached: list[int] = []

    @dp.message(F.text == "hi")
    async def ping(message: Message) -> None:
        reached.append(message.from_user.id)

    await dp.feed_update(bot, _update(1, user_id=42))
    assert reached == []
    assert [m.text for m in session.methods if isinstance(m, SendMessage)] == [
        DENIAL_TEXT
    ]


def test_allowlist_is_wired_before_throttle_and_routers_on_both_channels():
    """Без регистрации на обоих каналах чужой пользователь дойдёт до роутеров."""
    source = inspect.getsource(main_module)
    order = re.findall(
        r"dp\.(message|callback_query)\.middleware\((allowlist|throttle)\)", source
    )
    assert order == [
        ("message", "allowlist"),
        ("callback_query", "allowlist"),
        ("message", "throttle"),
        ("callback_query", "throttle"),
    ]
    assert source.index("dp.callback_query.middleware(throttle)") < source.index(
        "setup_routers(dp)"
    )
