"""Telegram sign-in for the admin dashboard: one-time codes bound to an admin account.

The bot proves it is the bot with a shared secret, then binds a code to the Telegram id
it saw. A code only ever resolves to an account that already exists, already has the
admin role, and already has that Telegram id linked - nothing is created or upgraded.
"""
from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import TelegramLoginCode, User, utcnow

# Unambiguous alphabet: no O/0, I/1, so a code read off a phone screen is typeable.
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8

DENIED = "الكود غلط أو انتهت صلاحيته، أو حساب تليجرام ده مش أدمن."
BOT_NOT_CONFIGURED = "دخول تليجرام مش مُهيّأ على السيرفر بعد."


def _normalise(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def _generate(db: Session) -> str:
    for _ in range(20):
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
        if db.scalar(select(TelegramLoginCode.id).where(TelegramLoginCode.code == code)) is None:
            return code
    raise RuntimeError("could not allocate a unique telegram code")


def create_code(db: Session) -> tuple[TelegramLoginCode, int]:
    settings = get_settings()
    minutes = max(1, settings.telegram_code_minutes)
    row = TelegramLoginCode(
        code=_generate(db),
        expires_at=utcnow() + timedelta(minutes=minutes),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, minutes * 60


def _active(db: Session, code: str) -> TelegramLoginCode | None:
    row = db.scalar(select(TelegramLoginCode).where(TelegramLoginCode.code == _normalise(code)))
    if row is None:
        return None
    if row.consumed_at is not None or row.expires_at <= utcnow():
        return None
    return row


def confirm(db: Session, code: str, telegram_id: str) -> TelegramLoginCode | None:
    """Bind the code to that Telegram account when it belongs to an existing admin."""
    row = _active(db, code)
    if row is None:
        return None
    telegram_id = str(telegram_id or "").strip()
    if not telegram_id:
        return None
    user = db.scalar(select(User).where(User.telegram_id == telegram_id))
    if user is None or user.role != "admin" or user.is_banned or not user.is_active:
        # Same generic outcome for "unknown id" and "not an admin": nothing is revealed.
        row.status = "refused"
        row.telegram_id = telegram_id
        db.commit()
        return None
    row.status = "confirmed"
    row.telegram_id = telegram_id
    row.user_id = user.id
    db.commit()
    db.refresh(row)
    return row


def poll(db: Session, code: str) -> tuple[str, User | None]:
    """Return (status, user). Tokens are issued by the caller, once."""
    row = db.scalar(select(TelegramLoginCode).where(TelegramLoginCode.code == _normalise(code)))
    if row is None:
        return "denied", None
    if row.consumed_at is not None:
        return "used", None
    if row.expires_at <= utcnow():
        return "expired", None
    if row.status == "refused":
        return "denied", None
    if row.status != "confirmed" or not row.user_id:
        return "pending", None
    user = db.get(User, row.user_id)
    if user is None or user.role != "admin" or user.is_banned or not user.is_active:
        return "denied", None
    row.consumed_at = utcnow()
    db.commit()
    return "confirmed", user


def bind(db: Session, user: User, telegram_id: str) -> User:
    """Link a Telegram id to this admin account permanently (one tap later)."""
    value = str(telegram_id or "").strip()
    if not value.isdigit() or not (5 <= len(value) <= 20):
        raise ValueError("telegram id must be digits")
    other = db.scalar(select(User).where(User.telegram_id == value, User.id != user.id))
    if other is not None:
        raise PermissionError("رقم تليجرام ده مربوط بحساب تاني.")
    user.telegram_id = value
    db.commit()
    db.refresh(user)
    return user
