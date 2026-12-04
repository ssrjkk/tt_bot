import hashlib
import hmac
import json
from pathlib import Path
from typing import Any, Callable, Optional

from aiohttp import web

from src.core.config import Settings
from src.core.incident_engine import IncidentEngine
from src.core.scheduler import MonitorScheduler
from src.core.ssrf import redact_url
from src.core.version import BOT_VERSION
from src.ingest.webhooks import (
    ReplayGuard,
    parse_alertmanager_payload,
    parse_cppload_payload,
    parse_github_payload,
    verify_hmac_sha256,
)
from src.interfaces.mcp.server import (
    MCPServer,
    is_allowed_mcp_origin,
    sanitize_session_id,
)
from src.interfaces.web.auth import RateLimiter, validate_telegram_init_data
from src.storage.protocol import StorageRepository

_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
)


class WebControlPlane:
    """HTTP server for healthz, metrics, status, webhooks, Mini App, and MCP."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: StorageRepository,
        scheduler: MonitorScheduler,
        incidents: IncidentEngine,
        mcp: MCPServer,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.scheduler = scheduler
        self.incidents = incidents
        self.mcp = mcp
        self.replay_guard = ReplayGuard()
        self.rate_limiter = RateLimiter(max_requests=settings.rate_limit_rpm)
        self._runner: Optional[web.AppRunner] = None
        self.app = self._build_app()

    def _build_app(self) -> web.Application:
        app = web.Application(
            client_max_size=1024 * 1024,
            middlewares=[self._security_middleware],
        )
        app.router.add_get("/healthz", self.handle_healthz)
        app.router.add_get("/metrics", self.handle_metrics)
        app.router.add_get("/status", self.handle_status)
        app.router.add_route("*", "/ping/{token}", self.handle_ping)
        app.router.add_post("/hooks/alertmanager", self.handle_alertmanager)
        app.router.add_post("/hooks/github", self.handle_github)
        app.router.add_post("/hooks/cppload", self.handle_cppload)
        app.router.add_get("/miniapp", self.handle_miniapp)
        app.router.add_get("/miniapp/telegram-web-app.js", self.handle_miniapp_sdk)
        app.router.add_get("/api/v1/overview", self.handle_miniapp_overview)
        app.router.add_post("/api/v1/monitors/{id}/probe", self.handle_miniapp_probe)
        app.router.add_post("/api/v1/incidents/{id}/ack", self.handle_miniapp_ack)
        app.router.add_post("/mcp", self.handle_mcp_post)
        app.router.add_get("/mcp", self.handle_mcp_get)
        return app

    @web.middleware
    async def _security_middleware(
        self, request: web.Request, handler: Callable[[web.Request], Any]
    ) -> web.StreamResponse:
        if not self.rate_limiter.allow(request.remote or "local"):
            return web.json_response({"error": "rate_limited"}, status=429)
        resp = await handler(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = _CSP
        if request.path.startswith(("/api/", "/mcp")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(
            self._runner, self.settings.http_host, self.settings.http_port
        )
        await site.start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def handle_healthz(self, _request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "version": f"{BOT_VERSION}.0"})

    async def handle_metrics(self, _request: web.Request) -> web.Response:
        body = (
            "# TYPE tt_bot_probes_total counter\n"
            f"tt_bot_probes_total {self.scheduler.probes_total}\n"
            "# TYPE tt_bot_probes_failed_total counter\n"
            f"tt_bot_probes_failed_total {self.scheduler.probes_failed}\n"
        )
        return web.Response(text=body, content_type="text/plain")

    async def handle_status(self, _request: web.Request) -> web.Response:
        monitors = await self.repo.get_public_monitors()
        return web.json_response(
            {
                "monitors": [
                    {
                        "id": m.id,
                        "title": redact_url(m.title),
                        "status": m.status,
                        "endpoint": redact_url(m.target_endpoint),
                    }
                    for m in monitors
                ]
            }
        )

    async def handle_ping(self, request: web.Request) -> web.Response:
        hb = await self.repo.ping_heartbeat(request.match_info["token"])
        if hb is None:
            return web.json_response({"error": "not_found"}, status=404)
        await self.incidents.ingest_external_alert(
            workspace_id=hb.workspace_id,
            user_id=hb.user_id,
            source="heartbeat",
            title=f"Heartbeat ok: {hb.name}",
            fingerprint=f"heartbeat:{hb.id}",
            details="Ping received",
            resolved=True,
        )
        return web.json_response({"ok": True, "heartbeat": hb.name})

    async def handle_alertmanager(self, request: web.Request) -> web.Response:
        secret = self.settings.alertmanager_bearer_token
        if not secret:
            return web.json_response(
                {"error": "webhook_secret_unavailable"}, status=503
            )
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not hmac.compare_digest(
            secret, auth.removeprefix("Bearer ").strip()
        ):
            return web.json_response({"error": "forbidden"}, status=403)
        owner = self.settings.mcp_owner_user_id
        if owner <= 0:
            return web.json_response({"error": "owner_not_configured"}, status=503)
        raw = await request.read()
        delivery = request.headers.get("X-Alertmanager-Delivery-Id", "").strip()
        replay_key = delivery or hashlib.sha256(raw).hexdigest()
        if not self.replay_guard.check_and_record(f"am:{replay_key}"):
            return web.json_response({"error": "replay_detected"}, status=409)
        try:
            firing, resolved = parse_alertmanager_payload(
                json.loads(raw.decode("utf-8"))
            )
        except OverflowError:
            return web.json_response({"error": "too_many_alerts"}, status=413)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return web.json_response({"error": "invalid_json"}, status=400)

        for flag, bucket in ((False, firing), (True, resolved)):
            for item in bucket:
                await self.incidents.ingest_external_alert(
                    workspace_id=owner,
                    user_id=owner,
                    source="alertmanager",
                    resolved=flag,
                    **item,
                )
        return web.json_response({"firing": len(firing), "resolved": len(resolved)})

    async def _verify_signed_hook(
        self,
        request: web.Request,
        secret: str,
        sig_header: str,
        delivery_header: str,
        prefix: str,
    ) -> tuple[Optional[Any], Optional[web.Response]]:
        if not secret:
            return None, web.json_response(
                {"error": "webhook_secret_unavailable"}, status=503
            )
        raw = await request.read()
        if not verify_hmac_sha256(secret, raw, request.headers.get(sig_header, "")):
            return None, web.json_response({"error": "invalid_signature"}, status=403)
        delivery = request.headers.get(delivery_header, "").strip()
        if not delivery:
            return None, web.json_response(
                {"error": "delivery_id_required"}, status=400
            )
        if not self.replay_guard.check_and_record(f"{prefix}:{delivery}"):
            return None, web.json_response({"error": "replay_detected"}, status=409)
        try:
            return json.loads(raw.decode("utf-8")), None
        except Exception:
            return None, web.json_response({"error": "invalid_json"}, status=400)

    async def handle_github(self, request: web.Request) -> web.Response:
        payload, err = await self._verify_signed_hook(
            request,
            self.settings.github_webhook_secret,
            "X-Hub-Signature-256",
            "X-GitHub-Delivery",
            "gh",
        )
        if err is not None:
            return err
        is_ping, alerts = parse_github_payload(
            request.headers.get("X-GitHub-Event", ""), payload
        )
        if is_ping:
            return web.json_response({"ok": True, "pong": True})
        owner = self.settings.mcp_owner_user_id
        if owner <= 0:
            return web.json_response({"error": "owner_not_configured"}, status=503)
        for alert in alerts:
            await self.incidents.ingest_external_alert(
                workspace_id=owner, user_id=owner, source="github", **alert
            )
        return web.json_response({"processed": len(alerts)})

    async def handle_cppload(self, request: web.Request) -> web.Response:
        payload, err = await self._verify_signed_hook(
            request,
            self.settings.cppload_webhook_secret,
            "X-Signature-256",
            "X-Delivery-Id",
            "cp",
        )
        if err is not None:
            return err
        owner = self.settings.mcp_owner_user_id
        if owner <= 0:
            return web.json_response({"error": "owner_not_configured"}, status=503)
        alerts = parse_cppload_payload(payload)
        for alert in alerts:
            await self.incidents.ingest_external_alert(
                workspace_id=owner, user_id=owner, source="cppload", **alert
            )
        return web.json_response({"processed": len(alerts)})

    async def handle_miniapp(self, _request: web.Request) -> web.Response:
        html_path = Path(__file__).with_name("miniapp.html")
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
        )

    async def handle_miniapp_sdk(self, _request: web.Request) -> web.Response:
        sdk_path = Path(__file__).with_name("assets") / "telegram-web-app.js"
        return web.Response(
            body=sdk_path.read_bytes(),
            content_type="application/javascript",
        )

    def _auth_miniapp(self, request: web.Request) -> int:
        raw = request.headers.get("X-Telegram-Init-Data", "")
        return int(validate_telegram_init_data(raw, self.settings.bot_token)["id"])

    async def handle_miniapp_overview(self, request: web.Request) -> web.Response:
        try:
            uid = self._auth_miniapp(request)
        except Exception:
            return web.json_response({"error": "unauthorized"}, status=401)
        monitors = await self.repo.get_user_monitors(uid, limit=50)
        incs = await self.repo.list_incidents(uid, only_active=True)
        return web.json_response(
            {
                "monitors": [
                    {
                        "id": m.id,
                        "title": redact_url(m.title),
                        "status": m.status,
                        "endpoint": redact_url(m.target_endpoint),
                    }
                    for m in monitors
                ],
                "incidents": [
                    {
                        "id": i.id,
                        "title": redact_url(i.title),
                        "status": i.status,
                    }
                    for i in incs
                ],
            }
        )

    async def handle_miniapp_probe(self, request: web.Request) -> web.Response:
        try:
            uid = self._auth_miniapp(request)
            mon_id = int(request.match_info["id"])
        except Exception:
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            res = await self.scheduler.execute_now(mon_id, user_id=uid)
            if res is None:
                return web.json_response({"error": "not_found"}, status=404)
            return web.json_response({"ok": res.ok, "details": redact_url(res.details)})
        except Exception as exc:
            return web.json_response({"error": redact_url(str(exc))}, status=500)

    async def handle_miniapp_ack(self, request: web.Request) -> web.Response:
        try:
            uid = self._auth_miniapp(request)
            inc_id = int(request.match_info["id"])
        except Exception:
            return web.json_response({"error": "unauthorized"}, status=401)
        inc = await self.repo.ack_incident(inc_id, uid)
        if inc is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"id": inc.id, "status": inc.status})

    async def handle_mcp_get(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"error": "method_not_allowed"},
            status=405,
            headers={"Allow": "POST"},
        )

    async def handle_mcp_post(self, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if not is_allowed_mcp_origin(origin, self.settings.mcp_allowed_origins):
            return web.json_response({"error": "forbidden_origin"}, status=403)
        if not self.mcp.check_bearer(request.headers.get("Authorization")):
            return web.json_response({"error": "unauthorized"}, status=401)
        raw_sid = request.headers.get("Mcp-Session-Id")
        if raw_sid is not None and sanitize_session_id(raw_sid) is None:
            return web.json_response({"error": "invalid_session_id"}, status=400)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        result = await self.mcp.handle_rpc(payload)
        if result is None:
            return web.Response(status=202)
        return web.json_response(result)
