"""Admin API: platform stats, user and bot management, plans, codes, audit log."""
from __future__ import annotations

import secrets
import shutil
from datetime import timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import client_ip, require_admin
from ..models import (
    ActivationCode,
    AppRelease,
    Notification,
    NotificationRecipient,
    TrialAttempt,
    AuditLog,
    Bot,
    BotStatus,
    Plan,
    Subscription,
    User,
    utcnow,
)
from ..schemas import (
    ActivationCodeCreate,
    ActivationCodeOut,
    AdminStats,
    AdminSubscriptionGrant,
    AdminUserOut,
    AuditLogOut,
    BanRequest,
    BotOut,
    PlanCreate,
    PlanOut,
    PlanUpdate,
    UserOut,
)
from ..services import accounts, maintenance, telegram_login, releases
from ..services.activity import log_audit

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
settings = get_settings()


def _manager():
    from ..main import runtime_manager

    return runtime_manager


def _plan_or_404(db: Session, code: str) -> Plan:
    plan = accounts.get_plan(db, code)
    if plan is None:
        raise HTTPException(status_code=404, detail="plan not found")
    return plan


@router.get("/stats", response_model=AdminStats)
def stats(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> AdminStats:
    day_ago = utcnow() - timedelta(hours=24)
    disk = shutil.disk_usage(str(settings.data_dir))
    bots_total = db.scalar(select(func.count()).select_from(Bot).where(Bot.status != BotStatus.DELETED)) or 0
    by_status = dict(
        db.execute(
            select(Bot.status, func.count()).where(Bot.status != BotStatus.DELETED).group_by(Bot.status)
        ).all()
    )
    subs_active = db.scalar(select(func.count()).select_from(Subscription).where(Subscription.status == "active")) or 0
    subs_expired = db.scalar(select(func.count()).select_from(Subscription).where(Subscription.status == "expired")) or 0
    trial_plan = accounts.get_plan(db, "trial")
    trials_active = 0
    trials_expired = 0
    if trial_plan is not None:
        now = utcnow()
        trials_active = (
            db.scalar(
                select(func.count())
                .select_from(Subscription)
                .where(
                    Subscription.plan_id == trial_plan.id,
                    Subscription.status == "active",
                    (Subscription.ends_at.is_(None)) | (Subscription.ends_at > now),
                )
            )
            or 0
        )
        trials_expired = (
            db.scalar(
                select(func.count())
                .select_from(Subscription)
                .where(Subscription.plan_id == trial_plan.id, Subscription.status == "expired")
            )
            or 0
        )
    storage_total = db.scalar(select(func.coalesce(func.sum(Bot.storage_bytes), 0))) or 0
    manager = _manager()
    return AdminStats(
        users_total=db.scalar(select(func.count()).select_from(User)) or 0,
        users_active_24h=db.scalar(
            select(func.count()).select_from(User).where(User.last_login_at >= day_ago)
        )
        or 0,
        users_banned=db.scalar(select(func.count()).select_from(User).where(User.is_banned.is_(True))) or 0,
        bots_total=bots_total,
        bots_running=by_status.get(BotStatus.RUNNING, 0),
        bots_stopped=by_status.get(BotStatus.STOPPED, 0) + by_status.get(BotStatus.DRAFT, 0),
        bots_error=by_status.get(BotStatus.ERROR, 0),
        subscriptions_active=subs_active,
        subscriptions_expired=subs_expired,
        trials_active=trials_active,
        trials_expired=trials_expired,
        storage_bytes_total=int(storage_total),
        runtime=manager.runner.name,
        host={
            "disk_total_mb": round(disk.total / (1024 * 1024), 1),
            "disk_free_mb": round(disk.free / (1024 * 1024), 1),
            "disk_used_mb": round(disk.used / (1024 * 1024), 1),
        },
    )


@router.get("/users", response_model=list[AdminUserOut])
def list_users(
    q: str = "",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[AdminUserOut]:
    query = select(User).order_by(User.created_at.desc())
    if q:
        like = f"%{q.lower()}%"
        query = query.where(
            or_(func.lower(User.email).like(like), func.lower(User.username).like(like), func.lower(User.display_name).like(like))
        )
    users = db.scalars(query.offset(offset).limit(limit)).all()
    out: list[AdminUserOut] = []
    for user in users:
        sub = accounts.active_subscription(db, user.id)
        plan = db.get(Plan, sub.plan_id) if sub else None
        bots_count = db.scalar(
            select(func.count()).select_from(Bot).where(Bot.user_id == user.id, Bot.status != BotStatus.DELETED)
        ) or 0
        item = AdminUserOut.model_validate(user)
        item.plan_code = plan.code if plan else None
        item.bots_count = bots_count
        item.subscription_ends_at = sub.ends_at if sub else None
        out.append(item)
    return out


@router.get("/users/{user_id}", response_model=AdminUserOut)
def get_user(user_id: str, admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> AdminUserOut:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    sub = accounts.active_subscription(db, user.id)
    plan = db.get(Plan, sub.plan_id) if sub else None
    item = AdminUserOut.model_validate(user)
    item.plan_code = plan.code if plan else None
    item.bots_count = db.scalar(
        select(func.count()).select_from(Bot).where(Bot.user_id == user.id, Bot.status != BotStatus.DELETED)
    ) or 0
    item.subscription_ends_at = sub.ends_at if sub else None
    return item


@router.post("/users/{user_id}/ban", response_model=UserOut)
def ban_user(
    user_id: str,
    payload: BanRequest,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    if user.role == "admin":
        raise HTTPException(status_code=400, detail="cannot ban an admin")
    user.is_banned = True
    user.ban_reason = payload.reason[:255]
    db.commit()
    for bot in db.scalars(select(Bot).where(Bot.user_id == user.id, Bot.status.in_(list(BotStatus.ACTIVE)))).all():
        _manager().stop(bot.id, "owner banned")
    log_audit(db, admin, "user.ban", "user", user.id, payload.reason, client_ip(request))
    db.refresh(user)
    return user


@router.post("/users/{user_id}/unban", response_model=UserOut)
def unban_user(
    user_id: str,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    user.is_banned = False
    user.ban_reason = ""
    db.commit()
    log_audit(db, admin, "user.unban", "user", user.id, "", client_ip(request))
    db.refresh(user)
    return user


@router.post("/users/{user_id}/subscription", response_model=PlanOut)
def grant_subscription(
    user_id: str,
    payload: AdminSubscriptionGrant,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Plan:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    plan = _plan_or_404(db, payload.plan_code)
    accounts.grant_subscription(db, user, plan, duration_days=payload.duration_days, source="admin", note=payload.note)
    log_audit(db, admin, "subscription.grant", "user", user.id, f"{plan.code} {payload.duration_days or plan.duration_days}", client_ip(request))
    return plan


@router.post("/users/{user_id}/bots/stop")
def stop_user_bots(
    user_id: str,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    stopped = 0
    for bot in db.scalars(select(Bot).where(Bot.user_id == user.id, Bot.status.in_(list(BotStatus.ACTIVE)))).all():
        _manager().stop(bot.id, "stopped by admin")
        stopped += 1
    log_audit(db, admin, "user.bots.stop", "user", user.id, f"{stopped} bots", client_ip(request))
    return {"stopped": stopped}


@router.get("/bots", response_model=list[BotOut])
def list_bots(
    q: str = "",
    status_filter: str = Query(default="", alias="status"),
    limit: int = Query(default=100, ge=1, le=300),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[Bot]:
    query = select(Bot).where(Bot.status != BotStatus.DELETED).order_by(Bot.created_at.desc())
    if q:
        query = query.where(func.lower(Bot.name).like(f"%{q.lower()}%"))
    if status_filter:
        query = query.where(Bot.status == status_filter)
    return list(db.scalars(query.limit(limit)).all())


@router.post("/bots/{bot_id}/{action}")
def force_bot_action(
    bot_id: str,
    action: str,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    bot = db.get(Bot, bot_id)
    if bot is None or bot.status == BotStatus.DELETED:
        raise HTTPException(status_code=404, detail="bot not found")
    if action not in {"stop", "start", "restart", "deploy"}:
        raise HTTPException(status_code=400, detail="unsupported action")
    manager = _manager()
    if action == "stop":
        result = manager.stop(bot.id, "stopped by admin")
    elif action == "restart":
        result = manager.restart(bot.id)
    elif action == "start":
        # The admin's way back from ERROR: reset the attempt counter and try again.
        bot.restart_count = 0
        bot.restarting_since = None
        db.commit()
        result = manager.ensure_running(bot.id)
    else:
        result = "queued" if manager.submit_deploy(bot.id) else "already running"
    log_audit(db, admin, f"bot.{action}", "bot", bot.id, result, client_ip(request))
    db.refresh(bot)
    if action in {"start", "restart"} and result != "running":
        raise HTTPException(status_code=503, detail=f"تعذّر تشغيل البوت: {result}")
    return {"bot_id": bot.id, "status": bot.status, "result": result}


@router.get("/bots/{bot_id}/logs")
def admin_bot_logs(
    bot_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict]:
    from ..models import BotLog

    bot = db.get(Bot, bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail="bot not found")
    _manager().collect_logs(bot.id)
    rows = db.scalars(
        select(BotLog).where(BotLog.bot_id == bot.id).order_by(BotLog.id.desc()).limit(limit)
    ).all()
    return [{"id": r.id, "ts": r.ts.isoformat(), "stream": r.stream, "message": r.message} for r in reversed(rows)]


# ---------- plans ----------
@router.get("/plans", response_model=list[PlanOut])
def all_plans(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> list[Plan]:
    return list(db.scalars(select(Plan).order_by(Plan.sort_order)).all())


@router.post("/plans", response_model=PlanOut, status_code=201)
def create_plan(
    payload: PlanCreate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Plan:
    if accounts.get_plan(db, payload.code) is not None:
        raise HTTPException(status_code=409, detail="plan code already exists")
    plan = Plan(**payload.model_dump())
    db.add(plan)
    db.commit()
    db.refresh(plan)
    log_audit(db, admin, "plan.create", "plan", plan.id, plan.code, client_ip(request))
    return plan


@router.patch("/plans/{plan_id}", response_model=PlanOut)
@router.put("/plans/{plan_id}", response_model=PlanOut)
def update_plan(
    plan_id: str,
    payload: PlanUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Plan:
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="plan not found")
    data = payload.model_dump(exclude_unset=True)
    for key, value in data.items():
        setattr(plan, key, value)
    db.commit()
    db.refresh(plan)
    log_audit(db, admin, "plan.update", "plan", plan.id, ", ".join(sorted(data)), client_ip(request))
    return plan


@router.delete("/plans/{plan_id}", status_code=204)
def delete_plan(
    plan_id: str,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> None:
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="plan not found")
    if plan.code == "free":
        raise HTTPException(status_code=400, detail="the free plan cannot be deleted")
    in_use = db.scalar(select(func.count()).select_from(Subscription).where(Subscription.plan_id == plan.id)) or 0
    if in_use:
        plan.is_active = False
        db.commit()
        log_audit(db, admin, "plan.deactivate", "plan", plan.id, "has subscriptions", client_ip(request))
        return None
    db.delete(plan)
    db.commit()
    log_audit(db, admin, "plan.delete", "plan", plan.id, plan.code, client_ip(request))
    return None


# ---------- activation codes ----------
@router.post("/codes", response_model=list[ActivationCodeOut], status_code=201)
def create_codes(
    payload: ActivationCodeCreate,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[ActivationCode]:
    plan = _plan_or_404(db, payload.plan_code)
    created: list[ActivationCode] = []
    for _ in range(payload.quantity):
        code = ActivationCode(
            code=f"DMR-{secrets.token_hex(4).upper()}-{secrets.token_hex(4).upper()}",
            plan_id=plan.id,
            duration_days=payload.duration_days,
            duration_minutes=payload.duration_minutes,
            max_uses=payload.max_uses,
            expires_at=(utcnow() + timedelta(days=payload.expires_in_days)) if payload.expires_in_days else None,
            created_by=admin.id,
        )
        db.add(code)
        created.append(code)
    db.commit()
    for code in created:
        db.refresh(code)
    log_audit(db, admin, "codes.create", "plan", plan.id, f"{payload.quantity} codes", client_ip(request))
    return created


@router.post("/codes/{code_id}/disable", response_model=ActivationCodeOut)
def disable_code(
    code_id: str,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ActivationCode:
    code = db.get(ActivationCode, code_id)
    if code is None:
        raise HTTPException(status_code=404, detail="code not found")
    code.is_active = False
    db.commit()
    db.refresh(code)
    log_audit(db, admin, "code.disable", "code", code.id, code.code, client_ip(request))
    return code


@router.get("/codes", response_model=list[ActivationCodeOut])
def list_codes(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> list[ActivationCode]:
    return list(db.scalars(select(ActivationCode).order_by(ActivationCode.created_at.desc()).limit(500)).all())


@router.get("/trial-attempts")
def trial_attempts(
    limit: int = Query(default=200, ge=1, le=1000),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict]:
    rows = db.scalars(select(TrialAttempt).order_by(TrialAttempt.id.desc()).limit(limit)).all()
    return [
        {
            "id": row.id,
            "user_id": row.user_id,
            "device_hash": (row.device_hash or "")[:12],
            "ip": row.ip,
            "subnet": row.subnet,
            "outcome": row.outcome,
            "reason": row.reason,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@router.get("/audit-logs", response_model=list[AuditLogOut])
def audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)).all())


# ---------------------------------------------------------------- maintenance


@router.get("/maintenance")
def get_maintenance(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> dict:
    return maintenance.state(db)


@router.put("/maintenance")
def set_maintenance(
    payload: dict,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    enabled = bool(payload.get("enabled", False))
    text = payload.get("message")
    if text is not None and not isinstance(text, str):
        raise HTTPException(status_code=400, detail="message must be text")
    state = maintenance.set_state(db, enabled, text)
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="maintenance.on" if enabled else "maintenance.off",
            target_type="platform",
            target_id="maintenance",
            detail=state["message"][:200],
            ip=client_ip(request),
        )
    )
    db.commit()
    return state


# ---------------------------------------------------------------- notifications


@router.post("/notifications", status_code=201)
def send_notification(
    payload: dict,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")
    raw_ids = payload.get("user_ids") or []
    if not isinstance(raw_ids, list):
        raise HTTPException(status_code=400, detail="user_ids must be a list")
    if raw_ids:
        users = list(db.scalars(select(User).where(User.id.in_(raw_ids))).all())
        missing = set(raw_ids) - {u.id for u in users}
        if missing:
            raise HTTPException(status_code=404, detail=f"unknown user ids: {sorted(missing)}")
        audience = "users"
    else:
        users = list(db.scalars(select(User).where(User.is_active.is_(True))).all())
        audience = "all"
    note = Notification(title=title[:160], body=body, audience=audience, created_by=admin.id)
    db.add(note)
    db.flush()
    for user in users:
        db.add(NotificationRecipient(notification_id=note.id, user_id=user.id))
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="notification.send",
            target_type="notification",
            target_id=note.id,
            detail=f"{audience} · {len(users)} recipients · {title[:80]}",
            ip=client_ip(request),
        )
    )
    db.commit()
    return {"id": note.id, "audience": audience, "delivered": len(users)}


@router.get("/notifications")
def list_notifications(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> list[dict]:
    notes = list(db.scalars(select(Notification).order_by(Notification.created_at.desc()).limit(200)).all())
    out = []
    for note in notes:
        delivered = db.scalar(
            select(func.count(NotificationRecipient.id)).where(NotificationRecipient.notification_id == note.id)
        )
        read = db.scalar(
            select(func.count(NotificationRecipient.id)).where(
                NotificationRecipient.notification_id == note.id,
                NotificationRecipient.seen_at.is_not(None),
            )
        )
        out.append(
            {
                "id": note.id,
                "title": note.title,
                "body": note.body,
                "audience": note.audience,
                "created_at": note.created_at.isoformat(),
                "delivered": int(delivered or 0),
                "read": int(read or 0),
            }
        )
    return out


# ---------------------------------------------------------------- app releases


@router.get("/releases")
def list_releases(admin: User = Depends(require_admin), db: Session = Depends(get_db)) -> list[dict]:
    rows = list(db.scalars(select(AppRelease).order_by(AppRelease.created_at.desc()).limit(100)).all())
    return [
        {
            "id": row.id,
            "platform": row.platform,
            "version_code": row.version_code,
            "version_name": row.version_name,
            "notes": row.notes,
            "url": row.url,
            "sha256": row.sha256,
            "is_active": row.is_active,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@router.post("/releases", status_code=201)
def publish_release(
    payload: dict,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    platform = str(payload.get("platform") or "user")
    if platform not in {"user", "admin"}:
        raise HTTPException(status_code=400, detail="platform must be user or admin")
    try:
        version_code = int(payload.get("version_code"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="version_code must be a number")
    if version_code < 1:
        raise HTTPException(status_code=400, detail="version_code must be positive")
    url = str(payload.get("url") or "").strip()
    if url and not url.startswith("http"):
        raise HTTPException(status_code=400, detail="url must start with http")
    sha256 = str(payload.get("sha256") or "").strip().lower()
    if sha256:
        if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
            raise HTTPException(status_code=400, detail="sha256 must be 64 hex characters")
        if not url:
            raise HTTPException(status_code=400, detail="an APK url is required with a sha256")
    release = AppRelease(
        platform=platform,
        version_code=version_code,
        version_name=str(payload.get("version_name") or "")[:32],
        notes=str(payload.get("notes") or "")[:2000],
        url=url[:500],
        sha256=sha256,
        is_active=bool(payload.get("is_active", True)),
    )
    db.add(release)
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="release.publish",
            target_type="release",
            target_id=release.id,
            detail=f"{platform} {version_code} {release.version_name}",
            ip=client_ip(request),
        )
    )
    db.commit()
    return {
        "id": release.id,
        "platform": release.platform,
        "version_code": release.version_code,
        "is_active": release.is_active,
    }


@router.put("/releases/{release_id}")
def update_release(
    release_id: str,
    payload: dict,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    release = db.get(AppRelease, release_id)
    if release is None:
        raise HTTPException(status_code=404, detail="release not found")
    if "is_active" in payload:
        release.is_active = bool(payload["is_active"])
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="release.update",
            target_type="release",
            target_id=release.id,
            detail=f"active={release.is_active}",
            ip=client_ip(request),
        )
    )
    db.commit()
    return {"id": release.id, "is_active": release.is_active}


@router.post("/releases/upload", status_code=201)
def upload_release(
    request: Request,
    platform: str = Form(default="user"),
    version_code: int = Form(...),
    version_name: str = Form(default=""),
    notes: str = Form(default=""),
    file: UploadFile = File(...),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Store the APK on our own server; the sha256 and the public URL are filled in here."""
    if platform not in {"user", "admin"}:
        raise HTTPException(status_code=400, detail="platform must be user or admin")
    if version_code < 1:
        raise HTTPException(status_code=400, detail="version_code must be positive")
    path, size, digest = releases.store_upload(platform, version_code, file)
    base = str(request.base_url).rstrip("/")
    url = f"{base}/releases/{platform}/{path.name}"
    release = AppRelease(
        platform=platform,
        version_code=version_code,
        version_name=version_name[:32],
        notes=notes[:2000],
        url=url[:500],
        sha256=digest,
        is_active=True,
    )
    db.add(release)
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="release.upload",
            target_type="release",
            target_id=release.id,
            detail=f"{platform} {version_code} {size} bytes sha={digest[:12]}",
            ip=client_ip(request),
        )
    )
    db.commit()
    removed = releases.prune(platform)
    return {
        "id": release.id,
        "platform": platform,
        "version_code": version_code,
        "url": url,
        "sha256": digest,
        "size": size,
        "pruned": removed,
    }


@router.post("/telegram/bind")
def bind_telegram(
    payload: dict,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Link a Telegram id to this admin account so the bot can sign him in with one tap."""
    telegram_id = str(payload.get("telegram_id") or "").strip()
    try:
        telegram_login.bind(db, admin, telegram_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.add(
        AuditLog(
            actor_id=admin.id,
            action="admin.telegram_bind",
            target_type="user",
            target_id=admin.id,
            detail=telegram_id,
            ip=client_ip(request),
        )
    )
    db.commit()
    return {"telegram_id": admin.telegram_id}
