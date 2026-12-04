"""Контракт конфигурации: пример окружения и зависимости = то, что читает код.

`.env.example` — паспорт настроек: имя каждой переменной обязано существовать в
`Settings`, а значение совпадать с дефолтом в коде. Иначе развёртывание молча
расходится с поведением: пример обещает одно, `load_settings` подставляет другое.

`requirements.txt` обязан накрывать каждый сторонний импорт `src/`. В виртуальном
окружении разработчика лишнее есть всегда, а Docker-образ ставит ровно то, что
записано в файле, — пропущенная зависимость всплывает уже на проде.
"""

import ast
import re
import sys
from dataclasses import MISSING, fields
from importlib import metadata
from pathlib import Path

from src.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = ROOT / ".env.example"
REQUIREMENTS = ROOT / "requirements.txt"
SRC = ROOT / "src"
ENV_LINE = re.compile(r"^([A-Z0-9_]+)=(.*)$")
SPEC_SPLIT = re.compile(r"[<>=!~;\[\s]")
SPEC_BOUND = re.compile(r"(>=|==|~=|>)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _env_example():
    entries = []
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = ENV_LINE.match(line.strip())
        if match:
            entries.append((match.group(1), match.group(2).strip()))
    assert entries, "`.env.example` не содержит ни одной переменной"
    return entries


def _value_matches_default(raw: str, default) -> bool:
    if isinstance(default, bool):
        return raw.lower() in {"true", "false"} and (raw.lower() == "true") is default
    if isinstance(default, (int, float)):
        return raw != "" and float(raw) == float(default)
    if isinstance(default, str):
        return raw == default
    return raw == ""


def _import_roots():
    local = {path.stem for path in SRC.iterdir()} | {"src"}
    stdlib = set(sys.stdlib_module_names)
    roots = set()
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            for name in names:
                head = name.split(".")[0]
                if head and head not in local and head not in stdlib:
                    roots.add(head)
    return roots


def _imported_distributions():
    mapping = metadata.packages_distributions()
    resolved = {}
    for root in sorted(_import_roots()):
        dists = mapping.get(root)
        assert dists, f"`{root}` импортируется из src/, но не установлен в окружении"
        resolved[root] = {_norm(dist) for dist in dists}
    return resolved


def _requirement_specs():
    specs = []
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if raw and not raw.startswith("#"):
            specs.append(raw)
    assert specs, "requirements.txt пуст — образ соберётся без зависимостей"
    return specs


def test_env_example_names_every_settings_field():
    declared = {field.name.upper() for field in fields(Settings)}
    listed = {name for name, _ in _env_example()}
    assert listed == declared, (
        f"в `.env.example` нет: {sorted(declared - listed)}; "
        f"лишние: {sorted(listed - declared)}"
    )


def test_env_example_values_are_the_code_defaults():
    listed = dict(_env_example())
    wrong = []
    for field in fields(Settings):
        raw = listed.get(field.name.upper())
        if raw is None:
            wrong.append(f"{field.name.upper()} отсутствует в `.env.example`")
            continue
        if field.default is MISSING:
            if not raw:
                wrong.append(f"{field.name.upper()} без заглушки")
            continue
        if not _value_matches_default(raw, field.default):
            wrong.append(f"{field.name.upper()}={raw!r} вместо {field.default!r}")
    assert not wrong, "; ".join(wrong)


def test_requirements_state_a_version_floor():
    unbounded = [raw for raw in _requirement_specs() if not SPEC_BOUND.search(raw)]
    assert not unbounded, f"без границы версии: {unbounded}"


def test_requirements_declare_every_runtime_import():
    declared = {_norm(SPEC_SPLIT.split(raw)[0]) for raw in _requirement_specs()}
    used = {dist for dists in _imported_distributions().values() for dist in dists}
    missing = sorted(used - declared)
    assert not missing, f"импортируется из src/, но не в requirements.txt: {missing}"
    unused = sorted(declared - used)
    assert not unused, f"в requirements.txt, но не импортируется: {unused}"
