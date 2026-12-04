import secrets
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.core.models import HeartbeatDTO
from src.interfaces.telegram.formatters import render_heartbeats_text
from src.interfaces.telegram.keyboards import heartbeats_kb
from src.storage.protocol import StorageRepository

router = Router(name="heartbeats")


def _cb_int(data: Optional[str], idx: int) -> Optional[int]:
    if not data:
        return None
    parts = data.split(":")
    if idx >= len(parts):
        return None
    try:
        return int(parts[idx])
    except ValueError:
        return None


@router.message(Command("heartbeats"))
async def cmd_heartbeats(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    items = await repo.list_heartbeats(message.from_user.id)
    await message.answer(
        render_heartbeats_text(items),
        parse_mode="HTML",
        reply_markup=heartbeats_kb(items),
    )


@router.message(Command("hb_add"))
async def cmd_hb_add(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: <code>/hb_add Название [сек]</code>",
            parse_mode="HTML",
        )
        return
    name = parts[1][:64]
    interval = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 3600
    await repo.create_heartbeat(
        HeartbeatDTO(
            id=None,
            workspace_id=message.from_user.id,
            user_id=message.from_user.id,
            name=name,
            token=secrets.token_urlsafe(16),
            expected_interval_sec=max(60, interval),
        )
    )
    items = await repo.list_heartbeats(message.from_user.id)
    await message.answer(
        render_heartbeats_text(items),
        parse_mode="HTML",
        reply_markup=heartbeats_kb(items),
    )


@router.callback_query(F.data == "hb:list")
async def cb_hb_list(call: CallbackQuery, repo: StorageRepository) -> None:
    if not call.from_user or call.message is None:
        return
    items = await repo.list_heartbeats(call.from_user.id)
    try:
        await call.message.edit_text(
            render_heartbeats_text(items),
            parse_mode="HTML",
            reply_markup=heartbeats_kb(items),
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@router.callback_query(F.data.startswith("hb:del:"))
async def cb_hb_del(call: CallbackQuery, repo: StorageRepository) -> None:
    hb_id = _cb_int(call.data, 2)
    if hb_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    ok = await repo.delete_heartbeat(hb_id, call.from_user.id)
    items = await repo.list_heartbeats(call.from_user.id)
    if call.message is not None:
        try:
            await call.message.edit_text(
                render_heartbeats_text(items),
                parse_mode="HTML",
                reply_markup=heartbeats_kb(items),
            )
        except TelegramBadRequest:
            pass
    await call.answer("🗑 Удалён" if ok else "Не найден")
