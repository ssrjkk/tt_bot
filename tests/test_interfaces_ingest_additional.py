import hashlib
import hmac
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer

from src.core.config import Settings
from src.core.models import HeartbeatDTO, MonitorDTO, ProbeResult
from src.core.version import BOT_VERSION
from src.ingest.opsgenie import import_opsgenie_json
from src.ingest.webhooks import (
    ReplayGuard,
    parse_alertmanager_payload,
    parse_cppload_payload,
    parse_github_payload,
    verify_hmac_sha256,
)
from src.interfaces.mcp.server import (
    MCP_PROTOCOL_VERSION,
    MCPServer,
    is_allowed_mcp_origin,
    sanitize_session_id,
)
from src.interfaces.web.auth import RateLimiter, validate_telegram_init_data
from src.interfaces.web.server import WebControlPlane

BOT_TOKEN = "123:TEST"
NOW = 1_800_000_000


def _signed_init_data(
    user=None,
    *,
    auth_date=None,
    bot_token=BOT_TOKEN,
    extra=None,
):
    if user is None:
        user = {"id": 42, "username": "tester"}
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "user": json.dumps(user, separators=(",", ":")),
    }
    pairs.update(extra or {})
    data_check = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(
        secret_key, data_check.encode(), hashlib.sha256
    ).hexdigest()
    return urlencode(pairs)


def _signature(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class StubScheduler:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []
        self.probes_total = 11
        self.probes_failed = 4

    async def execute_now(self, monitor_id, *, user_id):
        self.calls.append((monitor_id, user_id))
        if self.error is not None:
            raise self.error
        return self.result


class RecordingIncidents:
    def __init__(self):
        self.calls = []

    async def ingest_external_alert(self, **kwargs):
        self.calls.append(kwargs)


class StubTriage:
    def __init__(self):
        self.calls = []

    async def triage(self, incident):
        self.calls.append(incident)
        return f"summary for incident {incident.id}"


def _make_web(repo, **settings_overrides):
    settings = Settings(
        bot_token=BOT_TOKEN,
        mcp_api_token="mcp-secret",
        mcp_owner_user_id=42,
        mcp_allowed_origins=("https://trusted.example",),
        alertmanager_bearer_token="am-secret",
        github_webhook_secret="gh-secret",
        cppload_webhook_secret="cp-secret",
        rate_limit_rpm=1000,
    )
    settings = replace(settings, **settings_overrides)
    scheduler = StubScheduler(
        ProbeResult(
            ok=False,
            details="HTTP 503",
            status_code=503,
        )
    )
    incidents = RecordingIncidents()
    mcp = MCPServer(
        repo=repo,
        scheduler=scheduler,
        incidents=incidents,
        api_token=settings.mcp_api_token,
        owner_user_id=settings.mcp_owner_user_id,
        ai_triage=StubTriage(),
    )
    control = WebControlPlane(
        settings=settings,
        repo=repo,
        scheduler=scheduler,
        incidents=incidents,
        mcp=mcp,
    )
    return SimpleNamespace(
        control=control,
        settings=settings,
        scheduler=scheduler,
        incidents=incidents,
        mcp=mcp,
    )


async def _create_monitor(
    repo,
    user_id,
    title,
    endpoint="https://example.test/health",
    *,
    is_public=False,
):
    return await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=user_id,
            workspace_id=user_id,
            title=title,
            category="backend",
            target_endpoint=endpoint,
            is_public=is_public,
        )
    )


async def _create_incident(repo, user_id, title, fingerprint):
    incident, created = await repo.upsert_open_incident(
        workspace_id=user_id,
        user_id=user_id,
        title=title,
        source="test",
        severity="P2",
        monitor_id=None,
        external_fingerprint=fingerprint,
        details="test details",
    )
    assert created is True
    return incident


async def _call_tool(server, name, arguments=None, req_id=1):
    return await server.handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )


def test_telegram_init_data_valid_signature_age_and_fields(monkeypatch):
    monkeypatch.setattr("src.interfaces.web.auth.time.time", lambda: NOW)
    init_data = _signed_init_data(
        auth_date=NOW - 86400,
        extra={"start_param": "launch"},
    )
    assert validate_telegram_init_data(init_data, BOT_TOKEN) == {
        "id": 42,
        "username": "tester",
    }


@pytest.mark.parametrize(
    ("init_data", "bot_token"),
    [
        ("", BOT_TOKEN),
        (_signed_init_data(), ""),
        ("auth_date=1&user=%7B%7D", BOT_TOKEN),
        ("auth_date", BOT_TOKEN),
        ("auth_date=not-an-int&hash=abc", BOT_TOKEN),
        (_signed_init_data(auth_date=0), BOT_TOKEN),
        (_signed_init_data(auth_date=NOW - 86401), BOT_TOKEN),
        (_signed_init_data(auth_date=NOW + 86401), BOT_TOKEN),
        (_signed_init_data(user={}), BOT_TOKEN),
        (_signed_init_data(user=[]), BOT_TOKEN),
        (_signed_init_data() + "&hash=" + "0" * 64, BOT_TOKEN),
    ],
)
def test_telegram_init_data_rejects_malformed_expired_or_tampered(
    monkeypatch, init_data, bot_token
):
    monkeypatch.setattr("src.interfaces.web.auth.time.time", lambda: NOW)
    with pytest.raises(ValueError):
        validate_telegram_init_data(init_data, bot_token)


def test_rate_limiter_sliding_window_and_client_isolation(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("src.interfaces.web.auth.time.monotonic", lambda: now[0])
    limiter = RateLimiter(max_requests=2, window_sec=10)
    assert limiter.allow("client-a") is True
    now[0] = 101.0
    assert limiter.allow("client-a") is True
    assert limiter.allow("client-a") is False
    assert limiter.allow("client-b") is True
    now[0] = 111.1
    assert limiter.allow("client-a") is True


def test_rate_limiter_prunes_stale_clients(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("src.interfaces.web.auth.time.monotonic", lambda: now[0])
    limiter = RateLimiter(max_requests=2, window_sec=10, max_entries=8)
    for i in range(5):
        assert limiter.allow(f"client-{i}") is True
    now[0] = 111.1
    assert limiter.allow("new-client") is True
    assert set(limiter._hits) == {"new-client"}


def test_rate_limiter_caps_unique_clients():
    limiter = RateLimiter(max_requests=2, window_sec=60, max_entries=4)
    for i in range(10):
        assert limiter.allow(f"client-{i}") is True
    assert len(limiter._hits) == 4


def test_replay_guard_rejects_blank_duplicates_and_honors_ttl(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("src.ingest.webhooks.time.monotonic", lambda: now[0])
    guard = ReplayGuard(ttl_sec=300)
    assert guard.check_and_record("") is False
    assert guard.check_and_record("   ") is False
    assert guard.check_and_record("delivery-1") is True
    now[0] = 300.0
    assert guard.check_and_record("delivery-1") is False
    now[0] = 300.1
    assert guard.check_and_record("delivery-1") is True


def test_replay_guard_evicts_oldest_at_capacity(monkeypatch):
    monkeypatch.setattr("src.ingest.webhooks.time.monotonic", lambda: 10.0)
    guard = ReplayGuard(max_entries=2)
    assert guard.check_and_record("first") is True
    assert guard.check_and_record("second") is True
    assert guard.check_and_record("third") is True
    assert "first" not in guard._seen
    assert guard.check_and_record("first") is True
    assert "second" not in guard._seen


@pytest.mark.parametrize(
    ("secret", "body", "header", "expected"),
    [
        (
            "secret",
            b"body",
            "sha256=" + hmac.new(b"secret", b"body", hashlib.sha256).hexdigest(),
            True,
        ),
        (
            "secret",
            b"body",
            "  " + hmac.new(b"secret", b"body", hashlib.sha256).hexdigest() + "  ",
            True,
        ),
        ("secret", b"body", "0" * 64, False),
        (
            "secret",
            b"changed",
            "sha256=" + hmac.new(b"secret", b"body", hashlib.sha256).hexdigest(),
            False,
        ),
        (
            "",
            b"body",
            "sha256=" + hmac.new(b"", b"body", hashlib.sha256).hexdigest(),
            False,
        ),
        ("secret", b"body", "", False),
    ],
)
def test_verify_hmac_sha256(secret, body, header, expected):
    assert verify_hmac_sha256(secret, body, header) is expected


def test_parse_alertmanager_maps_alerts_and_skips_non_objects():
    firing, resolved = parse_alertmanager_payload(
        {
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": "CPU", "severity": "critical"},
                    "annotations": {"summary": "CPU hot"},
                    "fingerprint": "cpu-1",
                },
                {
                    "status": "RESOLVED",
                    "labels": {"alertname": "Memory", "severity": "P1"},
                    "annotations": {"description": "Memory recovered"},
                },
                {"labels": [], "annotations": {}},
                "not-an-alert",
            ]
        }
    )
    assert firing == [
        {
            "title": "CPU",
            "severity": "P1",
            "fingerprint": "am:cpu-1",
            "details": "CPU hot",
        },
        {
            "title": "Alertmanager alert",
            "severity": "P2",
            "fingerprint": "am:am:Alertmanager alert",
            "details": "Alertmanager alert",
        },
    ]
    assert resolved == [
        {
            "title": "Memory",
            "severity": "P1",
            "fingerprint": "am:am:Memory",
            "details": "Memory recovered",
        }
    ]


@pytest.mark.parametrize("payload", [None, [], {}, {"alerts": {}}])
def test_parse_alertmanager_rejects_invalid_shapes(payload):
    with pytest.raises(ValueError):
        parse_alertmanager_payload(payload)


def test_parse_alertmanager_enforces_alert_limit():
    with pytest.raises(OverflowError, match="too_many_alerts"):
        parse_alertmanager_payload({"alerts": [{}] * 101})


def test_parse_github_ping_failure_timeout_success_and_ignored():
    assert parse_github_payload("ping", None) == (True, [])
    assert parse_github_payload("workflow_run", []) == (False, [])
    assert parse_github_payload("workflow_run", {"workflow_run": []}) == (
        False,
        [],
    )
    payload = {
        "repository": {"full_name": "org/repo"},
        "workflow_run": {
            "name": "CI",
            "conclusion": "failure",
            "html_url": "https://ci.example/run/1",
        },
    }
    assert parse_github_payload("workflow_run", payload) == (
        False,
        [
            {
                "title": "CI failed: org/repo / CI",
                "fingerprint": "gh:org/repo:CI",
                "details": "https://ci.example/run/1",
                "severity": "P2",
                "resolved": False,
            }
        ],
    )
    payload["workflow_run"].update(conclusion="timed_out", html_url=None)
    assert parse_github_payload("workflow_run", payload)[1][0]["details"] == (
        "timed_out"
    )
    payload["workflow_run"]["conclusion"] = "success"
    assert parse_github_payload("workflow_run", payload)[1][0] == {
        "title": "CI ok: org/repo / CI",
        "fingerprint": "gh:org/repo:CI",
        "details": "Workflow recovered",
        "severity": "P2",
        "resolved": True,
    }
    payload["repository"] = None
    payload["workflow_run"]["conclusion"] = "cancelled"
    assert parse_github_payload("workflow_run", payload) == (False, [])


def test_parse_cppload_defaults_and_sla_state():
    assert parse_cppload_payload(None) == []
    assert parse_cppload_payload({}) == [
        {
            "title": "cppload SLA violation: load-test",
            "fingerprint": "cppload:load-test",
            "details": "p99=n/ams",
            "severity": "P1",
            "resolved": True,
        }
    ]
    assert parse_cppload_payload(
        {"scenario": "checkout", "sla_passed": False, "p99_ms": 950}
    ) == [
        {
            "title": "cppload SLA violation: checkout",
            "fingerprint": "cppload:checkout",
            "details": "p99=950ms",
            "severity": "P1",
            "resolved": False,
        }
    ]


@pytest.mark.asyncio
async def test_import_opsgenie_normalizes_and_skips_invalid_entries(repo):
    result = await import_opsgenie_json(
        repo,
        42,
        json.dumps(
            {
                "heartbeats": [
                    {
                        "name": " Fast ",
                        "interval": 1,
                        "intervalUnit": "seconds",
                        "enabled": False,
                    },
                    {"name": "Hourly", "interval": 2, "intervalUnit": "HOURS"},
                    {"name": "Daily", "interval": 1, "intervalUnit": "days"},
                    {"name": "Minutes", "interval": 5, "intervalUnit": "minutes"},
                    {"name": "Unknown", "interval": 2, "intervalUnit": "weeks"},
                    {"name": "   "},
                    "bad",
                ],
                "monitors": [
                    {
                        "name": " API ",
                        "url": "api.example.test/health",
                        "interval_sec": 1,
                    },
                    {
                        "name": "Secure",
                        "url": "https://secure.example.test",
                        "interval_sec": 120,
                    },
                    {"name": "", "url": "https://missing-title.example"},
                    {"name": "Missing URL"},
                    "bad",
                ],
            }
        ),
    )
    assert result == {"monitors": 2, "heartbeats": 5}
    heartbeats = {item.name: item for item in await repo.list_heartbeats(42)}
    assert {name: item.expected_interval_sec for name, item in heartbeats.items()} == {
        "Fast": 60,
        "Hourly": 7200,
        "Daily": 86400,
        "Minutes": 300,
        "Unknown": 120,
    }
    assert heartbeats["Fast"].enabled is False
    assert len({item.token for item in heartbeats.values()}) == 5
    assert all(item.user_id == item.workspace_id == 42 for item in heartbeats.values())
    monitors = await repo.get_user_monitors(42)
    by_title = {item.title: item for item in monitors}
    assert by_title["API"].target_endpoint == "https://api.example.test/health"
    assert by_title["API"].check_interval_sec == 60
    assert by_title["API"].category == "opsgenie"
    assert by_title["Secure"].check_interval_sec == 120


@pytest.mark.parametrize("raw_json", ["{", "[]", "null"])
@pytest.mark.asyncio
async def test_import_opsgenie_rejects_invalid_json_documents(repo, raw_json):
    with pytest.raises(ValueError):
        await import_opsgenie_json(repo, 42, raw_json)


@pytest.mark.parametrize(
    ("origin", "extra", "expected"),
    [
        (None, (), True),
        ("", (), True),
        (" http://localhost:8080 ", (), True),
        ("https://127.0.0.1", (), True),
        ("http://[::1]:8080", (), True),
        ("https://trusted.example", ("https://trusted.example",), True),
        ("https://evil.example", (), False),
        ("ftp://127.0.0.1", (), False),
        ("https://localhost.evil.example", (), False),
        ("null", (), False),
    ],
)
def test_mcp_origin_validation(origin, extra, expected):
    assert is_allowed_mcp_origin(origin, extra) is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (" session.1-A_b ", "session.1-A_b"),
        ("a" * 128, "a" * 128),
        ("a" * 129, None),
        ("", None),
        ("   ", None),
        ("bad;id", None),
        ("bad/id", None),
        ("bad id", None),
        ("bad\rid", None),
        ("bad\nid", None),
        ("bad\x00id", None),
    ],
)
def test_mcp_session_id_sanitization(raw, expected):
    assert sanitize_session_id(raw) == expected


@pytest.mark.parametrize(
    ("owner", "auth", "expected"),
    [
        (42, "Bearer secret", True),
        (42, "Bearer secret   ", True),
        (42, "Bearer wrong", False),
        (42, "Basic secret", False),
        (42, "bearer secret", False),
        (42, "", False),
        (42, None, False),
        (0, "Bearer secret", False),
    ],
)
def test_mcp_bearer_validation(owner, auth, expected):
    server = MCPServer(
        repo=None,
        scheduler=None,
        incidents=None,
        api_token="secret",
        owner_user_id=owner,
    )
    assert server.check_bearer(auth) is expected


@pytest.mark.asyncio
async def test_mcp_rpc_validation_notifications_and_discovery(repo):
    server = MCPServer(
        repo=repo,
        scheduler=StubScheduler(),
        incidents=None,
        api_token="secret",
        owner_user_id=42,
    )
    for payload in (None, [], {}, {"jsonrpc": "1.0", "method": "initialize"}):
        assert await server.handle_rpc(payload) == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid JSON-RPC request"},
        }
    assert (
        await server.handle_rpc(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        is None
    )
    assert await server.handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "notifications/unknown",
        }
    ) == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {
            "code": -32601,
            "message": "Unknown method: notifications/unknown",
        },
    }
    initialized = await server.handle_rpc(
        {"jsonrpc": "2.0", "id": "init", "method": "initialize"}
    )
    assert initialized == {
        "jsonrpc": "2.0",
        "id": "init",
        "result": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "serverInfo": {"name": "tt_bot", "version": f"{BOT_VERSION}.0"},
            "capabilities": {"tools": {}},
        },
    }
    listed = await server.handle_rpc(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    )
    assert [tool["name"] for tool in listed["result"]["tools"]] == [
        "list_monitors",
        "run_probe",
        "list_incidents",
        "ack_incident",
        "resolve_incident",
        "triage_incident",
    ]
    assert await server.handle_rpc(
        {"jsonrpc": "2.0", "id": 4, "method": "does/not/exist"}
    ) == {
        "jsonrpc": "2.0",
        "id": 4,
        "error": {"code": -32601, "message": "Unknown method: does/not/exist"},
    }


@pytest.mark.asyncio
async def test_mcp_tools_dispatch_with_owner_scope_and_redaction(repo):
    scheduler = StubScheduler(
        ProbeResult(
            ok=True,
            details="fetched https://user:pass@probe.example/health?token=SECRET",
        )
    )
    triage = StubTriage()
    server = MCPServer(
        repo=repo,
        scheduler=scheduler,
        incidents=None,
        api_token="secret",
        owner_user_id=42,
        ai_triage=triage,
    )
    own_monitor = await _create_monitor(
        repo,
        42,
        "Owner monitor",
        "https://owner.example/health?api_key=SECRET",
    )
    await _create_monitor(repo, 99, "Other monitor")
    ack_incident = await _create_incident(repo, 42, "Ack me", "ack-me")
    resolve_incident = await _create_incident(repo, 42, "Resolve me", "resolve-me")
    await _create_incident(repo, 99, "Other incident", "other-incident")

    monitors = await _call_tool(server, "list_monitors")
    monitor_data = monitors["result"]["structuredContent"]
    assert [item["id"] for item in monitor_data["monitors"]] == [own_monitor]
    assert "SECRET" not in monitor_data["monitors"][0]["endpoint"]
    assert "api_key=%2A%2A%2A" in monitor_data["monitors"][0]["endpoint"]
    assert monitors["result"]["content"] == [
        {"type": "text", "text": str(monitor_data)}
    ]

    incidents = await _call_tool(server, "list_incidents")
    assert {
        item["id"] for item in incidents["result"]["structuredContent"]["incidents"]
    } == {
        ack_incident.id,
        resolve_incident.id,
    }

    probe = await _call_tool(server, "run_probe", {"monitor_id": own_monitor})
    assert probe["result"]["structuredContent"] == {
        "ok": True,
        "details": "fetched https://***@probe.example/health?token=%2A%2A%2A",
    }
    assert scheduler.calls == [(own_monitor, 42)]

    acknowledged = await _call_tool(
        server, "ack_incident", {"incident_id": ack_incident.id}
    )
    assert acknowledged["result"]["structuredContent"] == {
        "id": ack_incident.id,
        "status": "acknowledged",
    }
    resolved = await _call_tool(
        server, "resolve_incident", {"incident_id": resolve_incident.id}
    )
    assert resolved["result"]["structuredContent"] == {
        "id": resolve_incident.id,
        "status": "resolved",
    }
    triaged = await _call_tool(
        server, "triage_incident", {"incident_id": ack_incident.id}
    )
    assert triaged["result"]["structuredContent"] == {
        "summary": f"summary for incident {ack_incident.id}"
    }
    assert [item.id for item in triage.calls] == [ack_incident.id]


@pytest.mark.parametrize(
    ("params", "message"),
    [
        (None, "params must be an object"),
        ([], "params must be an object"),
        ({"name": "list_monitors", "arguments": []}, "arguments must be an object"),
        ({"name": "unknown"}, "Unknown tool: unknown"),
        ({"name": "run_probe"}, "monitor_id must be an integer"),
        (
            {"name": "run_probe", "arguments": {"monitor_id": True}},
            "monitor_id must be an integer",
        ),
        (
            {"name": "run_probe", "arguments": {"monitor_id": "1"}},
            "monitor_id must be an integer",
        ),
        ({"name": "run_probe", "arguments": {"monitor_id": 999}}, "monitor not found"),
        (
            {"name": "ack_incident", "arguments": {"incident_id": 999}},
            "incident not found",
        ),
        (
            {"name": "resolve_incident", "arguments": {"incident_id": 999}},
            "incident not found",
        ),
        (
            {"name": "triage_incident", "arguments": {"incident_id": 999}},
            "incident not found",
        ),
    ],
)
@pytest.mark.asyncio
async def test_mcp_tool_errors_are_json_rpc_invalid_params(repo, params, message):
    server = MCPServer(
        repo=repo,
        scheduler=StubScheduler(result=None),
        incidents=None,
        api_token="secret",
        owner_user_id=42,
        ai_triage=StubTriage(),
    )
    result = await server.handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": params,
        }
    )
    assert result == {
        "jsonrpc": "2.0",
        "id": 9,
        "error": {"code": -32602, "message": message},
    }


@pytest.mark.asyncio
async def test_web_health_metrics_status_headers_and_redaction(repo):
    stack = _make_web(repo)
    malicious_title = '<img src=x onerror="alert(1)">'
    public_id = await _create_monitor(
        repo,
        42,
        malicious_title,
        "https://alice:password@public.example/v2/"
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        "?api_key=QUERY_SECRET&visible=yes#fragment",
        is_public=True,
    )
    await _create_monitor(repo, 42, "Private", is_public=False)
    async with TestClient(TestServer(stack.control.app)) as client:
        health = await client.get("/healthz")
        assert health.status == 200
        assert await health.json() == {"status": "ok", "version": f"{BOT_VERSION}.0"}
        assert health.headers["X-Content-Type-Options"] == "nosniff"
        assert "frame-ancestors 'none'" in health.headers["Content-Security-Policy"]

        metrics = await client.get("/metrics")
        assert metrics.status == 200
        assert metrics.content_type == "text/plain"
        assert await metrics.text() == (
            "# TYPE tt_bot_probes_total counter\n"
            "tt_bot_probes_total 11\n"
            "# TYPE tt_bot_probes_failed_total counter\n"
            "tt_bot_probes_failed_total 4\n"
        )

        status = await client.get("/status")
        assert status.status == 200
        assert status.content_type == "application/json"
        assert status.headers["X-Content-Type-Options"] == "nosniff"
        assert await status.json() == {
            "monitors": [
                {
                    "id": public_id,
                    "title": malicious_title,
                    "status": "pending",
                    "endpoint": "https://***@public.example/v2/***"
                    "?api_key=%2A%2A%2A&visible=yes",
                }
            ]
        }

        miniapp = await client.get("/miniapp")
        miniapp_html = await miniapp.text()
        assert miniapp.status == 200
        assert miniapp.content_type == "text/html"
        assert malicious_title not in miniapp_html
        assert "innerHTML" not in miniapp_html
        assert "textContent" in miniapp_html
        assert '<script src="/miniapp/telegram-web-app.js"></script>' in miniapp_html
        assert miniapp.headers["X-Content-Type-Options"] == "nosniff"
        sdk = await client.get("/miniapp/telegram-web-app.js")
        sdk_body = await sdk.read()
        assert sdk.status == 200
        assert sdk.content_type == "application/javascript"
        assert hashlib.sha256(sdk_body).hexdigest() == (
            "baa788a6f686f4238db1b82ce8e76470930af7411b18b521ebb95a2c1480a267"
        )


@pytest.mark.asyncio
async def test_web_start_and_stop_bind_loopback_only(repo):
    stack = _make_web(repo, http_host="127.0.0.1", http_port=0)
    await stack.control.start()
    try:
        runner = stack.control._runner
        assert runner is not None
        assert runner.addresses[0][0] == "127.0.0.1"
        port = runner.addresses[0][1]
        async with ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/healthz") as response:
                assert response.status == 200
                assert await response.json() == {
                    "status": "ok",
                    "version": f"{BOT_VERSION}.0",
                }
    finally:
        await stack.control.stop()
    assert stack.control._runner is None
    await stack.control.stop()


@pytest.mark.asyncio
async def test_web_security_middleware_rate_limits(repo):
    stack = _make_web(repo, rate_limit_rpm=2)
    async with TestClient(TestServer(stack.control.app)) as client:
        assert (await client.get("/healthz")).status == 200
        assert (await client.get("/healthz")).status == 200
        limited = await client.get("/healthz")
        assert limited.status == 429
        assert await limited.json() == {"error": "rate_limited"}


@pytest.mark.asyncio
async def test_web_ping_success_not_found_and_external_resolution(repo):
    stack = _make_web(repo)
    heartbeat_id = await repo.create_heartbeat(
        HeartbeatDTO(None, 42, 42, "Backup", "ping-token")
    )
    async with TestClient(TestServer(stack.control.app)) as client:
        missing = await client.get("/ping/missing")
        assert missing.status == 404
        assert await missing.json() == {"error": "not_found"}
        success = await client.post("/ping/ping-token")
        assert success.status == 200
        assert await success.json() == {"ok": True, "heartbeat": "Backup"}
    assert stack.incidents.calls == [
        {
            "workspace_id": 42,
            "user_id": 42,
            "source": "heartbeat",
            "title": "Heartbeat ok: Backup",
            "fingerprint": f"heartbeat:{heartbeat_id}",
            "details": "Ping received",
            "resolved": True,
        }
    ]


@pytest.mark.asyncio
async def test_alertmanager_fails_closed_without_secret_or_owner(repo):
    no_secret = _make_web(repo, alertmanager_bearer_token="")
    async with TestClient(TestServer(no_secret.control.app)) as client:
        response = await client.post(
            "/hooks/alertmanager",
            headers={"Authorization": "Bearer am-secret"},
            json={"alerts": []},
        )
        assert response.status == 503
        assert await response.json() == {"error": "webhook_secret_unavailable"}

    no_owner = _make_web(repo, mcp_owner_user_id=0)
    async with TestClient(TestServer(no_owner.control.app)) as client:
        response = await client.post(
            "/hooks/alertmanager",
            headers={"Authorization": "Bearer am-secret"},
            json={"alerts": []},
        )
        assert response.status == 503
        assert await response.json() == {"error": "owner_not_configured"}


@pytest.mark.asyncio
async def test_alertmanager_auth_json_shape_and_limit_errors(repo):
    stack = _make_web(repo)
    async with TestClient(TestServer(stack.control.app)) as client:
        for headers in (
            {},
            {"Authorization": "Basic am-secret"},
            {"Authorization": "Bearer wrong"},
        ):
            response = await client.post(
                "/hooks/alertmanager", headers=headers, json={"alerts": []}
            )
            assert response.status == 403
            assert await response.json() == {"error": "forbidden"}

        cases = [
            (b"{bad", "bad-json", 400, "invalid_json"),
            (b"\xff", "bad-utf8", 400, "invalid_json"),
            (b"[]", "bad-shape", 400, "invalid_json"),
            (
                json.dumps({"alerts": [{}] * 101}).encode(),
                "too-many",
                413,
                "too_many_alerts",
            ),
        ]
        for body, delivery, status, error in cases:
            response = await client.post(
                "/hooks/alertmanager",
                headers={
                    "Authorization": "Bearer am-secret",
                    "X-Alertmanager-Delivery-Id": delivery,
                },
                data=body,
            )
            assert response.status == status
            assert await response.json() == {"error": error}
    assert stack.incidents.calls == []


@pytest.mark.asyncio
async def test_alertmanager_mapping_counts_and_replay_protection(repo):
    stack = _make_web(repo)
    payload = {
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "CPU", "severity": "critical"},
                "annotations": {"summary": "CPU hot"},
                "fingerprint": "cpu-1",
            },
            {
                "status": "resolved",
                "labels": {"alertname": "Memory", "severity": "P1"},
                "annotations": {"description": "Recovered"},
                "fingerprint": "memory-1",
            },
            {"labels": None, "annotations": None},
            None,
        ]
    }
    body = json.dumps(payload).encode()
    auth = {"Authorization": "Bearer am-secret"}
    async with TestClient(TestServer(stack.control.app)) as client:
        first = await client.post(
            "/hooks/alertmanager",
            headers={**auth, "X-Alertmanager-Delivery-Id": "delivery-1"},
            data=body,
        )
        assert first.status == 200
        assert await first.json() == {"firing": 2, "resolved": 1}
        assert stack.incidents.calls == [
            {
                "workspace_id": 42,
                "user_id": 42,
                "source": "alertmanager",
                "resolved": False,
                "title": "CPU",
                "severity": "P1",
                "fingerprint": "am:cpu-1",
                "details": "CPU hot",
            },
            {
                "workspace_id": 42,
                "user_id": 42,
                "source": "alertmanager",
                "resolved": False,
                "title": "Alertmanager alert",
                "severity": "P2",
                "fingerprint": "am:am:Alertmanager alert",
                "details": "Alertmanager alert",
            },
            {
                "workspace_id": 42,
                "user_id": 42,
                "source": "alertmanager",
                "resolved": True,
                "title": "Memory",
                "severity": "P1",
                "fingerprint": "am:memory-1",
                "details": "Recovered",
            },
        ]
        replay = await client.post(
            "/hooks/alertmanager",
            headers={**auth, "X-Alertmanager-Delivery-Id": "delivery-1"},
            data=body,
        )
        assert replay.status == 409
        assert await replay.json() == {"error": "replay_detected"}
        assert len(stack.incidents.calls) == 3

        assert (
            await client.post("/hooks/alertmanager", headers=auth, data=body)
        ).status == 200
        assert (
            await client.post("/hooks/alertmanager", headers=auth, data=body)
        ).status == 409
        different_delivery = await client.post(
            "/hooks/alertmanager",
            headers={**auth, "X-Alertmanager-Delivery-Id": "delivery-2"},
            data=body,
        )
        assert different_delivery.status == 200


@pytest.mark.parametrize(
    ("path", "setting", "signature_header", "delivery_header", "body"),
    [
        (
            "/hooks/github",
            "github_webhook_secret",
            "X-Hub-Signature-256",
            "X-GitHub-Delivery",
            b'{"workflow_run":{"conclusion":"failure"}}',
        ),
        (
            "/hooks/cppload",
            "cppload_webhook_secret",
            "X-Signature-256",
            "X-Delivery-Id",
            b'{"sla_passed":false}',
        ),
    ],
)
@pytest.mark.asyncio
async def test_signed_hooks_secret_signature_delivery_and_replay_errors(
    repo, path, setting, signature_header, delivery_header, body
):
    no_secret = _make_web(repo, **{setting: ""})
    async with TestClient(TestServer(no_secret.control.app)) as client:
        response = await client.post(path, data=body)
        assert response.status == 503
        assert await response.json() == {"error": "webhook_secret_unavailable"}

    stack = _make_web(repo)
    signature = _signature("gh-secret" if "github" in path else "cp-secret", body)
    async with TestClient(TestServer(stack.control.app)) as client:
        for header in ("", "sha256=" + "0" * 64):
            response = await client.post(
                path,
                headers={signature_header: header, delivery_header: "delivery-1"},
                data=body,
            )
            assert response.status == 403
            assert await response.json() == {"error": "invalid_signature"}

        missing_delivery = await client.post(
            path, headers={signature_header: signature}, data=body
        )
        assert missing_delivery.status == 400
        assert await missing_delivery.json() == {"error": "delivery_id_required"}

        headers = {
            signature_header: signature,
            delivery_header: "delivery-1",
        }
        first = await client.post(path, headers=headers, data=body)
        assert first.status == 200
        replay = await client.post(path, headers=headers, data=body)
        assert replay.status == 409
        assert await replay.json() == {"error": "replay_detected"}


@pytest.mark.parametrize(
    ("path", "secret", "signature_header", "delivery_header"),
    [
        ("/hooks/github", "gh-secret", "X-Hub-Signature-256", "X-GitHub-Delivery"),
        ("/hooks/cppload", "cp-secret", "X-Signature-256", "X-Delivery-Id"),
    ],
)
@pytest.mark.asyncio
async def test_signed_hooks_reject_invalid_json_and_oversize_bodies(
    repo, path, secret, signature_header, delivery_header
):
    stack = _make_web(repo)
    async with TestClient(TestServer(stack.control.app)) as client:
        for index, body in enumerate((b"{bad", b"\xff", b"x" * (1024 * 1024 + 1))):
            response = await client.post(
                path,
                headers={
                    signature_header: _signature(secret, body),
                    delivery_header: f"delivery-{index}",
                },
                data=body,
            )
            if len(body) > 1024 * 1024:
                assert response.status == 413
                assert response.content_type == "text/plain"
                assert await response.text() == (
                    "Maximum request body size 1048576 exceeded."
                )
            else:
                assert response.status == 400
                assert await response.json() == {"error": "invalid_json"}
    assert stack.incidents.calls == []


@pytest.mark.asyncio
async def test_github_and_cppload_hooks_map_events_and_require_owner(repo):
    no_owner = _make_web(repo, mcp_owner_user_id=0)
    ping_body = b'{"zen":"ping"}'
    ping_headers = {
        "X-Hub-Signature-256": _signature("gh-secret", ping_body),
        "X-GitHub-Delivery": "ping-1",
        "X-GitHub-Event": "ping",
    }
    async with TestClient(TestServer(no_owner.control.app)) as client:
        ping = await client.post("/hooks/github", headers=ping_headers, data=ping_body)
        assert ping.status == 200
        assert await ping.json() == {"ok": True, "pong": True}
        workflow_body = b'{"workflow_run":{"conclusion":"failure"}}'
        workflow = await client.post(
            "/hooks/github",
            headers={
                "X-Hub-Signature-256": _signature("gh-secret", workflow_body),
                "X-GitHub-Delivery": "gh-no-owner",
                "X-GitHub-Event": "workflow_run",
            },
            data=workflow_body,
        )
        assert workflow.status == 503
        assert await workflow.json() == {"error": "owner_not_configured"}
        cpp_body = b'{"sla_passed":false}'
        cpp = await client.post(
            "/hooks/cppload",
            headers={
                "X-Signature-256": _signature("cp-secret", cpp_body),
                "X-Delivery-Id": "cpp-no-owner",
            },
            data=cpp_body,
        )
        assert cpp.status == 503
        assert await cpp.json() == {"error": "owner_not_configured"}

    stack = _make_web(repo)
    async with TestClient(TestServer(stack.control.app)) as client:
        for delivery, conclusion in (("gh-fail", "failure"), ("gh-ok", "success")):
            body = json.dumps(
                {
                    "repository": {"full_name": "org/repo"},
                    "workflow_run": {"name": "CI", "conclusion": conclusion},
                }
            ).encode()
            response = await client.post(
                "/hooks/github",
                headers={
                    "X-Hub-Signature-256": _signature("gh-secret", body),
                    "X-GitHub-Delivery": delivery,
                    "X-GitHub-Event": "workflow_run",
                },
                data=body,
            )
            assert response.status == 200
            assert await response.json() == {"processed": 1}
        cpp_body = b'{"scenario":"checkout","sla_passed":false,"p99_ms":950}'
        response = await client.post(
            "/hooks/cppload",
            headers={
                "X-Signature-256": _signature("cp-secret", cpp_body),
                "X-Delivery-Id": "cpp-map",
            },
            data=cpp_body,
        )
        assert response.status == 200
        assert await response.json() == {"processed": 1}

    assert stack.incidents.calls == [
        {
            "workspace_id": 42,
            "user_id": 42,
            "source": "github",
            "title": "CI failed: org/repo / CI",
            "fingerprint": "gh:org/repo:CI",
            "details": "failure",
            "severity": "P2",
            "resolved": False,
        },
        {
            "workspace_id": 42,
            "user_id": 42,
            "source": "github",
            "title": "CI ok: org/repo / CI",
            "fingerprint": "gh:org/repo:CI",
            "details": "Workflow recovered",
            "severity": "P2",
            "resolved": True,
        },
        {
            "workspace_id": 42,
            "user_id": 42,
            "source": "cppload",
            "title": "cppload SLA violation: checkout",
            "fingerprint": "cppload:checkout",
            "details": "p99=950ms",
            "severity": "P1",
            "resolved": False,
        },
    ]


@pytest.mark.asyncio
async def test_miniapp_overview_requires_valid_init_data_and_scopes_results(repo):
    stack = _make_web(repo)
    malicious_title = '<img src=x onerror="alert(1)">'
    own_id = await _create_monitor(
        repo,
        42,
        malicious_title,
        "https://owner.example/health?token=SECRET",
    )
    private_id = await _create_monitor(repo, 42, "Private")
    await _create_monitor(repo, 99, "Other user")
    active = await _create_incident(repo, 42, "Active", "active")
    resolved = await _create_incident(repo, 42, "Resolved", "resolved")
    await repo.resolve_incident(resolved.id, 42)
    await _create_incident(repo, 99, "Other incident", "other")
    valid_headers = {"X-Telegram-Init-Data": _signed_init_data()}

    async with TestClient(TestServer(stack.control.app)) as client:
        for headers in (
            {},
            {"Cookie": "session=forged"},
            {"X-Telegram-Init-Data": _signed_init_data() + "&hash=" + "0" * 64},
        ):
            response = await client.get("/api/v1/overview", headers=headers)
            assert response.status == 401
            assert await response.json() == {"error": "unauthorized"}

        response = await client.get("/api/v1/overview", headers=valid_headers)
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        data = await response.json()
        assert {item["id"] for item in data["monitors"]} == {own_id, private_id}
        own = next(item for item in data["monitors"] if item["id"] == own_id)
        assert own["title"] == malicious_title
        assert own["endpoint"] == "https://owner.example/health?token=%2A%2A%2A"
        assert data["incidents"] == [
            {"id": active.id, "title": "Active", "status": "open"}
        ]
        assert "SECRET" not in await response.text()


@pytest.mark.asyncio
async def test_miniapp_probe_auth_ownership_redaction_and_errors(repo):
    stack = _make_web(repo)
    own_id = await _create_monitor(repo, 42, "Own")
    other_id = await _create_monitor(repo, 99, "Other")
    headers = {"X-Telegram-Init-Data": _signed_init_data()}
    stack.scheduler.result = ProbeResult(
        ok=False,
        details="GET https://user:pass@probe.example/health?token=SECRET failed",
        status_code=503,
    )
    async with TestClient(TestServer(stack.control.app)) as client:
        assert (await client.post(f"/api/v1/monitors/{own_id}/probe")).status == 401
        invalid_id = await client.post(
            "/api/v1/monitors/not-an-int/probe", headers=headers
        )
        assert invalid_id.status == 401
        assert await invalid_id.json() == {"error": "unauthorized"}

        own = await client.post(f"/api/v1/monitors/{own_id}/probe", headers=headers)
        assert own.status == 200
        assert await own.json() == {
            "ok": False,
            "details": "GET https://***@probe.example/health?token=%2A%2A%2A failed",
        }

        stack.scheduler.result = None
        other = await client.post(f"/api/v1/monitors/{other_id}/probe", headers=headers)
        assert other.status == 404
        assert await other.json() == {"error": "not_found"}

        stack.scheduler.error = RuntimeError(
            "probe failed at https://user:pass@probe.example?api_key=SECRET"
        )
        failed = await client.post(f"/api/v1/monitors/{own_id}/probe", headers=headers)
        assert failed.status == 500
        assert await failed.json() == {
            "error": "probe failed at https://***@probe.example?api_key=%2A%2A%2A"
        }
    assert stack.scheduler.calls == [(own_id, 42), (other_id, 42), (own_id, 42)]


@pytest.mark.asyncio
async def test_miniapp_ack_auth_ownership_and_returned_state(repo):
    stack = _make_web(repo)
    own = await _create_incident(repo, 42, "Own", "own-ack")
    other = await _create_incident(repo, 99, "Other", "other-ack")
    headers = {"X-Telegram-Init-Data": _signed_init_data()}
    async with TestClient(TestServer(stack.control.app)) as client:
        assert (await client.post(f"/api/v1/incidents/{own.id}/ack")).status == 401
        invalid_id = await client.post(
            "/api/v1/incidents/not-an-int/ack", headers=headers
        )
        assert invalid_id.status == 401
        assert await invalid_id.json() == {"error": "unauthorized"}

        acknowledged = await client.post(
            f"/api/v1/incidents/{own.id}/ack", headers=headers
        )
        assert acknowledged.status == 200
        assert await acknowledged.json() == {
            "id": own.id,
            "status": "acknowledged",
        }
        for incident_id in (other.id, 999999):
            missing = await client.post(
                f"/api/v1/incidents/{incident_id}/ack", headers=headers
            )
            assert missing.status == 404
            assert await missing.json() == {"error": "not_found"}
    assert (await repo.get_incident_by_id(own.id, 42)).status == "acknowledged"
    assert (await repo.get_incident_by_id(other.id, 99)).status == "open"


@pytest.mark.asyncio
async def test_mcp_http_origin_auth_session_json_and_methods(repo):
    stack = _make_web(repo)
    auth = {"Authorization": "Bearer mcp-secret"}
    async with TestClient(TestServer(stack.control.app)) as client:
        get_response = await client.get("/mcp")
        assert get_response.status == 405
        assert get_response.headers["Allow"] == "POST"
        assert await get_response.json() == {"error": "method_not_allowed"}

        forbidden = await client.post(
            "/mcp", headers={"Origin": "https://evil.example"}, json={}
        )
        assert forbidden.status == 403
        assert await forbidden.json() == {"error": "forbidden_origin"}
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            unauthorized = await client.post("/mcp", headers=headers, json={})
            assert unauthorized.status == 401
            assert await unauthorized.json() == {"error": "unauthorized"}

        invalid_session = await client.post(
            "/mcp",
            headers={**auth, "Mcp-Session-Id": "bad;id"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert invalid_session.status == 400
        assert await invalid_session.json() == {"error": "invalid_session_id"}
        invalid_json = await client.post("/mcp", headers=auth, data="{not-json")
        assert invalid_json.status == 400
        assert await invalid_json.json() == {"error": "invalid_json"}

        invalid_rpc = await client.post("/mcp", headers=auth, json=[])
        assert invalid_rpc.status == 200
        assert await invalid_rpc.json() == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid JSON-RPC request"},
        }
        notification = await client.post(
            "/mcp",
            headers=auth,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notification.status == 202
        assert await notification.text() == ""

        initialized = await client.post(
            "/mcp",
            headers={
                **auth,
                "Origin": "http://127.0.0.1:8080",
                "Mcp-Session-Id": " session-1 ",
            },
            json={"jsonrpc": "2.0", "id": "init", "method": "initialize"},
        )
        assert initialized.status == 200
        assert initialized.headers["Cache-Control"] == "no-store"
        assert (await initialized.json())["result"] == {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "serverInfo": {"name": "tt_bot", "version": f"{BOT_VERSION}.0"},
            "capabilities": {"tools": {}},
        }
        trusted = await client.post(
            "/mcp",
            headers={**auth, "Origin": "https://trusted.example"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert trusted.status == 200
        assert len((await trusted.json())["result"]["tools"]) == 6
