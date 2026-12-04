import hashlib
import hmac
import time
from typing import Any, Dict, List, Tuple

MAX_ALERTMANAGER_ALERTS = 100


class ReplayGuard:
    """Bounded TTL cache preventing webhook replay attacks."""

    def __init__(self, ttl_sec: int = 300, max_entries: int = 4096) -> None:
        self.ttl_sec = ttl_sec
        self.max_entries = max_entries
        self._seen: Dict[str, float] = {}

    def check_and_record(self, delivery_id: str) -> bool:
        key = delivery_id.strip()
        if not key:
            return False
        now = time.monotonic()
        self._evict(now)
        if key in self._seen:
            return False
        if len(self._seen) >= self.max_entries:
            self._seen.pop(next(iter(self._seen)), None)
        self._seen[key] = now
        return True

    def _evict(self, now: float) -> None:
        expired = [k for k, ts in self._seen.items() if now - ts > self.ttl_sec]
        for key in expired:
            self._seen.pop(key, None)


def verify_hmac_sha256(secret: str, body: bytes, signature_header: str) -> bool:
    if not secret or not signature_header:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    provided = signature_header.strip()
    if provided.startswith("sha256="):
        provided = provided.removeprefix("sha256=")
    return hmac.compare_digest(expected, provided)


def _parse_single_alert(item: Dict[str, Any]) -> Tuple[bool, Dict[str, str]]:
    labels = item.get("labels")
    labels_d = labels if isinstance(labels, dict) else {}
    ann = item.get("annotations")
    ann_d = ann if isinstance(ann, dict) else {}
    name = str(labels_d.get("alertname") or "Alertmanager alert")
    sev = str(labels_d.get("severity") or "P2").upper()
    fp = str(item.get("fingerprint") or f"am:{name}")
    summary = str(ann_d.get("summary") or ann_d.get("description") or name)
    entry = {
        "title": name,
        "severity": "P1" if sev in {"CRITICAL", "P1"} else "P2",
        "fingerprint": f"am:{fp}",
        "details": summary,
    }
    is_resolved = str(item.get("status", "firing")).lower() == "resolved"
    return is_resolved, entry


def parse_alertmanager_payload(
    payload: Any,
) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    if not isinstance(payload, dict):
        raise ValueError("Payload должен быть JSON-объектом")
    alerts = payload.get("alerts")
    if not isinstance(alerts, list):
        raise ValueError("Поле alerts должно быть списком")
    if len(alerts) > MAX_ALERTMANAGER_ALERTS:
        raise OverflowError("too_many_alerts")

    firing: List[Dict[str, str]] = []
    resolved: List[Dict[str, str]] = []
    for item in alerts:
        if not isinstance(item, dict):
            continue
        is_resolved, entry = _parse_single_alert(item)
        (resolved if is_resolved else firing).append(entry)
    return firing, resolved


def parse_github_payload(event: str, payload: Any) -> Tuple[bool, List[Dict[str, Any]]]:
    if event == "ping":
        return True, []
    if not isinstance(payload, dict):
        return False, []
    run = payload.get("workflow_run")
    if not isinstance(run, dict):
        return False, []
    repo = payload.get("repository")
    repo_name = str(repo.get("full_name", "repo")) if isinstance(repo, dict) else "repo"
    wf_name = str(run.get("name") or "workflow")
    conclusion = str(run.get("conclusion") or "").lower()
    fp = f"gh:{repo_name}:{wf_name}"
    if conclusion in {"failure", "timed_out"}:
        return False, [
            {
                "title": f"CI failed: {repo_name} / {wf_name}",
                "fingerprint": fp,
                "details": str(run.get("html_url") or conclusion),
                "severity": "P2",
                "resolved": False,
            }
        ]
    if conclusion == "success":
        return False, [
            {
                "title": f"CI ok: {repo_name} / {wf_name}",
                "fingerprint": fp,
                "details": "Workflow recovered",
                "severity": "P2",
                "resolved": True,
            }
        ]
    return False, []


def parse_cppload_payload(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    scenario = str(payload.get("scenario") or "load-test")
    sla_passed = bool(payload.get("sla_passed", True))
    p99 = payload.get("p99_ms", "n/a")
    return [
        {
            "title": f"cppload SLA violation: {scenario}",
            "fingerprint": f"cppload:{scenario}",
            "details": f"p99={p99}ms",
            "severity": "P1",
            "resolved": sla_passed,
        }
    ]
