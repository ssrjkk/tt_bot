import asyncio

from aiohttp import web
import pytest

from src.core.crypto import SecretBox, encode_headers_map, generate_master_key
from src.core.models import MonitorDTO
from src.probes.contract import validate_json_contract
from src.probes.engine import ProbeEngine, strip_cross_origin_headers


def test_json_contract_rules():
    body = '{"status":"ok","items":[1,2],"meta":{"ok":true,"n":5}}'
    ok, _ = validate_json_contract(
        body,
        '{"exists":["meta.n"],"equals":{"status":"ok"},'
        '"types":{"meta.n":"int","meta.ok":"bool"}}',
    )
    assert ok is True
    bad, msg = validate_json_contract(body, '{"types":{"meta.ok":"int"}}')
    assert bad is False
    assert "неверный тип" in msg


def test_strip_cross_origin_headers_default_ports():
    hdrs = {
        "Authorization": "Bearer X",
        "Cookie": "a=1",
        "X-Custom": "ok",
        "Accept": "application/json",
    }
    same = strip_cross_origin_headers(
        hdrs, "https://api.test:443/a", "https://api.test/b"
    )
    assert "Authorization" in same
    diff = strip_cross_origin_headers(
        hdrs, "https://api.test/a", "https://other.test/b"
    )
    assert diff == {"Accept": "application/json"}


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["http://[::1", "rpc://[::1", "tcp://[::1"])
async def test_malformed_ipv6_endpoint_returns_failed_result(endpoint):
    monitor = MonitorDTO(1, 1, "Malformed", "infra", endpoint)
    result = await ProbeEngine().probe(monitor)
    assert result.ok is False
    assert "Invalid IPv6 URL" in result.details


@pytest.mark.asyncio
async def test_http_probe_cross_origin_redirect_and_contract():
    seen = {}

    async def target_handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["custom"] = request.headers.get("X-Trace")
        return web.json_response({"status": "ok"})

    app_target = web.Application()
    app_target.router.add_get("/final", target_handler)
    r_target = web.AppRunner(app_target)
    await r_target.setup()
    s_target = web.TCPSite(r_target, "127.0.0.1", 0)
    await s_target.start()
    p_target = s_target._server.sockets[0].getsockname()[1]

    async def redir_handler(_request):
        raise web.HTTPFound(f"http://127.0.0.1:{p_target}/final")

    app_src = web.Application()
    app_src.router.add_get("/start", redir_handler)
    r_src = web.AppRunner(app_src)
    await r_src.setup()
    s_src = web.TCPSite(r_src, "127.0.0.1", 0)
    await s_src.start()
    p_src = s_src._server.sockets[0].getsockname()[1]

    try:
        box = SecretBox(f"k1:{generate_master_key()}")
        enc = encode_headers_map(
            {"Authorization": "Bearer secret", "X-Trace": "1"}, box
        )
        mon = MonitorDTO(
            id=1,
            user_id=1,
            title="Redir",
            category="backend",
            target_endpoint=f"http://127.0.0.1:{p_src}/start",
            headers_encrypted=enc,
            json_contract='{"equals":{"status":"ok"}}',
        )
        res = await ProbeEngine(allow_private=True, secret_box=box).probe(mon)
        assert res.ok is True
        assert seen["auth"] is None
        assert seen["custom"] is None
    finally:
        await r_src.cleanup()
        await r_target.cleanup()


@pytest.mark.asyncio
async def test_tcp_probe_local():
    async def handle(reader, writer):
        writer.close()
        await writer.wait_closed()
        del reader

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        mon = MonitorDTO(
            id=2,
            user_id=1,
            title="TCP",
            category="infra",
            target_endpoint=f"tcp://127.0.0.1:{port}",
        )
        assert (await ProbeEngine(allow_private=True).probe(mon)).ok is True
        assert (await ProbeEngine(allow_private=False).probe(mon)).ok is False
    finally:
        srv.close()
        await srv.wait_closed()
