from typing import List

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.core.models import HeartbeatDTO, IncidentDTO, MonitorDTO
from src.core.ssrf import redact_url


def _truncate(text: str, limit: int = 30) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Мониторы", callback_data="m:list:all:0"),
                InlineKeyboardButton(text="➕ Добавить", callback_data="m:new"),
            ],
            [
                InlineKeyboardButton(text="🚨 Инциденты", callback_data="inc:list"),
                InlineKeyboardButton(text="💓 Heartbeats", callback_data="hb:list"),
            ],
            [
                InlineKeyboardButton(text="🔄 Проверить все", callback_data="m:runall"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="menu:stats"),
            ],
            [
                InlineKeyboardButton(
                    text="Дерево зависимостей", callback_data="menu:tree"
                )
            ],
        ]
    )


def cancel_fsm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✖️ Отмена", callback_data="fsm:cancel")]
        ]
    )


def category_selection_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Backend", callback_data="fsm:cat:backend"),
                InlineKeyboardButton(text="Web3 RPC", callback_data="fsm:cat:web3"),
            ],
            [
                InlineKeyboardButton(text="Infra / TCP", callback_data="fsm:cat:infra"),
                InlineKeyboardButton(text="✖️ Отмена", callback_data="fsm:cancel"),
            ],
        ]
    )


def interval_selection_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1 мин", callback_data="fsm:int:60"),
                InlineKeyboardButton(text="5 мин", callback_data="fsm:int:300"),
                InlineKeyboardButton(text="15 мин", callback_data="fsm:int:900"),
            ],
            [
                InlineKeyboardButton(text="Ручной", callback_data="fsm:int:0"),
                InlineKeyboardButton(text="✖️ Отмена", callback_data="fsm:cancel"),
            ],
        ]
    )


def priority_selection_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="P1 (Crit)", callback_data="fsm:prio:3"),
                InlineKeyboardButton(text="P2 (Norm)", callback_data="fsm:prio:2"),
                InlineKeyboardButton(text="P3 (Low)", callback_data="fsm:prio:1"),
            ],
            [InlineKeyboardButton(text="✖️ Отмена", callback_data="fsm:cancel")],
        ]
    )


def monitors_list_kb(
    monitors: List[MonitorDTO],
    *,
    status_filter: str = "all",
    page: int = 0,
) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="All", callback_data="m:list:all:0"),
            InlineKeyboardButton(text="🟢", callback_data="m:list:completed:0"),
            InlineKeyboardButton(text="🔴", callback_data="m:list:failed:0"),
            InlineKeyboardButton(text="⏳", callback_data="m:list:pending:0"),
        ]
    ]
    for mon in monitors[:10]:
        icon = (
            "🟢"
            if mon.status == "completed"
            else ("🔴" if mon.status == "failed" else "⏳")
        )
        pause = "⏸" if not mon.enabled else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{icon}{pause} #{mon.id} {_truncate(redact_url(mon.title))}",
                    callback_data=f"m:view:{mon.id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="⏸ Пауза всех", callback_data="m:pauseall"),
            InlineKeyboardButton(text="▶️ Запустить всех", callback_data="m:resumeall"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
            InlineKeyboardButton(
                text="🔄 Обновить",
                callback_data=f"m:list:{status_filter}:{page}",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def monitor_actions_kb(mon: MonitorDTO) -> InlineKeyboardMarkup:
    toggle_lbl = "⏸ Пауза" if mon.enabled else "▶️ Включить"
    pub_lbl = "🔒 Скрыть" if mon.is_public else "🌐 Public"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚡️ Проверить", callback_data=f"m:run:{mon.id}"
                ),
                InlineKeyboardButton(
                    text=toggle_lbl, callback_data=f"m:toggle:{mon.id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🔔 Порог ({mon.alert_threshold})",
                    callback_data=f"m:thr:{mon.id}",
                ),
                InlineKeyboardButton(text=pub_lbl, callback_data=f"m:pub:{mon.id}"),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Удалить", callback_data=f"m:delask:{mon.id}"
                ),
                InlineKeyboardButton(text="⬅️ Список", callback_data="m:list:all:0"),
            ],
        ]
    )


def delete_confirm_kb(monitor_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, удалить", callback_data=f"m:delok:{monitor_id}"
                ),
                InlineKeyboardButton(
                    text="✖️ Отмена", callback_data=f"m:view:{monitor_id}"
                ),
            ]
        ]
    )


def impact_kb(monitor_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="↻ Перепроверить поддерево",
                    callback_data=f"tree:recheck:{monitor_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="‖ Обслуживание 30м",
                    callback_data=f"tree:maintenance:{monitor_id}:30",
                ),
                InlineKeyboardButton(
                    text="▸ Снять окно",
                    callback_data=f"tree:maintenance:{monitor_id}:0",
                ),
            ],
            [
                InlineKeyboardButton(text="← Дерево", callback_data="menu:tree"),
                InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
            ],
        ]
    )


def incidents_kb(incidents: List[IncidentDTO]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for inc in incidents[:5]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"✅ Ack #{inc.id}", callback_data=f"inc:ack:{inc.id}"
                ),
                InlineKeyboardButton(
                    text=f"🔕 1ч #{inc.id}",
                    callback_data=f"inc:sil:{inc.id}:60",
                ),
                InlineKeyboardButton(
                    text=f"🟢 Close #{inc.id}",
                    callback_data=f"inc:res:{inc.id}",
                ),
                InlineKeyboardButton(
                    text=f"🤖 AI #{inc.id}", callback_data=f"inc:ai:{inc.id}"
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔁 Перепроверить упавшие", callback_data="inc:recheck"
            ),
            InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def heartbeats_kb(items: List[HeartbeatDTO]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for hb in items[:6]:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🗑 Удалить #{hb.id} {_truncate(hb.name, 18)}",
                    callback_data=f"hb:del:{hb.id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data="hb:list"),
            InlineKeyboardButton(text="⬅️ Меню", callback_data="menu:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
