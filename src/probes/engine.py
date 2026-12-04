import asyncio
import json
import ssl
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import aiohttp

from src.core.crypto import SecretBox, decode_headers_map
from src.core.models import MonitorDTO, ProbeResult
from src.core.ssrf import (
    ALLOWED_SCHEMES,
    SafeResolver,
    normalize_endpoint,
    redact_url,
    resolve_safe_ips,
)
from src.probes.contract import validate_json_contract

MAX_BODY_INSPECT_BYTES = 65536
MAX_REDIRECT_HOPS = 5
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_SAFE_CROSS_ORIGIN_HEADERS = {"accept", "accept-language", "content-type"}
_BODY_HEADERS = {"content-length", "content-type"}


def _origin_key(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    default_port = 443 if scheme == "https" else 80
    return scheme, host, parsed.port or default_port


def strip_cross_origin_headers(
    headers: Dict[str, str], prev_url: str, next_url: str
) -> Dict[str, str]:
    if _origin_key(prev_url) == _origin_key(next_url):
        return dict(headers)
    return {k: v for k, v in headers.items() if k.lower() in _SAFE_CROSS_ORIGIN_HEADERS}


def parse_cert_days_left(not_after: str) -> int:
    """Дни до конца сертификата по ``notAfter`` из ``getpeercert()``.

    ``ssl`` отдаёт RFC-2822 («Jan  5 00:00:00 2035 GMT»): у однозначного дня два
    пробела, а ``%b``/``%Z`` в ``strptime`` читают имена месяцев и зон через
    активную локаль. Разбор обязан оставаться локале-независимым.
    """
    expiry = parsedate_to_datetime(not_after.strip())
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return int((expiry - datetime.now(timezone.utc)).total_seconds() // 86400)


def _extract_peer_cert_days(
    resp: aiohttp.ClientResponse,
) -> Tuple[Optional[int], Optional[str]]:
    """(дни, причина) по сертификату живого TLS-соединения.

    Причина нужна потому, что «срок не прочитан» — это не «срок хороший»:
    без неё монитор с нечитаемым сертификатом всегда выглядел бы здоровым.
    """
    conn = getattr(resp, "connection", None)
    transport = getattr(conn, "transport", None) if conn else None
    if transport is None:
        return None, "нет данных о TLS-транспорте"
    ssl_obj = transport.get_extra_info("ssl_object")
    if ssl_obj is None:
        return None, "соединение не TLS"
    cert = ssl_obj.getpeercert()
    if not cert or "notAfter" not in cert:
        return None, "сертификат без notAfter"
    try:
        return parse_cert_days_left(cert["notAfter"]), None
    except Exception as exc:
        return None, f"notAfter {cert['notAfter']!r}: {exc}"


async def _read_capped_body(resp: aiohttp.ClientResponse) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(8192):
        need = MAX_BODY_INSPECT_BYTES - total
        if need <= 0:
            break
        chunks.append(chunk[:need])
        total += len(chunks[-1])
        if total >= MAX_BODY_INSPECT_BYTES:
            break
    return b"".join(chunks)


class ProbeEngine:
    """Async HTTP/HTTPS/TLS, TCP (multi-IP), and Web3 JSON-RPC probe engine."""

    def __init__(
        self,
        timeout_sec: float = 10.0,
        allow_private: bool = False,
        force_ipv4: bool = False,
        secret_box: Optional[SecretBox] = None,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.allow_private = allow_private
        self.force_ipv4 = force_ipv4
        self.secret_box = secret_box

    async def probe(self, monitor: MonitorDTO) -> ProbeResult:
        try:
            endpoint = normalize_endpoint(monitor.target_endpoint)
            parsed = urlparse(endpoint)
            hostname = parsed.hostname
        except ValueError as exc:
            return ProbeResult(ok=False, details=str(exc))

        scheme = parsed.scheme.lower()
        if scheme not in ALLOWED_SCHEMES or not hostname:
            return ProbeResult(
                ok=False,
                details=f"Неподдерживаемый эндпоинт: {redact_url(endpoint)}",
            )

        if scheme == "tcp":
            try:
                port = parsed.port
            except ValueError as exc:
                return ProbeResult(ok=False, details=str(exc))
            return await self._probe_tcp(hostname, port)
        if scheme == "rpc":
            rpc_url = "https://" + endpoint.partition("://")[2]
            return await self._probe_web3_rpc(rpc_url, monitor)
        return await self._probe_http(endpoint, monitor)

    async def _probe_tcp(self, host: str, port: Optional[int]) -> ProbeResult:
        if not port or port < 1 or port > 65535:
            return ProbeResult(ok=False, details="TCP-порт должен быть 1..65535")
        try:
            ips = await resolve_safe_ips(
                host, self.allow_private, force_ipv4=self.force_ipv4
            )
        except Exception as exc:
            return ProbeResult(ok=False, details=str(exc))

        last_err = "TCP connect failed"
        for ip in ips:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(ip, port),
                    timeout=self.timeout_sec,
                )
                writer.close()
                await writer.wait_closed()
                del reader
                return ProbeResult(ok=True, details=f"TCP {ip}:{port} OK")
            except Exception as exc:
                last_err = f"TCP {ip}:{port}: {type(exc).__name__}"
        return ProbeResult(ok=False, details=last_err)

    def _build_ssl_param(self, verify_ssl: bool) -> Any:
        return ssl.create_default_context() if verify_ssl else False

    async def _probe_http(self, url: str, monitor: MonitorDTO) -> ProbeResult:
        try:
            headers = decode_headers_map(monitor.headers_encrypted, self.secret_box)
        except Exception as exc:
            return ProbeResult(ok=False, details=f"Ошибка секретов: {exc}")

        timeout = aiohttp.ClientTimeout(
            total=self.timeout_sec,
            sock_connect=min(5.0, self.timeout_sec),
            sock_read=self.timeout_sec,
        )
        resolver = SafeResolver(
            allow_private=self.allow_private, force_ipv4=self.force_ipv4
        )
        connector = aiohttp.TCPConnector(
            resolver=resolver,
            ttl_dns_cache=0,
            ssl=self._build_ssl_param(monitor.verify_ssl),
        )
        try:
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout, trust_env=False
            ) as session:
                return await self._follow_redirects(session, url, headers, monitor)
        except Exception as exc:
            return ProbeResult(
                ok=False,
                details=f"{type(exc).__name__}: {redact_url(str(exc))}",
            )

    def _prepare_redirect_step(
        self,
        status: int,
        cur_url: str,
        next_url: str,
        cur_method: str,
        cur_headers: Dict[str, str],
        cur_body: Optional[dict[str, Any]],
    ) -> tuple[str, Dict[str, str], Optional[dict[str, Any]]]:
        hdrs = strip_cross_origin_headers(cur_headers, cur_url, next_url)
        if status in {301, 302, 303} and cur_method == "POST":
            hdrs = {k: v for k, v in hdrs.items() if k.lower() not in _BODY_HEADERS}
            return "GET", hdrs, None
        return cur_method, hdrs, cur_body

    async def _follow_redirects(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: Dict[str, str],
        monitor: MonitorDTO,
        *,
        method: str = "GET",
        json_body: Optional[dict[str, Any]] = None,
    ) -> ProbeResult:
        cur_url, cur_headers, cur_method, cur_body = (
            url,
            dict(headers),
            method,
            json_body,
        )
        for hop in range(MAX_REDIRECT_HOPS + 1):
            parsed = urlparse(cur_url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                return ProbeResult(ok=False, details="Недопустимый редирект")
            await resolve_safe_ips(
                parsed.hostname, self.allow_private, force_ipv4=self.force_ipv4
            )
            async with session.request(
                cur_method,
                cur_url,
                headers=cur_headers,
                json=cur_body,
                allow_redirects=False,
            ) as resp:
                loc = resp.headers.get("Location")
                if resp.status in _REDIRECT_CODES and loc:
                    if hop >= MAX_REDIRECT_HOPS:
                        return ProbeResult(
                            ok=False,
                            details=f"Лимит редиректов ({MAX_REDIRECT_HOPS})",
                            status_code=resp.status,
                        )
                    nxt = urljoin(cur_url, loc)
                    cur_method, cur_headers, cur_body = self._prepare_redirect_step(
                        resp.status,
                        cur_url,
                        nxt,
                        cur_method,
                        cur_headers,
                        cur_body,
                    )
                    cur_url = nxt
                    continue
                return await self._evaluate_response(resp, cur_url, monitor)
        return ProbeResult(ok=False, details="Цикл редиректов")

    def _check_body_rules(self, body_text: str, monitor: MonitorDTO) -> Optional[str]:
        if monitor.expected_text and monitor.expected_text not in body_text:
            return f"Текст {monitor.expected_text!r} не найден"
        if monitor.json_contract:
            ok_c, msg_c = validate_json_contract(body_text, monitor.json_contract)
            if not ok_c:
                return msg_c
        return None

    async def _evaluate_response(
        self,
        resp: aiohttp.ClientResponse,
        final_url: str,
        monitor: MonitorDTO,
    ) -> ProbeResult:
        ssl_days: Optional[int] = None
        ssl_error: Optional[str] = None
        # Срок читаем только там, где TLS проверяется: при verify_ssl=False
        # peercert пустой, и «нет срока» было бы вечной ложной аварией.
        must_read_ssl = (
            urlparse(final_url).scheme.lower() == "https"
            and monitor.verify_ssl
            and monitor.ssl_min_days > 0
        )
        if must_read_ssl:
            ssl_days, ssl_error = _extract_peer_cert_days(resp)
        body_text = (await _read_capped_body(resp)).decode("utf-8", errors="replace")
        if resp.status != monitor.expected_status:
            return ProbeResult(
                ok=False,
                details=f"HTTP {resp.status} (ожидался {monitor.expected_status})",
                status_code=resp.status,
                ssl_days_left=ssl_days,
            )
        if must_read_ssl and ssl_days is None:
            return ProbeResult(
                ok=False,
                details=f"Срок SSL недоступен: {ssl_error}",
                status_code=resp.status,
                ssl_days_left=None,
            )
        if ssl_days is not None and ssl_days < monitor.ssl_min_days:
            return ProbeResult(
                ok=False,
                details=f"SSL истекает через {ssl_days} дн.",
                status_code=resp.status,
                ssl_days_left=ssl_days,
            )
        body_err = self._check_body_rules(body_text, monitor)
        if body_err is not None:
            return ProbeResult(
                ok=False,
                details=body_err,
                status_code=resp.status,
                ssl_days_left=ssl_days,
            )
        ssl_note = f" | SSL {ssl_days}d" if ssl_days is not None else ""
        return ProbeResult(
            ok=True,
            details=f"HTTP {resp.status} OK{ssl_note}",
            status_code=resp.status,
            ssl_days_left=ssl_days,
        )

    async def _probe_web3_rpc(self, url: str, monitor: MonitorDTO) -> ProbeResult:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_blockNumber",
            "params": [],
        }
        try:
            headers = decode_headers_map(monitor.headers_encrypted, self.secret_box)
        except Exception as exc:
            return ProbeResult(ok=False, details=f"Ошибка секретов: {exc}")

        connector = aiohttp.TCPConnector(
            resolver=SafeResolver(
                allow_private=self.allow_private, force_ipv4=self.force_ipv4
            ),
            ttl_dns_cache=0,
            ssl=self._build_ssl_param(monitor.verify_ssl),
        )
        timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        try:
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout, trust_env=False
            ) as session:
                async with session.post(
                    url, headers=headers, json=payload, allow_redirects=False
                ) as resp:
                    body = (await _read_capped_body(resp)).decode(
                        "utf-8", errors="replace"
                    )
                    if resp.status != 200:
                        return ProbeResult(
                            ok=False,
                            details=f"RPC HTTP {resp.status}",
                            status_code=resp.status,
                        )
                    data = json.loads(body)
                    if "error" in data or "result" not in data:
                        return ProbeResult(
                            ok=False,
                            details=f"RPC error: {redact_url(str(data.get('error')))}",
                            status_code=resp.status,
                        )
                    return ProbeResult(
                        ok=True,
                        details=f"Web3 RPC OK ({redact_url(str(data['result']))})",
                        status_code=resp.status,
                    )
        except Exception as exc:
            return ProbeResult(
                ok=False,
                details=f"RPC {type(exc).__name__}: {redact_url(str(exc))}",
            )
