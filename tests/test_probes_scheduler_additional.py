import asyncio
import base64
import json
import logging
import socket
import ssl
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from src.core.crypto import SecretBox, encode_headers_map
from src.core.incident_engine import IncidentEngine
from src.core.models import (
    ExecutionLogDTO,
    HeartbeatDTO,
    MonitorDTO,
    ProbeAlertState,
    ProbeResult,
)
from src.core import scheduler as scheduler_module
from src.core.scheduler import MonitorScheduler
from src.probes import engine as engine_module
from src.probes.contract import validate_json_contract
from src.probes.engine import (
    MAX_BODY_INSPECT_BYTES,
    ProbeEngine,
    _extract_peer_cert_days,
    parse_cert_days_left,
    strip_cross_origin_headers,
)


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch):
    def blocked(*_args, **_kwargs):
        raise AssertionError("Real network access is forbidden in these tests")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    yield


class FakeContent:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.iterated = 0

    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            self.iterated += 1
            yield chunk


class FakeResponse:
    def __init__(
        self,
        status=200,
        body=b"",
        headers=None,
        *,
        chunks=None,
        connection=None,
    ):
        self.status = status
        self.headers = dict(headers or {})
        self.content = FakeContent(chunks if chunks is not None else [body])
        self.connection = connection
        self.exited = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):
        self.exited = True
        return False


class FakeSession:
    def __init__(self, responses, kwargs):
        self.responses = deque(responses)
        self.kwargs = kwargs
        self.requests = []
        self.exited = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb):
        self.exited = True
        return False

    def request(self, method, url, **kwargs):
        self.requests.append(SimpleNamespace(method=method, url=url, kwargs=kwargs))
        if not self.responses:
            raise AssertionError(f"Unexpected request: {method} {url}")
        outcome = self.responses.popleft()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


class FakeConnector:
    def __init__(self, kwargs):
        self.kwargs = kwargs


class FakeDNS:
    def __init__(self, ips, error=None, blocked_hosts=()):
        self.ips = list(ips)
        self.error = error
        self.blocked_hosts = set(blocked_hosts)
        self.calls = []

    async def __call__(self, host, allow_private, *, force_ipv4=False):
        self.calls.append((host, allow_private, force_ipv4))
        if self.error is not None:
            raise self.error
        if host in self.blocked_hosts:
            raise PermissionError(f"SSRF guard blocked {host}")
        return list(self.ips)


class HTTPBoundary:
    def __init__(self, monkeypatch, dns, responses):
        self.dns = dns
        self.responses = deque(responses)
        self.connectors = []
        self.sessions = []
        monkeypatch.setattr(engine_module.aiohttp, "TCPConnector", self.connector)
        monkeypatch.setattr(engine_module.aiohttp, "ClientSession", self.session)

    def connector(self, **kwargs):
        connector = FakeConnector(kwargs)
        self.connectors.append(connector)
        return connector

    def session(self, **kwargs):
        session = FakeSession(self.responses, kwargs)
        self.sessions.append(session)
        return session


@pytest.fixture
def dns_boundary(monkeypatch):
    def install(ips=("93.184.216.34",), error=None, blocked_hosts=()):
        dns = FakeDNS(ips, error=error, blocked_hosts=blocked_hosts)
        monkeypatch.setattr(engine_module, "resolve_safe_ips", dns)
        return dns

    return install


@pytest.fixture
def http_boundary(monkeypatch, dns_boundary):
    def install(responses, **dns_kwargs):
        dns = dns_boundary(**dns_kwargs)
        return HTTPBoundary(monkeypatch, dns, responses)

    return install


@pytest.fixture
def secret_box():
    key = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef")
    return SecretBox("k1:" + key.decode("ascii"))


@pytest.fixture
def frozen_engine_time(monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(engine_module, "datetime", FrozenDateTime)
    return FrozenDateTime


def _monitor(endpoint="https://api.test/health", **changes):
    values = {
        "id": 1,
        "user_id": 42,
        "title": "API",
        "category": "backend",
        "target_endpoint": endpoint,
    }
    values.update(changes)
    return MonitorDTO(**values)


def _tls_response(cert, **kwargs):
    ssl_object = SimpleNamespace(getpeercert=lambda: cert)
    transport = SimpleNamespace(get_extra_info=lambda _name: ssl_object)
    connection = SimpleNamespace(transport=transport)
    return FakeResponse(connection=connection, **kwargs)


@pytest.mark.parametrize(
    ("rules", "message"),
    [
        ("", ""),
        (" \n\t ", ""),
        ("{}", "JSON-контракт пройден"),
    ],
)
def test_json_contract_empty_rules_accept_valid_json(rules, message):
    assert validate_json_contract('{"anything": 1}', rules) == (True, message)


def test_json_contract_nested_paths_and_all_type_aliases():
    body = json.dumps(
        {
            "items": [{"name": "first"}, {"name": "second"}],
            "string": "x",
            "int": 1,
            "integer": 2,
            "float": 1.5,
            "number": 2.5,
            "boolean": True,
            "list": [],
            "array": [1],
            "dict": {},
            "object": {"nested": True},
        }
    )
    rules = json.dumps(
        {
            "exists": ["items.1.name", "items.0.name"],
            "equals": {"items.1.name": "second"},
            "types": {
                "items.0.name": "str",
                "string": "string",
                "int": "int",
                "integer": "integer",
                "float": "float",
                "number": "number",
                "boolean": "bool",
                "list": "list",
                "array": "array",
                "dict": "dict",
                "object": "object",
            },
        }
    )
    assert validate_json_contract(body, rules) == (
        True,
        "JSON-контракт пройден",
    )


@pytest.mark.parametrize("expected_type", ["int", "integer", "float", "number"])
def test_json_contract_numeric_types_reject_booleans(expected_type):
    rules = json.dumps({"types": {"value": expected_type}})
    ok, message = validate_json_contract('{"value": true}', rules)
    assert ok is False
    assert message == f"Контракт: неверный тип value ({expected_type})"


@pytest.mark.parametrize(
    ("body", "rules", "message"),
    [
        (
            '{"meta": {}}',
            {"exists": ["meta.id"]},
            "Контракт: отсутствует поле meta.id",
        ),
        (
            '{"meta": {}}',
            {"equals": {"meta.status": "ok"}},
            "Контракт: meta.status=None != 'ok'",
        ),
        (
            '{"status": "down"}',
            {"equals": {"status": "ok"}},
            "Контракт: status='down' != 'ok'",
        ),
        (
            '{"meta": {}}',
            {"types": {"meta.count": "int"}},
            "Контракт: неверный тип meta.count (int)",
        ),
        (
            '{"value": "x"}',
            {"types": {"value": "date"}},
            "Контракт: неверный тип value (date)",
        ),
    ],
)
def test_json_contract_rule_failures(body, rules, message):
    assert validate_json_contract(body, json.dumps(rules)) == (False, message)


@pytest.mark.parametrize(
    "path", ["items.2.name", "items.-1.name", "items.name", "items.0.name.x"]
)
def test_json_contract_rejects_invalid_list_paths(path):
    body = '{"items": [{"name": "first"}]}'
    rules = json.dumps({"exists": [path]})
    ok, message = validate_json_contract(body, rules)
    assert ok is False
    assert message == f"Контракт: отсутствует поле {path}"


@pytest.mark.parametrize(
    ("body", "rules", "message"),
    [
        ("{}", "{", "Невалидный JSON-контракт"),
        ("not-json", "{}", "Ответ не является валидным JSON"),
        ("{}", "[]", "Контракт должен быть JSON-объектом"),
    ],
)
def test_json_contract_rejects_malformed_inputs(body, rules, message):
    ok, detail = validate_json_contract(body, rules)
    assert ok is False
    assert detail.startswith(message)


@pytest.mark.parametrize(
    ("not_after", "expected"),
    [
        ("Jan 11 00:00:00 2026 GMT", 10),
        ("Dec 31 23:59:59 2025 GMT", -1),
        # RFC 2822 дополняет однозначный день вторым пробелом: strptime с «%d »
        # на таком формате падает, а сертификат именно так и приходит.
        ("Jan  5 00:00:00 2026 GMT", 4),
        ("11 Jan 2026 00:00:00 +0000", 10),
        # Сертификат без зоны в notAfter тоже встречается: наивную дату надо
        # считать UTC, иначе вычитание из aware-времени падает.
        ("Jan 11 00:00:00 2026", 10),
    ],
)
def test_parse_cert_days_left_uses_utc_floor(frozen_engine_time, not_after, expected):
    assert parse_cert_days_left(not_after) == expected


def test_parse_cert_days_left_rejects_garbage(frozen_engine_time):
    with pytest.raises((ValueError, TypeError)):
        parse_cert_days_left("when the moon is high")


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (SimpleNamespace(connection=None), "нет данных о TLS-транспорте"),
        (
            SimpleNamespace(connection=SimpleNamespace(transport=None)),
            "нет данных о TLS-транспорте",
        ),
        (
            SimpleNamespace(
                connection=SimpleNamespace(
                    transport=SimpleNamespace(get_extra_info=lambda _name: None)
                )
            ),
            "соединение не TLS",
        ),
        (_tls_response({}), "сертификат без notAfter"),
        (_tls_response({"serialNumber": "123"}), "сертификат без notAfter"),
    ],
)
def test_extract_peer_cert_days_reports_why_tls_metadata_is_unusable(response, reason):
    assert _extract_peer_cert_days(response) == (None, reason)


def test_extract_peer_cert_days_names_unparseable_expiry(frozen_engine_time):
    days, reason = _extract_peer_cert_days(_tls_response({"notAfter": "later"}))
    assert days is None
    assert "notAfter 'later'" in reason


def test_extract_peer_cert_days_reads_expiry(frozen_engine_time):
    response = _tls_response({"notAfter": "Jan 11 00:00:00 2026 GMT"})
    assert _extract_peer_cert_days(response) == (10, None)


def test_strip_cross_origin_headers_preserves_input_and_non_default_ports():
    headers = {
        "AUTHORIZATION": "Bearer secret",
        "Cookie": "session=1",
        "X-Api-Key": "key",
        "Proxy-Authorization": "Basic secret",
        "X-Trace": "trace",
    }
    original = dict(headers)
    same = strip_cross_origin_headers(
        headers, "https://api.test:8443/a", "https://API.TEST:8443/b"
    )
    changed_port = strip_cross_origin_headers(
        headers, "https://api.test:8443/a", "https://api.test:9443/b"
    )
    changed_scheme = strip_cross_origin_headers(
        headers, "https://api.test/a", "http://api.test/b"
    )
    assert same == headers
    assert same is not headers
    assert changed_port == {}
    assert changed_scheme == {}
    assert headers == original


@pytest.mark.parametrize("status", [301, 302, 303])
def test_post_redirect_becomes_get_and_drops_body_and_secrets(status):
    headers = {
        "Authorization": "Bearer secret",
        "Content-Type": "application/json",
        "Content-Length": "17",
        "X-Trace": "trace",
    }
    body = {"ping": "pong"}
    (
        method,
        next_headers,
        next_body,
    ) = engine_module.ProbeEngine()._prepare_redirect_step(
        status,
        "https://api.test/start",
        "https://other.test/final",
        "POST",
        headers,
        body,
    )
    assert method == "GET"
    assert next_headers == {}
    assert next_body is None
    assert headers["Content-Type"] == "application/json"
    assert body == {"ping": "pong"}


@pytest.mark.parametrize("status", [307, 308])
def test_post_redirect_preserves_body_but_strips_cross_origin_secrets(status):
    headers = {
        "Authorization": "Bearer secret",
        "Content-Type": "application/json",
        "Content-Length": "17",
        "X-Trace": "trace",
    }
    body = {"ping": "pong"}
    (
        method,
        next_headers,
        next_body,
    ) = engine_module.ProbeEngine()._prepare_redirect_step(
        status,
        "https://api.test/start",
        "https://other.test/final",
        "POST",
        headers,
        body,
    )
    assert method == "POST"
    assert next_headers == {"Content-Type": "application/json"}
    assert next_body is body


def test_same_origin_post_redirect_keeps_auth_but_drops_body_headers():
    headers = {
        "Authorization": "Bearer secret",
        "Content-Type": "application/json",
        "Content-Length": "17",
    }
    (
        method,
        next_headers,
        next_body,
    ) = engine_module.ProbeEngine()._prepare_redirect_step(
        303,
        "https://api.test/start",
        "https://api.test/final",
        "POST",
        headers,
        {"ping": "pong"},
    )
    assert method == "GET"
    assert next_headers == {"Authorization": "Bearer secret"}
    assert next_body is None


@pytest.mark.asyncio
async def test_http_success_headers_tls_contract_and_timeout_settings(
    http_boundary, secret_box, frozen_engine_time
):
    response = _tls_response(
        {"notAfter": "Jan 11 00:00:00 2026 GMT"},
        body=b'{"status": "healthy", "items": [1]}',
    )
    boundary = http_boundary([response])
    headers = {"Authorization": "Bearer secret", "X-Trace": "trace"}
    monitor = _monitor(
        headers_encrypted=encode_headers_map(headers, secret_box),
        expected_text="healthy",
        json_contract='{"equals":{"status":"healthy"},' '"types":{"items":"array"}}',
        ssl_min_days=10,
    )
    result = await ProbeEngine(
        timeout_sec=7.0,
        allow_private=True,
        force_ipv4=True,
        secret_box=secret_box,
    ).probe(monitor)
    assert result == ProbeResult(
        ok=True,
        details="HTTP 200 OK | SSL 10d",
        status_code=200,
        ssl_days_left=10,
    )
    assert boundary.dns.calls == [("api.test", True, True)]
    connector = boundary.connectors[0].kwargs
    assert connector["ttl_dns_cache"] == 0
    assert connector["resolver"]._allow_private is True
    assert connector["resolver"]._force_ipv4 is True
    assert isinstance(connector["ssl"], ssl.SSLContext)
    assert connector["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert connector["ssl"].check_hostname is True
    session = boundary.sessions[0]
    assert session.kwargs["trust_env"] is False
    timeout = session.kwargs["timeout"]
    assert timeout.total == 7.0
    assert timeout.sock_connect == 5.0
    assert timeout.sock_read == 7.0
    request = session.requests[0]
    assert (request.method, request.url) == ("GET", monitor.target_endpoint)
    assert request.kwargs == {
        "headers": headers,
        "json": None,
        "allow_redirects": False,
    }
    assert response.exited is True
    assert session.exited is True


@pytest.mark.asyncio
async def test_http_verify_ssl_false_skips_expiry_and_certificate_validation(
    http_boundary,
):
    response = _tls_response({"notAfter": "Jan 01 00:00:00 2020 GMT"}, body=b"healthy")
    boundary = http_boundary([response])
    result = await ProbeEngine().probe(
        _monitor(verify_ssl=False, ssl_min_days=999, expected_text="healthy")
    )
    assert result == ProbeResult(True, "HTTP 200 OK", 200, None)
    assert boundary.connectors[0].kwargs["ssl"] is False


@pytest.mark.asyncio
async def test_plain_http_probe_needs_no_certificate(http_boundary):
    http_boundary([FakeResponse(body=b"healthy")])
    result = await ProbeEngine().probe(
        _monitor(endpoint="http://api.test/health", expected_text="healthy")
    )
    assert result == ProbeResult(True, "HTTP 200 OK", 200, None)


@pytest.mark.asyncio
async def test_http_without_readable_ssl_expiry_fails_closed(http_boundary):
    # Просроченный сертификат остаётся HTTP 200: если срок не прочитан,
    # «не знаю» не имеет права превращаться в «работает».
    boundary = http_boundary([FakeResponse(body=b"healthy")])
    result = await ProbeEngine().probe(_monitor(expected_text="healthy"))
    assert result.ok is False
    assert result.details == "Срок SSL недоступен: нет данных о TLS-транспорте"
    assert result.ssl_days_left is None
    assert boundary.dns.calls


@pytest.mark.asyncio
async def test_http_ssl_min_days_zero_opts_out_of_expiry_check(http_boundary):
    http_boundary([FakeResponse(body=b"healthy")])
    result = await ProbeEngine().probe(
        _monitor(expected_text="healthy", ssl_min_days=0)
    )
    assert result == ProbeResult(True, "HTTP 200 OK", 200, None)


@pytest.mark.asyncio
async def test_http_status_failure_preserves_status_and_tls_days(
    http_boundary, frozen_engine_time
):
    response = _tls_response(
        {"notAfter": "Jan 31 00:00:00 2026 GMT"}, status=503, body=b"down"
    )
    http_boundary([response])
    result = await ProbeEngine().probe(_monitor(expected_status=204))
    assert result == ProbeResult(
        False,
        "HTTP 503 (ожидался 204)",
        status_code=503,
        ssl_days_left=30,
    )


@pytest.mark.asyncio
async def test_http_expiring_certificate_fails_matching_status(
    http_boundary, frozen_engine_time
):
    response = _tls_response(
        {"notAfter": "Jan 11 00:00:00 2026 GMT"},
        body=b"healthy",
    )
    http_boundary([response])
    result = await ProbeEngine().probe(
        _monitor(expected_text="healthy", ssl_min_days=14)
    )
    assert result == ProbeResult(
        False,
        "SSL истекает через 10 дн.",
        status_code=200,
        ssl_days_left=10,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "monitor_changes", "message"),
    [
        (
            b"degraded",
            {"expected_text": "healthy"},
            "Текст 'healthy' не найден",
        ),
        (
            b'{"status": "degraded"}',
            {"json_contract": '{"equals": {"status": "healthy"}}'},
            "Контракт: status='degraded' != 'healthy'",
        ),
    ],
)
async def test_http_body_expectation_failures(
    http_boundary, body, monitor_changes, message
):
    http_boundary([FakeResponse(body=body)])
    result = await ProbeEngine().probe(_monitor(**monitor_changes, ssl_min_days=0))
    assert result == ProbeResult(False, message, status_code=200)


@pytest.mark.asyncio
async def test_http_body_inspection_is_capped(http_boundary):
    chunks = [b"x" * 8192 for _ in range(8)] + [b"healthy"]
    response = FakeResponse(chunks=chunks)
    http_boundary([response])
    result = await ProbeEngine().probe(
        _monitor(expected_text="healthy", ssl_min_days=0)
    )
    assert result.ok is False
    assert result.details == "Текст 'healthy' не найден"
    assert response.content.iterated == 8
    assert MAX_BODY_INSPECT_BYTES == 65536


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "details"),
    [
        (asyncio.TimeoutError(), "TimeoutError: "),
        (
            aiohttp.ClientError("connection reset"),
            "ClientError: connection reset",
        ),
    ],
)
async def test_http_transport_errors_become_failed_results(
    http_boundary, error, details
):
    boundary = http_boundary([error])
    result = await ProbeEngine().probe(_monitor())
    assert result == ProbeResult(False, details)
    assert len(boundary.sessions[0].requests) == 1
    assert boundary.sessions[0].exited is True


@pytest.mark.asyncio
async def test_http_transport_error_redacts_url_credentials(http_boundary):
    url = "https://alice:password-value@api.test/health?token=query-secret"
    boundary = http_boundary([aiohttp.ClientError(f"cannot connect {url}")])
    result = await ProbeEngine().probe(_monitor())
    assert result == ProbeResult(
        False,
        "ClientError: cannot connect " "https://***@api.test/health?token=%2A%2A%2A",
    )
    assert len(boundary.sessions[0].requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing-key", "corrupt-secret"])
async def test_http_header_decryption_errors_fail_before_network(
    http_boundary, secret_box, mode
):
    boundary = http_boundary([])
    encrypted = "enc:v2:k1:broken" if mode == "corrupt-secret" else "encrypted"
    box = secret_box if mode == "corrupt-secret" else None
    result = await ProbeEngine(secret_box=box).probe(
        _monitor(headers_encrypted=encrypted)
    )
    assert result.ok is False
    assert result.details.startswith("Ошибка секретов:")
    assert boundary.connectors == []
    assert boundary.sessions == []
    assert boundary.dns.calls == []


@pytest.mark.asyncio
async def test_http_non_object_decrypted_headers_are_empty(http_boundary, secret_box):
    boundary = http_boundary([FakeResponse(body=b"ok")])
    encrypted = secret_box.encrypt('["not", "a", "map"]')
    result = await ProbeEngine(secret_box=secret_box).probe(
        _monitor(headers_encrypted=encrypted, ssl_min_days=0)
    )
    assert result.ok is True
    assert boundary.sessions[0].requests[0].kwargs["headers"] == {}


@pytest.mark.asyncio
async def test_http_redirects_strip_secrets_only_after_origin_change(
    http_boundary, secret_box
):
    headers = {
        "Authorization": "Bearer secret",
        "Cookie": "session=1",
        "X-Api-Key": "key",
        "Proxy-Authorization": "Basic secret",
        "X-Trace": "trace",
    }
    boundary = http_boundary(
        [
            FakeResponse(302, headers={"Location": "/next"}),
            FakeResponse(307, headers={"Location": "https://cdn.test/final"}),
            FakeResponse(body=b'{"status": "ok"}'),
        ]
    )
    result = await ProbeEngine(secret_box=secret_box).probe(
        _monitor(
            endpoint="https://api.test/start",
            headers_encrypted=encode_headers_map(headers, secret_box),
            json_contract='{"equals": {"status": "ok"}}',
            ssl_min_days=0,
        )
    )
    assert result == ProbeResult(True, "HTTP 200 OK", 200)
    requests = boundary.sessions[0].requests
    assert [request.url for request in requests] == [
        "https://api.test/start",
        "https://api.test/next",
        "https://cdn.test/final",
    ]
    assert requests[1].kwargs["headers"] == headers
    assert requests[2].kwargs["headers"] == {}
    assert boundary.dns.calls == [
        ("api.test", False, False),
        ("api.test", False, False),
        ("cdn.test", False, False),
    ]


@pytest.mark.asyncio
async def test_http_post_302_redirect_switches_to_get_without_body(
    dns_boundary,
):
    headers = {
        "Authorization": "Bearer secret",
        "Content-Type": "application/json",
        "X-Trace": "trace",
    }
    dns_boundary()
    session = FakeSession(
        [
            FakeResponse(302, headers={"Location": "https://other.test/final"}),
            FakeResponse(body=b"ok"),
        ],
        {},
    )
    result = await ProbeEngine()._follow_redirects(
        session,
        "https://api.test/start",
        headers,
        _monitor(ssl_min_days=0),
        method="POST",
        json_body={"ping": "pong"},
    )
    assert result.ok is True
    first, second = session.requests
    assert first.method == "POST"
    assert first.kwargs["json"] == {"ping": "pong"}
    assert second.method == "GET"
    assert second.kwargs["json"] is None
    assert second.kwargs["headers"] == {}


@pytest.mark.asyncio
async def test_http_rejects_non_http_redirect_before_request(http_boundary):
    boundary = http_boundary(
        [FakeResponse(302, headers={"Location": "ftp://cdn.test/file"})]
    )
    result = await ProbeEngine().probe(_monitor())
    assert result == ProbeResult(False, "Недопустимый редирект")
    assert len(boundary.sessions[0].requests) == 1
    assert boundary.dns.calls == [("api.test", False, False)]


@pytest.mark.asyncio
async def test_http_redirect_limit_reports_last_redirect_status(http_boundary):
    responses = [
        FakeResponse(302, headers={"Location": f"/hop/{hop}"}) for hop in range(6)
    ]
    boundary = http_boundary(responses)
    result = await ProbeEngine().probe(_monitor())
    assert result == ProbeResult(
        False,
        "Лимит редиректов (5)",
        status_code=302,
    )
    assert len(boundary.sessions[0].requests) == 6


@pytest.mark.asyncio
async def test_http_redirect_without_location_is_evaluated_as_response(
    http_boundary,
):
    boundary = http_boundary([FakeResponse(302, body=b"redirect")])
    result = await ProbeEngine().probe(_monitor(expected_status=302, ssl_min_days=0))
    assert result == ProbeResult(True, "HTTP 302 OK", 302)
    assert len(boundary.sessions[0].requests) == 1


@pytest.mark.asyncio
async def test_http_redirect_target_is_ssrf_checked_before_request(
    http_boundary,
):
    boundary = http_boundary(
        [FakeResponse(302, headers={"Location": "https://127.0.0.1/private"})],
        blocked_hosts={"127.0.0.1"},
    )
    result = await ProbeEngine().probe(_monitor())
    assert result.ok is False
    assert result.details.startswith("PermissionError: SSRF guard blocked")
    assert len(boundary.sessions[0].requests) == 1
    assert boundary.dns.calls[-1] == ("127.0.0.1", False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        ("bad url", "Некорректный адрес эндпоинта"),
        (
            "ftp://api.test/file",
            "Неподдерживаемый эндпоинт: ftp://api.test/file",
        ),
        ("http:///missing-host", "Неподдерживаемый эндпоинт:"),
    ],
)
async def test_probe_rejects_invalid_or_unsupported_endpoints(endpoint, message):
    result = await ProbeEngine().probe(_monitor(endpoint=endpoint))
    assert result.ok is False
    assert result.details.startswith(message)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["tcp://worker.test", "tcp://worker.test:0"])
async def test_tcp_rejects_missing_or_zero_port(endpoint):
    result = await ProbeEngine().probe(_monitor(endpoint=endpoint))
    assert result == ProbeResult(False, "TCP-порт должен быть 1..65535")


@pytest.mark.asyncio
async def test_tcp_dns_failure_becomes_failed_result(dns_boundary):
    dns = dns_boundary(error=OSError("DNS failed"))
    result = await ProbeEngine().probe(_monitor(endpoint="tcp://worker.test:443"))
    assert result == ProbeResult(False, "DNS failed")
    assert dns.calls == [("worker.test", False, False)]


@pytest.mark.asyncio
async def test_tcp_tries_next_resolved_ip_and_closes_writer(dns_boundary, monkeypatch):
    dns = dns_boundary(ips=("192.0.2.1", "192.0.2.2"))
    writer = SimpleNamespace(
        closed=False,
        wait_closed=AsyncMock(),
    )
    writer.close = lambda: setattr(writer, "closed", True)
    outcomes = iter([ConnectionRefusedError("refused"), (object(), writer)])
    calls = []

    async def open_connection(host, port):
        calls.append((host, port))
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(engine_module.asyncio, "open_connection", open_connection)
    result = await ProbeEngine(timeout_sec=3.0, force_ipv4=True).probe(
        _monitor(endpoint="tcp://worker.test:443")
    )
    assert result == ProbeResult(True, "TCP 192.0.2.2:443 OK")
    assert calls == [("192.0.2.1", 443), ("192.0.2.2", 443)]
    assert dns.calls == [("worker.test", False, True)]
    assert writer.closed is True
    writer.wait_closed.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_tcp_reports_last_connection_failure(dns_boundary, monkeypatch):
    dns_boundary(ips=("192.0.2.1", "192.0.2.2"))
    outcomes = iter([ConnectionRefusedError("refused"), OSError("unreachable")])

    async def open_connection(_host, _port):
        outcome = next(outcomes)
        raise outcome

    monkeypatch.setattr(engine_module.asyncio, "open_connection", open_connection)
    result = await ProbeEngine().probe(_monitor(endpoint="tcp://worker.test:443"))
    assert result == ProbeResult(False, "TCP 192.0.2.2:443: OSError")


@pytest.mark.asyncio
async def test_tcp_connection_timeout_becomes_failed_result(dns_boundary, monkeypatch):
    dns_boundary()

    async def never_connects(_host, _port):
        await asyncio.Event().wait()

    monkeypatch.setattr(engine_module.asyncio, "open_connection", never_connects)
    result = await ProbeEngine(timeout_sec=0).probe(
        _monitor(endpoint="tcp://worker.test:443")
    )
    assert result == ProbeResult(False, "TCP 93.184.216.34:443: TimeoutError")


@pytest.mark.asyncio
async def test_web3_rpc_success_payload_headers_and_connector(
    http_boundary, secret_box
):
    headers = {"X-RPC-Key": "secret"}
    boundary = http_boundary(
        [FakeResponse(body=b'{"jsonrpc":"2.0","id":1,"result":"0x10"}')]
    )
    result = await ProbeEngine(
        timeout_sec=2.0,
        allow_private=True,
        force_ipv4=True,
        secret_box=secret_box,
    ).probe(
        _monitor(
            endpoint="rpc://rpc.test/v2",
            headers_encrypted=encode_headers_map(headers, secret_box),
        )
    )
    assert result == ProbeResult(True, "Web3 RPC OK (0x10)", 200)
    session = boundary.sessions[0]
    request = session.requests[0]
    assert request.method == "POST"
    assert request.url == "https://rpc.test/v2"
    assert request.kwargs == {
        "headers": headers,
        "json": {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_blockNumber",
            "params": [],
        },
        "allow_redirects": False,
    }
    assert session.kwargs["trust_env"] is False
    assert session.kwargs["timeout"].total == 2.0
    connector = boundary.connectors[0].kwargs
    assert connector["ttl_dns_cache"] == 0
    assert connector["resolver"]._allow_private is True
    assert connector["resolver"]._force_ipv4 is True
    assert isinstance(connector["ssl"], ssl.SSLContext)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "details", "status_code"),
    [
        (
            FakeResponse(503, body=b"unavailable"),
            "RPC HTTP 503",
            503,
        ),
        (
            FakeResponse(body=b'{"jsonrpc":"2.0","error":{"code":-32601}}'),
            "RPC error: {'code': -32601}",
            200,
        ),
        (
            FakeResponse(body=b'{"jsonrpc":"2.0"}'),
            "RPC error: None",
            200,
        ),
        (
            FakeResponse(body=b"not-json"),
            "RPC JSONDecodeError:",
            None,
        ),
        (asyncio.TimeoutError(), "RPC TimeoutError: ", None),
    ],
)
async def test_web3_rpc_failures_are_failed_results(
    http_boundary, outcome, details, status_code
):
    boundary = http_boundary([outcome])
    result = await ProbeEngine().probe(_monitor(endpoint="rpc://rpc.test"))
    if details.endswith(":"):
        assert result.ok is False
        assert result.details.startswith(details)
    else:
        assert result.details == details
    assert result.status_code == status_code
    assert len(boundary.sessions[0].requests) == 1
    assert boundary.sessions[0].exited is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "ok"),
    [
        (
            {
                "jsonrpc": "2.0",
                "error": {
                    "message": (
                        "https://alice:password-value@rpc.test/path"
                        "?token=query-secret"
                    )
                },
            },
            False,
        ),
        (
            {
                "jsonrpc": "2.0",
                "result": (
                    "https://alice:password-value@rpc.test/path" "?token=query-secret"
                ),
            },
            True,
        ),
    ],
)
async def test_web3_rpc_values_are_redacted(http_boundary, payload, ok):
    http_boundary([FakeResponse(body=json.dumps(payload).encode("utf-8"))])
    result = await ProbeEngine().probe(_monitor(endpoint="rpc://rpc.test"))
    assert result.ok is ok
    assert "password-value" not in result.details
    assert "query-secret" not in result.details
    assert "rpc.test" in result.details


@pytest.mark.asyncio
async def test_web3_rpc_transport_error_redacts_url(http_boundary):
    url = "https://alice:password-value@rpc.test/path?token=query-secret"
    http_boundary([aiohttp.ClientError(f"cannot connect {url}")])
    result = await ProbeEngine().probe(_monitor(endpoint="rpc://rpc.test"))
    assert result.ok is False
    assert "password-value" not in result.details
    assert "query-secret" not in result.details
    assert "rpc.test" in result.details


@pytest.mark.asyncio
async def test_web3_rpc_header_decryption_error_precedes_network(
    http_boundary, secret_box
):
    boundary = http_boundary([])
    result = await ProbeEngine(secret_box=secret_box).probe(
        _monitor(
            endpoint="rpc://rpc.test",
            headers_encrypted="enc:v2:k1:broken",
        )
    )
    assert result.ok is False
    assert result.details.startswith("Ошибка секретов:")
    assert boundary.connectors == []
    assert boundary.sessions == []


class FakeRepository:
    def __init__(self, monitors=(), due=(), overdue=(), user_monitors=None):
        self.monitors = {monitor.id: monitor for monitor in monitors}
        self.due = list(due)
        self.overdue = list(overdue)
        self.user_monitors = list(
            user_monitors if user_monitors is not None else monitors
        )
        self.monitor_calls = []
        self.user_calls = []
        self.due_calls = 0
        self.overdue_calls = 0
        self.outcomes = []
        self.root_causes = {}
        self.children = {}
        self.cascade_flags = []
        self.marked_overdue = []
        self.compacted = 0
        self.pruned = []

    async def get_monitor_by_id(self, monitor_id, user_id=None):
        self.monitor_calls.append((monitor_id, user_id))
        return self.monitors.get(monitor_id)

    async def get_user_monitors(
        self, user_id, *, status_filter="all", limit=50, offset=0
    ):
        self.user_calls.append((user_id, status_filter, limit, offset))
        return list(self.user_monitors)

    async def get_due_monitors(self):
        self.due_calls += 1
        return list(self.due)

    async def get_overdue_heartbeats(self):
        self.overdue_calls += 1
        return list(self.overdue)

    async def mark_heartbeat_overdue(self, heartbeat_id):
        self.marked_overdue.append(heartbeat_id)

    async def record_probe_outcome(self, monitor_id, ok, log_dto, alert_state=None):
        self.outcomes.append((monitor_id, ok, log_dto, alert_state))
        monitor = self.monitors.get(monitor_id)
        if monitor is not None and alert_state is not None:
            monitor.incident_active = alert_state.incident_active
            monitor.pending_alert = alert_state.pending_alert
            monitor.cascade_pending = alert_state.cascade_pending

    async def find_root_cause(self, monitor_id):
        return self.root_causes.get(monitor_id)

    async def get_monitor_children(self, monitor_id, user_id):
        return list(self.children.get(monitor_id, []))

    async def set_monitor_cascade_pending(self, monitor_id, user_id, value):
        self.cascade_flags.append((monitor_id, user_id, value))
        return True

    async def compact_hourly_rollups(self):
        self.compacted += 1
        return 2, 3

    async def prune_old_data(self, log_days, rollup_days):
        self.pruned.append((log_days, rollup_days))
        return 4, 5


class FakeIncidents:
    def __init__(self):
        self.batcher = SimpleNamespace(drain=AsyncMock())
        self.outcomes = []
        self.external_alerts = []
        self.escalations = 0

    async def process_probe_outcome(
        self, monitor, result, latency_ms, *, suppressed_by=None
    ):
        self.outcomes.append((monitor, result, latency_ms, suppressed_by))

    async def ingest_external_alert(self, **kwargs):
        self.external_alerts.append(kwargs)

    async def run_escalations(self):
        self.escalations += 1
        return 0


def _scheduler(repo, incidents=None, prober=None, **kwargs):
    incidents = incidents or FakeIncidents()
    prober = prober or SimpleNamespace(
        probe=AsyncMock(return_value=ProbeResult(True, "probe ok"))
    )
    scheduler = MonitorScheduler(
        repo=repo,
        prober=prober,
        incidents=incidents,
        **kwargs,
    )
    return scheduler, incidents, prober


@pytest.mark.asyncio
async def test_execute_now_handles_missing_unsaved_and_owned_monitors():
    saved = _monitor(id=1)
    unsaved = _monitor(id=None)
    repo = FakeRepository(monitors=[saved, unsaved])
    repo.monitors[2] = unsaved
    scheduler, _incidents, prober = _scheduler(repo)
    assert await scheduler.execute_now(999, user_id=7) is None
    assert await scheduler.execute_now(2, user_id=7) is None
    result = await scheduler.execute_now(1, user_id=7)
    assert result == ProbeResult(True, "probe ok")
    assert repo.monitor_calls == [(999, 7), (2, 7), (1, 7)]
    prober.probe.assert_awaited_once_with(saved)
    assert len(repo.outcomes) == 1


@pytest.mark.asyncio
async def test_run_single_override_records_latency_and_full_result_dto(
    monkeypatch,
):
    monitor = _monitor(id=7)
    result = ProbeResult(True, "custom ok", status_code=201, ssl_days_left=30)
    override = AsyncMock(return_value=result)
    repo = FakeRepository([monitor])
    scheduler, incidents, prober = _scheduler(repo, probe_override=override)
    times = iter([10.0, 10.12525])
    monkeypatch.setattr(scheduler_module.time, "perf_counter", lambda: next(times))
    assert await scheduler._run_single(monitor) is result
    assert repo.outcomes == [
        (
            7,
            True,
            ExecutionLogDTO(
                id=None,
                monitor_id=7,
                result_status="success",
                latency_ms=125.25,
                details="custom ok",
                status_code=201,
                ssl_days_left=30,
            ),
            ProbeAlertState(
                incident_active=False, pending_alert=None, cascade_pending=False
            ),
        )
    ]
    assert incidents.outcomes == [(monitor, result, 125.25, None)]
    assert scheduler.probes_total == 1
    assert scheduler.probes_failed == 0
    assert scheduler._runs == {}
    override.assert_awaited_once_with(monitor)
    prober.probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduler_redacts_override_details_before_recording():
    monitor = _monitor(id=9)
    result = ProbeResult(
        False,
        "https://alice:password-value@api.test/health?token=query-secret",
    )
    repo = FakeRepository([monitor])
    scheduler, _incidents, _prober = _scheduler(
        repo, probe_override=AsyncMock(return_value=result)
    )
    assert await scheduler._run_single(monitor) is result
    details = repo.outcomes[0][2].details
    assert "password-value" not in details
    assert "query-secret" not in details
    assert "api.test" in details


@pytest.mark.asyncio
async def test_run_single_prober_failure_records_failed_dto(monkeypatch):
    monitor = _monitor(id=8)
    result = ProbeResult(False, "HTTP 503", status_code=503)
    prober = SimpleNamespace(probe=AsyncMock(return_value=result))
    repo = FakeRepository([monitor])
    scheduler, incidents, _ = _scheduler(repo, prober=prober)
    times = iter([20.0, 20.2505])
    monkeypatch.setattr(scheduler_module.time, "perf_counter", lambda: next(times))
    assert await scheduler._run_single(monitor) is result
    assert repo.outcomes == [
        (
            8,
            False,
            ExecutionLogDTO(
                id=None,
                monitor_id=8,
                result_status="failed",
                latency_ms=250.5,
                details="HTTP 503",
                status_code=503,
                ssl_days_left=None,
            ),
            ProbeAlertState(
                incident_active=False, pending_alert=None, cascade_pending=False
            ),
        )
    ]
    assert incidents.outcomes == [(monitor, result, 250.5, None)]
    assert scheduler.probes_total == 1
    assert scheduler.probes_failed == 1
    assert scheduler._runs == {}


@pytest.mark.asyncio
async def test_scheduler_persists_failure_and_recovery_with_real_incidents(
    repo, monkeypatch
):
    monitor = MonitorDTO(
        None,
        42,
        "API",
        "backend",
        "https://api.test?token=SECRET123",
        alert_threshold=1,
    )
    monitor_id = await repo.create_monitor(monitor)
    monitor = await repo.get_monitor_by_id(monitor_id, user_id=42)
    batcher = SimpleNamespace(enqueue=AsyncMock(), drain=AsyncMock())
    incidents = IncidentEngine(repo=repo, batcher=batcher)
    prober = SimpleNamespace(
        probe=AsyncMock(
            side_effect=[
                ProbeResult(False, "HTTP 503", status_code=503),
                ProbeResult(True, "HTTP 200", status_code=200),
            ]
        )
    )
    scheduler, _, _ = _scheduler(repo, incidents=incidents, prober=prober)
    times = iter([1.0, 1.125, 2.0, 2.25])
    monkeypatch.setattr(scheduler_module.time, "perf_counter", lambda: next(times))
    try:
        failed = await scheduler.execute_now(monitor_id, user_id=42)
        assert failed.ok is False
        logs = await repo.get_monitor_logs(monitor_id, user_id=42)
        assert [(log.result_status, log.latency_ms) for log in logs] == [
            ("failed", 125.0)
        ]
        assert logs[0].status_code == 503
        assert len(await repo.list_incidents(42)) == 1
        batcher.enqueue.assert_awaited_once()

        recovered = await scheduler.execute_now(monitor_id, user_id=42)
        assert recovered.ok is True
        logs = await repo.get_monitor_logs(monitor_id, user_id=42)
        assert [(log.result_status, log.latency_ms) for log in logs] == [
            ("success", 250.0),
            ("failed", 125.0),
        ]
        assert logs[0].status_code == 200
        assert await repo.list_incidents(42) == []
        assert batcher.enqueue.await_count == 2
        assert scheduler.probes_total == 2
        assert scheduler.probes_failed == 1
    finally:
        await scheduler.stop()
    batcher.drain.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_run_single_coalesces_duplicate_requests():
    monitor = _monitor(id=1)
    started = asyncio.Event()
    release = asyncio.Event()
    probe_calls = []

    async def blocking_probe(_monitor):
        probe_calls.append(1)
        started.set()
        await release.wait()
        return ProbeResult(True, "done")

    repo = FakeRepository([monitor])
    scheduler, incidents, _ = _scheduler(repo, probe_override=blocking_probe)
    first = asyncio.create_task(scheduler._run_single(monitor))
    await asyncio.wait_for(started.wait(), timeout=1)
    duplicate = asyncio.create_task(scheduler._run_single(monitor))
    await asyncio.sleep(0)
    assert not duplicate.done()
    release.set()
    results = await asyncio.wait_for(asyncio.gather(first, duplicate), timeout=1)
    assert results == [ProbeResult(True, "done"), ProbeResult(True, "done")]
    assert len(probe_calls) == 1
    assert len(repo.outcomes) == 1
    assert len(incidents.outcomes) == 1
    assert scheduler.probes_total == 1
    assert scheduler._runs == {}


@pytest.mark.asyncio
async def test_scheduler_semaphore_bounds_concurrent_probes():
    monitors = [_monitor(id=index) for index in range(1, 6)]
    repo = FakeRepository(monitors)
    both_started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0
    started = []

    async def blocking_probe(monitor):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.append(monitor.id)
        if active == 2:
            both_started.set()
        await release.wait()
        active -= 1
        return ProbeResult(True, "done")

    scheduler, _, _ = _scheduler(repo, probe_override=blocking_probe, max_concurrent=2)
    tasks = [
        asyncio.create_task(scheduler._run_single(monitor)) for monitor in monitors
    ]
    try:
        await asyncio.wait_for(both_started.wait(), timeout=1)
        assert active == 2
        assert len(started) == 2
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
    assert all(result.ok for result in results)
    assert peak == 2
    assert sorted(started) == [1, 2, 3, 4, 5]
    assert len(repo.outcomes) == 5
    assert scheduler.probes_total == 5
    assert scheduler._runs == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("only_failed", "status_filter"), [(False, "all"), (True, "failed")]
)
async def test_run_all_user_monitors_filters_and_runs_active_ids(
    only_failed, status_filter
):
    active = _monitor(id=1)
    disabled = replace(_monitor(id=2), enabled=False)
    unsaved = _monitor(id=None)
    repo = FakeRepository(user_monitors=[active, disabled, unsaved])
    scheduler, _, prober = _scheduler(repo)
    count = await scheduler.run_all_user_monitors(42, only_failed=only_failed)
    assert count == 1
    assert repo.user_calls == [(42, status_filter, 200, 0)]
    prober.probe.assert_awaited_once_with(active)
    assert [outcome[0] for outcome in repo.outcomes] == [1]


@pytest.mark.asyncio
async def test_run_all_user_monitors_returns_zero_without_active_ids():
    repo = FakeRepository(
        user_monitors=[
            replace(_monitor(id=1), enabled=False),
            _monitor(id=None),
        ]
    )
    scheduler, _, prober = _scheduler(repo)
    assert await scheduler.run_all_user_monitors(42) == 0
    assert repo.user_calls == [(42, "all", 200, 0)]
    assert repo.outcomes == []
    prober.probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_all_user_monitors_propagates_probe_error_and_cleans_state():
    repo = FakeRepository([_monitor(id=1)])
    override = AsyncMock(side_effect=RuntimeError("probe crashed"))
    scheduler, incidents, _ = _scheduler(repo, probe_override=override)
    with pytest.raises(RuntimeError, match="probe crashed"):
        await scheduler.run_all_user_monitors(42)
    assert scheduler._runs == {}
    assert scheduler.probes_total == 0
    assert scheduler.probes_failed == 0
    assert repo.outcomes == []
    assert incidents.outcomes == []


@pytest.mark.asyncio
async def test_tick_skips_in_flight_runs_jitter_and_runs_background_work(
    monkeypatch,
):
    first = _monitor(id=1)
    in_flight = _monitor(id=2)
    repo = FakeRepository(due=[first, in_flight])
    scheduler, incidents, prober = _scheduler(repo)
    scheduler._runs[2] = asyncio.Future()
    scheduler._last_maintenance_ts = scheduler_module.time.monotonic()
    jitter_calls = []
    sleep_calls = []

    def uniform(low, high):
        jitter_calls.append((low, high))
        return 0.125

    async def no_sleep(delay):
        sleep_calls.append(delay)

    monkeypatch.setattr(scheduler_module.random, "uniform", uniform)
    monkeypatch.setattr(scheduler_module.asyncio, "sleep", no_sleep)
    try:
        assert await scheduler.tick_once() == 1
    finally:
        scheduler._runs.pop(2, None)
    assert jitter_calls == [(0.0, 0.25)]
    assert sleep_calls == [0.125]
    prober.probe.assert_awaited_once_with(first)
    assert [outcome[0] for outcome in repo.outcomes] == [1]
    assert repo.due_calls == 1
    assert repo.overdue_calls == 1
    assert incidents.escalations == 1
    assert repo.compacted == 0


@pytest.mark.asyncio
async def test_tick_marks_overdue_heartbeat_and_ingests_external_alert():
    unsaved = HeartbeatDTO(None, 7, 42, "Unsaved", "token")
    overdue = HeartbeatDTO(
        9,
        7,
        42,
        "Backup",
        "token",
        expected_interval_sec=60,
        grace_sec=10,
    )
    repo = FakeRepository(overdue=[unsaved, overdue])
    scheduler, incidents, _ = _scheduler(repo)
    scheduler._last_maintenance_ts = scheduler_module.time.monotonic()
    assert await scheduler.tick_once() == 0
    assert repo.marked_overdue == [9]
    assert incidents.external_alerts == [
        {
            "workspace_id": 7,
            "user_id": 42,
            "source": "heartbeat",
            "title": "Пропущен heartbeat: Backup",
            "fingerprint": "heartbeat:9",
            "details": "Ожидался пинг каждые 60s (+grace 10s)",
            "severity": "P1",
        }
    ]
    assert incidents.escalations == 1


@pytest.mark.asyncio
async def test_maintenance_runs_hourly_with_configured_retention(monkeypatch):
    repo = FakeRepository()
    scheduler, _, _ = _scheduler(
        repo,
        log_retention_days=3,
        rollup_retention_days=90,
    )
    now = [4000.0]
    monkeypatch.setattr(scheduler_module.time, "monotonic", lambda: now[0])
    await scheduler._maybe_maintenance()
    assert scheduler._last_maintenance_ts == 4000.0
    assert repo.compacted == 1
    assert repo.pruned == [(3, 90)]

    now[0] = 4100.0
    await scheduler._maybe_maintenance()
    assert repo.compacted == 1
    assert repo.pruned == [(3, 90)]

    now[0] = 7700.0
    await scheduler._maybe_maintenance()
    assert scheduler._last_maintenance_ts == 7700.0
    assert repo.compacted == 2
    assert repo.pruned == [(3, 90), (3, 90)]


@pytest.mark.asyncio
async def test_scheduler_start_is_idempotent_and_stop_cancels_and_drains(
    monkeypatch,
):
    repo = FakeRepository()
    scheduler, incidents, _ = _scheduler(repo)
    loop_started = asyncio.Event()
    loop_release = asyncio.Event()

    async def blocking_loop():
        loop_started.set()
        await loop_release.wait()

    monkeypatch.setattr(scheduler, "_loop", blocking_loop)
    await scheduler.start()
    task = scheduler._task
    await scheduler.start()
    assert scheduler._task is task
    await asyncio.wait_for(loop_started.wait(), timeout=1)
    await scheduler.stop()
    assert task.cancelled() is True
    assert scheduler._task is None
    incidents.batcher.drain.assert_awaited_once_with()

    await scheduler.stop()
    assert incidents.batcher.drain.await_count == 2


@pytest.mark.asyncio
async def test_scheduler_restarts_after_previous_loop_finishes():
    scheduler, incidents, _ = _scheduler(FakeRepository(), tick_sec=0)
    ticks = 0

    async def one_tick():
        nonlocal ticks
        ticks += 1
        scheduler._stop_event.set()
        return 0

    scheduler.tick_once = one_tick
    await scheduler.start()
    first_task = scheduler._task
    await asyncio.wait_for(first_task, timeout=1)
    assert first_task.done() is True

    await scheduler.start()
    second_task = scheduler._task
    assert second_task is not first_task
    await asyncio.wait_for(second_task, timeout=1)
    assert ticks == 2
    await scheduler.stop()
    assert scheduler._task is None
    incidents.batcher.drain.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_scheduler_loop_logs_tick_errors_and_continues_after_timeout(
    caplog,
):
    scheduler, incidents, _ = _scheduler(FakeRepository(), tick_sec=0)
    ticks = 0

    async def flaky_tick():
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            raise RuntimeError("tick failed")
        scheduler._stop_event.set()
        return 0

    scheduler.tick_once = flaky_tick
    with caplog.at_level(logging.ERROR, logger="src.core.scheduler"):
        await scheduler.start()
        await asyncio.wait_for(scheduler._task, timeout=1)
    assert ticks == 2
    assert "Scheduler tick error: tick failed" in caplog.text
    assert scheduler._task.done() is True
    await scheduler.stop()
    incidents.batcher.drain.assert_awaited_once_with()
