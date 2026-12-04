import html
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.core.models import MonitorDTO
from src.core.scheduler import MonitorScheduler
from src.interfaces.telegram.formatters import (
    render_impact_text,
    render_maintenance_text,
    render_recheck_text,
    render_tree_text,
)
from src.interfaces.telegram.keyboards import impact_kb, main_menu_kb
from src.storage.protocol import StorageRepository

router = Router(name="tree")

MAINTENANCE_MAX_MINUTES = 1440
_MAINTENANCE_USAGE = (
    "Формат: <code>/maintenance ID 30</code> — окно на 30 минут.\n"
    "Снятие: <code>/maintenance ID -</code>. Диапазон: 1..1440 минут."
)


def parse_int(value: Optional[str]) -> Optional[int]:
    try:
        return int((value or "").strip())
    except ValueError:
        return None


def parse_command_id(text: Optional[str]) -> Optional[int]:
    """Идентификатор из «/impact 12»: первый аргумент после команды."""
    parts = (text or "").split(maxsplit=2)
    return parse_int(parts[1]) if len(parts) >= 2 else None


def parse_link_args(text: Optional[str]) -> Tuple[Optional[int], Optional[int], bool]:
    """(ребёнок, родитель, разобралось_ли) для «/link 12 7» и «/link 12 -»."""
    parts = (text or "").split(maxsplit=2)
    if len(parts) < 3:
        return None, None, False
    child_id = parse_int(parts[1])
    if child_id is None:
        return None, None, False
    raw_parent = parts[2].strip()
    if raw_parent == "-":
        return child_id, None, True
    parent_id = parse_int(raw_parent)
    if parent_id is None:
        return None, None, False
    return child_id, parent_id, True


def parse_maintenance_args(text: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    """(ID, минуты); минуты None — снять окно, ID None — аргументы не годятся."""
    parts = (text or "").split(maxsplit=2)
    if len(parts) < 3:
        return None, None
    monitor_id = parse_int(parts[1])
    raw = parts[2].strip()
    if monitor_id is None:
        return None, None
    if raw == "-":
        return monitor_id, None
    minutes = parse_int(raw)
    if minutes is None or not 1 <= minutes <= MAINTENANCE_MAX_MINUTES:
        return None, None
    return monitor_id, minutes


def _until_iso(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def _author_id(event) -> Optional[int]:
    user = getattr(event, "from_user", None)
    return user.id if user else None


def _cb_part(data: Optional[str], idx: int) -> Optional[str]:
    if not data:
        return None
    parts = data.split(":")
    return parts[idx] if len(parts) > idx else None


async def _load_subtree(
    repo: StorageRepository, monitor_id: int, user_id: int
) -> Tuple[Optional[MonitorDTO], List[MonitorDTO]]:
    root = await repo.get_monitor_by_id(monitor_id, user_id=user_id)
    if root is None:
        return None, []
    return root, await repo.get_monitor_subtree(monitor_id, user_id)


async def _apply_maintenance(
    repo: StorageRepository, monitor_id: int, user_id: int, minutes: Optional[int]
) -> Optional[str]:
    """Текст результата или None, если узел недоступно и окно не сдвинулось."""
    until = None if minutes is None else _until_iso(minutes)
    count = await repo.set_maintenance_window(monitor_id, user_id, until)
    root, subtree = await _load_subtree(repo, monitor_id, user_id)
    if root is None or not subtree:
        return None
    return render_maintenance_text(count, until, subtree[0], subtree)


@router.message(Command("link"))
async def cmd_link(message: Message, repo: StorageRepository) -> None:
    user_id = _author_id(message)
    if user_id is None:
        return
    child_id, parent_id, parsed = parse_link_args(message.text)
    if not parsed:
        await message.answer(
            "Формат: <code>/link 12 7</code> — монитор 12 зависит от 7.\n"
            "Сброс связи: <code>/link 12 -</code>",
            parse_mode="HTML",
        )
        return
    try:
        linked = await repo.set_monitor_parent(child_id, parent_id, user_id)
    except ValueError as exc:
        await message.answer(
            f"Связь отклонена: {html.escape(str(exc))}", parse_mode="HTML"
        )
        return
    if not linked:
        await message.answer("Монитор не найден или нет доступа.")
        return
    monitors = await repo.get_user_monitors(user_id, limit=None)
    target = f"#{parent_id}" if parent_id is not None else "сброшена"
    await message.answer(
        f"✓ Связь обновлена: <b>#{child_id}</b> → зависимость {target}.\n\n"
        + render_tree_text(monitors),
        reply_markup=main_menu_kb(),
        parse_mode="HTML",
    )


@router.message(Command("tree"))
async def cmd_tree(message: Message, repo: StorageRepository) -> None:
    user_id = _author_id(message)
    if user_id is None:
        return
    monitors = await repo.get_user_monitors(user_id, limit=None)
    await message.answer(
        render_tree_text(monitors), reply_markup=main_menu_kb(), parse_mode="HTML"
    )


@router.message(Command("impact"))
async def cmd_impact(message: Message, repo: StorageRepository) -> None:
    user_id = _author_id(message)
    if user_id is None:
        return
    monitor_id = parse_command_id(message.text)
    if monitor_id is None:
        await message.answer(
            "Формат: <code>/impact ID</code> — показать зависимые сервисы.",
            parse_mode="HTML",
        )
        return
    root, subtree = await _load_subtree(repo, monitor_id, user_id)
    if root is None:
        await message.answer("Монитор не найден или нет доступа.")
        return
    await message.answer(
        render_impact_text(root, subtree),
        reply_markup=impact_kb(monitor_id),
        parse_mode="HTML",
    )


@router.message(Command("recheck"))
async def cmd_recheck(
    message: Message, repo: StorageRepository, scheduler: MonitorScheduler
) -> None:
    user_id = _author_id(message)
    if user_id is None:
        return
    monitor_id = parse_command_id(message.text)
    if monitor_id is None:
        await message.answer(
            "Формат: <code>/recheck ID</code> — перепроверить узел и поддерево.",
            parse_mode="HTML",
        )
        return
    root, _subtree = await _load_subtree(repo, monitor_id, user_id)
    if root is None:
        await message.answer("Монитор не найден или нет доступа.")
        return
    queued = await scheduler.run_monitor_subtree(monitor_id, user_id)
    await message.answer(
        render_recheck_text(monitor_id, queued),
        reply_markup=impact_kb(monitor_id),
        parse_mode="HTML",
    )


@router.message(Command("maintenance"))
async def cmd_maintenance(message: Message, repo: StorageRepository) -> None:
    user_id = _author_id(message)
    if user_id is None:
        return
    monitor_id, minutes = parse_maintenance_args(message.text)
    if monitor_id is None:
        await message.answer(_MAINTENANCE_USAGE, parse_mode="HTML")
        return
    text = await _apply_maintenance(repo, monitor_id, user_id, minutes)
    await message.answer(
        text or "Монитор не найден или нет доступа.",
        reply_markup=impact_kb(monitor_id),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "menu:tree")
async def cb_tree(call: CallbackQuery, repo: StorageRepository) -> None:
    user_id = _author_id(call)
    if user_id is None:
        await call.answer()
        return
    monitors = await repo.get_user_monitors(user_id, limit=None)
    if call.message:
        await call.message.edit_text(
            render_tree_text(monitors),
            reply_markup=main_menu_kb(),
            parse_mode="HTML",
        )
    await call.answer()


@router.callback_query(F.data.startswith("tree:recheck:"))
async def cb_recheck(call: CallbackQuery, scheduler: MonitorScheduler) -> None:
    user_id = _author_id(call)
    monitor_id = parse_int(_cb_part(call.data, 2))
    if user_id is None or monitor_id is None:
        await call.answer("Не понимаю, какой узел перепроверять.", show_alert=True)
        return
    queued = await scheduler.run_monitor_subtree(monitor_id, user_id)
    if call.message:
        await call.message.edit_text(
            render_recheck_text(monitor_id, queued),
            reply_markup=impact_kb(monitor_id),
            parse_mode="HTML",
        )
    await call.answer(f"В очереди узлов: {queued}")


@router.callback_query(F.data.startswith("tree:maintenance:"))
async def cb_maintenance(call: CallbackQuery, repo: StorageRepository) -> None:
    user_id = _author_id(call)
    monitor_id = parse_int(_cb_part(call.data, 2))
    minutes = parse_int(_cb_part(call.data, 3))
    if user_id is None or monitor_id is None or minutes is None:
        await call.answer("Не понимаю окно обслуживания.", show_alert=True)
        return
    text = await _apply_maintenance(repo, monitor_id, user_id, minutes or None)
    if text is None:
        await call.answer("Монитор не найден или нет доступа.", show_alert=True)
        return
    if call.message:
        await call.message.edit_text(
            text, reply_markup=impact_kb(monitor_id), parse_mode="HTML"
        )
    await call.answer()
