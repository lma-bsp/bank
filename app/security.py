import base64
import hashlib
import hmac
import secrets
import struct
import time


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sign_body(secret: str, body: bytes, timestamp: str) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, timestamp: str, signature: str, *, skew=300) -> bool:
    try:
        if abs(time.time() - int(timestamp)) > skew:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign_body(secret, body, timestamp), signature)


# --- TOTP (RFC 6238, SHA1, 6 digits, 30s) -------------------------------------------------


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[off : off + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def totp_now(secret: str, at: float | None = None) -> str:
    return _hotp(secret, int((at if at is not None else time.time()) // 30))


def totp_verify(secret: str, code: str, at: float | None = None, window: int = 1) -> bool:
    t = int((at if at is not None else time.time()) // 30)
    code = code.strip()
    return any(hmac.compare_digest(_hotp(secret, t + d), code) for d in range(-window, window + 1))


def totp_uri(secret: str, account: str, issuer: str = "Bank") -> str:
    return f"otpauth://totp/{issuer}:{account}?secret={secret}&issuer={issuer}"
