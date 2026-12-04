import pytest

from src.core.ai_triage import AITriageService
from src.core.config import load_settings
from src.core.crypto import (
    SecretBox,
    decode_headers_map,
    encode_headers_map,
    generate_master_key,
    validate_header_name,
    validate_header_value,
)
from src.core.models import IncidentDTO
from src.core.ssrf import (
    is_blocked_ip,
    normalize_endpoint,
    redact_url,
    sanitize_csv_cell,
)


def test_load_settings_defaults_and_port(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("PORT", "9090")
    monkeypatch.setenv("ALLOW_PRIVATE_ENDPOINTS", "true")
    monkeypatch.setenv("ALLOWED_USER_IDS", " 42, 7 ,42 ")
    monkeypatch.delenv("ALLOW_ALL_USERS", raising=False)
    monkeypatch.setenv("LOG_FORMAT", "invalid")
    s = load_settings(require_token=True)
    assert s.bot_token == "123:ABC"
    assert s.http_port == 9090
    assert s.allow_private_endpoints is True
    assert s.allowed_user_ids == frozenset({42, 7})
    assert s.allow_all_users is False
    assert s.log_format == "text"


def test_load_settings_denies_everyone_without_an_allowlist(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:ABC")
    monkeypatch.delenv("ALLOWED_USER_IDS", raising=False)
    monkeypatch.delenv("ALLOW_ALL_USERS", raising=False)
    s = load_settings(require_token=True)
    assert s.allowed_user_ids == frozenset()
    assert s.allow_all_users is False


def test_allow_all_users_parses_as_a_bool(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:ABC")
    monkeypatch.delenv("ALLOW_PRIVATE_ENDPOINTS", raising=False)
    for raw, expected in (("1", True), ("on", True), ("0", False), ("", False)):
        monkeypatch.setenv("ALLOW_ALL_USERS", raw)
        assert load_settings(require_token=True).allow_all_users is expected, raw


def test_allowed_user_ids_reject_garbage(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("ALLOWED_USER_IDS", "42,nope")
    with pytest.raises(ValueError, match="comma-separated integers"):
        load_settings(require_token=True)


@pytest.mark.parametrize(
    "env",
    [
        {"ALLOWED_USER_IDS": "", "ALLOW_ALL_USERS": ""},
        {"ALLOWED_USER_IDS": "42", "ALLOW_ALL_USERS": "1"},
    ],
)
def test_private_endpoints_refuse_an_open_bot(monkeypatch, env):
    monkeypatch.setenv("BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("ALLOW_PRIVATE_ENDPOINTS", "true")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(
        RuntimeError,
        match="requires a non-empty ALLOWED_USER_IDS and an unset ALLOW_ALL_USERS",
    ):
        load_settings(require_token=True)


def test_private_endpoints_start_with_a_closed_allowlist(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "123:ABC")
    monkeypatch.setenv("ALLOW_PRIVATE_ENDPOINTS", "true")
    monkeypatch.setenv("ALLOWED_USER_IDS", "42")
    monkeypatch.delenv("ALLOW_ALL_USERS", raising=False)
    assert load_settings(require_token=True).allow_private_endpoints is True


def test_load_settings_missing_token_raises(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError):
        load_settings(require_token=True)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "100.64.0.1",
        "192.88.99.1",
        "198.18.0.1",
        "2001::1",
        "2002:c000:0204::1",
        "fec0::1",
        "::ffff:127.0.0.1",
    ],
)
def test_ssrf_blocked_ranges(ip):
    assert is_blocked_ip(ip) is True


def test_ssrf_public_ip_and_redaction():
    assert is_blocked_ip("8.8.8.8") is False
    assert normalize_endpoint("example.com") == "https://example.com"
    with pytest.raises(ValueError):
        normalize_endpoint("bad url with spaces")
    red = redact_url(
        "https://user:pw@rpc.example.com/v2/SUPER_SECRET_API_TOKEN_999"
        "?api_key=SECRET123&mode=fast"
    )
    assert "SECRET" not in red
    assert "pw" not in red
    assert "mode=fast" in red
    assert sanitize_csv_cell("=CMD()") == "'=CMD()"
    assert sanitize_csv_cell("normal") == "normal"


def test_secret_box_rotation_and_header_validation():
    k1, k2 = generate_master_key(), generate_master_key()
    box1 = SecretBox(f"k1:{k1}")
    enc = encode_headers_map({"X-Auth": "top-secret"}, box1)
    assert decode_headers_map(enc, box1) == {"X-Auth": "top-secret"}

    box2 = SecretBox(f"k2:{k2},k1:{k1}")
    assert box2.needs_rotation(enc) is True
    rot = box2.reencrypt(enc)
    assert rot.startswith("enc:v2:k2:")
    assert box2.needs_rotation(rot) is False
    assert decode_headers_map(rot, box2) == {"X-Auth": "top-secret"}

    assert validate_header_name("X-Api-Key") == "X-Api-Key"
    with pytest.raises(ValueError):
        validate_header_name("Host")
    with pytest.raises(ValueError):
        validate_header_name("Bad Header!")
    assert validate_header_value("Bearer 123") == "Bearer 123"
    with pytest.raises(ValueError):
        validate_header_value("bad\r\nvalue")


@pytest.mark.asyncio
async def test_ai_triage_heuristic_cache():
    svc = AITriageService()
    inc = IncidentDTO(
        id=1,
        workspace_id=42,
        user_id=42,
        title="API 503",
        source="probe",
        details="https://rpc.test/v2/SUPER_LONG_SECRET_KEY_99999 failed",
    )
    first = await svc.triage(inc, endpoint="https://x.test?api_key=SECRET999")
    second = await svc.triage(inc, endpoint="https://x.test?api_key=SECRET999")
    assert first == second
    assert "SECRET" not in first
