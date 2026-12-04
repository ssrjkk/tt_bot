import hashlib
import hmac

from aiohttp.test_utils import TestClient, TestServer
import pytest

from src.core.config import Settings
from src.core.incident_engine import IncidentEngine
from src.core.models import ExecutionLogDTO, MonitorDTO, ProbeResult
from src.core.ssrf import redact_url
from src.interfaces.mcp.server import MCPServer
from src.interfaces.telegram.formatters import (
    render_incidents_text,
    render_monitor_card,
)
from src.interfaces.telegram.keyboards import monitors_list_kb
from src.interfaces.web.server import WebControlPlane


def _signature(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_redaction_covers_embedded_urls_and_path_params():
    secret = "SUPER_LONG_SECRET_KEY_99999"
    text = f"request https://rpc.test/v2/{secret} failed"
    assert secret not in redact_url(text)
    redacted = redact_url("https://example.test/health;token=SECRET123")
    assert "SECRET123" not in redacted
    assert "token=%2A%2A%2A" in redacted


def test_redaction_uses_last_userinfo_delimiter():
    redacted = redact_url("https://alice:super@secret@api.example/health?token=abc")
    assert redacted == "https://***@api.example/health?token=%2A%2A%2A"


@pytest.mark.asyncio
async def test_probe_details_are_redacted_before_storage(repo):
    monitor_id = await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=42,
            title="API",
            category="backend",
            target_endpoint="https://api.test/health",
        )
    )
    details = (
        "ClientError: request "
        "https://alice:password-value@api.test/health?token=query-secret"
    )
    await repo.record_probe_outcome(
        monitor_id,
        False,
        ExecutionLogDTO(None, monitor_id, "failed", 1.0, details),
    )
    await repo.flush_batch_queue()
    logs = await repo.get_monitor_logs(monitor_id, user_id=42)
    assert len(logs) == 1
    assert "password-value" not in logs[0].details
    assert "query-secret" not in logs[0].details
    assert "api.test" in logs[0].details


@pytest.mark.parametrize(
    "segment",
    [
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature_value_long",
        "eyJhbGciOiJIUzI1NiJ9%2EeyJzdWIiOiIxMjM0NTY3ODkwIn0%2Esignature_value_long",
        "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxMjM0NTY3ODkwIn0.",
        "abc%2Fdef%2Fghi%2Fjkl%2Fmno%2Fpqr%2Fstu%2Fvwx%2Fyz",
    ],
)
def test_redaction_masks_opaque_and_encoded_path_tokens(segment):
    assert redact_url(f"https://example.test/{segment}") == ("https://example.test/***")


def test_mcp_token_without_owner_is_rejected():
    mcp = MCPServer(
        repo=None,
        scheduler=None,
        incidents=None,
        api_token="secret",
        owner_user_id=0,
    )
    assert mcp.check_bearer("Bearer secret") is False


@pytest.mark.asyncio
async def test_webhooks_fail_closed_without_owner_and_delivery_id():
    settings = Settings(
        bot_token="123:TEST",
        mcp_api_token="mcp-secret",
        alertmanager_bearer_token="am-secret",
        github_webhook_secret="gh-secret",
        cppload_webhook_secret="cp-secret",
    )
    mcp = MCPServer(
        repo=None,
        scheduler=None,
        incidents=None,
        api_token="mcp-secret",
        owner_user_id=0,
    )
    web_cp = WebControlPlane(
        settings=settings,
        repo=None,
        scheduler=None,
        incidents=None,
        mcp=mcp,
    )
    gh_body = b'{"workflow_run":{"conclusion":"failure"}}'
    gh_headers = {
        "X-Hub-Signature-256": _signature("gh-secret", gh_body),
        "X-GitHub-Event": "workflow_run",
    }
    cp_body = b'{"sla_passed":false}'
    cp_headers = {
        "X-Signature-256": _signature("cp-secret", cp_body),
        "X-Delivery-Id": "cp-1",
    }
    async with TestClient(TestServer(web_cp.app)) as client:
        assert (
            await client.post(
                "/hooks/alertmanager",
                headers={"Authorization": "Bearer am-secret"},
                json={"alerts": []},
            )
        ).status == 503
        assert (
            await client.post("/hooks/github", headers=gh_headers, data=gh_body)
        ).status == 400
        gh_headers["X-GitHub-Delivery"] = "gh-1"
        assert (
            await client.post("/hooks/github", headers=gh_headers, data=gh_body)
        ).status == 503
        assert (
            await client.post("/hooks/cppload", headers=cp_headers, data=cp_body)
        ).status == 503


@pytest.mark.asyncio
async def test_alertmanager_identical_payload_is_replay_protected():
    settings = Settings(
        bot_token="123:TEST",
        mcp_owner_user_id=42,
        alertmanager_bearer_token="am-secret",
    )
    mcp = MCPServer(
        repo=None,
        scheduler=None,
        incidents=None,
        api_token="",
        owner_user_id=42,
    )
    web_cp = WebControlPlane(
        settings=settings,
        repo=None,
        scheduler=None,
        incidents=None,
        mcp=mcp,
    )
    headers = {"Authorization": "Bearer am-secret"}
    async with TestClient(TestServer(web_cp.app)) as client:
        first = await client.post(
            "/hooks/alertmanager", headers=headers, json={"alerts": []}
        )
        second = await client.post(
            "/hooks/alertmanager", headers=headers, json={"alerts": []}
        )
    assert first.status == 200
    assert second.status == 409


@pytest.mark.asyncio
async def test_incident_alert_escapes_user_controlled_html(repo):
    messages = []

    class Batcher:
        async def enqueue(self, _chat_id, text):
            messages.append(text)

    mid = await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=42,
            title="<b>Injected</b>",
            category="backend",
            target_endpoint="https://api.test",
            alert_threshold=1,
        )
    )
    monitor = await repo.get_monitor_by_id(mid, user_id=42)
    # Состояние выставляет планировщик до вызова движка: порог пройден,
    # сигнал ещё не отправлен.
    monitor.consecutive_failures = 1
    monitor.pending_alert = "incident"
    engine = IncidentEngine(repo=repo, batcher=Batcher())
    await engine.process_probe_outcome(
        monitor,
        ProbeResult(ok=False, details="<script>alert(1)</script>", status_code=503),
        12.0,
    )
    assert len(messages) == 1
    assert "<b>Injected</b>" not in messages[0]
    assert "&lt;b&gt;Injected&lt;/b&gt;" in messages[0]
    assert "<script>" not in messages[0]
    assert "&lt;script&gt;" in messages[0]


@pytest.mark.asyncio
async def test_external_incident_title_is_redacted_before_storage(repo):
    messages = []

    class Batcher:
        async def enqueue(self, _chat_id, text):
            messages.append(text)

    engine = IncidentEngine(repo=repo, batcher=Batcher())
    incident = await engine.ingest_external_alert(
        workspace_id=42,
        user_id=42,
        source="alertmanager",
        title="https://alice:password@example.test/path?token=query-secret",
        fingerprint="audit:title",
        details="failure",
    )
    stored = await repo.get_incident_by_id(incident.id, user_id=42)
    assert stored is not None
    assert "password" not in stored.title
    assert "query-secret" not in stored.title
    assert "password" not in messages[0]
    assert "query-secret" not in messages[0]
    assert "example.test" in stored.title


@pytest.mark.asyncio
async def test_legacy_incident_title_is_redacted_in_recovery_and_formatters(repo):
    messages = []

    class Batcher:
        async def enqueue(self, _chat_id, text):
            messages.append(text)

    secret_title = "https://alice:password@example.test/path?token=query-secret"
    incident, _ = await repo.upsert_open_incident(
        workspace_id=42,
        user_id=42,
        title=secret_title,
        source="alertmanager",
        severity="P2",
        monitor_id=None,
        external_fingerprint="legacy:title",
        details="failure",
    )
    engine = IncidentEngine(repo=repo, batcher=Batcher())
    await engine.ingest_external_alert(
        workspace_id=42,
        user_id=42,
        source="alertmanager",
        title="ignored",
        fingerprint="legacy:title",
        details="",
        resolved=True,
    )
    assert "password" not in messages[0]
    assert "query-secret" not in messages[0]
    rendered = render_incidents_text([incident])
    assert "password" not in rendered
    assert "query-secret" not in rendered


@pytest.mark.asyncio
async def test_interface_and_csv_outputs_redact_legacy_titles(repo, monkeypatch):
    secret_title = "https://alice:password@example.test/path?token=query-secret"
    monitor_id = await repo.create_monitor(
        MonitorDTO(
            id=None,
            user_id=42,
            title=secret_title,
            category="backend",
            target_endpoint="https://api.test",
            is_public=True,
        )
    )
    monitor = await repo.get_monitor_by_id(monitor_id, user_id=42)
    await repo.upsert_open_incident(
        workspace_id=42,
        user_id=42,
        title=secret_title,
        source="alertmanager",
        severity="P2",
        monitor_id=None,
        external_fingerprint="legacy:interface-title",
        details="failure",
    )
    mcp = MCPServer(
        repo=repo,
        scheduler=None,
        incidents=None,
        api_token="secret",
        owner_user_id=42,
    )
    mcp_monitors = await mcp._tool_list_monitors({})
    mcp_incidents = await mcp._tool_list_incidents({})
    assert "password" not in str(mcp_monitors)
    assert "query-secret" not in str(mcp_monitors)
    assert "password" not in str(mcp_incidents)
    assert "query-secret" not in str(mcp_incidents)

    web = WebControlPlane(
        settings=Settings(bot_token="123:TEST"),
        repo=repo,
        scheduler=None,
        incidents=None,
        mcp=mcp,
    )
    status = await web.handle_status(None)
    assert "password" not in status.text
    assert "query-secret" not in status.text
    monkeypatch.setattr(web, "_auth_miniapp", lambda _request: 42)
    overview = await web.handle_miniapp_overview(None)
    assert "password" not in overview.text
    assert "query-secret" not in overview.text

    assert "password" not in render_monitor_card(monitor, [])
    assert "query-secret" not in render_monitor_card(monitor, [])
    button_text = monitors_list_kb([monitor]).inline_keyboard[1][0].text
    assert "password" not in button_text
    assert "query-secret" not in button_text
    csv_text = await IncidentEngine(repo=repo).export_monitors_csv(42)
    assert "password" not in csv_text
    assert "query-secret" not in csv_text
