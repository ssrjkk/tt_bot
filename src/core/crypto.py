import base64
import json
import os
import re
from typing import Dict, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9\-]{1,64}$")
_FORBIDDEN_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
}


def generate_master_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def _decode_key(raw_key: str) -> bytes:
    padded = raw_key.strip()
    if not padded:
        raise ValueError("Пустой ключ шифрования")
    key = base64.urlsafe_b64decode(padded.encode("ascii"))
    if len(key) != 32:
        raise ValueError("Ключ AES-256-GCM должен быть длиной ровно 32 байта")
    return key


def parse_key_ring(spec: str) -> tuple[str, Dict[str, bytes]]:
    entries = [part.strip() for part in spec.split(",") if part.strip()]
    if not entries:
        raise ValueError("ENCRYPTION_KEYS не задан")
    ring: Dict[str, bytes] = {}
    primary_kid = ""
    for idx, entry in enumerate(entries):
        if ":" in entry:
            kid, raw = entry.split(":", 1)
            kid = kid.strip()
        else:
            kid, raw = f"k{idx + 1}", entry
        if not kid or not re.match(r"^[A-Za-z0-9_\-]{1,32}$", kid):
            raise ValueError(f"Некорректный kid: {kid!r}")
        ring[kid] = _decode_key(raw)
        if not primary_kid:
            primary_kid = kid
    return primary_kid, ring


class SecretBox:
    """AES-256-GCM key ring supporting seamless key rotation via kid."""

    def __init__(self, keys_spec: str) -> None:
        primary_kid, ring = parse_key_ring(keys_spec)
        self.primary_kid = primary_kid
        self._ring = ring

    def encrypt(self, plaintext: str) -> str:
        nonce = os.urandom(12)
        aes = AESGCM(self._ring[self.primary_kid])
        aad = self.primary_kid.encode("utf-8")
        ct = aes.encrypt(nonce, plaintext.encode("utf-8"), aad)
        blob = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"enc:v2:{self.primary_kid}:{blob}"

    def decrypt(self, token: str) -> str:
        parts = token.split(":", 3)
        if len(parts) != 4 or parts[0] != "enc" or parts[1] != "v2":
            raise ValueError("Неподдерживаемый формат секрета")
        kid, blob = parts[2], parts[3]
        key = self._ring.get(kid)
        if key is None:
            raise KeyError(f"Не найден ключ kid={kid}")
        raw = base64.urlsafe_b64decode(blob.encode("ascii"))
        if len(raw) < 28:
            raise ValueError("Повреждённый шифртекст")
        nonce, ct = raw[:12], raw[12:]
        aes = AESGCM(key)
        pt = aes.decrypt(nonce, ct, kid.encode("utf-8"))
        return pt.decode("utf-8")

    def needs_rotation(self, token: str) -> bool:
        if not token:
            return False
        parts = token.split(":", 3)
        return len(parts) == 4 and parts[2] != self.primary_kid

    def reencrypt(self, token: str) -> str:
        return self.encrypt(self.decrypt(token))


def validate_header_name(name: str) -> str:
    cleaned = name.strip()
    if not _HEADER_NAME_RE.match(cleaned):
        raise ValueError("Имя заголовка должно состоять из [A-Za-z0-9-]")
    if cleaned.lower() in _FORBIDDEN_HEADERS:
        raise ValueError(f"Запрещённый hop-by-hop заголовок: {cleaned}")
    return cleaned


def validate_header_value(value: str) -> str:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError("Запрещённые управляющие символы в значении")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 2048:
        raise ValueError("Значение заголовка должно быть 1..2048 символов")
    return cleaned


def decode_headers_map(
    encrypted: str, secret_box: Optional[SecretBox]
) -> Dict[str, str]:
    if not encrypted:
        return {}
    if secret_box is None:
        raise RuntimeError("ENCRYPTION_KEYS требуется для расшифровки")
    data = json.loads(secret_box.decrypt(encrypted))
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


def encode_headers_map(headers: Dict[str, str], secret_box: SecretBox) -> str:
    if not headers:
        return ""
    return secret_box.encrypt(json.dumps(headers, ensure_ascii=False))
