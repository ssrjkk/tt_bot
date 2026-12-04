import html
from typing import Any, Dict, List, Optional

from src.core.models import (
    ExecutionLogDTO,
    HeartbeatDTO,
    IncidentDTO,
    MonitorDTO,
)
from src.core.ssrf import redact_url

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
        return "⬜" * 5
    return "".join(
        "🟩" if lg.result_status == "success" else "🟥" for lg in reversed(logs[:10])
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
        "<b>tt_bot v3.0 — ChatOps Control Plane</b>\n\n"
        f"🟢 UP: <b>{stats.get('up', 0)}</b> | "
        f"🔴 DOWN: <b>{stats.get('down', 0)}</b> | "
        f"⏳ WAIT: <b>{stats.get('pending', 0)}</b>\n"
        f"📊 SLA 24ч: <code>{build_sla_meter(sla)} {sla:.1f}%</code> | "
        f"P95: <code>{stats.get('p95_ms', 0)} ms</code>\n\n"
        "Команды: <code>/add</code>, <code>/status</code>, "
        "<code>/incidents</code>, <code>/heartbeats</code>, "
        "<code>/stats</code>, <code>/export</code>"
    )


def render_monitor_card(mon: MonitorDTO, logs: List[ExecutionLogDTO]) -> str:
    badge = (
        "🟢 UP"
        if mon.status == "completed"
        else ("🔴 DOWN" if mon.status == "failed" else "⏳ PENDING")
    )
    safe_url = html.escape(redact_url(mon.target_endpoint))
    safe_title = html.escape(redact_url(mon.title))
    pub = "🌐 public" if mon.is_public else "🔒 private"
    ssl_flag = "TLS verify" if mon.verify_ssl else "TLS insecure"
    lines = [
        f"<b>#{mon.id} {safe_title}</b> [{badge}]",
        f"▪️ Цель: <code>{safe_url}</code>",
        f"▪️ Категория: <code>{html.escape(mon.category)}</code> | "
        f"Интервал: <code>{format_interval(mon.check_interval_sec)}</code>",
        f"▪️ Порог: <code>{mon.alert_threshold}</code> | "
        f"{pub} | {ssl_flag} | <code>{mon.managed_by}</code>",
        f"▪️ История: {build_uptime_bar(logs)}",
        f"▪️ Latency: <code>{build_latency_sparkline(logs)}</code>",
    ]
    if mon.expected_text:
        lines.append(f"▪️ Expect: <code>{html.escape(mon.expected_text)}</code>")
    if mon.headers_encrypted:
        lines.append("▪️ Headers: <code>🔐 AES-256-GCM</code>")
    if logs:
        last = logs[0]
        safe_d = html.escape(redact_url(last.details))
        lines.append(f"▪️ Последняя: <code>{safe_d}</code> ({last.latency_ms:.0f} ms)")
    return "\n".join(lines)


def render_incidents_text(incidents: List[IncidentDTO]) -> str:
    if not incidents:
        return "🟢 <b>Активных инцидентов нет.</b> Все сервисы в норме."
    lines = ["🚨 <b>Активные инциденты</b>\n"]
    for inc in incidents[:15]:
        icon = "🔴" if inc.status == "open" else "🟡"
        lines.append(
            f"{icon} <b>#{inc.id}</b> [{html.escape(inc.severity)}] "
            f"{html.escape(redact_url(inc.title))} "
            f"(<code>{html.escape(inc.source)}</code> / {inc.status})"
        )
    return "\n".join(lines)


def render_heartbeats_text(items: List[HeartbeatDTO]) -> str:
    if not items:
        return (
            "💓 <b>Heartbeats не настроены.</b>\n"
            "Создайте: <code>/hb_add NightlyBackup 3600</code>"
        )
    lines = ["💓 <b>Dead-Man's Switch Heartbeats</b>\n"]
    for hb in items[:15]:
        icon = "🟢" if hb.status == "ok" else ("🔴" if hb.status == "overdue" else "⏳")
        lines.append(
            f"{icon} <b>#{hb.id} {html.escape(hb.name)}</b> — "
            f"каждые {format_interval(hb.expected_interval_sec)}\n"
            f"   <code>/ping/{html.escape(hb.token)}</code>"
        )
    return "\n".join(lines)


def render_stats_text(stats: Dict[str, Any]) -> str:
    sla = float(stats.get("sla_24h", 100.0))
    return (
        "📈 <b>Сводка за 24 часа</b>\n\n"
        f"▪️ Мониторов: <b>{stats.get('total', 0)}</b> "
        f"(🟢 {stats.get('up', 0)} / 🔴 {stats.get('down', 0)} / "
        f"⏳ {stats.get('pending', 0)})\n"
        f"▪️ Проверок: <b>{stats.get('checks_24h', 0)}</b>\n"
        f"▪️ SLA 24ч: <code>{build_sla_meter(sla)} {sla:.2f}%</code>\n"
        f"▪️ Latency P95: <code>{stats.get('p95_ms', 0)} ms</code>"
    )
