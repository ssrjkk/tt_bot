import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer
import pytest

from src.core.config import Settings
from src.core.incident_engine import IncidentEngine
from src.core.models import HeartbeatDTO, MonitorDTO, ProbeResult
from src.core.scheduler import MonitorScheduler
from src.interfaces.mcp.server import MCPServer, sanitize_session_id
from src.interfaces.web.server import WebControlPlane
from src.probes.engine import ProbeEngine


def _make_init_data(bot_token: str, user_id: int) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id}),
    }
    dc = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    sk = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(sk, dc.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


@pytest.mark.asyncio
async def test_web_webhooks_status_miniapp_and_mcp(repo):
    settings = Settings(
        bot_token="123:TEST",
        mcp_api_token="mcp-secret",
        mcp_owner_user_id=42,
        alertmanager_bearer_token="am-secret",
        github_webhook_secret="gh-secret",
        cppload_webhook_secret="cp-secret",
    )
    inc_eng = IncidentEngine(repo=repo)

    async def fake_probe(_m):
        return ProbeResult(ok=False, details="HTTP 503", status_code=503)

    sched = MonitorScheduler(
        repo=repo,
        prober=ProbeEngine(allow_private=True),
        incidents=inc_eng,
        probe_override=fake_probe,
    )
    mcp = MCPServer(
        repo=repo,
        scheduler=sched,
        incidents=inc_eng,
        api_token="mcp-secret",
        owner_user_id=42,
    )
    web_cp = WebControlPlane(
        settings=settings,
        repo=repo,
        scheduler=sched,
        incidents=inc_eng,
        mcp=mcp,
    )
    mid = await repo.create_monitor(
        MonitorDTO(
            None,
            42,
            "PublicSvc",
            "backend",
            "https://pub.test?api_key=SECRET12345",
            is_public=True,
            alert_threshold=1,
        )
    )
    await repo.create_monitor(
        MonitorDTO(None, 42, "Priv", "backend", "https://priv.test", is_public=False)
    )
    await repo.create_heartbeat(HeartbeatDTO(None, 42, 42, "Backup", "hb-tok"))

    async with TestClient(TestServer(web_cp.app)) as client:
        r = await client.get("/healthz")
        assert r.status == 200
        assert r.headers["X-Content-Type-Options"] == "nosniff"

        st = await (await client.get("/status")).json()
        assert len(st["monitors"]) == 1
        assert "SECRET" not in st["monitors"][0]["endpoint"]

        assert (await client.get("/ping/hb-tok")).status == 200
        assert (await client.get("/ping/missing")).status == 404

        assert (await client.post("/hooks/alertmanager", data="{}")).status == 403
        am_hdr = {"Authorization": "Bearer am-secret"}
        r_bad = await client.post("/hooks/alertmanager", headers=am_hdr, data="{bad")
        assert r_bad.status == 400
        r_cap = await client.post(
            "/hooks/alertmanager", headers=am_hdr, json={"alerts": [{}] * 101}
        )
        assert r_cap.status == 413
        r_ok = await client.post(
            "/hooks/alertmanager",
            headers=am_hdr,
            json={
                "alerts": [
                    {
                        "status": "firing",
                        "labels": None,
                        "annotations": None,
                        "fingerprint": "fp-am",
                    }
                ]
            },
        )
        assert r_ok.status == 200

        gh_body = b'{"repository":null}'
        gh_sig = "sha256=" + hmac.new(b"gh-secret", gh_body, hashlib.sha256).hexdigest()
        gh_h = {
            "X-Hub-Signature-256": gh_sig,
            "X-GitHub-Event": "ping",
            "X-GitHub-Delivery": "del-1",
        }
        assert (
            await client.post("/hooks/github", headers=gh_h, data=gh_body)
        ).status == 200
        assert (
            await client.post("/hooks/github", headers=gh_h, data=gh_body)
        ).status == 409

        assert (await client.get("/mcp")).status == 405
        assert (
            await client.post(
                "/mcp",
                headers={"Origin": "https://evil.tld"},
                data="{not-json",
            )
        ).status == 403
        mcp_h = {"Authorization": "Bearer mcp-secret"}
        assert sanitize_session_id("bad\r\n") is None
        assert (
            await client.post(
                "/mcp",
                headers={**mcp_h, "Mcp-Session-Id": "bad;id"},
                json={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
            )
        ).status == 400
        assert (
            await client.post(
                "/mcp",
                headers=mcp_h,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
        ).status == 202
        r_probe = await client.post(
            "/mcp",
            headers=mcp_h,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "run_probe", "arguments": {"monitor_id": mid}},
            },
        )
        assert (await r_probe.json())["result"]["structuredContent"]["ok"] is False

        init_h = {"X-Telegram-Init-Data": _make_init_data("123:TEST", 42)}
        ov = await client.get("/api/v1/overview", headers=init_h)
        assert ov.status == 200
        assert ov.headers["Cache-Control"] == "no-store"
        assert len((await ov.json())["incidents"]) >= 1
    await sched.stop()
