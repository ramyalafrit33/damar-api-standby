"""Password hashing and JWT helpers."""
from __future__ import annotations

import hashlib
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from .config import get_settings

settings = get_settings()
# argon2id allocates memory_cost KiB for the whole duration of every hash. At 64 MiB a
# single login cost more than a quarter of this box's 256 MB, and two concurrent logins
# were enough to push the container over its cgroup limit. 19456 KiB (19 MiB) is the
# OWASP floor for argon2id; time_cost 3 keeps the work factor where it was.
_hasher = PasswordHasher(time_cost=3, memory_cost=19456, parallelism=2)

# One hash at a time. Even at 19 MiB a burst of logins stacks allocations, and a
# per-minute rate limit cannot prevent that - it bounds how many, not how many at once.
_HASH_GATE = threading.Semaphore(1)


def _release_memory() -> None:
    """Give the 19 MiB back to the kernel. glibc keeps a freed block of this size in the
    thread's arena, so without this every thread that ever hashes adds ~19 MiB of RSS
    that never comes down on a box with a 256 MB cap."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001
        pass


def hash_password(password: str) -> str:
    with _HASH_GATE:
        try:
            return _hasher.hash(password)
        finally:
            _release_memory()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        with _HASH_GATE:
            try:
                return _hasher.verify(password_hash, password)
            finally:
                _release_memory()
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
