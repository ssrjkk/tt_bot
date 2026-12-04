import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.core.crypto import SecretBox, generate_master_key
from src.core.incident_engine import IncidentEngine
from src.interfaces.telegram.middlewares import ThrottleMiddleware
from src.interfaces.telegram.routers import (
    common,
    heartbeats,
    incidents,
    monitors,
)

ROOT = Path(__file__).resolve().parents[1]


def _fake_msg(text: str, user_id: int = 42):
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(
            id=user_id,
            username="ssrjkk",
            full_name="Sergey",
            first_name="Sergey",
        ),
        answer=AsyncMock(),
        answer_document=AsyncMock(),
        delete=AsyncMock(),
    )


def _fake_call(data: str, user_id: int = 42):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
        answer=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_telegram_commands_and_single_answer(repo):
    m_start = _fake_msg("/start")
    await common.cmd_start(m_start, repo)
    assert m_start.answer.await_count == 1

    m_add = _fake_msg("/add Api https://api.test 60")
    await monitors.cmd_add_monitor(m_add, repo)
    assert m_add.answer.await_count == 1

    box = SecretBox(f"k1:{generate_master_key()}")
    m_hdr = _fake_msg("/header 1 X-Token secret123")
    await monitors.cmd_header(m_hdr, repo, secret_box=box)
    assert m_hdr.delete.await_count == 1

    c_pause = _fake_call("m:pauseall")
    await monitors.cb_pause_all(c_pause, repo)
    assert c_pause.answer.await_count == 1

    c_resume = _fake_call("m:resumeall")
    await monitors.cb_resume_all(c_resume, repo)
    assert c_resume.answer.await_count == 1

    m_hb = _fake_msg("/hb_add Nightly 3600")
    await heartbeats.cmd_hb_add(m_hb, repo)
    assert len(await repo.list_heartbeats(42)) == 1

    inc_eng = IncidentEngine(repo=repo)
    m_exp = _fake_msg("/export")
    await common.cmd_export(m_exp, inc_eng)
    assert m_exp.answer_document.await_count == 1

    m_fb = _fake_msg("https://quick.example.com")
    await common.fallback_message(m_fb)
    assert "/add Service" in m_fb.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_throttle_middleware():
    mw = ThrottleMiddleware(rate_limit_sec=10.0)
    handler = AsyncMock(return_value="ok")
    ev = SimpleNamespace(from_user=SimpleNamespace(id=7))
    assert await mw(handler, ev, {}) == "ok"
    assert await mw(handler, ev, {}) is None


@pytest.mark.asyncio
async def test_incident_ack_and_idor(repo):
    inc, _ = await repo.upsert_open_incident(
        workspace_id=42,
        user_id=42,
        title="Fail",
        source="probe",
        severity="P1",
        monitor_id=None,
        external_fingerprint="fp:tg",
        details="err",
    )
    c_other = _fake_call(f"inc:ack:{inc.id}", user_id=999)
    await incidents.cb_incident_ack(c_other, repo)
    assert "Не найден" in c_other.answer.call_args.args[0]

    c_owner = _fake_call(f"inc:ack:{inc.id}", user_id=42)
    await incidents.cb_incident_ack(c_owner, repo)
    assert "Ack" in c_owner.answer.call_args.args[0]


def test_every_keyboard_callback_is_routed():
    """Инвариант ARCHITECTURE.md: у каждой кнопки есть обработчик."""
    telegram = ROOT / "src" / "interfaces" / "telegram"
    keyboards = (telegram / "keyboards.py").read_text(encoding="utf-8")
    callbacks = set(re.findall(r'callback_data=f?"([^"{}]+)', keyboards))
    assert callbacks, "гейт не нашёл ни одной кнопки в keyboards.py"

    sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(telegram.rglob("*.py"))
        if path.name != "keyboards.py"
    )
    exact = set(re.findall(r'F\.data == "([^"]+)"', sources))
    prefixes = set(re.findall(r'F\.data\.startswith\("([^"]+)"', sources))
    unrouted = {
        data
        for data in callbacks
        if data not in exact and not any(data.startswith(p) for p in prefixes)
    }
    assert unrouted == set()
    assert "menu:tree" in callbacks
