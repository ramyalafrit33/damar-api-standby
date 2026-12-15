"""Password hashing and JWT helpers."""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from .config import get_settings

settings = get_settings()
_hasher = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except (InvalidHashError, ValueError):
        return True


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_token(subject: str, token_type: str, expires_delta: timedelta, extra: dict | None = None) -> tuple[str, str, datetime]:
    """Return (encoded_jwt, jti, expires_at_utc_naive)."""
    jti = uuid.uuid4().hex
    expires_at = _now() + expires_delta
    payload = {
        "sub": subject,
        "type": token_type,
        "jti": jti,
        "iat": int(_now().timestamp()),
        "exp": int(expires_at.timestamp()),
        "iss": "damar-bot-hosting",
    }
    if extra:
        payload.update(extra)
    token = jwt.encode(payload, settings.secret(), algorithm=settings.jwt_algorithm)
    return token, jti, expires_at.replace(tzinfo=None)


def create_access_token(user_id: str, role: str) -> tuple[str, str, datetime]:
    return create_token(
        user_id,
        "access",
        timedelta(minutes=settings.access_token_minutes),
        {"role": role},
    )


def create_refresh_token(user_id: str) -> tuple[str, str, datetime]:
    return create_token(user_id, "refresh", timedelta(days=settings.refresh_token_days))


def decode_token(token: str, expected_type: str | None = None) -> dict:
    payload = jwt.decode(
        token,
        settings.secret(),
        algorithms=[settings.jwt_algorithm],
        issuer="damar-bot-hosting",
    )
    if expected_type and payload.get("type") != expected_type:
        raise jwt.InvalidTokenError("wrong token type")
    return payload


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)
