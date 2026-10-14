"""Token encryption (AES-256-GCM) and log redaction.

Ciphertext layout: b"v1" | key_id (1 byte) | 12-byte nonce | ciphertext+tag.
The associated data binds a ciphertext to its purpose, so a token blob cannot
be swapped into a different column/record type without failing authentication.
"""
import base64
import logging
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FORMAT = b"v1"
KEY_ID = 1
TOKEN_AAD = b"insta_web:meta_connection:access_token"


class CryptoError(RuntimeError):
    pass


def generate_key() -> str:
    """For the user to run locally once; never called automatically."""
    return base64.urlsafe_b64encode(AESGCM.generate_key(bit_length=256)).decode()


class TokenCipher:
    def __init__(self, key_b64: str):
        if not key_b64:
            raise CryptoError("TOKEN_ENCRYPTION_KEY is not set")
        try:
            key = base64.urlsafe_b64decode(key_b64.encode())
        except (ValueError, TypeError):
            raise CryptoError("TOKEN_ENCRYPTION_KEY is not valid base64") from None
        if len(key) != 32:
            raise CryptoError("TOKEN_ENCRYPTION_KEY must decode to 32 bytes (AES-256)")
        self._aes = AESGCM(key)

    def encrypt(self, plaintext: str, aad: bytes = TOKEN_AAD) -> bytes:
        nonce = os.urandom(12)
        return FORMAT + bytes([KEY_ID]) + nonce + self._aes.encrypt(nonce, plaintext.encode(), aad)

    def decrypt(self, blob: bytes, aad: bytes = TOKEN_AAD) -> str:
        if not blob or blob[:2] != FORMAT or len(blob) < 2 + 1 + 12 + 16:
            raise CryptoError("Unrecognised token ciphertext format")
        if blob[2] != KEY_ID:
            raise CryptoError(f"Unknown encryption key id {blob[2]}")
        nonce, ct = blob[3:15], blob[15:]
        try:
            return self._aes.decrypt(nonce, ct, aad).decode()
        except InvalidTag:
            raise CryptoError("Token ciphertext failed authentication (wrong key or tampered)") from None


# Long opaque tokens (Meta tokens start with EA.. / IG..) and token-bearing query params.
_PATTERNS = [
    re.compile(r"(access_token|client_secret|fb_exchange_token|code)=([^&\s\"']+)", re.I),
    re.compile(r"\b(EA[A-Za-z0-9]{20,}|IG[A-Za-z0-9]{20,})\b"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{10,}", re.I),
]


def redact(text: str) -> str:
    text = _PATTERNS[0].sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    text = _PATTERNS[1].sub("[REDACTED]", text)
    return _PATTERNS[2].sub(lambda m: f"{m.group(1)}[REDACTED]", text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Redact msg and each string arg in place, keeping the args structure:
        # some formatters (e.g. uvicorn's access log) unpack record.args.
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: redact(v) if isinstance(v, str) else v for k, v in record.args.items()}
        return True


def install_log_redaction() -> None:
    f = RedactingFilter()
    for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "insta_web"):
        logger = logging.getLogger(name)
        if not any(isinstance(x, RedactingFilter) for x in logger.filters):
            logger.addFilter(f)
        for h in logger.handlers:
            if not any(isinstance(x, RedactingFilter) for x in h.filters):
                h.addFilter(f)
