import html

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from src.core.incident_engine import IncidentEngine
from src.core.models import UserDTO
from src.core.ssrf import redact_url
from src.core.version import BOT_VERSION
from src.interfaces.telegram.formatters import (
    render_home_text,
    render_stats_text,
)
from src.interfaces.telegram.keyboards import main_menu_kb
from src.storage.protocol import StorageRepository

router = Router(name="common")


@router.message(Command("start"))
async def cmd_start(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    await repo.upsert_user(
        UserDTO(
            id=message.from_user.id,
            username=message.from_user.username or "",
            full_name=message.from_user.full_name or "",
        )
    )
    stats = await repo.get_user_stats(message.from_user.id)
    await message.answer(
        render_home_text(stats, name=message.from_user.first_name),
        parse_mode="HTML",
        reply_markup=main_menu_kb(),
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        f"<b>Команды tt_bot v{BOT_VERSION}</b>\n"
        "• <code>/add Название https://url [sec]</code> — добавить монитор\n"
        "• <code>/expect ID text|-</code> — проверка подстроки\n"
        "• <code>/contract ID json|-</code> — JSON-контракт\n"
        "• <code>/header ID Name Value|-</code> — секретный заголовок\n"
        "• <code>/public ID</code> — публикация на /status\n"
        "• <code>/link ID PARENT|-</code> — связь в дереве\n"
        "• <code>/tree</code> — дерево мониторов\n"
        "• <code>/impact ID</code> — зависимые сервисы\n"
        "• <code>/recheck ID</code> — перепроверить поддерево\n"
        "• <code>/maintenance ID 30|-</code> — окно обслуживания\n"
        "• <code>/incidents</code> — инциденты (Ack/Silence/AI)\n"
        "• <code>/heartbeats</code> / <code>/hb_add Name [sec]</code>\n"
        "• <code>/status</code>, <code>/stats</code>, <code>/export</code>\n"
        "• <code>/cancel</code> — выйти из анкеты создания",
        parse_mode="HTML",
    )


@router.message(Command("status"))
async def cmd_status(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    stats = await repo.get_user_stats(message.from_user.id)
    await message.answer(
        render_home_text(stats),
        parse_mode="HTML",
        reply_markup=main_menu_kb(),
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    stats = await repo.get_user_stats(message.from_user.id)
    await message.answer(render_stats_text(stats), parse_mode="HTML")


@router.message(Command("export"))
async def cmd_export(message: Message, incidents: IncidentEngine) -> None:
    if not message.from_user:
        return
    csv_text = await incidents.export_monitors_csv(message.from_user.id)
    doc = BufferedInputFile(csv_text.encode("utf-8"), filename="monitors.csv")
    await message.answer_document(doc, caption="Sanitized CSV export")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Операция отменена.", reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu:home")
async def cb_menu_home(call: CallbackQuery, repo: StorageRepository) -> None:
    if not call.from_user or call.message is None:
        return
    stats = await repo.get_user_stats(call.from_user.id)
    try:
        await call.message.edit_text(
            render_home_text(stats),
            parse_mode="HTML",
            reply_markup=main_menu_kb(),
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@router.callback_query(F.data == "menu:stats")
async def cb_menu_stats(call: CallbackQuery, repo: StorageRepository) -> None:
    if not call.from_user or call.message is None:
        return
    stats = await repo.get_user_stats(call.from_user.id)
    try:
        await call.message.edit_text(
            render_stats_text(stats),
            parse_mode="HTML",
            reply_markup=main_menu_kb(),
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@router.message()
async def fallback_message(message: Message) -> None:
    raw = (message.text or "").strip()
    if raw.startswith(("http://", "https://", "tcp://", "rpc://")):
        safe = html.escape(redact_url(raw))
        await message.answer(
            "Похоже на эндпоинт. Добавьте одной командой:\n"
            f"<code>/add Service {safe} 60</code>",
            parse_mode="HTML",
        )
        return
    await message.answer(
        "Неизвестная команда. Используйте <code>/help</code> или меню:",
        parse_mode="HTML",
        reply_markup=main_menu_kb(),
    )
