"""Job tokens and spend receipts: HMAC-SHA256 under a secret that fri-core and the proxy share.

fri-core mints a token per job (`mint`); the proxy verifies it and signs receipts; fri-core verifies
the receipt. The forge holds neither the secret nor a way to forge either.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass


class TokenError(Exception):
    """`reason` is one of: malformed, signature, expired."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Claims:
    job: str
    cap_micros: int
    expires: int


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(secret: bytes, tag: bytes, data: bytes) -> bytes:
    return hmac.new(secret, tag + b"\n" + data, hashlib.sha256).digest()


def mint(secret: bytes, job: str, cap_micros: int, expires: int) -> str:
    body = _b64(json.dumps({"j": job, "c": cap_micros, "e": expires}, sort_keys=True).encode())
    return f"{body}.{_b64(_mac(secret, b'token', body.encode()))}"


def verify(secret: bytes, token: str, now: float | None = None) -> Claims:
    """Raise `TokenError` unless the token is well formed, correctly signed and (when `now` is given) unexpired."""
    body, dot, sig = token.partition(".")
    try:
        if not dot or not hmac.compare_digest(_unb64(sig), _mac(secret, b"token", body.encode())):
            raise TokenError("signature" if dot else "malformed")
        raw = json.loads(_unb64(body))
        claims = Claims(raw["j"], raw["c"], raw["e"])
    except TokenError:
        raise
    except (ValueError, KeyError, TypeError):
        raise TokenError("malformed") from None
    if not (isinstance(claims.job, str) and type(claims.cap_micros) is int and type(claims.expires) is int):
        raise TokenError("malformed")
    if now is not None and now >= claims.expires:
        raise TokenError("expired")
    return claims


def _canonical(receipt: dict) -> bytes:
    return json.dumps({k: v for k, v in receipt.items() if k != "sig"}, sort_keys=True,
                      separators=(",", ":")).encode()


def sign_receipt(secret: bytes, receipt: dict) -> dict:
    return {**receipt, "sig": _mac(secret, b"receipt", _canonical(receipt)).hex()}


def verify_receipt(secret: bytes, receipt: dict) -> bool:
    sig = receipt.get("sig")
    return isinstance(sig, str) and hmac.compare_digest(
        sig, _mac(secret, b"receipt", _canonical(receipt)).hex())
