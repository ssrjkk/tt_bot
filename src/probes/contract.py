import json
from typing import Any, Tuple

_TYPE_MAP = {
    "str": str,
    "string": str,
    "int": int,
    "integer": int,
    "float": (int, float),
    "number": (int, float),
    "bool": bool,
    "boolean": bool,
    "list": list,
    "array": list,
    "dict": dict,
    "object": dict,
}


def _resolve_dot_path(payload: Any, path: str) -> Tuple[bool, Any]:
    cur = payload
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(cur):
                cur = cur[idx]
            else:
                return False, None
        else:
            return False, None
    return True, cur


def _check_type(value: Any, expected_type: str) -> bool:
    key = expected_type.strip().lower()
    py_type = _TYPE_MAP.get(key)
    if py_type is None:
        return False
    if key in {"int", "integer", "float", "number"} and isinstance(value, bool):
        return False
    return isinstance(value, py_type)


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    return left == right


def _check_rules(data: Any, rules: dict[str, Any]) -> Tuple[bool, str]:
    for path in rules.get("exists", []):
        found, _ = _resolve_dot_path(data, str(path))
        if not found:
            return False, f"Контракт: отсутствует поле {path}"

    for path, expected in rules.get("equals", {}).items():
        found, actual = _resolve_dot_path(data, str(path))
        if not found or not _json_equal(actual, expected):
            return False, f"Контракт: {path}={actual!r} != {expected!r}"

    for path, exp_type in rules.get("types", {}).items():
        found, actual = _resolve_dot_path(data, str(path))
        if not found or not _check_type(actual, str(exp_type)):
            return False, f"Контракт: неверный тип {path} ({exp_type})"

    return True, "JSON-контракт пройден"


def validate_json_contract(body_text: str, contract_json: str) -> Tuple[bool, str]:
    if not contract_json.strip():
        return True, ""
    try:
        rules = json.loads(contract_json)
    except json.JSONDecodeError as exc:
        return False, f"Невалидный JSON-контракт: {exc.msg}"
    if not isinstance(rules, dict):
        return False, "Контракт должен быть JSON-объектом"

    try:
        data = json.loads(body_text)
    except json.JSONDecodeError as exc:
        return False, f"Ответ не является валидным JSON: {exc.msg}"

    return _check_rules(data, rules)
