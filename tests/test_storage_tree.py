"""Дерево мониторов, maintenance-окна и лимиты: тесты на настоящем SQLiteRepository.

Моков нет: проверяются реальные SQL-запросы и реальные строки в файле БД.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.core.models import ExecutionLogDTO, MonitorDTO
from src.storage import sqlite_repo
from src.storage.sqlite_repo import (
    MAX_TREE_DEPTH,
    MonitorQuotaExceeded,
    SQLiteRepository,
)


async def _create(repo, title, **changes):
    payload = {
        "id": None,
        "user_id": 42,
        "title": title,
        "category": "backend",
        "target_endpoint": f"https://api.test/{title}",
    }
    payload.update(changes)
    return await repo.create_monitor(MonitorDTO(**payload))


def _future(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


@pytest.mark.asyncio
async def test_create_monitor_persists_parent_and_maintenance(repo):
    root = await _create(repo, "Root")
    child = await _create(
        repo,
        "Child",
        parent_id=root,
        maintenance_until=_future(30),
    )
    loaded = await repo.get_monitor_by_id(child, user_id=42)
    assert loaded.parent_id == root
    assert loaded.maintenance_until is not None
    assert (await repo.get_monitor_parent(child)).id == root
    assert [m.id for m in await repo.get_monitor_children(root, 42)] == [child]


@pytest.mark.asyncio
async def test_create_monitor_rejects_foreign_parent(repo):
    foreign = await _create(repo, "Foreign", user_id=777)
    with pytest.raises(ValueError, match="другому пользователю"):
        await _create(repo, "Orphan", parent_id=foreign)
    assert await repo.get_monitor_by_id(foreign, user_id=42) is None


@pytest.mark.asyncio
async def test_parent_link_rejects_self_foreign_user_and_cycle(repo):
    node = await _create(repo, "Node")
    other = await _create(repo, "Other", user_id=777)
    child = await _create(repo, "Child")

    with pytest.raises(ValueError, match="сам себе"):
        await repo.set_monitor_parent(node, node, 42)
    with pytest.raises(ValueError, match="другому пользователю"):
        await repo.set_monitor_parent(node, other, 42)
    assert await repo.set_monitor_parent(node, other, 777) is False
    assert (await repo.get_monitor_by_id(node)).parent_id is None

    assert await repo.set_monitor_parent(child, node, 42) is True
    with pytest.raises(ValueError, match="замкнула бы цикл"):
        await repo.set_monitor_parent(node, child, 42)

    assert await repo.set_monitor_parent(child, None, 42) is True
    assert (await repo.get_monitor_by_id(child)).parent_id is None


@pytest.mark.asyncio
async def test_reciprocal_links_cannot_create_a_cycle(repo):
    first = await _create(repo, "First")
    second = await _create(repo, "Second")

    results = await asyncio.gather(
        repo.set_monitor_parent(first, second, 42),
        repo.set_monitor_parent(second, first, 42),
        return_exceptions=True,
    )
    assert sum(1 for res in results if res is True) == 1
    assert sum(1 for res in results if isinstance(res, ValueError)) == 1
    parent_first = (await repo.get_monitor_by_id(first)).parent_id
    parent_second = (await repo.get_monitor_by_id(second)).parent_id
    assert not (parent_first == second and parent_second == first)


@pytest.mark.asyncio
async def test_chain_stops_at_max_tree_depth(repo):
    ids = [await _create(repo, f"N{idx}") for idx in range(MAX_TREE_DEPTH + 2)]
    linked = 0
    for parent, child in zip(ids, ids[1:]):
        try:
            assert await repo.set_monitor_parent(child, parent, 42) is True
        except ValueError as exc:
            assert f"Цепочка длиннее {MAX_TREE_DEPTH}" in str(exc)
            break
        linked += 1
    assert linked == MAX_TREE_DEPTH
    assert len(await repo.get_monitor_ancestors(ids[linked])) == MAX_TREE_DEPTH
    assert (await repo.get_monitor_by_id(ids[linked + 1])).parent_id is None


@pytest.mark.asyncio
async def test_subtree_is_user_scoped_and_breadth_first(repo):
    root = await _create(repo, "Root")
    left = await _create(repo, "Left", parent_id=root)
    right = await _create(repo, "Right", parent_id=root)
    leaf = await _create(repo, "Leaf", parent_id=left)
    outsider = await _create(repo, "Outsider", user_id=777)

    subtree = await repo.get_monitor_subtree(root, 42)
    ids = [m.id for m in subtree]
    assert ids[0] == root
    assert set(ids) == {root, left, right, leaf}
    assert ids.index(leaf) > ids.index(left)
    assert outsider not in ids
    assert await repo.get_monitor_subtree(root, 777) == []
    assert await repo.get_monitor_subtree(999999, 42) == []


@pytest.mark.asyncio
async def test_subtree_walk_survives_a_hand_written_cycle(repo):
    first = await _create(repo, "First")
    second = await _create(repo, "Second", parent_id=first)
    await repo._db().execute(
        "UPDATE monitors SET parent_id = ? WHERE id = ?", (second, first)
    )
    subtree = await repo.get_monitor_subtree(first, 42)
    ids = [m.id for m in subtree]
    assert len(ids) == len(set(ids))
    assert set(ids) <= {first, second}
    assert len(await repo.get_monitor_ancestors(first)) <= MAX_TREE_DEPTH


@pytest.mark.asyncio
async def test_moving_a_subtree_rejects_depth_overflow(repo):
    ids = [await _create(repo, f"S{idx}") for idx in range(MAX_TREE_DEPTH + 1)]
    for parent, child in zip(ids, ids[1:]):
        await repo.set_monitor_parent(child, parent, 42)
    assert await repo._subtree_depth(ids[0], 42) == MAX_TREE_DEPTH
    branch = await _create(repo, "Branch")
    with pytest.raises(ValueError, match="длиннее"):
        await repo.set_monitor_parent(ids[0], branch, 42)
    assert (await repo.get_monitor_by_id(ids[0])).parent_id is None


@pytest.mark.asyncio
async def test_find_root_cause_picks_topmost_failed_ancestor(repo):
    top = await _create(repo, "Top")
    mid = await _create(repo, "Mid", parent_id=top)
    low = await _create(repo, "Low", parent_id=mid)

    assert await repo.find_root_cause(low) is None
    await repo.update_monitor_fields(mid, 42, status="failed")
    assert (await repo.find_root_cause(low)).id == mid
    await repo.update_monitor_fields(top, 42, status="failed")
    assert (await repo.find_root_cause(low)).id == top
    assert await repo.find_root_cause(top) is None

    await repo.update_monitor_fields(top, 42, status="failed", enabled=False)
    assert (await repo.find_root_cause(low)).id == mid


@pytest.mark.asyncio
async def test_ancestor_walk_returns_parent_order(repo):
    top = await _create(repo, "Top")
    mid = await _create(repo, "Mid", parent_id=top)
    low = await _create(repo, "Low", parent_id=mid)
    assert [m.id for m in await repo.get_monitor_ancestors(low)] == [mid, top]
    assert await repo.get_monitor_parent(top) is None


@pytest.mark.asyncio
async def test_soft_delete_detaches_children_and_their_attribution(repo):
    root = await _create(repo, "Root")
    child = await _create(repo, "Child", parent_id=root)
    await repo.update_monitor_fields(root, 42, status="failed")
    assert (await repo.find_root_cause(child)).id == root

    assert await repo.soft_delete_monitor(root, 42) is True
    assert (await repo.get_monitor_by_id(child)).parent_id is None
    assert await repo.find_root_cause(child) is None
    assert await repo.get_monitor_children(root, 42) == []


@pytest.mark.asyncio
async def test_maintenance_window_is_inherited_not_copied(repo):
    root = await _create(repo, "Root")
    child = await _create(repo, "Child", parent_id=root)
    leaf = await _create(repo, "Leaf", parent_id=child)
    until = _future(30)

    assert await repo.set_maintenance_window(root, 42, until) == 3
    assert (await repo.get_monitor_by_id(root)).maintenance_until == until
    assert (await repo.get_monitor_by_id(child)).maintenance_until is None
    assert await repo.get_active_maintenance_until(leaf, 42) is not None
    assert await repo.get_active_maintenance_until(root, 777) is None
    assert await repo.get_active_maintenance_until(999999, 42) is None

    assert await repo.set_maintenance_window(root, 42, None) == 3
    assert await repo.get_active_maintenance_until(leaf, 42) is None

    own = _future(15)
    assert await repo.set_maintenance_window(child, 42, own) == 2
    assert await repo.set_maintenance_window(root, 42, _future(5)) == 3
    assert (await repo.get_active_maintenance_until(leaf, 42)).startswith(own[:19])


@pytest.mark.asyncio
async def test_expired_or_unparsable_maintenance_is_inactive(repo):
    node = await _create(repo, "Node")
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    assert await repo.set_maintenance_window(node, 42, past) == 1
    assert await repo.get_active_maintenance_until(node, 42) is None
    assert await repo.set_maintenance_window(node, 42, "не дата") == 1
    assert await repo.get_active_maintenance_until(node, 42) is None
    assert await repo.set_maintenance_window(node, 42, "2099-01-01T00:00:00") == 1
    assert await repo.get_active_maintenance_until(node, 42) is not None
    assert await repo.set_maintenance_window(node, 42, "2099-01-01T00:00:00Z") == 1
    assert (await repo.get_monitor_by_id(node)).maintenance_until.endswith("Z")


@pytest.mark.asyncio
async def test_monitor_quota_blocks_extra_monitors(tmp_path):
    repo = SQLiteRepository(
        str(tmp_path / "quota.db"),
        batch_interval_sec=0.05,
        max_tasks_per_user=2,
    )
    await repo.init_db()
    try:
        await _create(repo, "One")
        await _create(repo, "Two")
        with pytest.raises(MonitorQuotaExceeded, match="лимит 2"):
            await _create(repo, "Three")
        assert await repo.count_user_monitors(42) == 2
        assert await _create(repo, "OtherUser", user_id=777) is not None
        assert await repo.count_user_monitors(777) == 1
        # Коллега в том же рабочем пространстве ест мою квоту: считает не только
        # user_id, но и workspace_id.
        peer = await _create(repo, "Peer", user_id=888, workspace_id=42)
        assert peer is not None
        assert await repo.count_user_monitors(42) == 3
        assert await repo.count_user_monitors(888) == 1
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_quota_counts_active_monitors_only(tmp_path):
    repo = SQLiteRepository(
        str(tmp_path / "quota-active.db"),
        batch_interval_sec=0.05,
        max_tasks_per_user=2,
    )
    await repo.init_db()
    try:
        first = await _create(repo, "First")
        await _create(repo, "Second")
        assert await repo.soft_delete_monitor(first, 42) is True
        assert await _create(repo, "Third") is not None
        assert await repo.count_user_monitors(42) == 2
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_saturated_outcome_queue_drops_row_instead_of_hanging(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(sqlite_repo, "QUEUE_PUT_TIMEOUT_SEC", 0.05)
    repo = SQLiteRepository(
        str(tmp_path / "queue.db"),
        batch_interval_sec=600.0,
        max_queue_size=1,
    )
    await repo.init_db()
    try:
        monitor_id = await _create(repo, "Node")
        await repo._batch_queue.put((monitor_id, True, _log(monitor_id, 1)))
        with caplog.at_level("ERROR"):
            await asyncio.wait_for(
                repo.record_probe_outcome(monitor_id, True, _log(monitor_id, 2)),
                timeout=2.0,
            )
        assert "saturated" in caplog.text
        assert repo._batch_queue.qsize() == 1
        assert await repo.flush_batch_queue() == 1
        assert [log.details for log in await repo.get_monitor_logs(monitor_id, 42)] == [
            "row 1"
        ]
    finally:
        await repo.close()


def _log(monitor_id: int, idx: int) -> ExecutionLogDTO:
    return ExecutionLogDTO(None, monitor_id, "success", 1.0, f"row {idx}")
