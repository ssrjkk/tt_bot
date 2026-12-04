import asyncio
import base64
import json

from aiogram import Dispatcher
import pytest

from src.core.ai_triage import AITriageService
from src.core.crypto import (
    SecretBox,
    decode_headers_map,
    encode_headers_map,
    generate_master_key,
    parse_key_ring,
    validate_header_name,
    validate_header_value,
)
from src.core.incident_engine import AlertStormBatcher, IncidentEngine
from src.core.models import (
    ExecutionLogDTO,
    HeartbeatDTO,
    IncidentDTO,
    MonitorDTO,
    ProbeResult,
)
from src.core.ssrf import SafeResolver, redact_url, resolve_safe_ips
from src.interfaces.telegram.formatters import (
    build_latency_sparkline,
    build_uptime_bar,
    render_heartbeats_text,
    render_incidents_text,
    render_monitor_card,
)
from src.interfaces.telegram.routers import setup_routers
from src.probes.contract import validate_json_contract
from src.probes.engine import ProbeEngine


def test_crypto_key_ring_and_token_errors():
    with pytest.raises(ValueError):
        parse_key_ring(" , ")
    with pytest.raises(ValueError):
        SecretBox("k1:   ")
    with pytest.raises(ValueError):
        SecretBox("k1:YQ==")
    with pytest.raises(ValueError):
        parse_key_ring("bad kid:YQ==")

    raw_key = generate_master_key()
    box = SecretBox(raw_key)
    assert box.primary_kid == "k1"
    token = box.encrypt("secret")
    assert box.decrypt(token) == "secret"
    assert box.needs_rotation("") is False
    assert box.needs_rotation("broken") is False
    with pytest.raises(ValueError):
        box.decrypt("enc:v1:k1:AAAA")
    with pytest.raises(KeyError):
        box.decrypt("enc:v2:missing:AAAA")
    with pytest.raises(ValueError):
        box.decrypt("enc:v2:k1:" + base64.urlsafe_b64encode(b"short").decode())


def test_header_validation_and_headers_map_errors():
    assert validate_header_name("  X-Trace-ID  ") == "X-Trace-ID"
    for value in ("", "bad_name", "x" * 65):
        with pytest.raises(ValueError):
            validate_header_name(value)
    with pytest.raises(ValueError):
        validate_header_value("")
    with pytest.raises(ValueError):
        validate_header_value("x" * 2049)
    with pytest.raises(ValueError):
        validate_header_value("bad\x00value")

    box = SecretBox(generate_master_key())
    assert decode_headers_map("", box) == {}
    with pytest.raises(RuntimeError):
        decode_headers_map("ciphertext", None)
    non_map = box.encrypt(json.dumps(["not", "a", "map"]))
    assert decode_headers_map(non_map, box) == {}
    assert encode_headers_map({}, box) == ""


class _FakeResponse:
    def __init__(self, status=200, data=None):
        self.status = status
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.data


class _FakeSession:
    response = None
    error = None
    requests = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


@pytest.mark.asyncio
async def test_ai_triage_llm_paths_and_cache_expiry(monkeypatch):
    monkeypatch.setattr("src.core.ai_triage.aiohttp.ClientSession", _FakeSession)
    monkeypatch.setattr("src.core.ai_triage.time.monotonic", lambda: 10.0)
    _FakeSession.requests = []
    svc = AITriageService("https://llm.test/v1", "secret-key", cache_ttl_sec=1)
    assert svc.enabled is True
    inc = IncidentDTO(1, 42, 42, "API <down>", "probe", details="timeout")
    prompt = svc._build_prompt(inc, "https://api.test?token=SECRET123")
    assert "token=%2A%2A%2A" in prompt
    assert "SECRET123" not in prompt

    _FakeSession.response = _FakeResponse(
        data={
            "choices": [{"message": {"content": "check https://x.test?key=SECRET999"}}]
        }
    )
    first = await svc.triage(inc)
    second = await svc.triage(inc)
    assert first == second
    assert "SECRET999" not in first
    assert len(_FakeSession.requests) == 1

    monkeypatch.setattr("src.core.ai_triage.time.monotonic", lambda: 12.0)
    await svc.triage(inc)
    assert len(_FakeSession.requests) == 2

    _FakeSession.response = _FakeResponse(status=503)
    inc.details = "http failure"
    assert "HTTP 503" in await svc.triage(inc)
    _FakeSession.response = _FakeResponse(data={"choices": []})
    inc.details = "empty response"
    assert "пустой ответ" in await svc.triage(inc)
    _FakeSession.error = OSError("offline")
    inc.details = "network failure"
    assert "OSError" in await svc.triage(inc)


@pytest.mark.asyncio
async def test_alert_batcher_paths(monkeypatch):
    sent = []

    async def sender(chat_id, text):
        sent.append((chat_id, text))

    empty = AlertStormBatcher(sender)
    await empty.flush_chat(1)
    no_sender = AlertStormBatcher()
    await no_sender._send_with_retry(1, "text")
    await no_sender.enqueue(1, "ignored")
    await no_sender.drain()

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("src.core.incident_engine.asyncio.sleep", fake_sleep)
    batcher = AlertStormBatcher(sender, window_sec=0)
    await batcher.enqueue(1, "one")
    await batcher.enqueue(1, "two")
    await batcher._flush_later(1)
    assert "Пакет алертов (2)" in sent[-1][1]
    await batcher.drain()

    class RetryError(Exception):
        retry_after = 45

    attempts = []

    async def flaky(chat_id, text):
        attempts.append(text)
        if len(attempts) == 1:
            raise RetryError()

    retry = AlertStormBatcher(flaky)
    await retry._send_with_retry(1, "retry")
    assert attempts == ["retry", "retry"]
    assert sleeps[-1] == 30.0

    async def broken(chat_id, text):
        raise RuntimeError("send failed")

    await AlertStormBatcher(broken)._send_with_retry(1, "ignored")


@pytest.mark.asyncio
async def test_incident_engine_probe_and_external_paths(repo):
    batcher = AlertStormBatcher()
    engine = IncidentEngine(repo, batcher)
    unsaved = MonitorDTO(None, 42, "Unsaved", "api", "https://x.test")
    assert (
        await engine.process_probe_outcome(unsaved, ProbeResult(False, "bad"), 1)
        is None
    )

    monitor = MonitorDTO(
        None,
        42,
        "API <down>",
        "backend",
        "https://api.test?token=SECRET123",
        priority=3,
        alert_threshold=2,
    )
    mid = await repo.create_monitor(monitor)
    monitor.id = mid
    assert (
        await engine.process_probe_outcome(monitor, ProbeResult(False, "bad"), 1)
        is None
    )
    # Планировщик передаёт движку уже пост-проверочный счётчик.
    monitor.consecutive_failures = 2
    incident = await engine.process_probe_outcome(
        monitor,
        ProbeResult(False, "https://api.test?token=SECRET123 failed"),
        20,
    )
    assert incident is not None
    assert "SECRET123" not in incident.details
    duplicate = await engine.process_probe_outcome(
        monitor, ProbeResult(False, "bad"), 21
    )
    assert duplicate.id == incident.id
    recovered = await engine.process_probe_outcome(monitor, ProbeResult(True, "ok"), 5)
    assert recovered.status == "resolved"
    assert (
        await engine.process_probe_outcome(monitor, ProbeResult(True, "ok"), 6) is None
    )

    external = await engine.ingest_external_alert(
        workspace_id=42,
        user_id=42,
        source="alertmanager",
        title="CPU <high>",
        fingerprint="cpu-high",
        details="host https://db.test?password=SECRET999",
        severity="P1",
    )
    assert "SECRET999" not in external.details
    await engine.ingest_external_alert(
        workspace_id=42,
        user_id=42,
        source="alertmanager",
        title="CPU <high>",
        fingerprint="cpu-high",
        details="still high",
    )
    resolved = await engine.ingest_external_alert(
        workspace_id=42,
        user_id=42,
        source="alertmanager",
        title="CPU <high>",
        fingerprint="cpu-high",
        details="",
        resolved=True,
    )
    assert resolved.status == "resolved"
    assert (
        await engine.ingest_external_alert(
            workspace_id=42,
            user_id=42,
            source="alertmanager",
            title="missing",
            fingerprint="missing",
            details="",
            resolved=True,
        )
        is None
    )
    await batcher.drain()


@pytest.mark.asyncio
async def test_incident_escalations_and_csv_exports(repo):
    batcher = AlertStormBatcher()
    engine = IncidentEngine(repo, batcher, escalation_interval_sec=-1)
    assert await engine.run_escalations() == 0
    monitor = MonitorDTO(
        None,
        42,
        "=SUM(A1:A2)",
        "backend",
        "https://api.test?token=SECRET123",
    )
    mid = await repo.create_monitor(monitor)
    monitor.id = mid
    incident, _ = await repo.upsert_open_incident(
        workspace_id=42,
        user_id=42,
        title="Outage",
        source="probe",
        severity="P1",
        monitor_id=mid,
        external_fingerprint="monitor-outage",
        details="probe failed",
    )
    await repo.bump_incident_escalation(incident.id)
    assert await engine.run_escalations() == 1

    monitor_csv = await engine.export_monitors_csv(42)
    assert "'=SUM(A1:A2)" in monitor_csv
    assert "SECRET123" not in monitor_csv
    assert await engine.export_logs_csv(999999, 42) is None
    logs_csv = await engine.export_logs_csv(mid, 42)
    assert "monitor_id" in logs_csv
    assert await engine.export_logs_csv(mid, 99) is None
    await batcher.drain()


def test_formatter_edge_paths():
    assert build_uptime_bar([]) == "░" * 5
    assert build_latency_sparkline([]) == "—"
    logs = [ExecutionLogDTO(1, 1, "success", 12.0, "HTTP 200")]
    assert len(build_latency_sparkline(logs)) == 1
    assert build_uptime_bar(logs) == "█"
    monitor = MonitorDTO(
        1,
        42,
        "API",
        "backend",
        "https://api.test?token=SECRET123",
        expected_text="ok",
        headers_encrypted="ciphertext",
        verify_ssl=False,
        is_public=True,
    )
    card = render_monitor_card(monitor, logs)
    assert "Expect" in card
    assert "AES-256-GCM" in card
    assert "SECRET123" not in card
    assert "Последняя" in card
    assert render_incidents_text([])
    assert render_heartbeats_text([])
    heartbeats = render_heartbeats_text(
        [
            HeartbeatDTO(1, 42, 42, "Backup", "token", status="ok"),
            HeartbeatDTO(2, 42, 42, "Cron", "token2", status="overdue"),
            HeartbeatDTO(3, 42, 42, "Other", "token3", status="pending"),
        ]
    )
    ok_line = next(ln for ln in heartbeats.splitlines() if "Backup" in ln)
    overdue_line = next(ln for ln in heartbeats.splitlines() if "Cron" in ln)
    pending_line = next(ln for ln in heartbeats.splitlines() if "Other" in ln)
    assert ok_line.startswith("✓ ")
    assert overdue_line.startswith("✗ ")
    assert pending_line.startswith("· ")


def test_router_registration_and_url_redaction_boundaries():
    dp = Dispatcher()
    setup_routers(dp)
    assert len(dp.sub_routers) == 5
    # common с fallback-хендлером обязан идти последним, иначе он перехватит
    # /link и /tree раньше доменного роутера.
    assert [r.name for r in dp.sub_routers] == [
        "monitors",
        "incidents",
        "heartbeats",
        "tree",
        "common",
    ]
    assert redact_url("not a url") == "not a url"
    assert redact_url("") == ""


@pytest.mark.asyncio
async def test_tcp_out_of_range_port_returns_failed_result():
    monitor = MonitorDTO(1, 42, "TCP", "infra", "tcp://worker.test:65536")
    result = await ProbeEngine().probe(monitor)
    assert result.ok is False
    assert "Port out of range" in result.details


@pytest.mark.parametrize(
    ("body", "rules"),
    [
        ('{"flag": true}', '{"equals": {"flag": 1}}'),
        ('{"flag": 1}', '{"equals": {"flag": true}}'),
        ('{"nested": [true]}', '{"equals": {"nested": [1]}}'),
        ('{"nested": {"flag": true}}', '{"equals": {"nested": {"flag": 1}}}'),
    ],
)
def test_json_contract_equality_does_not_conflate_booleans(body, rules):
    ok, message = validate_json_contract(body, rules)
    assert ok is False
    assert "Контракт:" in message


def test_json_contract_numeric_equality_remains_valid():
    assert (
        validate_json_contract('{"value": 1}', '{"equals": {"value": 1.0}}')[0] is True
    )


@pytest.mark.asyncio
async def test_safe_dns_resolution_paths(monkeypatch):
    async def public_lookup(host, port, family=0, type=0):
        return [
            (2, 1, 6, "", ("2606:4700:4700::1111", 0, 0, 0)),
            (2, 1, 6, "", ("8.8.8.8", 0)),
            (2, 1, 6, "", ("8.8.8.8", 0)),
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", public_lookup)
    assert await resolve_safe_ips("public.test", False) == [
        "8.8.8.8",
        "2606:4700:4700::1111",
    ]
    assert await resolve_safe_ips("public.test", False, force_ipv4=True) == ["8.8.8.8"]
    assert await resolve_safe_ips("public.test", True) == [
        "8.8.8.8",
        "2606:4700:4700::1111",
    ]

    async def empty_lookup(*args, **kwargs):
        return []

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", empty_lookup)
    with pytest.raises(ValueError):
        await resolve_safe_ips("empty.test", False)

    async def private_lookup(*args, **kwargs):
        return [(2, 1, 6, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", private_lookup)
    with pytest.raises(PermissionError):
        await resolve_safe_ips("private.test", False)

    async def fake_default_resolve(self, host, port=0, family=0):
        return [{"hostname": host, "host": "8.8.4.4"}]

    monkeypatch.setattr("src.core.ssrf.DefaultResolver.resolve", fake_default_resolve)
    resolver = SafeResolver()
    assert (await resolver.resolve("public.test"))[0]["host"] == "8.8.4.4"

    async def blocked_records(self, host, port=0, family=0):
        return [{"hostname": host, "host": "10.0.0.1"}]

    monkeypatch.setattr("src.core.ssrf.DefaultResolver.resolve", blocked_records)
    with pytest.raises(PermissionError):
        await resolver.resolve("private.test")
    assert await SafeResolver(allow_private=True).resolve("private.test")

    async def no_records(self, host, port=0, family=0):
        return []

    monkeypatch.setattr("src.core.ssrf.DefaultResolver.resolve", no_records)
    with pytest.raises(ValueError):
        await resolver.resolve("empty.test")
