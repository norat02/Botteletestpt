"""Mã hóa trường bằng AES-256-GCM; chỉ DatabaseService và script migrate dùng module này."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_VERSION = "v1"
NONCE_BYTES = 12

# collection -> {field path: kind}. Path có "[]." là trường trong từng phần tử list.
ENCRYPTED_FIELDS: dict[str, dict[str, str]] = {
    "users": {"username": "text", "first_name": "text"},
    "groups": {"group_name": "text"},
    "verification": {"username": "text", "group_name": "text"},
    "group_settings": {"rules_text": "text", "welcome_text": "text"},
    "moderation_logs": {"reason": "text", "details": "json"},
    "kickban_history": {"reason": "text", "target_name": "text", "actor_name": "text", "details": "json"},
    "whitelist": {"reason": "text"},
    "warnings": {"warning_history[].reason": "text"},
    "member_reports": {
        "group_name": "text", "reporter_name": "text", "target_name": "text",
        "reason": "text", "snippet": "text", "handler_name": "text", "result": "text",
    },
    "global_bans": {"name": "text", "username": "text", "reason": "text"},
    "kick_recovery": {"reason": "text"},
    "cultivation": {"first_name": "text", "username": "text"},
    "send_library": {"name": "text", "data": "json"},
}


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(f"{KEY_VERSION}:")


class FieldCrypto:
    """AES-256-GCM với nonce ngẫu nhiên 12 byte; AAD = collection.tên_trường."""

    def __init__(self, key_b64: str | None) -> None:
        raw = (key_b64 or "").strip()
        if not raw:
            raise ValueError("Thiếu DATA_ENCRYPTION_KEY (32 byte, base64).")
        try:
            self._key = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("DATA_ENCRYPTION_KEY không hợp lệ: cần 32 byte mã base64.") from exc
        if len(self._key) != 32:
            raise ValueError("DATA_ENCRYPTION_KEY không hợp lệ: cần 32 byte mã base64.")
        self._aes = AESGCM(self._key)
        # Khóa riêng cho chỉ mục tìm theo username, không dùng chung khóa mã hóa.
        self._hmac_key = hmac.new(self._key, b"username-index-key", hashlib.sha256).digest()
        self._hmac_name_key_key = hmac.new(self._key, b"library-name-key", hashlib.sha256).digest()

    @staticmethod
    def _aad(collection: str, field: str) -> bytes:
        return f"{collection}.{field}".encode("utf-8")

    def encrypt(self, collection: str, field: str, kind: str, value: Any) -> Any:
        if value is None or is_encrypted(value):
            return value
        if kind == "json":
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        else:
            raw = str(value).encode("utf-8")
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._aes.encrypt(nonce, raw, self._aad(collection, field))
        return f"{KEY_VERSION}:" + base64.b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, collection: str, field: str, kind: str, value: Any) -> Any:
        if value is None or not is_encrypted(value):
            return value
        try:
            blob = base64.b64decode(value.split(":", 1)[1], validate=True)
            if len(blob) <= NONCE_BYTES:
                raise ValueError("ciphertext quá ngắn")
            raw = self._aes.decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], self._aad(collection, field))
        except (InvalidTag, binascii.Error, ValueError) as exc:
            raise ValueError(
                f"Không giải mã được {collection}.{field}: sai khóa hoặc dữ liệu bị sửa."
            ) from exc
        text = raw.decode("utf-8")
        return json.loads(text) if kind == "json" else text

    def username_hash(self, username: str | None) -> str | None:
        if not username:
            return None
        return hmac.new(self._hmac_key, username.strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()

    def library_name_key(self, name: str) -> str:
        return hmac.new(self._hmac_name_key_key, name.strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()
