import hashlib
import hmac
import secrets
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
