"""Версия бота живёт в одной константе, и гейт сторожит каждую поверхность.

Порт гейта из v2.5: там `BOT_VERSION` уже был единственным источником, а в
модульной архитектуре версия разъехалась по семи файлам — тексты Telegram, карточка
MCP, `/healthz`, CLI, мини-апп, `server.json` и страницы `docs/`. Гейт требует, чтобы
каждая заявка о версии поднималась именно в `BOT_VERSION`, и проверяет сам список
поверхностей отдельным тестом: вычеркнуть файл или паттерн — красное CI.
"""

import re
from pathlib import Path

from src.core.version import BOT_VERSION
from src.interfaces.cli import build_parser
from src.interfaces.telegram.formatters import render_home_text

ROOT = Path(__file__).resolve().parents[1]

STAMP = r"tt_bot v(\d+\.\d+)"

SURFACES = {
    "README.md": (STAMP, r"Key capabilities in v(\d+\.\d+)\.\d+"),
    "README.ru.md": (STAMP, r"Возможности v(\d+\.\d+)\.\d+"),
    "ARCHITECTURE.md": (r"Architecture \(v(\d+\.\d+)",),
    "docs/DESIGN.md": (r"`tt_bot` v(\d+\.\d+)",),
    "docs/index.html": (
        STAMP,
        r"REV (\d+\.\d+)",
        r'"softwareVersion":"(\d+\.\d+)\.\d+',
    ),
    "docs/showcase/index.html": (STAMP, r"Telegram-бота v(\d+\.\d+)"),
    "docs/og-card.html": (
        r'class="stamp">v(\d+\.\d+)',
        r"REV (\d+\.\d+)",
        r"PRODUCTION v(\d+\.\d+)",
    ),
    "server.json": (r'"version":\s*"(\d+\.\d+)\.\d+"',),
    "src/interfaces/web/miniapp.html": (STAMP,),
}


def _read(rel: str) -> str:
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert len(text) > 200, rel
    return text


def test_surface_list_is_pinned():
    """Поверхности и их паттерны — часть контракта, а не деталь реализации."""
    assert SURFACES == {
        "README.md": (STAMP, r"Key capabilities in v(\d+\.\d+)\.\d+"),
        "README.ru.md": (STAMP, r"Возможности v(\d+\.\d+)\.\d+"),
        "ARCHITECTURE.md": (r"Architecture \(v(\d+\.\d+)",),
        "docs/DESIGN.md": (r"`tt_bot` v(\d+\.\d+)",),
        "docs/index.html": (
            STAMP,
            r"REV (\d+\.\d+)",
            r'"softwareVersion":"(\d+\.\d+)\.\d+',
        ),
        "docs/showcase/index.html": (STAMP, r"Telegram-бота v(\d+\.\d+)"),
        "docs/og-card.html": (
            r'class="stamp">v(\d+\.\d+)',
            r"REV (\d+\.\d+)",
            r"PRODUCTION v(\d+\.\d+)",
        ),
        "server.json": (r'"version":\s*"(\d+\.\d+)\.\d+"',),
        "src/interfaces/web/miniapp.html": (STAMP,),
    }


def test_every_version_claim_resolves_to_the_constant():
    for rel, patterns in SURFACES.items():
        text = _read(rel)
        for pattern in patterns:
            found = set(re.findall(pattern, text))
            assert found, (rel, pattern)
            assert found == {BOT_VERSION}, (rel, pattern, found)


def test_no_hard_coded_version_literals_in_python_sources():
    """Никакого `v3.0` или `"3.0.0"` в коде: только `BOT_VERSION` и его f-строки."""
    offenders = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        if path.name == "version.py":
            continue
        for line_no, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if re.search(r"v\d+\.\d+|\"\d+\.\d+\.\d+\"", line):
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{line_no}")
    assert offenders == []


def test_bot_version_matches_the_released_changelog_head():
    head = re.search(r"^## \[(\d+)\.(\d+)\.\d+\]", _read("CHANGELOG.md"), re.M)
    assert head is not None, "в CHANGELOG нет release-заголовка вида ## [X.Y.Z]"
    assert f"{head.group(1)}.{head.group(2)}" == BOT_VERSION


def test_telegram_and_cli_text_carry_the_constant():
    home = render_home_text({"up": 1, "down": 0, "pending": 0, "sla_24h": 100.0})
    assert f"tt_bot v{BOT_VERSION}" in home
    assert build_parser().description == f"tt_bot v{BOT_VERSION} CLI"
