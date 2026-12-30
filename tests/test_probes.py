import asyncio
import hashlib
import json
import re
import socket
import sys
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from src.probes import (
    BOT_VERSION,
    EndpointProber,
    MAX_BODY_INSPECT_BYTES,
    _is_blocked_ip,
    _ProbeResponse,
    _ssl_days_from_object,
    _SafeResolver,
    normalize_endpoint,
    parse_cert_days_left,
)


def test_normalize_endpoint():
    assert normalize_endpoint("example.com/health") == "https://example.com/health"
    assert normalize_endpoint("  http://api.local/ping ") == "http://api.local/ping"
    assert normalize_endpoint("tcp://10.0.0.1:5432") == "tcp://10.0.0.1:5432"

    with pytest.raises(ValueError):
        normalize_endpoint("   ")
    with pytest.raises(ValueError):
        normalize_endpoint("https://bad host/path")


def test_parse_cert_days_left_ignores_locale_bound_strptime(monkeypatch):
    class LocaleBrokenDatetime:
        """``datetime`` with ``strptime`` unusable, as under a non-English LC_TIME."""

        @staticmethod
        def now(tz):
            return datetime.now(tz)

        @staticmethod
        def strptime(*_args, **_kwargs):
            raise ValueError("unsupported locale for directory format")

    monkeypatch.setattr("src.probes.datetime", LocaleBrokenDatetime)

    target = datetime(2035, 1, 5, tzinfo=timezone.utc)
    expected = int((target - datetime.now(timezone.utc)).total_seconds() // 86400)
    assert parse_cert_days_left("Jan  5 00:00:00 2035 GMT") == expected
    assert parse_cert_days_left("Jan 5 00:00:00 2035 GMT") == expected
    assert parse_cert_days_left("Jan  5 00:00:00 2020 GMT") < 0


def test_binary_proof_assets_match_their_text_sources():
    """PNG и JPEG гейтом не читаются, поэтому манифест хранит git-blob хэш HTML, из которого их рендерили."""
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads(
        (root / "docs" / "proof-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["assets"], "манифест пуст — гейт ничего не проверяет"

    for asset in manifest["assets"]:
        source = root / asset["source"]
        digest = hashlib.sha1(
            b"blob %d\0" % source.stat().st_size + source.read_bytes()
        )
        assert (root / asset["file"]).is_file(), asset["file"]
        assert digest.hexdigest() == asset["source_blob"], (
            asset["file"],
            asset["source"],
        )


def test_prober_version_is_one_constant_shared_with_docs():
    assert EndpointProber().user_agent == f"tt_bot-monitor/{BOT_VERSION}"

    root = Path(__file__).resolve().parents[1]
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    head = re.search(r"^## \[(\d+\.\d+)\.\d+\]", changelog, re.M)
    assert head is not None and head.group(1) == BOT_VERSION

    for rel in ("README.ru.md", "ARCHITECTURE.md", "docs/DESIGN.md"):
        assert f"v{BOT_VERSION}" in (root / rel).read_text(encoding="utf-8"), rel


def test_landing_page_version_claims_match_the_bot():
    """Pages-лендинг и OG-карточка живут отдельно от README: без гейта они кричат про прошлую версию."""
    root = Path(__file__).resolve().parents[1]
    stamp = r"\bv(\d+\.\d+)\b"
    rev = r"REV (\d+\.\d+)"
    surfaces = {
        "index.html": (stamp, rev, r'"softwareVersion":"(\d+\.\d+)'),
        # Пиксели PNG не проверить, поэтому гейт читает исходник карточки.
        "og-card.html": (stamp, rev, r"PRODUCTION v(\d+\.\d+)"),
    }
    for name, patterns in surfaces.items():
        text = (root / "docs" / name).read_text(encoding="utf-8")
        claims = {pat: set(re.findall(pat, text)) for pat in patterns}
        assert claims == {pat: {BOT_VERSION} for pat in patterns}, (name, claims)


def test_subtree_ops_commands_are_documented():
    root = Path(__file__).resolve().parents[1]
    for rel in ("README.md", "README.ru.md", "docs/index.html"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "/impact" in text, rel
        assert "/recheck" in text, rel
        assert "/maintenance" in text, rel
    landing = (root / "docs" / "index.html").read_text(encoding="utf-8")
    assert "карта воздействия <code>/impact</code>" in landing
    assert "перепроверка поддерева <code>/recheck</code>" in landing
    assert "<code>/maintenance</code> — окно без алертов на ветку" in landing


def test_recovery_cascade_is_documented():
    root = Path(__file__).resolve().parents[1]
    assert "continues the wave" in (root / "README.md").read_text(encoding="utf-8")
    assert "продолжает волну" in (root / "README.ru.md").read_text(encoding="utf-8")
    assert "волна восстановления" in (root / "docs" / "index.html").read_text(
        encoding="utf-8"
    )


def test_verify_ssl_reports_unavailable_expired_and_skipped():
    prober = EndpointProber(timeout_sec=1.0, allow_private=True)
    ok, days, details = prober._verify_ssl(
        "https", _ssl_days_from_object(None), 7, "HTTP 200 OK"
    )
    assert ok is False
    assert days is None
    assert "срок SSL недоступен" in details

    class Cert:
        def getpeercert(self):
            expiry = datetime.now(timezone.utc) + timedelta(days=3)
            return {"notAfter": formatdate(expiry.timestamp(), usegmt=True)}

    ok_exp, days_exp, details_exp = prober._verify_ssl(
        "https", _ssl_days_from_object(Cert()), 7, "HTTP 200 OK"
    )
    assert ok_exp is False
    assert days_exp in {2, 3}
    assert f"SSL истекает через {days_exp} дн." in details_exp
    assert prober._verify_ssl(
        "http", _ssl_days_from_object(None), 7, "HTTP 200 OK"
    ) == (
        True,
        None,
        "HTTP 200 OK",
    )
    assert prober._verify_ssl(
        "https", _ssl_days_from_object(None), 0, "HTTP 200 OK"
    ) == (
        True,
        None,
        "HTTP 200 OK",
    )


@pytest.mark.asyncio
async def test_http_probe_uses_the_real_connection_certificate(monkeypatch):
    expiry = datetime.now(timezone.utc) + timedelta(days=30)
    cert = SimpleNamespace(
        getpeercert=lambda: {"notAfter": formatdate(expiry.timestamp(), usegmt=True)}
    )
    transport = SimpleNamespace(get_extra_info=lambda _name: cert)
    connection = SimpleNamespace(transport=transport)

    async def start_and_release(response, _connection):
        # Model aiohttp eagerly releasing an already-complete short response.
        response._connection = None
        return response

    monkeypatch.setattr("aiohttp.ClientResponse.start", start_and_release)
    started = object.__new__(_ProbeResponse)
    await started.start(connection)
    assert started.connection is None

    response = SimpleNamespace(
        status=200,
        reason="OK",
        connection=None,
        probe_ssl_info=started.probe_ssl_info,
        content=SimpleNamespace(read=lambda _limit: asyncio.sleep(0, result=b"")),
    )

    class Response:
        async def __aenter__(self):
            return response

        async def __aexit__(self, *_args):
            return False

    class Session:
        def get(self, _url, allow_redirects):
            assert allow_redirects is False
            return Response()

    prober = EndpointProber(timeout_sec=1.0, allow_private=True)

    async def get_session():
        return Session()

    async def forbidden(*_args):
        raise AssertionError("second TLS handshake must not run")

    monkeypatch.setattr(prober, "_get_session", get_session)
    monkeypatch.setattr(prober, "_inspect_ssl_days", forbidden)
    result = await prober._probe_http(
        "https://h.example/health",
        "https",
        "h.example",
        "1.2.3.4",
        443,
        200,
        "",
        7,
    )
    assert result.ok is True
    assert result.ssl_days_left in {29, 30}


@pytest.mark.asyncio
async def test_ssl_inspection_of_non_tls_port_reports_error_not_none():
    async def handle_client(_reader, writer):
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    prober = EndpointProber(timeout_sec=2.0, allow_private=True)
    try:
        days, error = await prober._inspect_ssl_days("127.0.0.1", "127.0.0.1", port)
        assert days is None
        assert error
    finally:
        server.close()
        await server.wait_closed()
        await prober.close()


def test_is_blocked_ip_variants():
    assert _is_blocked_ip("127.0.0.1") is True
    assert _is_blocked_ip("10.0.0.5") is True
    assert _is_blocked_ip("169.254.169.254") is True
    assert _is_blocked_ip("::1") is True
    assert _is_blocked_ip("::ffff:127.0.0.1") is True
    assert _is_blocked_ip("100.64.0.1") is True
    assert _is_blocked_ip("::ffff:100.64.0.1") is True
    assert _is_blocked_ip("198.18.0.1") is True
    assert _is_blocked_ip("2001:db8::1") is True
    assert _is_blocked_ip("8.8.8.8") is False
    assert _is_blocked_ip("::ffff:8.8.8.8") is False


@pytest.mark.asyncio
async def test_ssrf_guard_blocks_loopback_and_private():
    prober = EndpointProber(timeout_sec=2.0, allow_private=False)
    try:
        res_local = await prober.probe("http://127.0.0.1:8080/health")
        assert res_local.ok is False
        assert "SSRF guard" in res_local.details

        res_v6 = await prober.probe("http://[::1]:8080/health")
        assert res_v6.ok is False
        assert "SSRF guard" in res_v6.details
    finally:
        await prober.close()


@pytest.mark.asyncio
async def test_ssrf_guard_blocks_dns_to_private_and_empty_dns(monkeypatch):
    loop = asyncio.get_running_loop()

    async def fake_private(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.42", 0))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_private)
    prober = EndpointProber(timeout_sec=2.0, allow_private=False)
    try:
        res = await prober.probe("https://internal.corp.example/health")
        assert res.ok is False
        assert "SSRF guard" in res.details

        async def fake_empty(host, port, **kwargs):
            return []

        monkeypatch.setattr(loop, "getaddrinfo", fake_empty)
        res_empty = await prober.probe("https://nodns.example/health")
        assert res_empty.ok is False
        assert "DNS" in res_empty.details
    finally:
        await prober.close()


@pytest.mark.asyncio
async def test_safe_resolver_blocks_private_records(monkeypatch):
    resolver = _SafeResolver(allow_private=False)

    async def fake_parent_resolve(self, host, port=0, family=socket.AF_UNSPEC):
        return [{"host": "127.0.0.1", "port": port, "hostname": host}]

    monkeypatch.setattr("aiohttp.resolver.DefaultResolver.resolve", fake_parent_resolve)
    with pytest.raises(PermissionError, match="SSRF guard"):
        await resolver.resolve("rebind.example", 80)

    resolver_priv = _SafeResolver(allow_private=True)
    recs = await resolver_priv.resolve("rebind.example", 80)
    assert recs[0]["host"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_unsupported_scheme_and_bad_tcp_port():
    prober = EndpointProber(timeout_sec=2.0, allow_private=True)
    try:
        bad_scheme = await prober.probe("ftp://127.0.0.1/file")
        assert bad_scheme.ok is False
        assert "Неподдерживаемый формат" in bad_scheme.details

        no_port = await prober.probe("tcp://127.0.0.1")
        assert no_port.ok is False
        assert "порт" in no_port.details
    finally:
        await prober.close()


@pytest.mark.asyncio
async def test_real_http_probe_ok_body_fail_and_timeout():
    async def handle_ok(_request):
        return web.Response(status=200, text='{"status":"healthy"}')

    async def handle_created(_request):
        return web.Response(status=201, text="created")

    async def handle_fail(_request):
        return web.Response(status=503, text="unavailable")

    async def handle_redirect(_request):
        raise web.HTTPFound(location="http://127.0.0.1/secret")

    async def handle_slow(_request):
        await asyncio.sleep(0.5)
        return web.Response(status=200, text="late")

    app = web.Application()
    app.router.add_get("/ok", handle_ok)
    app.router.add_get("/created", handle_created)
    app.router.add_get("/fail", handle_fail)
    app.router.add_get("/redir", handle_redirect)
    app.router.add_get("/slow", handle_slow)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    prober = EndpointProber(timeout_sec=0.2, allow_private=True)
    try:
        r_ok = await prober.probe(
            f"http://127.0.0.1:{port}/ok", expected_text="healthy"
        )
        assert r_ok.ok is True
        assert r_ok.status_code == 200

        r_bad_body = await prober.probe(
            f"http://127.0.0.1:{port}/ok", expected_text="MISSING_TOKEN"
        )
        assert r_bad_body.ok is False
        assert "не найдена строка" in r_bad_body.details

        r_exact = await prober.probe(
            f"http://127.0.0.1:{port}/created", expected_status=201
        )
        assert r_exact.ok is True

        r_fail = await prober.probe(f"http://127.0.0.1:{port}/fail")
        assert r_fail.ok is False
        assert r_fail.status_code == 503

        r_redir = await prober.probe(f"http://127.0.0.1:{port}/redir")
        assert r_redir.ok is False
        assert r_redir.status_code == 302

        r_slow = await prober.probe(f"http://127.0.0.1:{port}/slow")
        assert r_slow.ok is False
        assert "Timeout" in r_slow.details
    finally:
        await prober.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_real_tcp_probe_success_and_refused():
    async def handle_client(_reader, writer):
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    prober = EndpointProber(timeout_sec=1.0, allow_private=True)
    try:
        res_ok = await prober.probe(f"tcp://127.0.0.1:{port}")
        assert res_ok.ok is True
        assert "TCP OK" in res_ok.details
    finally:
        server.close()
        await server.wait_closed()

    try:
        res_closed = await prober.probe(f"tcp://127.0.0.1:{port}")
        assert res_closed.ok is False
        if sys.platform.startswith("win"):
            # Windows drops SYNs to a closed loopback port instead of replying RST,
            # so a refused TCP probe surfaces as TimeoutError here, not OSError.
            assert "Timeout" in res_closed.details
        else:
            assert "Ошибка сети" in res_closed.details
    finally:
        await prober.close()


@pytest.mark.asyncio
async def test_body_probe_handles_streamed_text_across_reads_before_match():
    async def read(_limit):
        return next(chunks)

    chunks = iter([b"prefix \xd0", b"\xb4\xd0\xb0", b" suffix"])
    response = SimpleNamespace(content=SimpleNamespace(read=read))
    assert await EndpointProber()._verify_body(response, "да", "HTTP 200") == (
        True,
        "HTTP 200",
    )


@pytest.mark.asyncio
async def test_body_probe_stays_within_limit():
    sizes = []

    async def read(limit):
        sizes.append(limit)
        return b"x" * limit

    response = SimpleNamespace(content=SimpleNamespace(read=read))
    ok, details = await EndpointProber()._verify_body(response, "missing", "HTTP 200")
    assert not ok
    assert "не найдена" in details
    assert sizes == [MAX_BODY_INSPECT_BYTES]


@pytest.mark.asyncio
async def test_dns_resolution_obeys_probe_timeout(monkeypatch):
    async def slow_resolve(_host, _allow_private):
        await asyncio.sleep(60)

    monkeypatch.setattr("src.probes._resolve_safe_ips", slow_resolve)
    result = await EndpointProber(timeout_sec=0.01).probe("https://example.invalid")
    assert not result.ok
    assert "Timeout" in result.details
