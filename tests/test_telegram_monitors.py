import pytest

from src.core.crypto import SecretBox, generate_master_key
from src.core.models import MonitorDTO, ProbeResult
from src.interfaces.telegram.routers import monitors
from src.interfaces.telegram.states import CreateMonitorSG


async def _create_monitor(repo, user_id=42, **kwargs):
    values = {
        "id": None,
        "user_id": user_id,
        "title": "API",
        "category": "backend",
        "target_endpoint": "https://api.test",
    }
    values.update(kwargs)
    return await repo.create_monitor(MonitorDTO(**values))


def test_parse_callback_integer_boundaries():
    assert monitors._parse_cb_int(None, 1) is None
    assert monitors._parse_cb_int("m:view", 2) is None
    assert monitors._parse_cb_int("m:view:nope", 2) is None
    assert monitors._parse_cb_int("m:view:7", 2) == 7


@pytest.mark.asyncio
async def test_add_monitor_command_paths(repo, message_factory, monkeypatch):
    no_user = message_factory("/add API https://api.test")
    no_user.from_user = None
    await monitors.cmd_add_monitor(no_user, repo)
    assert no_user.answers == []

    usage = message_factory("/add")
    await monitors.cmd_add_monitor(usage, repo)
    assert "Использование" in usage.answers[0][0]

    invalid = message_factory("/add API https://bad")
    original_normalize = monitors.normalize_endpoint

    def reject_endpoint(_raw):
        raise ValueError("Некорректный адрес эндпоинта")

    monkeypatch.setattr(monitors, "normalize_endpoint", reject_endpoint)
    await monitors.cmd_add_monitor(invalid, repo)
    monkeypatch.setattr(monitors, "normalize_endpoint", original_normalize)
    assert "Некорректный адрес" in invalid.answers[0][0]

    missing = message_factory("/add API совсем-не-адрес")
    await monitors.cmd_add_monitor(missing, repo)
    assert "Эндпоинт не найден" in missing.answers[0][0]
    assert await repo.get_user_monitors(42) == []

    created = message_factory("/add API example.com 30")
    await monitors.cmd_add_monitor(created, repo)
    items = await repo.get_user_monitors(42)
    assert len(items) == 1
    assert items[0].target_endpoint == "https://example.com"
    assert items[0].check_interval_sec == 30
    assert created.answers[0][1]["reply_markup"] is not None

    default = message_factory("/add Worker tcp://worker.test:9000")
    await monitors.cmd_add_monitor(default, repo)
    items = await repo.get_user_monitors(42)
    assert len(items) == 2
    assert items[0].check_interval_sec == 60
    # TCP-эндпоинт попадает в свою категорию без шага в анкете.
    assert items[0].category == "infra"
    assert items[1].category == "backend"


def test_add_parser_accepts_multiword_titles():
    assert monitors.parse_add_args("/add Мой Первый API https://x.test 30") == (
        "Мой Первый API",
        "https://x.test",
        30,
    )
    assert monitors.parse_add_args("/add Сайт example.com") == (
        "Сайт",
        "example.com",
        60,
    )
    assert monitors.parse_add_args("/add Worker tcp://w.test:9000 0") == (
        "Worker",
        "tcp://w.test:9000",
        0,
    )
    long_title = monitors.parse_add_args("/add " + "слово " * 40 + "https://x.test")
    assert len(long_title[0]) == 80


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("/add", "Использование"),
        ("/add ТолькоНазвание", "Использование"),
        ("/add API совсем не адрес", "Эндпоинт не найден"),
        ("/add https://x.test лишний", "Название монитора не может быть пустым"),
        ("/add API https://x.test 1 2", "Слишком много аргументов"),
        ("/add API https://x.test минуту", "должен быть числом"),
        ("/add API https://x.test -5", "не меньше нуля"),
    ],
)
def test_add_parser_rejects_ambiguous_arguments(text, reason):
    with pytest.raises(ValueError, match=reason):
        monitors.parse_add_args(text)


@pytest.mark.asyncio
async def test_expect_and_contract_commands(repo, message_factory):
    mid = await _create_monitor(repo)
    for handler, command in (
        (monitors.cmd_expect, "/expect"),
        (monitors.cmd_contract, "/contract"),
    ):
        invalid = message_factory(f"{command} nope value")
        await handler(invalid, repo)
        assert "Использование" in invalid.answers[0][0]

        cleared = message_factory(f"{command} {mid} -")
        await handler(cleared, repo)
        assert (
            "Обновлено" in cleared.answers[0][0] or "Контракт" in cleared.answers[0][0]
        )

        foreign = message_factory(f"{command} {mid} value", user_id=99)
        await handler(foreign, repo)
        assert (
            "не найден" in foreign.answers[0][0] or "Не найден" in foreign.answers[0][0]
        )

    mon = await repo.get_monitor_by_id(mid, user_id=42)
    assert mon.expected_text == ""
    assert mon.json_contract == ""

    updated = message_factory(f"/expect {mid} healthy")
    await monitors.cmd_expect(updated, repo)
    mon = await repo.get_monitor_by_id(mid, user_id=42)
    assert mon.expected_text == "healthy"


@pytest.mark.asyncio
async def test_header_command_paths(repo, message_factory):
    mid = await _create_monitor(repo)
    box = SecretBox(generate_master_key())

    no_user = message_factory(f"/header {mid} X-Key value")
    no_user.from_user = None
    await monitors.cmd_header(no_user, repo, box)
    assert no_user.answers == []

    usage = message_factory("/header")
    await monitors.cmd_header(usage, repo, box)
    assert "Использование" in usage.answers[0][0]

    no_box = message_factory(f"/header {mid} X-Key value")
    await monitors.cmd_header(no_box, repo)
    assert "ENCRYPTION_KEYS" in no_box.answers[0][0]

    foreign = message_factory(f"/header {mid} X-Key value", user_id=99)
    await monitors.cmd_header(foreign, repo, box)
    assert "не найден" in foreign.answers[0][0]

    invalid = message_factory(f"/header {mid} Host value")
    await monitors.cmd_header(invalid, repo, box)
    assert "Запрещённый" in invalid.answers[0][0]

    added = message_factory(f"/header {mid} X-Key value")
    added.delete_error = True
    await monitors.cmd_header(added, repo, box)
    mon = await repo.get_monitor_by_id(mid, user_id=42)
    assert mon.headers_encrypted

    removed = message_factory(f"/header {mid} X-Key -")
    await monitors.cmd_header(removed, repo, box)
    mon = await repo.get_monitor_by_id(mid, user_id=42)
    assert mon.headers_encrypted == ""


@pytest.mark.asyncio
async def test_public_command_paths(repo, message_factory):
    mid = await _create_monitor(repo)
    invalid = message_factory("/public nope")
    await monitors.cmd_public(invalid, repo)
    assert "Использование" in invalid.answers[0][0]

    foreign = message_factory(f"/public {mid}", user_id=99)
    await monitors.cmd_public(foreign, repo)
    assert "не найден" in foreign.answers[0][0]

    public = message_factory(f"/public {mid}")
    await monitors.cmd_public(public, repo)
    assert (await repo.get_monitor_by_id(mid, user_id=42)).is_public is True
    private = message_factory(f"/public {mid}")
    await monitors.cmd_public(private, repo)
    assert (await repo.get_monitor_by_id(mid, user_id=42)).is_public is False


@pytest.mark.asyncio
async def test_monitor_list_and_bulk_callbacks(repo, call_factory, scheduler_factory):
    await _create_monitor(repo)
    call = call_factory("m:list:failed:1")
    await monitors.cb_monitors_list(call, repo)
    assert call.message.edits
    assert call.answers

    no_user = call_factory("m:list:all:0")
    no_user.from_user = None
    await monitors.cb_monitors_list(no_user, repo)
    assert no_user.answers

    no_message = call_factory("m:list:all:0", with_message=False)
    await monitors.cb_monitors_list(no_message, repo)
    assert no_message.answers

    pause = call_factory("m:pauseall")
    await monitors.cb_pause_all(pause, repo)
    assert (await repo.get_user_monitors(42))[0].enabled is False
    resume = call_factory("m:resumeall")
    await monitors.cb_resume_all(resume, repo)
    assert (await repo.get_user_monitors(42))[0].enabled is True

    scheduler = scheduler_factory(run_count=1)
    run_all = call_factory("m:runall")
    await monitors.cb_run_all(run_all, scheduler)
    assert scheduler.calls == [(42, False)]


@pytest.mark.asyncio
async def test_monitor_action_callbacks(repo, call_factory, scheduler_factory):
    mid = await _create_monitor(repo)
    invalid = call_factory("m:view:nope")
    await monitors.cb_monitor_view(invalid, repo)
    assert invalid.answers[0][1]["show_alert"] is True

    foreign = call_factory(f"m:view:{mid}", user_id=99)
    await monitors.cb_monitor_view(foreign, repo)
    assert "IDOR" in foreign.answers[0][0]

    view = call_factory(f"m:view:{mid}")
    await monitors.cb_monitor_view(view, repo)
    assert view.message.edits

    unchanged = call_factory(f"m:view:{mid}")
    unchanged.message.edit_error = True
    await monitors.cb_monitor_view(unchanged, repo)

    missing = call_factory("m:run:999")
    await monitors.cb_monitor_run(missing, repo, scheduler_factory(result=None))
    assert "не найден" in missing.answers[0][0]

    scheduler = scheduler_factory(result=ProbeResult(ok=True, details="ok"))
    run = call_factory(f"m:run:{mid}")
    await monitors.cb_monitor_run(run, repo, scheduler)
    assert "OK" in run.answers[0][0]

    toggle = call_factory(f"m:toggle:{mid}")
    await monitors.cb_monitor_toggle(toggle, repo)
    assert (await repo.get_monitor_by_id(mid, user_id=42)).enabled is False

    threshold = call_factory(f"m:thr:{mid}")
    await monitors.cb_monitor_threshold(threshold, repo)
    assert (await repo.get_monitor_by_id(mid, user_id=42)).alert_threshold == 3
    await repo.update_monitor_fields(mid, 42, alert_threshold=3)
    wrap = call_factory(f"m:thr:{mid}")
    await monitors.cb_monitor_threshold(wrap, repo)
    assert (await repo.get_monitor_by_id(mid, user_id=42)).alert_threshold == 1

    public = call_factory(f"m:pub:{mid}")
    await monitors.cb_monitor_public(public, repo)
    assert (await repo.get_monitor_by_id(mid, user_id=42)).is_public is True

    delete_ask = call_factory(f"m:delask:{mid}")
    await monitors.cb_monitor_delask(delete_ask)
    assert "soft-delete" in delete_ask.message.edits[0][0]
    no_message = call_factory(f"m:delask:{mid}", with_message=False)
    await monitors.cb_monitor_delask(no_message)

    foreign_delete = call_factory(f"m:delok:{mid}", user_id=99)
    await monitors.cb_monitor_delok(foreign_delete, repo)
    assert foreign_delete.answers[0][0] == "Не найден"
    deleted = call_factory(f"m:delok:{mid}")
    await monitors.cb_monitor_delok(deleted, repo)
    assert await repo.get_monitor_by_id(mid, user_id=42) is None


@pytest.mark.asyncio
async def test_monitor_callback_guard_paths(repo, call_factory, scheduler_factory):
    mid = await _create_monitor(repo)
    scheduler = scheduler_factory(result=ProbeResult(ok=False, details="failed"))

    for data in (
        "m:run:nope",
        "m:toggle:nope",
        "m:thr:nope",
        "m:pub:nope",
        "m:delask:nope",
        "m:delok:nope",
    ):
        call = call_factory(data)
        handler = {
            "m:run": monitors.cb_monitor_run,
            "m:toggle": monitors.cb_monitor_toggle,
            "m:thr": monitors.cb_monitor_threshold,
            "m:pub": monitors.cb_monitor_public,
            "m:delask": monitors.cb_monitor_delask,
            "m:delok": monitors.cb_monitor_delok,
        }[":".join(data.split(":")[:2])]
        if handler in (
            monitors.cb_monitor_run,
            monitors.cb_monitor_toggle,
            monitors.cb_monitor_threshold,
            monitors.cb_monitor_public,
            monitors.cb_monitor_delok,
        ):
            (
                await handler(call, repo, scheduler)
                if handler is monitors.cb_monitor_run
                else await handler(call, repo)
            )
        else:
            await handler(call)
        assert call.answers[0][1]["show_alert"] is True

    for data, handler in (
        ("m:view:1", monitors.cb_monitor_view),
        ("m:run:1", monitors.cb_monitor_run),
        ("m:toggle:1", monitors.cb_monitor_toggle),
        ("m:thr:1", monitors.cb_monitor_threshold),
        ("m:pub:1", monitors.cb_monitor_public),
        ("m:delok:1", monitors.cb_monitor_delok),
    ):
        call = call_factory(data)
        call.from_user = None
        if handler is monitors.cb_monitor_run:
            await handler(call, repo, scheduler)
        else:
            await handler(call, repo)
        assert call.answers[0][1]["show_alert"] is True

    for data, handler in (
        ("m:toggle:999999", monitors.cb_monitor_toggle),
        ("m:thr:999999", monitors.cb_monitor_threshold),
        ("m:pub:999999", monitors.cb_monitor_public),
    ):
        call = call_factory(data)
        await handler(call, repo)
        assert call.answers[0][0] == "Монитор не найден"

    for data, handler in (
        ("m:pauseall", monitors.cb_pause_all),
        ("m:resumeall", monitors.cb_resume_all),
    ):
        call = call_factory(data)
        call.from_user = None
        await handler(call, repo)
        assert call.answers == []
    run_all = call_factory("m:runall")
    run_all.from_user = None
    await monitors.cb_run_all(run_all, scheduler)
    assert run_all.answers == []

    failed = call_factory(f"m:run:{mid}")
    await monitors.cb_monitor_run(failed, repo, scheduler)
    assert "FAIL" in failed.answers[0][0]


@pytest.mark.asyncio
async def test_monitor_fsm_full_flow(repo, call_factory, message_factory, fsm_factory):
    state = fsm_factory()
    start = call_factory("m:new")
    await monitors.cb_fsm_start(start, state)
    assert state.state == CreateMonitorSG.waiting_title

    title = message_factory("Nightly API")
    await monitors.fsm_title(title, state)
    assert state.data["title"] == "Nightly API"

    category = call_factory("fsm:cat:web3")
    await monitors.fsm_category(category, state)
    assert state.data["category"] == "web3"

    invalid_endpoint = message_factory("bad url")
    await monitors.fsm_endpoint(invalid_endpoint, state)
    assert "Некорректный адрес" in invalid_endpoint.answers[0][0]

    endpoint = message_factory("rpc://rpc.test")
    await monitors.fsm_endpoint(endpoint, state)
    assert state.data["target_endpoint"] == "rpc://rpc.test"

    interval = call_factory("fsm:int:300")
    await monitors.fsm_interval(interval, state)
    assert state.data["check_interval_sec"] == 300

    priority = call_factory("fsm:prio:3")
    await monitors.fsm_priority(priority, state, repo)
    items = await repo.get_user_monitors(42)
    assert len(items) == 1
    assert items[0].priority == 3
    assert items[0].category == "web3"
    assert state.state is None

    no_user = call_factory("fsm:prio:2")
    no_user.from_user = None
    await monitors.fsm_priority(no_user, state, repo)

    cancel = call_factory("fsm:cancel")
    await monitors.cb_fsm_cancel(cancel, state)
    assert state.state is None
