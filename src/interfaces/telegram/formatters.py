import html
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.core.models import (
    ExecutionLogDTO,
    HeartbeatDTO,
    IncidentDTO,
    MonitorDTO,
)
from src.core.ssrf import redact_url
from src.core.version import BOT_VERSION

_SPARK_CHARS = "▁▂▃▄▅▆▇█"


def format_interval(sec: int) -> str:
    if sec <= 0:
        return "ручной"
    if sec < 60:
        return f"{sec}с"
    if sec < 3600:
        return f"{sec // 60}м"
    return f"{sec // 3600}ч"


def build_uptime_bar(logs: List[ExecutionLogDTO]) -> str:
    if not logs:
        return "░" * 5
    return "".join(
        "█" if lg.result_status == "success" else "░" for lg in reversed(logs[:10])
    )


def build_latency_sparkline(logs: List[ExecutionLogDTO]) -> str:
    vals = [lg.latency_ms for lg in reversed(logs[:12])]
    if not vals:
        return "—"
    lo, hi = min(vals), max(vals)
    span = max(hi - lo, 1.0)
    top = len(_SPARK_CHARS) - 1
    return "".join(
        _SPARK_CHARS[max(0, min(top, int(((v - lo) / span) * top)))] for v in vals
    )


def build_sla_meter(pct: float) -> str:
    filled = max(0, min(10, int(round(pct / 10.0))))
    return "█" * filled + "░" * (10 - filled)


def render_home_text(stats: Dict[str, Any], name: Optional[str] = None) -> str:
    greeting = f"Привет, {html.escape(name)}!\n" if name else ""
    sla = float(stats.get("sla_24h", 100.0))
    return (
        f"{greeting}"
        f"<b>tt_bot v{BOT_VERSION} — ChatOps Control Plane</b>\n\n"
        f"✓ UP: <b>{stats.get('up', 0)}</b> | "
        f"✗ DOWN: <b>{stats.get('down', 0)}</b> | "
        f"· WAIT: <b>{stats.get('pending', 0)}</b>\n"
        f"SLA 24ч: <code>{build_sla_meter(sla)} {sla:.1f}%</code> | "
        f"P95: <code>{stats.get('p95_ms', 0)} ms</code>\n\n"
        "Команды: <code>/add</code>, <code>/status</code>, "
        "<code>/incidents</code>, <code>/heartbeats</code>, "
        "<code>/stats</code>, <code>/export</code>"
    )


def render_monitor_card(mon: MonitorDTO, logs: List[ExecutionLogDTO]) -> str:
    badge = (
        "✓ UP"
        if mon.status == "completed"
        else ("✗ DOWN" if mon.status == "failed" else "· PENDING")
    )
    safe_url = html.escape(redact_url(mon.target_endpoint))
    safe_title = html.escape(redact_url(mon.title))
    pub = "public" if mon.is_public else "private"
    ssl_flag = "TLS verify" if mon.verify_ssl else "TLS insecure"
    lines = [
        f"<b>#{mon.id} {safe_title}</b> [{badge}]",
        f"· Цель: <code>{safe_url}</code>",
        f"· Категория: <code>{html.escape(mon.category)}</code> | "
        f"Интервал: <code>{format_interval(mon.check_interval_sec)}</code>",
        f"· Порог: <code>{mon.alert_threshold}</code> | "
        f"{pub} | {ssl_flag} | <code>{mon.managed_by}</code>",
        f"· История: {build_uptime_bar(logs)}",
        f"· Latency: <code>{build_latency_sparkline(logs)}</code>",
    ]
    if mon.expected_text:
        lines.append(f"· Expect: <code>{html.escape(mon.expected_text)}</code>")
    if mon.headers_encrypted:
        lines.append("· Headers: <code>AES-256-GCM</code>")
    if logs:
        last = logs[0]
        safe_d = html.escape(redact_url(last.details))
        lines.append(f"· Последняя: <code>{safe_d}</code> ({last.latency_ms:.0f} ms)")
    return "\n".join(lines)


def render_incidents_text(incidents: List[IncidentDTO]) -> str:
    if not incidents:
        return "✓ <b>Активных инцидентов нет.</b> Все сервисы в норме."
    lines = ["✗ <b>Активные инциденты</b>\n"]
    for inc in incidents[:15]:
        icon = "✗" if inc.status == "open" else "‖"
        lines.append(
            f"{icon} <b>#{inc.id}</b> [{html.escape(inc.severity)}] "
            f"{html.escape(redact_url(inc.title))} "
            f"(<code>{html.escape(inc.source)}</code> / {inc.status})"
        )
    return "\n".join(lines)


def render_heartbeats_text(items: List[HeartbeatDTO]) -> str:
    if not items:
        return (
            "<b>Heartbeats не настроены.</b>\n"
            "Создайте: <code>/hb_add NightlyBackup 3600</code>"
        )
    lines = ["<b>Dead-Man's Switch Heartbeats</b>\n"]
    for hb in items[:15]:
        icon = "✓" if hb.status == "ok" else ("✗" if hb.status == "overdue" else "·")
        lines.append(
            f"{icon} <b>#{hb.id} {html.escape(hb.name)}</b> — "
            f"каждые {format_interval(hb.expected_interval_sec)}\n"
            f"   <code>/ping/{html.escape(hb.token)}</code>"
        )
    return "\n".join(lines)


def render_stats_text(stats: Dict[str, Any]) -> str:
    sla = float(stats.get("sla_24h", 100.0))
    return (
        "<b>Сводка за 24 часа</b>\n\n"
        f"· Мониторов: <b>{stats.get('total', 0)}</b> "
        f"(✓ {stats.get('up', 0)} / ✗ {stats.get('down', 0)} / "
        f"· {stats.get('pending', 0)})\n"
        f"· Проверок: <b>{stats.get('checks_24h', 0)}</b>\n"
        f"· SLA 24ч: <code>{build_sla_meter(sla)} {sla:.2f}%</code>\n"
        f"· Latency P95: <code>{stats.get('p95_ms', 0)} ms</code>"
    )


TREE_MARKS = {"completed": "✓", "failed": "✗", "pending": "—", "running": "→"}
TREE_MAX_DEPTH = 6
TREE_CHAR_BUDGET = 3500


def parse_maintenance_until(value: Optional[str]) -> Optional[datetime]:
    """Момент конца окна, если оно ещё открыто; просроченное окно не активно."""
    if not value:
        return None
    try:
        until = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until if until > datetime.now(timezone.utc) else None


def maintenance_until_text(value: Optional[str]) -> Optional[str]:
    until = parse_maintenance_until(value)
    if until is None:
        return None
    return until.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def effective_maintenance_map(monitors: List[MonitorDTO]) -> Dict[int, str]:
    """Окно предка действует на всё поддерево: снимается только своё."""
    by_id = {m.id: m for m in monitors if m.id is not None}
    cache: Dict[int, Optional[datetime]] = {}

    def resolve(monitor_id: int, seen: set) -> Optional[datetime]:
        if monitor_id in cache:
            return cache[monitor_id]
        if monitor_id in seen:
            return None
        mon = by_id.get(monitor_id)
        if mon is None:
            return None
        candidates = [parse_maintenance_until(mon.maintenance_until)]
        if mon.parent_id in by_id:
            candidates.append(resolve(mon.parent_id, seen | {monitor_id}))
        active = [value for value in candidates if value is not None]
        result = max(active) if active else None
        cache[monitor_id] = result
        return result

    result: Dict[int, str] = {}
    for monitor_id in by_id:
        until = resolve(monitor_id, set())
        if until is not None:
            result[monitor_id] = until.isoformat()
    return result


def split_tree(monitors: List[MonitorDTO]) -> Tuple[dict, Dict[int, List[int]], list]:
    by_id = {m.id: m for m in monitors if m.id is not None}
    kids: Dict[int, List[int]] = {}
    roots: List[int] = []
    for mon in monitors:
        parent = by_id.get(mon.parent_id if mon.parent_id is not None else -1)
        if parent is None or parent.id == mon.id:
            roots.append(mon.id)
        else:
            kids.setdefault(parent.id, []).append(mon.id)
    return by_id, kids, roots


def tree_line(
    mon: MonitorDTO,
    branch: str,
    note: str = "",
    maintenance_until: Optional[str] = None,
) -> str:
    mark = TREE_MARKS.get(mon.status, "—")
    pause = " · пауза" if not mon.enabled else ""
    raw = maintenance_until or mon.maintenance_until
    maintenance = " · обслуживание" if maintenance_until_text(raw) else ""
    title = html.escape((mon.title or "")[:32])
    return (
        f"{branch}{mark} <b>#{mon.id}</b> {title} "
        f"<code>{html.escape(mon.status.upper())}</code>{pause}{maintenance}{note}"
    )


def walk_tree(
    by_id: dict,
    kids: Dict[int, List[int]],
    seen: set,
    lines: List[str],
    monitor_id: int,
    depth: int,
    maintenance: Dict[int, str],
) -> None:
    seen.add(monitor_id)
    for idx, child_id in enumerate(kids.get(monitor_id, [])):
        branch = "  " * depth + ("└─ " if idx == len(kids[monitor_id]) - 1 else "├─ ")
        child = by_id[child_id]
        if child_id in seen:
            note = " · ⟲ цикл"
        elif depth >= TREE_MAX_DEPTH:
            note = " · глубина обрезана"
        else:
            note = ""
        lines.append(tree_line(child, branch, note, maintenance.get(child_id)))
        if not note:
            walk_tree(by_id, kids, seen, lines, child_id, depth + 1, maintenance)


def join_tree_lines(lines: List[str]) -> List[str]:
    """Обрезаем по бюджету символов: Telegram режет сообщение на 4096."""
    body: List[str] = []
    used = 0
    for line in lines:
        used += len(line) + 1
        if used > TREE_CHAR_BUDGET:
            break
        body.append(line)
    if len(body) < len(lines):
        body.append(f"<i>… ещё {len(lines) - len(body)} узлов</i>")
    return body


def render_tree_text(monitors: List[MonitorDTO]) -> str:
    if not monitors:
        return (
            "<b>Дерево мониторов пусто.</b>\n"
            "Добавьте сервис: <code>/add Название https://url [сек]</code>"
        )
    by_id, kids, roots = split_tree(monitors)
    maintenance = effective_maintenance_map(monitors)
    lines: List[str] = []
    seen: set = set()
    for root_id in roots:
        lines.append(
            tree_line(by_id[root_id], "", maintenance_until=maintenance.get(root_id))
        )
        walk_tree(by_id, kids, seen, lines, root_id, 0, maintenance)
    outside = [mon for mon in monitors if mon.id not in seen]
    if outside:
        lines.append("\n<b>Вне дерева:</b>")
        for mon in outside:
            note = f" · предок #{mon.parent_id} вне дерева"
            lines.append(tree_line(mon, "", note, maintenance.get(mon.id)))
    links = sum(
        1 for mon in monitors if mon.parent_id in by_id and mon.parent_id != mon.id
    )
    header = f"<b>Дерево мониторов</b> · узлов {len(monitors)} · связей {links}\n\n"
    return header + "\n".join(join_tree_lines(lines))


def render_recheck_text(monitor_id: int, queued: int) -> str:
    if not queued:
        return "Нет активных узлов для перепроверки: все на паузе или уже в очереди."
    return f"↻ Поддерево <b>#{monitor_id}</b>: в очередь <b>{queued}</b> узлов."


def render_maintenance_text(
    count: int, until: Optional[str], root: MonitorDTO, subtree: List[MonitorDTO]
) -> str:
    moment = maintenance_until_text(until)
    if until is None:
        action = f"снято с <b>{count}</b> узлов"
    else:
        action = f"включено до <code>{moment}</code> на <b>{count}</b> узлах"
    return f"✓ Обслуживание: {action}.\n\n" + render_impact_text(root, subtree)


def render_impact_text(root: MonitorDTO, subtree: List[MonitorDTO]) -> str:
    by_id, kids, _ = split_tree(subtree)
    descendants = [mon for mon in subtree if mon.id != root.id]
    down = sum(mon.status == "failed" for mon in descendants)
    up = sum(mon.status == "completed" for mon in descendants)
    paused = sum(not mon.enabled for mon in descendants)
    maintenance = effective_maintenance_map(subtree)
    covered = sum(mon.id in maintenance for mon in descendants)
    title = html.escape((root.title or "")[:32])
    lines = [
        f"<b>Воздействие #{root.id} {title}</b>",
        f"· Корень: <code>{html.escape(root.status.upper())}</code> · "
        f"зависимых: {len(descendants)}",
        f"· UP: {up} · DOWN: {down} · пауза: {paused} · " f"обслуживание: {covered}",
    ]
    if descendants:
        tree_lines = [tree_line(root, "", maintenance_until=maintenance.get(root.id))]
        walk_tree(by_id, kids, set(), tree_lines, root.id, 0, maintenance)
        lines.extend(["", *join_tree_lines(tree_lines)])
    else:
        lines.append("· Зависимых сервисов нет — ветка не затрагивает другие узлы.")
    lines.append(f"\n<code>/recheck {root.id}</code> — перепроверить всё поддерево")
    return "\n".join(lines)
