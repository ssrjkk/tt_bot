import html
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from src.core.ai_triage import AITriageService
from src.core.scheduler import MonitorScheduler
from src.interfaces.telegram.formatters import render_incidents_text
from src.interfaces.telegram.keyboards import incidents_kb
from src.storage.protocol import StorageRepository

router = Router(name="incidents")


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


async def _edit_incidents(call: CallbackQuery, repo: StorageRepository) -> None:
    if not call.from_user or call.message is None:
        return
    items = await repo.list_incidents(call.from_user.id, only_active=True)
    try:
        await call.message.edit_text(
            render_incidents_text(items),
            parse_mode="HTML",
            reply_markup=incidents_kb(items),
        )
    except TelegramBadRequest:
        pass


@router.message(Command("incidents"))
async def cmd_incidents(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    items = await repo.list_incidents(message.from_user.id, only_active=True)
    await message.answer(
        render_incidents_text(items),
        parse_mode="HTML",
        reply_markup=incidents_kb(items),
    )


@router.callback_query(F.data == "inc:list")
async def cb_incidents_list(call: CallbackQuery, repo: StorageRepository) -> None:
    await _edit_incidents(call, repo)
    await call.answer()


@router.callback_query(F.data.startswith("inc:ack:"))
async def cb_incident_ack(call: CallbackQuery, repo: StorageRepository) -> None:
    inc_id = _cb_int(call.data, 2)
    if inc_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    inc = await repo.ack_incident(inc_id, call.from_user.id)
    await _edit_incidents(call, repo)
    await call.answer("✅ Ack" if inc else "Не найден")


@router.callback_query(F.data.startswith("inc:sil:"))
async def cb_incident_silence(call: CallbackQuery, repo: StorageRepository) -> None:
    inc_id = _cb_int(call.data, 2)
    mins = _cb_int(call.data, 3) or 60
    if inc_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    inc = await repo.silence_incident(inc_id, call.from_user.id, mins)
    await _edit_incidents(call, repo)
    await call.answer(f"🔕 Заглушен на {mins}м" if inc else "Не найден")


@router.callback_query(F.data.startswith("inc:res:"))
async def cb_incident_resolve(call: CallbackQuery, repo: StorageRepository) -> None:
    inc_id = _cb_int(call.data, 2)
    if inc_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    inc = await repo.resolve_incident(inc_id, call.from_user.id)
    await _edit_incidents(call, repo)
    await call.answer("🟢 Закрыт" if inc else "Не найден")


@router.callback_query(F.data.startswith("inc:ai:"))
async def cb_incident_ai(
    call: CallbackQuery,
    repo: StorageRepository,
    ai_triage: AITriageService,
) -> None:
    inc_id = _cb_int(call.data, 2)
    if inc_id is None or not call.from_user or call.message is None:
        await call.answer("Некорректный ID", show_alert=True)
        return
    inc = await repo.get_incident_by_id(inc_id, call.from_user.id)
    if inc is None:
        await call.answer("Не найден", show_alert=True)
        return
    ep = ""
    if inc.monitor_id is not None:
        mon = await repo.get_monitor_by_id(inc.monitor_id, user_id=call.from_user.id)
        ep = mon.target_endpoint if mon else ""
    summary = await ai_triage.triage(inc, endpoint=ep)
    await call.message.answer(
        f"🤖 <b>AI-триаж #{inc.id}</b>\n\n{html.escape(summary)}",
        parse_mode="HTML",
    )
    await call.answer()


@router.callback_query(F.data == "inc:recheck")
async def cb_incident_recheck(call: CallbackQuery, scheduler: MonitorScheduler) -> None:
    if not call.from_user:
        return
    cnt = await scheduler.run_all_user_monitors(call.from_user.id, only_failed=True)
    await call.answer(f"🔁 Перепроверено: {cnt}")
