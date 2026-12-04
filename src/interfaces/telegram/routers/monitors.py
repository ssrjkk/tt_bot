import html
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from src.core.crypto import (
    SecretBox,
    decode_headers_map,
    encode_headers_map,
    validate_header_name,
    validate_header_value,
)
from src.core.models import AuditLogDTO, MonitorDTO
from src.core.scheduler import MonitorScheduler
from src.core.ssrf import normalize_endpoint
from src.interfaces.telegram.formatters import render_monitor_card
from src.interfaces.telegram.keyboards import (
    cancel_fsm_kb,
    category_selection_kb,
    delete_confirm_kb,
    interval_selection_kb,
    monitor_actions_kb,
    monitors_list_kb,
    priority_selection_kb,
)
from src.interfaces.telegram.states import CreateMonitorSG
from src.storage.protocol import StorageRepository

router = Router(name="monitors")


def _parse_cb_int(data: Optional[str], idx: int) -> Optional[int]:
    if not data:
        return None
    parts = data.split(":")
    if idx >= len(parts):
        return None
    try:
        return int(parts[idx])
    except ValueError:
        return None


async def _safe_edit(call: CallbackQuery, text: str, reply_markup: object) -> None:
    if call.message is None:
        return
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramBadRequest:
        pass


async def _render_monitors_list(
    call: CallbackQuery,
    repo: StorageRepository,
    status_filter: str = "all",
    page: int = 0,
) -> None:
    if call.from_user is None:
        return
    monitors = await repo.get_user_monitors(
        call.from_user.id,
        status_filter=status_filter,
        limit=10,
        offset=page * 10,
    )
    flt = html.escape(status_filter)
    header = f"📋 <b>Мониторы</b> (фильтр: <code>{flt}</code>)"
    if not monitors:
        header += "\n\nСписок пуст. Добавьте через <code>/add Name https://url</code>."
    await _safe_edit(
        call,
        header,
        monitors_list_kb(monitors, status_filter=status_filter, page=page),
    )


_ADD_USAGE = "Использование: <code>/add Название https://example.com [сек]</code>"
_DEFAULT_ADD_INTERVAL_SEC = 60


def parse_add_args(text: Optional[str]) -> tuple[str, str, int]:
    """(название, эндпоинт, секунды) из «/add Мой API https://x.test 30».

    Название может быть из нескольких слов: эндпоинтом считаем первый токен со
    схемой, а если схемы нет — первый токен, похожий на хост (с точкой).
    """
    parts = (text or "").split()
    if len(parts) < 3:
        raise ValueError(_ADD_USAGE)
    scheme_idx = next((i for i in range(1, len(parts)) if "://" in parts[i]), None)
    host_idx = next((i for i in range(1, len(parts)) if "." in parts[i]), None)
    ep_idx = scheme_idx if scheme_idx is not None else host_idx
    if ep_idx is None:
        raise ValueError(f"Эндпоинт не найден. {_ADD_USAGE}")
    title = " ".join(parts[1:ep_idx]).strip()[:80]
    if not title:
        raise ValueError("Название монитора не может быть пустым.")
    tail_start = ep_idx + 1
    tail = parts[tail_start:]
    if len(tail) > 1:
        raise ValueError(f"Слишком много аргументов. {_ADD_USAGE}")
    if not tail:
        return title, parts[ep_idx], _DEFAULT_ADD_INTERVAL_SEC
    try:
        interval = int(tail[0])
    except ValueError:
        raise ValueError("Интервал в секундах должен быть числом.") from None
    if interval < 0:
        raise ValueError("Интервал в секундах должен быть не меньше нуля.")
    return title, parts[ep_idx], interval


@router.message(Command("add"))
async def cmd_add_monitor(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    try:
        title, raw_url, interval = parse_add_args(message.text)
    except ValueError as exc:
        await message.answer(str(exc), parse_mode="HTML")
        return
    try:
        endpoint = normalize_endpoint(raw_url)
    except ValueError as exc:
        await message.answer(f"❌ {html.escape(str(exc))}", parse_mode="HTML")
        return
    mon_id = await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=message.from_user.id,
            workspace_id=message.from_user.id,
            title=title,
            category="infra" if endpoint.startswith("tcp://") else "backend",
            target_endpoint=endpoint,
            check_interval_sec=max(0, interval),
        )
    )
    await repo.add_audit_log(
        AuditLogDTO(
            id=None,
            workspace_id=message.from_user.id,
            actor_id=message.from_user.id,
            interface="telegram",
            action="create_monitor",
            target_type="monitor",
            target_id=str(mon_id),
            details=title,
        )
    )
    mon = await repo.get_monitor_by_id(mon_id, user_id=message.from_user.id)
    if mon is not None:
        await message.answer(
            render_monitor_card(mon, []),
            parse_mode="HTML",
            reply_markup=monitor_actions_kb(mon),
        )


@router.message(Command("expect"))
async def cmd_expect(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer(
            "Использование: <code>/expect ID строка|-</code>",
            parse_mode="HTML",
        )
        return
    expected = "" if parts[2].strip() == "-" else parts[2].strip()
    ok = await repo.update_monitor_fields(
        int(parts[1]), message.from_user.id, expected_text=expected
    )
    await message.answer("✅ Обновлено." if ok else "❌ Монитор не найден.")


@router.message(Command("contract"))
async def cmd_contract(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer(
            'Использование: <code>/contract ID {"equals":{"ok":true}}|-</code>',
            parse_mode="HTML",
        )
        return
    contract = "" if parts[2].strip() == "-" else parts[2].strip()
    ok = await repo.update_monitor_fields(
        int(parts[1]), message.from_user.id, json_contract=contract
    )
    await message.answer("✅ Контракт обновлён." if ok else "❌ Не найден.")


def _apply_header_update(
    mon: MonitorDTO, raw_name: str, raw_val: str, box: SecretBox
) -> tuple[str, str]:
    h_name = validate_header_name(raw_name)
    headers = decode_headers_map(mon.headers_encrypted, box)
    if raw_val.strip() == "-":
        headers.pop(h_name, None)
    else:
        headers[h_name] = validate_header_value(raw_val)
    return h_name, encode_headers_map(headers, box)


@router.message(Command("header"))
async def cmd_header(
    message: Message,
    repo: StorageRepository,
    secret_box: Optional[SecretBox] = None,
) -> None:
    if not message.from_user:
        return
    try:
        await message.delete()
    except Exception:
        pass
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) < 4 or not parts[1].isdigit():
        await message.answer(
            "Использование: <code>/header ID Name Value|-</code>",
            parse_mode="HTML",
        )
        return
    if secret_box is None:
        await message.answer("❌ ENCRYPTION_KEYS не настроен.")
        return
    mon = await repo.get_monitor_by_id(int(parts[1]), user_id=message.from_user.id)
    if mon is None or mon.id is None:
        await message.answer("❌ Монитор не найден.")
        return
    try:
        h_name, enc = _apply_header_update(mon, parts[2], parts[3], secret_box)
    except ValueError as exc:
        await message.answer(f"❌ {html.escape(str(exc))}", parse_mode="HTML")
        return
    await repo.update_monitor_fields(
        mon.id, message.from_user.id, headers_encrypted=enc
    )
    await message.answer(
        f"🔐 Заголовок <code>{html.escape(h_name)}</code> сохранён.",
        parse_mode="HTML",
    )


@router.message(Command("public"))
async def cmd_public(message: Message, repo: StorageRepository) -> None:
    if not message.from_user:
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer(
            "Использование: <code>/public ID</code>", parse_mode="HTML"
        )
        return
    mon = await repo.get_monitor_by_id(int(parts[1]), user_id=message.from_user.id)
    if mon is None or mon.id is None:
        await message.answer("❌ Монитор не найден.")
        return
    new_val = not mon.is_public
    await repo.update_monitor_fields(mon.id, message.from_user.id, is_public=new_val)
    lbl = "публичным (/status)" if new_val else "приватным"
    await message.answer(f"✅ Монитор #{mon.id} стал {lbl}.")


@router.callback_query(F.data.startswith("m:list:"))
async def cb_monitors_list(call: CallbackQuery, repo: StorageRepository) -> None:
    parts = (call.data or "").split(":")
    status_filter = parts[2] if len(parts) > 2 else "all"
    page = _parse_cb_int(call.data, 3) or 0
    await _render_monitors_list(call, repo, status_filter, page)
    await call.answer()


@router.callback_query(F.data == "m:pauseall")
async def cb_pause_all(call: CallbackQuery, repo: StorageRepository) -> None:
    if not call.from_user:
        return
    cnt = await repo.set_all_monitors_enabled(call.from_user.id, False)
    await _render_monitors_list(call, repo)
    await call.answer(f"⏸ На паузе: {cnt}")


@router.callback_query(F.data == "m:resumeall")
async def cb_resume_all(call: CallbackQuery, repo: StorageRepository) -> None:
    if not call.from_user:
        return
    cnt = await repo.set_all_monitors_enabled(call.from_user.id, True)
    await _render_monitors_list(call, repo)
    await call.answer(f"▶️ Запущено: {cnt}")


@router.callback_query(F.data == "m:runall")
async def cb_run_all(call: CallbackQuery, scheduler: MonitorScheduler) -> None:
    if not call.from_user:
        return
    cnt = await scheduler.run_all_user_monitors(call.from_user.id)
    await call.answer(f"🔄 Проверено: {cnt}")


@router.callback_query(F.data.startswith("m:view:"))
async def cb_monitor_view(call: CallbackQuery, repo: StorageRepository) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    mon = await repo.get_monitor_by_id(mon_id, user_id=call.from_user.id)
    if mon is None:
        await call.answer("Монитор не найден (IDOR guard)", show_alert=True)
        return
    logs = await repo.get_monitor_logs(mon_id, user_id=call.from_user.id, limit=12)
    await _safe_edit(call, render_monitor_card(mon, logs), monitor_actions_kb(mon))
    await call.answer()


@router.callback_query(F.data.startswith("m:run:"))
async def cb_monitor_run(
    call: CallbackQuery, repo: StorageRepository, scheduler: MonitorScheduler
) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    res = await scheduler.execute_now(mon_id, user_id=call.from_user.id)
    if res is None:
        await call.answer("Монитор не найден", show_alert=True)
        return
    mon = await repo.get_monitor_by_id(mon_id, user_id=call.from_user.id)
    logs = await repo.get_monitor_logs(mon_id, user_id=call.from_user.id, limit=12)
    if mon is not None:
        await _safe_edit(call, render_monitor_card(mon, logs), monitor_actions_kb(mon))
    await call.answer("🟢 OK" if res.ok else "🔴 FAIL")


@router.callback_query(F.data.startswith("m:toggle:"))
async def cb_monitor_toggle(call: CallbackQuery, repo: StorageRepository) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    mon = await repo.get_monitor_by_id(mon_id, user_id=call.from_user.id)
    if mon is None:
        await call.answer("Монитор не найден", show_alert=True)
        return
    mon.enabled = not mon.enabled
    await repo.update_monitor_fields(mon_id, call.from_user.id, enabled=mon.enabled)
    logs = await repo.get_monitor_logs(mon_id, user_id=call.from_user.id, limit=12)
    await _safe_edit(call, render_monitor_card(mon, logs), monitor_actions_kb(mon))
    await call.answer("Статус обновлён")


@router.callback_query(F.data.startswith("m:thr:"))
async def cb_monitor_threshold(call: CallbackQuery, repo: StorageRepository) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    mon = await repo.get_monitor_by_id(mon_id, user_id=call.from_user.id)
    if mon is None:
        await call.answer("Монитор не найден", show_alert=True)
        return
    mon.alert_threshold = 1 if mon.alert_threshold >= 3 else mon.alert_threshold + 1
    await repo.update_monitor_fields(
        mon_id, call.from_user.id, alert_threshold=mon.alert_threshold
    )
    logs = await repo.get_monitor_logs(mon_id, user_id=call.from_user.id, limit=12)
    await _safe_edit(call, render_monitor_card(mon, logs), monitor_actions_kb(mon))
    await call.answer(f"Порог: {mon.alert_threshold}")


@router.callback_query(F.data.startswith("m:pub:"))
async def cb_monitor_public(call: CallbackQuery, repo: StorageRepository) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    mon = await repo.get_monitor_by_id(mon_id, user_id=call.from_user.id)
    if mon is None:
        await call.answer("Монитор не найден", show_alert=True)
        return
    mon.is_public = not mon.is_public
    await repo.update_monitor_fields(mon_id, call.from_user.id, is_public=mon.is_public)
    logs = await repo.get_monitor_logs(mon_id, user_id=call.from_user.id, limit=12)
    await _safe_edit(call, render_monitor_card(mon, logs), monitor_actions_kb(mon))
    await call.answer("Видимость обновлена")


@router.callback_query(F.data.startswith("m:delask:"))
async def cb_monitor_delask(call: CallbackQuery) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None:
        await call.answer("Некорректный ID", show_alert=True)
        return
    await _safe_edit(
        call,
        f"🗑 Удалить монитор <b>#{mon_id}</b> (soft-delete)?",
        delete_confirm_kb(mon_id),
    )
    await call.answer()


@router.callback_query(F.data.startswith("m:delok:"))
async def cb_monitor_delok(call: CallbackQuery, repo: StorageRepository) -> None:
    mon_id = _parse_cb_int(call.data, 2)
    if mon_id is None or not call.from_user:
        await call.answer("Некорректный ID", show_alert=True)
        return
    ok = await repo.soft_delete_monitor(mon_id, call.from_user.id)
    await _render_monitors_list(call, repo)
    await call.answer("🗑 Удалён" if ok else "Не найден")


@router.callback_query(F.data == "m:new")
async def cb_fsm_start(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CreateMonitorSG.waiting_title)
    await _safe_edit(
        call, "Шаг 1/5: Введите <b>название</b> монитора:", cancel_fsm_kb()
    )
    await call.answer()


@router.callback_query(F.data == "fsm:cancel")
async def cb_fsm_cancel(call: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await _safe_edit(call, "Создание отменено.", None)
    await call.answer()


@router.message(CreateMonitorSG.waiting_title)
async def fsm_title(message: Message, state: FSMContext) -> None:
    await state.update_data(title=(message.text or "Service").strip()[:80])
    await state.set_state(CreateMonitorSG.waiting_category)
    await message.answer(
        "Шаг 2/5: Выберите категорию:", reply_markup=category_selection_kb()
    )


@router.callback_query(F.data.startswith("fsm:cat:"))
async def fsm_category(call: CallbackQuery, state: FSMContext) -> None:
    cat = (call.data or "fsm:cat:backend").split(":")[-1]
    await state.update_data(category=cat)
    await state.set_state(CreateMonitorSG.waiting_endpoint)
    await _safe_edit(
        call,
        "Шаг 3/5: Введите URL (<code>https://...</code>, "
        "<code>tcp://...</code>, <code>rpc://...</code>):",
        cancel_fsm_kb(),
    )
    await call.answer()


@router.message(CreateMonitorSG.waiting_endpoint)
async def fsm_endpoint(message: Message, state: FSMContext) -> None:
    try:
        ep = normalize_endpoint(message.text or "")
    except ValueError as exc:
        await message.answer(f"❌ {html.escape(str(exc))}", parse_mode="HTML")
        return
    await state.update_data(target_endpoint=ep)
    await state.set_state(CreateMonitorSG.waiting_interval)
    await message.answer(
        "Шаг 4/5: Выберите интервал проверки:",
        reply_markup=interval_selection_kb(),
    )


@router.callback_query(F.data.startswith("fsm:int:"))
async def fsm_interval(call: CallbackQuery, state: FSMContext) -> None:
    sec = _parse_cb_int(call.data, 2) or 0
    await state.update_data(check_interval_sec=sec)
    await state.set_state(CreateMonitorSG.waiting_priority)
    await _safe_edit(call, "Шаг 5/5: Выберите приоритет:", priority_selection_kb())
    await call.answer()


@router.callback_query(F.data.startswith("fsm:prio:"))
async def fsm_priority(
    call: CallbackQuery, state: FSMContext, repo: StorageRepository
) -> None:
    if not call.from_user:
        return
    prio = _parse_cb_int(call.data, 2) or 2
    data = await state.get_data()
    await state.clear()
    mon_id = await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=call.from_user.id,
            workspace_id=call.from_user.id,
            title=str(data.get("title", "Service")),
            category=str(data.get("category", "backend")),
            target_endpoint=str(data.get("target_endpoint", "")),
            check_interval_sec=int(data.get("check_interval_sec", 60)),
            priority=prio,
        )
    )
    mon = await repo.get_monitor_by_id(mon_id, user_id=call.from_user.id)
    if mon is not None:
        await _safe_edit(call, render_monitor_card(mon, []), monitor_actions_kb(mon))
    await call.answer("✅ Монитор создан")
