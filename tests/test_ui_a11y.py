"""Мобильная доступность обеих страниц витрины.

Порт гейта из ветки v2.5: на узком экране цель нажатия обязана быть не меньше
44px, поле ввода — не мельче 16px (иначе iOS самовольно зумит страницу), у
прокручиваемого блока — клавиатурный фокус и имя, а командная палитра —
возвращать фокус элементу, который её открыл. Каждый контракт проверяется по
фактической разметке `docs/`, а не по слепку стиля: правка CSS без правки
контракта делает тест красным.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

from typing import Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _mobile(text: str, width: int) -> str:
    """Тело медиазапроса указанной ширины: лендинг — 900px, витрина — 980px.

    Запрос ищется по своей ширине и до первой закрывающей скобки в начале
    строки: без этого следующий `@media` попадал бы в найденное тело.
    """
    match = re.search(rf"@media\(max-width:{width}px\)\{{(.*?)\n\}}", text, re.S)
    assert match is not None, width
    return match.group(1)


class LandmarkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.elements[attrs["id"]] = (tag, attrs)


@pytest.fixture
def landing():
    text = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert len(text) > 70_000, "a11y gate is not scanning the real landing"
    assert text.count("<button") >= 30 and text.count("<a ") >= 5
    return text


@pytest.fixture
def mobile_css(landing):
    body = _mobile(landing, 900)
    assert len(body) > 500
    return body


@pytest.fixture
def showcase():
    """Витрина отдаётся с того же GitHub Pages, поэтому и контракты те же."""
    text = (ROOT / "docs" / "showcase" / "index.html").read_text(encoding="utf-8")
    assert len(text) > 40_000, "a11y gate is not scanning the real showcase"
    assert text.count("<button") >= 15
    return text


def test_mobile_interactive_targets_are_at_least_44px(mobile_css):
    assert "button,input,select,textarea,a[href]{min-height:44px}" in mobile_css
    assert "button,input,select,textarea{min-width:44px}" in mobile_css
    assert ".ink-dot{width:44px;height:44px}" in mobile_css
    assert "min-height:24px" not in mobile_css


def test_mobile_endpoint_input_prevents_ios_auto_zoom(mobile_css):
    assert "#pad-input{font-size:16px}" in mobile_css


def test_mobile_code_bar_keeps_the_copy_action_visible(mobile_css):
    assert ".code-bar{flex-wrap:wrap;gap:8px}" in mobile_css
    assert "#code-caption{flex:1 1 100%}" in mobile_css


def test_scrollable_code_block_is_keyboard_focusable_and_named(landing):
    parser = LandmarkParser()
    parser.feed(landing)
    tag, attrs = parser.elements["code-block"]
    assert tag == "pre"
    assert attrs.get("tabindex") == "0"
    assert attrs.get("role") == "region"
    caption_id = attrs["aria-labelledby"]
    assert caption_id == "code-caption"
    assert re.search(r'<span id="code-caption">[^<]+</span>', landing)


def _palette(text: str) -> Tuple[str, str]:
    """Тела openCmdk/closeCmdk: палитра обязана помнить, кто её открыл."""
    opened = re.search(r"function openCmdk\(\)\{(.*?)\n  \}", text, re.S)
    closed = re.search(r"function closeCmdk\(\)\{(.*?)\n  \}", text, re.S)
    assert opened is not None and closed is not None, "палитра без openCmdk/closeCmdk"
    return opened.group(1), closed.group(1)


def _check_palette(text: str) -> None:
    assert "let cmdkReturnFocus = null;" in text
    opened, closed = _palette(text)
    assert (
        "cmdkReturnFocus = document.activeElement instanceof HTMLElement ? "
        "document.activeElement : null;" in opened
    )
    guard = closed.index('if(!backdrop.classList.contains("open")) return;')
    restore = closed.index("if(target && target.isConnected) target.focus();")
    assert guard < restore, "фокус возвращается до проверки, что палитра была открыта"
    assert "cmdkReturnFocus = null;" in closed
    # закрытие вне closeCmdk означает, что часть путей не возвращает фокус
    assert text.count('backdrop.classList.remove("open")') == 1


def test_command_palette_restores_trigger_focus(landing):
    _check_palette(landing)


def test_showcase_palette_restores_trigger_focus(showcase):
    _check_palette(showcase)


def test_showcase_grid_tracks_are_fluid(showcase):
    """Сетка не должна растягиваться шире экрана: у трека min-width:auto — ловушка.

    Таблица сравнения и WAL-таблица шире 360px, поэтому трек задан через
    `minmax(0, …)`, а таблицы лежат в `.table-scroll` и скроллятся у себя.
    """
    assert "grid-template-columns:minmax(0,1.05fr) minmax(0,1fr)" in showcase
    assert "grid-template-columns:minmax(0,1fr)" in _mobile(showcase, 980)
    assert re.search(r"\.page\{[^}]*min-width:0", showcase)
    assert showcase.count('class="table-scroll"') == 2
    assert ".table-scroll{overflow-x:auto" in showcase
    assert 'style="overflow-x:auto"' not in showcase


def test_showcase_mobile_targets_match_the_landing(showcase):
    css = _mobile(showcase, 980)
    assert "button,input,select,textarea,a[href]{min-height:44px}" in css
    assert "button,input,select,textarea{min-width:44px}" in css
    assert "#tg-input,#cmdk-input{font-size:16px}" in css
    assert "min-height:24px" not in showcase
