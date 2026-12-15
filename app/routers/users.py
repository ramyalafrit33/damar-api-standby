"""Profile and activity endpoints."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import client_ip, get_current_user
from ..models import (
    ActivityLog,
    Bot,
    NotificationRecipient,
    PasswordResetToken,
    RefreshToken,
    Subscription,
    TrialAttempt,
    User,
)
from ..schemas import ActivityOut, DeleteAccountRequest, UserOut, UserUpdate
from ..security import verify_password
from ..services import google_auth
from ..services.activity import log_activity

router = APIRouter(prefix="/api/v1/users", tags=["users"])
settings = get_settings()

ALLOWED_AVATAR_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
MAX_AVATAR_BYTES = 2 * 1024 * 1024


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)) -> User:
    return user


@router.patch("/me", response_model=UserOut)
@router.put("/me", response_model=UserOut)
def update_me(
    payload: UserUpdate,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    if payload.username and payload.username != user.username:
        taken = db.scalar(select(User).where(User.username == payload.username, User.id != user.id))
        if taken is not None:
            raise HTTPException(status_code=409, detail="username already taken")
        user.username = payload.username
    if payload.display_name is not None:
        user.display_name = payload.display_name.strip()
    db.commit()
    db.refresh(user)
    log_activity(db, user, "profile.updated", "", client_ip(request))
    return user


@router.post("/me/avatar", response_model=UserOut)
async def upload_avatar(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    suffix = ALLOWED_AVATAR_TYPES.get(file.content_type or "")
    if suffix is None:
        raise HTTPException(status_code=400, detail="avatar must be png, jpeg or webp")
    data = await file.read(MAX_AVATAR_BYTES + 1)
    if len(data) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=400, detail="avatar must be 2 MB or smaller")
    folder = settings.data_dir / "avatars"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{user.id}{suffix}"
    target.write_bytes(data)
    user.avatar_path = str(target.relative_to(settings.data_dir))
    db.commit()
    db.refresh(user)
    log_activity(db, user, "profile.avatar", "", client_ip(request))
    return user


@router.get("/me/activity", response_model=list[ActivityOut])
def my_activity(
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ActivityLog]:
    limit = max(1, min(limit, 200))
    return list(
        db.scalars(
            select(ActivityLog).where(ActivityLog.user_id == user.id).order_by(ActivityLog.id.desc()).limit(limit)
        ).all()
    )


@router.delete("/me")
@router.post("/me/delete")
def delete_account(
    payload: DeleteAccountRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Delete the account for real: bots, their files, their logs and the trial record."""
    if user.password_hash:
        if not payload.password or not verify_password(payload.password, user.password_hash):
            raise HTTPException(status_code=401, detail="كلمة المرور غير صحيحة")
    else:
        if not payload.google_id_token:
            raise HTTPException(status_code=400, detail="أعد تسجيل الدخول بجوجل للتأكيد")
        try:
            info = google_auth.verify_id_token(payload.google_id_token)
        except google_auth.GoogleTokenError:
            raise HTTPException(status_code=401, detail="تعذّر التحقق من حساب جوجل")
        if not user.google_sub or info.get("sub") != user.google_sub:
            raise HTTPException(status_code=401, detail="حساب جوجل مختلف عن صاحب الحساب")

    from ..main import runtime_manager

    bots = list(db.scalars(select(Bot).where(Bot.user_id == user.id)).all())
    for bot in bots:
        try:
            runtime_manager.remove(bot.id)  # stops the process and deletes the bot directory
        except Exception:  # noqa: BLE001 - deletion must finish even if the runtime is gone
            pass

    removed_bots = len(bots)
    user_id = user.id
    db.query(TrialAttempt).filter(TrialAttempt.user_id == user_id).delete(synchronize_session=False)
    db.query(NotificationRecipient).filter(NotificationRecipient.user_id == user_id).delete(synchronize_session=False)
    db.query(RefreshToken).filter(RefreshToken.user_id == user_id).delete(synchronize_session=False)
    db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user_id).delete(synchronize_session=False)
    db.query(Subscription).filter(Subscription.user_id == user_id).delete(synchronize_session=False)
    db.query(Bot).filter(Bot.user_id == user.id).delete(synchronize_session=False)
    db.query(ActivityLog).filter(ActivityLog.user_id == user_id).delete(synchronize_session=False)
    db.delete(user)
    db.commit()
    return {"deleted": True, "bots_removed": removed_bots}
