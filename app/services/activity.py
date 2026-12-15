"""Activity and admin audit logging."""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..models import ActivityLog, AuditLog, User


def log_activity(db: Session, user: User | None, action: str, detail: str = "", ip: str = "") -> None:
    db.add(ActivityLog(user_id=user.id if user else None, action=action, detail=detail[:2000], ip=ip[:64]))
    db.commit()


def log_audit(
    db: Session,
    actor: User | None,
    action: str,
    target_type: str = "",
    target_id: str = "",
    detail: str = "",
    ip: str = "",
) -> None:
    db.add(
        AuditLog(
            actor_id=actor.id if actor else None,
            action=action,
            target_type=target_type[:32],
            target_id=str(target_id)[:64],
            detail=detail[:2000],
            ip=ip[:64],
        )
    )
    db.commit()
