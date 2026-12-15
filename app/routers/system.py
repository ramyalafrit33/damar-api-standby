"""Public platform state, app releases and the user's own notifications."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user
from ..models import AppRelease, Notification, NotificationRecipient, User, utcnow
from ..services import maintenance, releases

router = APIRouter(prefix="/api/v1", tags=["system"])

# Served at /releases/... (no prefix, no auth) so the app can download it directly.
public_router = APIRouter(tags=["releases"])


@public_router.get("/releases/{platform}/{filename}")
def download_release(platform: str, filename: str):
    from fastapi.responses import FileResponse

    path = releases.release_file(platform, filename)
    if path is None:
        raise HTTPException(status_code=404, detail="release not found")
    return FileResponse(path, media_type=releases.CONTENT_TYPE, filename=filename)


@router.get("/system/status")
def system_status(db: Session = Depends(get_db)) -> dict:
    """Public: the user app polls this so maintenance shows even before sign-in."""
    return maintenance.state(db)


@router.get("/system/capacity")
def system_capacity(user: User = Depends(get_current_user)) -> dict:
    """Admin view: what the runner pool can hold, and what the bots use right now."""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="admins only")
    from ..services import placement

    hosts = placement.pool()
    return placement.capacity(hosts)


@router.get("/system/version")
def latest_version(
    platform: str = Query(default="user", pattern="^(user|admin)$"),
    current: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """The newest published build for this platform, or update_available=false."""
    release = db.scalar(
        select(AppRelease)
        .where(AppRelease.platform == platform, AppRelease.is_active.is_(True))
        .order_by(AppRelease.version_code.desc())
        .limit(1)
    )
    if release is None or release.version_code <= current:
        return {"update_available": False}
    return {
        "update_available": True,
        "version_code": release.version_code,
        "version_name": release.version_name,
        "notes": release.notes,
        "url": release.url,
        "sha256": release.sha256,
    }


@router.get("/notifications")
def my_notifications(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=200),
) -> list[dict]:
    rows = db.execute(
        select(Notification, NotificationRecipient)
        .join(NotificationRecipient, NotificationRecipient.notification_id == Notification.id)
        .where(NotificationRecipient.user_id == user.id)
        .order_by(Notification.created_at.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": note.id,
            "title": note.title,
            "body": note.body,
            "created_at": note.created_at.isoformat(),
            "seen": recipient.seen_at is not None,
        }
        for note, recipient in rows
    ]


@router.get("/notifications/unread-count")
def unread_count(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    unread = db.scalar(
        select(func.count(NotificationRecipient.id)).where(
            NotificationRecipient.user_id == user.id,
            NotificationRecipient.seen_at.is_(None),
        )
    )
    return {"unread": int(unread or 0)}


def _mark_seen(db: Session, user: User, notification_id: str | None = None) -> int:
    query = select(NotificationRecipient).where(
        NotificationRecipient.user_id == user.id,
        NotificationRecipient.seen_at.is_(None),
    )
    if notification_id is not None:
        query = query.where(NotificationRecipient.notification_id == notification_id)
    rows = list(db.scalars(query).all())
    now = utcnow()
    for row in rows:
        row.seen_at = now
    db.commit()
    return len(rows)


@router.post("/notifications/{notification_id}/seen")
def mark_seen(notification_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    exists = db.scalar(
        select(NotificationRecipient.id).where(
            NotificationRecipient.user_id == user.id,
            NotificationRecipient.notification_id == notification_id,
        )
    )
    if exists is None:
        raise HTTPException(status_code=404, detail="notification not found")
    return {"marked": _mark_seen(db, user, notification_id)}


@router.post("/notifications/seen-all")
def mark_all_seen(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    return {"marked": _mark_seen(db, user, None)}
