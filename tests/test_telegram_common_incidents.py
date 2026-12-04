from datetime import datetime, timezone
import time
from types import SimpleNamespace

from aiogram.types import CallbackQuery, Chat, Message, User
import pytest

from src.core.ai_triage import AITriageService
from src.core.incident_engine import IncidentEngine
from src.core.models import MonitorDTO
from src.core.version import BOT_VERSION
from src.interfaces.telegram.middlewares import ThrottleMiddleware
from src.interfaces.telegram.routers import common, heartbeats, incidents


async def _incident(repo, user_id=42, monitor_id=None):
    incident, _ = await repo.upsert_open_incident(
        workspace_id=user_id,
        user_id=user_id,
        title="API <down>",
        source="probe",
        severity="P1",
        monitor_id=monitor_id,
        external_fingerprint=f"fp-{user_id}-{monitor_id}",
        details="https://api.test?token=SECRET123 failed",
    )
    return incident


@pytest.mark.asyncio
async def test_common_commands(repo, message_factory, fsm_factory):
    no_user = message_factory("/start")
    no_user.from_user = None
    await common.cmd_start(no_user, repo)
    await common.cmd_status(no_user, repo)
    await common.cmd_stats(no_user, repo)
    await common.cmd_export(no_user, IncidentEngine(repo))
    assert no_user.answers == []

    start = message_factory("/start", username="alice", full_name="Alice A")
    await common.cmd_start(start, repo)
    assert "Привет" in start.answers[0][0]

    help_message = message_factory("/help")
    await common.cmd_help(help_message)
    assert f"v{BOT_VERSION}" in help_message.answers[0][0]

    status = message_factory("/status")
    await common.cmd_status(status, repo)
    stats = message_factory("/stats")
    await common.cmd_stats(stats, repo)

    export = message_factory("/export")
    await common.cmd_export(export, IncidentEngine(repo))
    assert export.documents[0][0].filename == "monitors.csv"

    state = fsm_factory()
    await state.set_state("waiting")
    cancel = message_factory("/cancel")
    await common.cmd_cancel(cancel, state)
    assert state.state is None


@pytest.mark.asyncio
async def test_common_callbacks_and_fallback(repo, call_factory, message_factory):
    home = call_factory("menu:home")
    await common.cb_menu_home(home, repo)
    assert home.message.edits

    stats = call_factory("menu:stats")
    await common.cb_menu_stats(stats, repo)
    assert stats.message.edits

    unchanged = call_factory("menu:home")
    unchanged.message.edit_error = True
    await common.cb_menu_home(unchanged, repo)

    no_user = call_factory("menu:home")
    no_user.from_user = None
    await common.cb_menu_home(no_user, repo)
    no_message = call_factory("menu:stats", with_message=False)
    await common.cb_menu_stats(no_message, repo)
    no_user_stats = call_factory("menu:stats")
    no_user_stats.from_user = None
    await common.cb_menu_stats(no_user_stats, repo)
    assert no_user_stats.answers == []

    endpoint = message_factory("https://example.test/<script>?token=SECRET123")
    await common.fallback_message(endpoint)
    assert "&lt;script&gt;" in endpoint.answers[0][0]
    assert "SECRET123" not in endpoint.answers[0][0]
    assert "token=%2A%2A%2A" in endpoint.answers[0][0]
    unknown = message_factory("hello")
    await common.fallback_message(unknown)
    assert "Неизвестная команда" in unknown.answers[0][0]


def test_heartbeat_callback_integer_boundaries():
    assert heartbeats._cb_int(None, 2) is None
    assert heartbeats._cb_int("hb:del", 2) is None
    assert heartbeats._cb_int("hb:del:nope", 2) is None
    assert heartbeats._cb_int("hb:del:7", 2) == 7


@pytest.mark.asyncio
async def test_heartbeat_commands_and_callbacks(repo, message_factory, call_factory):
    no_user = message_factory("/heartbeats")
    no_user.from_user = None
    await heartbeats.cmd_heartbeats(no_user, repo)
    await heartbeats.cmd_hb_add(no_user, repo)
    assert no_user.answers == []

    empty = message_factory("/heartbeats")
    await heartbeats.cmd_heartbeats(empty, repo)
    assert "не настроены" in empty.answers[0][0]

    usage = message_factory("/hb_add")
    await heartbeats.cmd_hb_add(usage, repo)
    assert "Использование" in usage.answers[0][0]

    added = message_factory("/hb_add Backup 30")
    await heartbeats.cmd_hb_add(added, repo)
    items = await repo.list_heartbeats(42)
    assert len(items) == 1
    assert items[0].expected_interval_sec == 60

    default = message_factory("/hb_add Cron")
    await heartbeats.cmd_hb_add(default, repo)
    items = await repo.list_heartbeats(42)
    assert len(items) == 2
    assert items[0].expected_interval_sec == 3600

    listing = call_factory("hb:list")
    await heartbeats.cb_hb_list(listing, repo)
    assert listing.message.edits

    unchanged = call_factory("hb:list")
    unchanged.message.edit_error = True
    await heartbeats.cb_hb_list(unchanged, repo)

    no_message = call_factory("hb:list", with_message=False)
    await heartbeats.cb_hb_list(no_message, repo)

    invalid = call_factory("hb:del:nope")
    await heartbeats.cb_hb_del(invalid, repo)
    assert invalid.answers[0][1]["show_alert"] is True

    foreign = call_factory(f"hb:del:{items[0].id}", user_id=99)
    await heartbeats.cb_hb_del(foreign, repo)
    assert foreign.answers[0][0] == "Не найден"

    deleted = call_factory(f"hb:del:{items[0].id}")
    await heartbeats.cb_hb_del(deleted, repo)
    assert len(await repo.list_heartbeats(42)) == 1

    no_message_delete = call_factory(f"hb:del:{items[1].id}", with_message=False)
    await heartbeats.cb_hb_del(no_message_delete, repo)
    assert await repo.list_heartbeats(42) == []

    remaining = message_factory("/hb_add Keep")
    await heartbeats.cmd_hb_add(remaining, repo)
    keep = (await repo.list_heartbeats(42))[0]
    unchanged = call_factory(f"hb:del:{keep.id}")
    unchanged.message.edit_error = True
    await heartbeats.cb_hb_del(unchanged, repo)
    assert await repo.list_heartbeats(42) == []


def test_incident_callback_integer_boundaries():
    assert incidents._cb_int(None, 2) is None
    assert incidents._cb_int("inc:ack", 2) is None
    assert incidents._cb_int("inc:ack:nope", 2) is None
    assert incidents._cb_int("inc:ack:7", 2) == 7


@pytest.mark.asyncio
async def test_incident_commands_and_callbacks(
    repo, message_factory, call_factory, scheduler_factory
):
    mid = await repo.create_monitor(
        MonitorDTO(None, 42, "API", "backend", "https://api.test")
    )
    inc = await _incident(repo, monitor_id=mid)

    no_user = message_factory("/incidents")
    no_user.from_user = None
    await incidents.cmd_incidents(no_user, repo)
    assert no_user.answers == []

    listing_message = message_factory("/incidents")
    await incidents.cmd_incidents(listing_message, repo)
    assert "API &lt;down&gt;" in listing_message.answers[0][0]

    listing = call_factory("inc:list")
    await incidents.cb_incidents_list(listing, repo)
    assert listing.message.edits

    unchanged = call_factory("inc:list")
    unchanged.message.edit_error = True
    await incidents.cb_incidents_list(unchanged, repo)

    no_message = call_factory("inc:list", with_message=False)
    await incidents.cb_incidents_list(no_message, repo)

    invalid = call_factory("inc:ack:nope")
    await incidents.cb_incident_ack(invalid, repo)
    assert invalid.answers[0][1]["show_alert"] is True

    foreign = call_factory(f"inc:ack:{inc.id}", user_id=99)
    await incidents.cb_incident_ack(foreign, repo)
    assert foreign.answers[0][0] == "Не найден"

    ack = call_factory(f"inc:ack:{inc.id}")
    await incidents.cb_incident_ack(ack, repo)
    assert ack.answers[0][0] == "✓ Ack"

    silence = call_factory(f"inc:sil:{inc.id}:15")
    await incidents.cb_incident_silence(silence, repo)
    assert "15" in silence.answers[0][0]

    resolve = call_factory(f"inc:res:{inc.id}")
    await incidents.cb_incident_resolve(resolve, repo)
    assert resolve.answers[0][0] == "✓ Закрыт"

    active = await _incident(repo, monitor_id=mid)
    ai_missing = call_factory(f"inc:ai:{active.id}", user_id=99)
    await incidents.cb_incident_ai(ai_missing, repo, AITriageService())
    assert ai_missing.answers[0][1]["show_alert"] is True

    ai = call_factory(f"inc:ai:{active.id}")
    await incidents.cb_incident_ai(ai, repo, AITriageService())
    assert "AI-триаж" in ai.message.answers[0][0]

    recheck = call_factory("inc:recheck")
    scheduler = scheduler_factory(run_count=2)
    await incidents.cb_incident_recheck(recheck, scheduler)
    assert scheduler.calls == [(42, True)]


@pytest.mark.asyncio
async def test_throttle_middleware_paths(monkeypatch):
    calls = []

    async def handler(event, data):
        calls.append((event, data))
        return "ok"

    middleware = ThrottleMiddleware(rate_limit_sec=0)
    event = User(id=42, is_bot=False, first_name="Test")
    assert await middleware(handler, event, {}) == "ok"

    middleware = ThrottleMiddleware(rate_limit_sec=60)
    no_user = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=42, type="private"),
    )
    assert await middleware(handler, no_user, {}) == "ok"

    callback = CallbackQuery(
        id="1",
        from_user=event,
        chat_instance="chat",
        message=Message(
            message_id=2,
            date=datetime.now(timezone.utc),
            chat=Chat(id=42, type="private"),
        ),
    )
    callback_answers = []

    async def fake_answer(self, text=None, **kwargs):
        callback_answers.append(text)

    monkeypatch.setattr(CallbackQuery, "answer", fake_answer)
    middleware._last_seen[42] = time.monotonic()
    assert await middleware(handler, callback, {}) is None
    assert callback_answers == ["Слишком часто, подождите секунду"]

    message = Message(
        message_id=3,
        date=datetime.now(timezone.utc),
        chat=Chat(id=42, type="private"),
        from_user=event,
    )
    assert await middleware(handler, message, {}) is None


@pytest.mark.asyncio
async def test_throttle_prunes_stale_users():
    async def handler(event, data):
        return "ok"

    middleware = ThrottleMiddleware(rate_limit_sec=0.4, max_users=4)
    stale = time.monotonic() - middleware.retention_sec - 1.0
    middleware._last_seen = {user_id: stale for user_id in range(4)}
    event = SimpleNamespace(from_user=SimpleNamespace(id=99))
    assert await middleware(handler, event, {}) == "ok"
    assert set(middleware._last_seen) == {99}


@pytest.mark.asyncio
async def test_throttle_caps_recent_users():
    async def handler(event, data):
        return "ok"

    now = time.monotonic()
    middleware = ThrottleMiddleware(rate_limit_sec=0.4, max_users=4)
    middleware._last_seen = {user_id: now - user_id * 0.001 for user_id in range(4)}
    middleware._last_cleanup = now
    event = SimpleNamespace(from_user=SimpleNamespace(id=99))
    assert await middleware(handler, event, {}) == "ok"
    assert len(middleware._last_seen) == 4
    assert 99 in middleware._last_seen
    assert 3 not in middleware._last_seen
