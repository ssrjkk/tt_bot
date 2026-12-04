import hmac
import re
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urlparse

from src.core.ai_triage import AITriageService
from src.core.incident_engine import IncidentEngine
from src.core.scheduler import MonitorScheduler
from src.core.ssrf import redact_url
from src.core.version import BOT_VERSION
from src.storage.protocol import StorageRepository

MCP_PROTOCOL_VERSION = "2026-07-28"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-\.]{1,128}$")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def is_allowed_mcp_origin(
    origin: Optional[str], extra_allowed: Iterable[str] = ()
) -> bool:
    if not origin:
        return True
    cleaned = origin.strip()
    if cleaned in set(extra_allowed):
        return True
    parsed = urlparse(cleaned)
    return parsed.scheme in {"http", "https"} and (parsed.hostname in _LOCAL_HOSTS)


def sanitize_session_id(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    if "\r" in raw or "\n" in raw or "\x00" in raw:
        return None
    cleaned = raw.strip()
    if not cleaned or not _SESSION_ID_RE.match(cleaned):
        return None
    return cleaned


class MCPServer:
    """Native Streamable HTTP MCP 2026-07-28 server bound to owner_user_id."""

    def __init__(
        self,
        *,
        repo: StorageRepository,
        scheduler: MonitorScheduler,
        incidents: IncidentEngine,
        api_token: str,
        owner_user_id: int,
        ai_triage: Optional[AITriageService] = None,
    ) -> None:
        self.repo = repo
        self.scheduler = scheduler
        self.incidents = incidents
        self.api_token = api_token
        self.owner_user_id = owner_user_id
        self.ai_triage = ai_triage or AITriageService()

    def check_bearer(self, auth_header: Optional[str]) -> bool:
        if self.owner_user_id <= 0:
            return False
        if not self.api_token or not auth_header:
            return False
        if not auth_header.startswith("Bearer "):
            return False
        supplied = auth_header.removeprefix("Bearer ").strip()
        return hmac.compare_digest(self.api_token, supplied)

    async def handle_rpc(self, payload: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return self._err(None, -32600, "Invalid JSON-RPC request")
        method = str(payload.get("method", ""))
        req_id = payload.get("id")
        if method.startswith("notifications/") and req_id is None:
            return None
        if method == "initialize":
            return self._ok(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "serverInfo": {"name": "tt_bot", "version": f"{BOT_VERSION}.0"},
                    "capabilities": {"tools": {}},
                },
            )
        if method == "tools/list":
            return self._ok(req_id, {"tools": self._tool_schemas()})
        if method == "tools/call":
            return await self._dispatch_tool(req_id, payload.get("params"))
        return self._err(req_id, -32601, f"Unknown method: {method}")

    async def _dispatch_tool(self, req_id: Any, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            return self._err(req_id, -32602, "params must be an object")
        name = str(params.get("name", ""))
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return self._err(req_id, -32602, "arguments must be an object")
        try:
            data = await self._run_tool(name, args)
        except ValueError as exc:
            return self._err(req_id, -32602, str(exc))
        return self._ok(
            req_id,
            {
                "content": [{"type": "text", "text": str(data)}],
                "structuredContent": data,
            },
        )

    async def _run_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handlers = {
            "list_monitors": self._tool_list_monitors,
            "run_probe": self._tool_run_probe,
            "list_incidents": self._tool_list_incidents,
            "ack_incident": self._tool_ack_incident,
            "resolve_incident": self._tool_resolve_incident,
            "triage_incident": self._tool_triage_incident,
        }
        fn = handlers.get(name)
        if fn is None:
            raise ValueError(f"Unknown tool: {name}")
        return await fn(args)

    async def _tool_list_monitors(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        items = await self.repo.get_user_monitors(self.owner_user_id, limit=100)
        return {
            "monitors": [
                {
                    "id": m.id,
                    "title": redact_url(m.title),
                    "endpoint": redact_url(m.target_endpoint),
                    "status": m.status,
                }
                for m in items
            ]
        }

    async def _tool_run_probe(self, args: Dict[str, Any]) -> Dict[str, Any]:
        mid = self._req_int(args, "monitor_id")
        res = await self.scheduler.execute_now(mid, user_id=self.owner_user_id)
        if res is None:
            raise ValueError("monitor not found")
        return {"ok": res.ok, "details": redact_url(res.details)}

    async def _tool_list_incidents(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        incs = await self.repo.list_incidents(self.owner_user_id, only_active=True)
        return {
            "incidents": [
                {
                    "id": i.id,
                    "title": redact_url(i.title),
                    "status": i.status,
                }
                for i in incs
            ]
        }

    async def _tool_ack_incident(self, args: Dict[str, Any]) -> Dict[str, Any]:
        iid = self._req_int(args, "incident_id")
        inc = await self.repo.ack_incident(iid, self.owner_user_id)
        if inc is None:
            raise ValueError("incident not found")
        return {"id": inc.id, "status": inc.status}

    async def _tool_resolve_incident(self, args: Dict[str, Any]) -> Dict[str, Any]:
        iid = self._req_int(args, "incident_id")
        inc = await self.repo.resolve_incident(iid, self.owner_user_id)
        if inc is None:
            raise ValueError("incident not found")
        return {"id": inc.id, "status": inc.status}

    async def _tool_triage_incident(self, args: Dict[str, Any]) -> Dict[str, Any]:
        iid = self._req_int(args, "incident_id")
        inc = await self.repo.get_incident_by_id(iid, self.owner_user_id)
        if inc is None:
            raise ValueError("incident not found")
        return {"summary": await self.ai_triage.triage(inc)}

    def _req_int(self, args: Dict[str, Any], key: str) -> int:
        val = args.get(key)
        if not isinstance(val, int) or isinstance(val, bool):
            raise ValueError(f"{key} must be an integer")
        return val

    def _tool_schemas(self) -> list[Dict[str, Any]]:
        return [
            {"name": "list_monitors", "description": "List user monitors"},
            {"name": "run_probe", "description": "Execute monitor probe"},
            {"name": "list_incidents", "description": "List active incidents"},
            {"name": "ack_incident", "description": "Acknowledge incident"},
            {"name": "resolve_incident", "description": "Resolve incident"},
            {"name": "triage_incident", "description": "Run AI triage"},
        ]

    def _ok(self, req_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(self, req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
