import asyncio
import ipaddress
import re
import socket
from typing import Any, List
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

from aiohttp.resolver import DefaultResolver

ALLOWED_SCHEMES = {"http", "https", "tcp", "rpc"}
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_SIX_TO_FOUR_V4 = ipaddress.ip_network("192.88.99.0/24")
_SIX_TO_FOUR_V6 = ipaddress.ip_network("2002::/16")
_TEREDO_V6 = ipaddress.ip_network("2001::/32")
_BENCHMARK_V4 = ipaddress.ip_network("198.18.0.0/15")

_SENSITIVE_QUERY_KEYS = {
    "key",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "auth",
    "secret",
    "password",
    "pass",
    "sig",
    "signature",
    "jwt",
}
_SECRET_SEGMENT_RE = re.compile(r"^([A-Za-z0-9_\-]{20,})([^A-Za-z0-9_\-]*)$")
_JWT_SEGMENT_RE = re.compile(
    r"^[A-Za-z0-9_-]{4,}={0,2}\.[A-Za-z0-9_-]{4,}={0,2}\.[A-Za-z0-9_-]*={0,2}$"
)
_ENCODED_SECRET_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_~./+\-=]{20,}$")
_URL_RE = re.compile(r"(?i)\b(?:https?|tcp|rpc)://[^\s<>\"']+")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def normalize_endpoint(raw: str) -> str:
    endpoint = raw.strip()
    if not endpoint or any(ch.isspace() for ch in endpoint):
        raise ValueError("Некорректный адрес эндпоинта")
    if "://" not in endpoint:
        return f"https://{endpoint}"
    return endpoint


def _is_special_network(ip: Any) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in (_CGNAT_NET, _SIX_TO_FOUR_V4, _BENCHMARK_V4))
    return ip in _SIX_TO_FOUR_V6 or ip in _TEREDO_V6


def is_blocked_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if _is_special_network(ip):
        return True
    return any(
        (
            ip.is_private,
            ip.is_loopback,
            ip.is_link_local,
            ip.is_multicast,
            ip.is_reserved,
            ip.is_unspecified,
            getattr(ip, "is_site_local", False),
        )
    )


def _prefer_ipv4(ips: List[str], force_ipv4: bool) -> List[str]:
    v4 = [ip for ip in ips if ":" not in ip]
    if force_ipv4:
        return v4
    v6 = [ip for ip in ips if ":" in ip]
    return v4 + v6


async def resolve_safe_ips(
    host: str, allow_private: bool, *, force_ipv4: bool = False
) -> List[str]:
    loop = asyncio.get_running_loop()
    family = socket.AF_INET if force_ipv4 else socket.AF_UNSPEC
    infos = await loop.getaddrinfo(host, None, family=family, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"DNS не вернул адресов для {host}")

    ips: List[str] = []
    for info in infos:
        ip_str = info[4][0]
        if not allow_private and is_blocked_ip(ip_str):
            raise PermissionError(
                f"Доступ к приватному/локальному адресу {ip_str} "
                "запрещён (SSRF guard)"
            )
        if ip_str not in ips:
            ips.append(ip_str)

    ordered = _prefer_ipv4(ips, force_ipv4=force_ipv4)
    if not ordered:
        raise ValueError(f"Нет подходящих IP-адресов для {host}")
    return ordered


class SafeResolver(DefaultResolver):
    """Anti-rebinding DNS resolver enforcing SSRF policy on connect."""

    def __init__(self, allow_private: bool = False, force_ipv4: bool = False) -> None:
        super().__init__()
        self._allow_private = allow_private
        self._force_ipv4 = force_ipv4

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> List[dict[str, Any]]:
        target_family = socket.AF_INET if self._force_ipv4 else family
        records = await super().resolve(host, port=port, family=target_family)
        if not records:
            raise ValueError(f"DNS не вернул адресов для {host}")
        if not self._allow_private:
            for rec in records:
                addr = str(rec.get("host", ""))
                if is_blocked_ip(addr):
                    raise PermissionError(
                        f"Доступ к приватному/локальному адресу {addr} "
                        "запрещён (SSRF guard)"
                    )
        return records


def _redact_path(path: str) -> str:
    if not path:
        return path
    parts = path.split("/")
    redacted = []
    for seg in parts:
        match = _SECRET_SEGMENT_RE.fullmatch(seg)
        decoded = unquote(seg)
        if match:
            redacted.append(f"***{match.group(2)}")
        elif _JWT_SEGMENT_RE.fullmatch(decoded) or (
            "%" in seg and _ENCODED_SECRET_SEGMENT_RE.fullmatch(decoded)
        ):
            redacted.append("***")
        else:
            redacted.append(seg)
    return "/".join(redacted)


def _redact_query(query: str) -> str:
    if not query:
        return ""
    pairs = parse_qsl(query, keep_blank_values=True)
    redacted = [
        (k, "***") if k.lower() in _SENSITIVE_QUERY_KEYS or len(v) >= 24 else (k, v)
        for k, v in pairs
    ]
    return urlencode(redacted)


def _redact_single_url(raw: str) -> str:
    parsed = urlparse(raw)
    netloc = parsed.netloc
    if "@" in netloc:
        netloc = f"***@{netloc.rsplit('@', 1)[1]}"
    params = _redact_query(parsed.params.replace(";", "&")).replace("&", ";")
    return urlunparse(
        (
            parsed.scheme,
            netloc,
            _redact_path(parsed.path),
            params,
            _redact_query(parsed.query),
            "",
        )
    )


def redact_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return raw
    if re.match(r"(?i)^(?:https?|tcp|rpc)://", raw) and not any(
        ch.isspace() for ch in raw
    ):
        return _redact_single_url(raw)
    if _URL_RE.search(raw):
        return _URL_RE.sub(lambda match: _redact_single_url(match.group(0)), raw)
    return raw


def sanitize_csv_cell(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value
