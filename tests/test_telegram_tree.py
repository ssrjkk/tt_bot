"""Командная поверхность дерева: /link, /tree, /impact, /recheck, /maintenance.

Настоящий SQLiteRepository и настоящий MonitorScheduler; подменён только
сетевой зонд, как и в остальных тестах интерфейса.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.core.incident_engine import AlertStormBatcher, IncidentEngine
from src.core.models import MonitorDTO, ProbeResult
from src.core.scheduler import MonitorScheduler
from src.interfaces.telegram import formatters, keyboards
from src.interfaces.telegram.routers import tree
from src.probes.engine import ProbeEngine

USER = 42


async def _create(repo, title, **changes):
    payload = {
        "id": None,
        "user_id": USER,
        "title": title,
        "category": "backend",
        "target_endpoint": f"https://api.test/{title}",
    }
    payload.update(changes)
    return await repo.create_monitor(MonitorDTO(**payload))


class _Zone:
    """Детерминированный зонд вместо сети: помнит, кого проверяли."""

    def __init__(self):
        self.calls = []
        self.gate = None

    async def __call__(self, mon):
        self.calls.append(mon.id)
        if self.gate is not None:
            await self.gate.wait()
        return ProbeResult(True, "HTTP 200", status_code=200)


def _scheduler(repo, zone):
    return MonitorScheduler(
        repo=repo,
        prober=ProbeEngine(),
        incidents=IncidentEngine(repo, AlertStormBatcher()),
        max_concurrent=4,
        probe_override=zone,
    )


async def _settle(scheduler):
    while scheduler.pending_runs:
        await asyncio.gather(*list(scheduler.pending_runs), return_exceptions=True)


@pytest.mark.asyncio
async def test_link_command_builds_and_resets_tree(repo, message_factory):
    child = await _create(repo, "Child")
    parent = await _create(repo, "Parent")

    usage = message_factory("/link 5")
    await tree.cmd_link(usage, repo)
    assert "Формат" in usage.answers[0][0]

    wrong = message_factory("/link abc 1")
    await tree.cmd_link(wrong, repo)
    assert "Формат" in wrong.answers[0][0]

    linked = message_factory(f"/link {child} {parent}")
    await tree.cmd_link(linked, repo)
    assert "Связь обновлена" in linked.answers[0][0]
    assert f"#{child}" in linked.answers[0][0]
    assert (await repo.get_monitor_by_id(child)).parent_id == parent

    missing = message_factory(f"/link {child} 999999")
    await tree.cmd_link(missing, repo)
    assert "Связь отклонена" in missing.answers[0][0]

    orphan = message_factory(f"/link 999999 {parent}")
    await tree.cmd_link(orphan, repo)
    assert "не найден или нет доступа" in orphan.answers[0][0]

    reset = message_factory(f"/link {child} -")
    await tree.cmd_link(reset, repo)
    assert "сброшена" in reset.answers[0][0]
    assert (await repo.get_monitor_by_id(child)).parent_id is None

    anonymous = message_factory("/link 1 2")
    anonymous.from_user = None
    await tree.cmd_link(anonymous, repo)
    assert anonymous.answers == []


@pytest.mark.asyncio
async def test_tree_command_lists_nodes_and_links(repo, message_factory):
    empty = message_factory("/tree")
    await tree.cmd_tree(empty, repo)
    assert "Дерево мониторов пусто" in empty.answers[0][0]

    parent = await _create(repo, "Parent")
    first = await _create(repo, "First", parent_id=parent)
    second = await _create(repo, "Second", parent_id=parent)
    await _create(repo, "Loner")

    shown = message_factory("/tree")
    await tree.cmd_tree(shown, repo)
    text = shown.answers[0][0]
    assert "узлов 4 · связей 2" in text
    assert f"#{parent}" in text and f"#{first}" in text and f"#{second}" in text
    assert "├─" in text and "└─" in text
    assert shown.answers[0][1]["reply_markup"] is not None

    anonymous = message_factory("/tree")
    anonymous.from_user = None
    await tree.cmd_tree(anonymous, repo)
    assert anonymous.answers == []


@pytest.mark.asyncio
async def test_impact_command_counts_descendants(repo, message_factory):
    usage = message_factory("/impact")
    await tree.cmd_impact(usage, repo)
    assert "Формат" in usage.answers[0][0]

    unknown = message_factory("/impact 4242")
    await tree.cmd_impact(unknown, repo)
    assert "не найден или нет доступа" in unknown.answers[0][0]

    root = await _create(repo, "Root")
    up = await _create(repo, "Up", parent_id=root, status="completed")
    down = await _create(repo, "Down", parent_id=root, status="failed")
    await _create(repo, "Deep", parent_id=down)
    paused = await _create(repo, "Paused", parent_id=root, enabled=False)

    call = message_factory(f"/impact {root}")
    await tree.cmd_impact(call, repo)
    text = call.answers[0][0]
    assert "зависимых: 4" in text
    assert "UP: 1" in text and "DOWN: 1" in text
    assert "пауза: 1" in text
    assert f"#{up}" in text and f"#{down}" in text and f"#{paused}" in text
    assert "/recheck" in text

    leaf = message_factory(f"/impact {up}")
    await tree.cmd_impact(leaf, repo)
    assert "Зависимых сервисов нет" in leaf.answers[0][0]

    anonymous = message_factory(f"/impact {root}")
    anonymous.from_user = None
    await tree.cmd_impact(anonymous, repo)
    assert anonymous.answers == []


@pytest.mark.asyncio
async def test_recheck_command_queues_whole_subtree(repo, message_factory):
    zone = _Zone()
    scheduler = _scheduler(repo, zone)
    try:
        usage = message_factory("/recheck")
        await tree.cmd_recheck(usage, repo, scheduler)
        assert "Формат" in usage.answers[0][0]

        unknown = message_factory("/recheck 8888")
        await tree.cmd_recheck(unknown, repo, scheduler)
        assert "не найден или нет доступа" in unknown.answers[0][0]

        root = await _create(repo, "Root")
        child = await _create(repo, "Child", parent_id=root)
        grand = await _create(repo, "Grand", parent_id=child)
        stopped = await _create(repo, "Stopped", parent_id=root, enabled=False)

        zone.gate = asyncio.Event()
        call = message_factory(f"/recheck {root}")
        await tree.cmd_recheck(call, repo, scheduler)
        assert "в очередь <b>3</b> узлов" in call.answers[0][0]

        # Узлы уже в работе: вторая заявка не удваивает зонды.
        idle = message_factory(f"/recheck {root}")
        await tree.cmd_recheck(idle, repo, scheduler)
        assert "Нет активных узлов" in idle.answers[0][0]

        zone.gate.set()
        await _settle(scheduler)
        assert sorted(zone.calls) == sorted([root, child, grand])
        assert stopped not in zone.calls

        anonymous = message_factory(f"/recheck {root}")
        anonymous.from_user = None
        await tree.cmd_recheck(anonymous, repo, scheduler)
        assert anonymous.answers == []
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_maintenance_command_opens_and_closes_window(repo, message_factory):
    root = await _create(repo, "Root")
    child = await _create(repo, "Child", parent_id=root)

    usage = message_factory("/maintenance")
    await tree.cmd_maintenance(usage, repo)
    assert "Формат" in usage.answers[0][0]

    for bad in ("/maintenance abc 30", "/maintenance 1 0", "/maintenance 1 9999"):
        msg = message_factory(bad)
        await tree.cmd_maintenance(msg, repo)
        assert "Формат" in msg.answers[0][0], bad

    opened = message_factory(f"/maintenance {root} 30")
    await tree.cmd_maintenance(opened, repo)
    text = opened.answers[0][0]
    assert "включено до" in text and "на <b>2</b> узлах" in text
    assert "UTC" in text
    assert (await repo.get_active_maintenance_until(child, USER)) is not None

    closed = message_factory(f"/maintenance {root} -")
    await tree.cmd_maintenance(closed, repo)
    assert "снято с <b>2</b> узлов" in closed.answers[0][0]
    assert await repo.get_active_maintenance_until(child, USER) is None

    vanished = message_factory("/maintenance 999999 30")
    await tree.cmd_maintenance(vanished, repo)
    assert "не найден или нет доступа" in vanished.answers[0][0]

    anonymous = message_factory(f"/maintenance {root} 30")
    anonymous.from_user = None
    await tree.cmd_maintenance(anonymous, repo)
    assert anonymous.answers == []


@pytest.mark.asyncio
async def test_tree_callbacks_render_same_views(repo, call_factory):
    zone = _Zone()
    scheduler = _scheduler(repo, zone)
    try:
        root = await _create(repo, "Root")
        await _create(repo, "Child", parent_id=root)

        open_tree = call_factory("menu:tree")
        await tree.cb_tree(open_tree, repo)
        assert "узлов 2 · связей 1" in open_tree.message.edits[0][0]

        recheck = call_factory(f"tree:recheck:{root}")
        await tree.cb_recheck(recheck, scheduler)
        assert "в очередь <b>2</b> узлов" in recheck.message.edits[0][0]
        await _settle(scheduler)

        busy = call_factory("tree:recheck:oops")
        await tree.cb_recheck(busy, scheduler)
        assert "Не понимаю" in busy.answers[0][0]

        silent = call_factory("tree:recheck:1")
        silent.from_user = None
        await tree.cb_recheck(silent, scheduler)
        assert "Не понимаю" in silent.answers[0][0]

        held = call_factory(f"tree:maintenance:{root}:30")
        await tree.cb_maintenance(held, repo)
        assert "включено до" in held.message.edits[0][0]

        cleared = call_factory(f"tree:maintenance:{root}:0")
        await tree.cb_maintenance(cleared, repo)
        assert "снято с" in cleared.message.edits[0][0]

        broken = call_factory("tree:maintenance:x:30")
        await tree.cb_maintenance(broken, repo)
        assert "Не понимаю окно" in broken.answers[0][0]

        gone = call_factory("tree:maintenance:999999:30")
        await tree.cb_maintenance(gone, repo)
        assert "не найден или нет доступа" in gone.answers[0][0]
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_maintenance_callback_without_message_only_answers(repo, call_factory):
    root = await _create(repo, "Root")
    call = call_factory(f"tree:maintenance:{root}:30", with_message=False)
    await tree.cb_maintenance(call, repo)
    assert call.answers == [(None, {})]

    broken = call_factory("tree:maintenance", with_message=False)
    await tree.cb_maintenance(broken, repo)
    assert "Не понимаю окно" in broken.answers[0][0]


@pytest.mark.asyncio
async def test_detached_run_failures_are_logged(repo, caplog):
    scheduler = _scheduler(repo, _Zone())

    async def broken(mon):
        raise RuntimeError("socket exploded")

    scheduler._probe_override = broken
    mid = await _create(repo, "Root")
    try:
        queued = await scheduler.run_monitor_subtree(mid, USER)
        assert queued == 1
        await _settle(scheduler)
        assert not scheduler.pending_runs
        assert "Detached probe failed: socket exploded" in caplog.text
    finally:
        await scheduler.stop()


def test_parser_helpers_boundaries():
    assert tree.parse_int(None) is None
    assert tree.parse_int(" 7 ") == 7
    assert tree.parse_int("seven") is None
    assert tree.parse_command_id(None) is None
    assert tree.parse_command_id("/tree") is None
    assert tree.parse_command_id("/impact 12 extra") == 12
    assert tree.parse_link_args("/link 1 2") == (1, 2, True)
    assert tree.parse_link_args("/link 1 -") == (1, None, True)
    assert tree.parse_link_args("/link 1 two") == (None, None, False)
    assert tree.parse_link_args("/link 1 2 3") == (None, None, False)
    assert tree.parse_maintenance_args("/maintenance 1 30 extra") == (None, None)
    assert tree.parse_maintenance_args("/maintenance 1 -") == (1, None)
    assert tree.parse_maintenance_args("/maintenance 1 30") == (1, 30)


def test_walk_tree_stops_on_cycles_and_truncates_depth():
    a = MonitorDTO(1, USER, "A", "backend", "https://a")
    b = MonitorDTO(2, USER, "B", "backend", "https://b")
    by_id = {1: a, 2: b}
    lines = []
    formatters.walk_tree(by_id, {1: [2], 2: [1]}, set(), lines, 1, 0, {})
    assert any("цикл" in line for line in lines)

    chain = [
        MonitorDTO(idx, USER, f"C{idx}", "backend", f"https://x/{idx}")
        for idx in range(1, 12)
    ]
    for parent, child in zip(chain, chain[1:]):
        child.parent_id = parent.id
    text = formatters.render_tree_text(chain)
    assert "глубина обрезана" in text


def test_render_tree_marks_nodes_without_known_parent():
    ring = [
        MonitorDTO(idx, USER, f"N{idx}", "backend", f"https://x/{idx}")
        for idx in range(1, 4)
    ]
    for node, other in zip(ring, ring[1:] + ring[:1]):
        node.parent_id = other.id
    text = formatters.render_tree_text(ring)
    assert "Вне дерева" in text and "предок #" in text


def test_tree_render_respects_char_budget():
    lines = ["x" * 100 for _ in range(80)]
    body = formatters.join_tree_lines(lines)
    assert len(body) < len(lines)
    assert sum(len(line) for line in body[:-1]) <= formatters.TREE_CHAR_BUDGET
    assert "ещё" in body[-1]


def test_tree_line_marks_status_pause_and_escaping():
    mon = MonitorDTO(
        7,
        USER,
        "<b>API</b>",
        "backend",
        "https://api.test",
        status="failed",
        enabled=False,
        maintenance_until=(
            datetime.now(timezone.utc) + timedelta(minutes=5)
        ).isoformat(),
    )
    line = formatters.tree_line(mon, "└─ ")
    assert "✗" in line and "пауза" in line and "обслуживание" in line
    assert "&lt;b&gt;API&lt;/b&gt;" in line
    assert "<b>API</b>" not in line
    unknown = MonitorDTO(8, USER, "x", "backend", "https://x", status="draining")
    assert "—" in formatters.tree_line(unknown, "")


def test_maintenance_text_and_helpers():
    assert formatters.maintenance_until_text(None) is None
    assert formatters.maintenance_until_text("не дата") is None
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    assert formatters.maintenance_until_text(past) is None
    future = "2030-01-01T10:20:30Z"
    assert formatters.maintenance_until_text(future) == "2030-01-01 10:20 UTC"

    root = MonitorDTO(1, USER, "Root", "backend", "https://x", status="failed")
    child = MonitorDTO(2, USER, "Child", "backend", "https://y", parent_id=1)
    text = formatters.render_maintenance_text(2, future, root, [root, child])
    assert "включено до" in text and "зависимых: 1" in text
    assert formatters.render_maintenance_text(2, None, root, [root, child])
    assert formatters.render_recheck_text(3, 0).startswith("Нет активных")
    assert "в очередь <b>2</b>" in formatters.render_recheck_text(3, 2)


def test_impact_keyboard_and_menu_expose_tree_actions():
    kb = keyboards.impact_kb(12)
    flat = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "tree:recheck:12" in flat
    assert "tree:maintenance:12:30" in flat
    assert "tree:maintenance:12:0" in flat
    assert "menu:tree" in flat
    menu = [
        btn.callback_data
        for row in keyboards.main_menu_kb().inline_keyboard
        for btn in row
    ]
    assert "menu:tree" in menu


def test_effective_maintenance_inherited_from_parent():
    parent = MonitorDTO(
        1,
        USER,
        "P",
        "backend",
        "https://x",
        maintenance_until=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    )
    child = MonitorDTO(2, USER, "C", "backend", "https://y", parent_id=1)
    grand = MonitorDTO(3, USER, "G", "backend", "https://z", parent_id=2)
    mapping = formatters.effective_maintenance_map([parent, child, grand])
    assert set(mapping) == {1, 2, 3}
    text = formatters.render_tree_text([parent, child, grand])
    assert text.count("обслуживание") == 3

    loop = MonitorDTO(4, USER, "L", "backend", "https://l", parent_id=5)
    orphan = MonitorDTO(5, USER, "O", "backend", "https://o", parent_id=4)
    inherited = formatters.effective_maintenance_map([loop, orphan])
    assert inherited == {}
