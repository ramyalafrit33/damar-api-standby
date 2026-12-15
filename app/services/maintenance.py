"""Platform-wide maintenance switch, stored server-side in app_settings."""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import AppSetting

ENABLED_KEY = "maintenance_enabled"
MESSAGE_KEY = "maintenance_message"
DEFAULT_MESSAGE = "المنصة تحت الصيانة حاليًا، جرّب تاني بعد شوية."


def _get(db: Session, key: str) -> str:
    row = db.get(AppSetting, key)
    return row.value if row is not None else ""


def _set(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def is_on(db: Session) -> bool:
    return _get(db, ENABLED_KEY) == "1"


def message(db: Session) -> str:
    return _get(db, MESSAGE_KEY) or DEFAULT_MESSAGE


def state(db: Session) -> dict:
    return {"maintenance": is_on(db), "message": message(db)}


def set_state(db: Session, enabled: bool, text: str | None = None) -> dict:
    _set(db, ENABLED_KEY, "1" if enabled else "0")
    if text is not None:
        _set(db, MESSAGE_KEY, text.strip()[:1000])
    return state(db)


def block(db: Session) -> str | None:
    """The maintenance message when the platform is closed to users, else None."""
    return message(db) if is_on(db) else None
