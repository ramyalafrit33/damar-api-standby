"""Plans, subscriptions and quota checks."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import (
    ActivationCode,
    ActivationCodeRedemption,
    Bot,
    BotStatus,
    Plan,
    Subscription,
    TrialAttempt,
    User,
    utcnow,
)

settings = get_settings()

# Shown when a user has no active subscription (trial ended, plan expired).
RENEWAL_MESSAGE = "انتهت تجربتك المجانية — جدّد اشتراكك أو فعّل كود للاستمرار"
# Shown when the one-time trial was already used on this device or network.
TRIAL_USED_MESSAGE = "التجربة المجانية مستخدمة بالفعل على هذا الجهاز. جدّد اشتراكك أو فعّل كود للاستمرار."
# Shown right after a successful grant, so the app never has to guess the length.
TRIAL_GRANTED_MESSAGE = "تم منحك تجربة مجانية {minutes} دقيقة"


def _subnet(ip: str | None) -> str | None:
    if not ip:
        return None
    parts = ip.split(".")
    return ".".join(parts[:3]) + ".0/24" if len(parts) == 4 else ip

DEFAULT_PLANS = [
    {
        "code": "trial",
        "name_ar": "تجربة مجانية",
        "name_en": "Free trial",
        "description_ar": "تجربة تلقائية عند التسجيل، مرة واحدة لكل حساب.",
        "price_cents": 0,
        "duration_days": None,
        "duration_minutes": settings.trial_minutes,
        "max_bots": 1,
        "max_ram_mb": 256,
        "max_cpu": 0.5,
        "max_storage_mb": 100,
        "is_active": False,
        "sort_order": 0,
    },
    {
        "code": "free",
        "name_ar": "الباقة المجانية",
        "name_en": "Free",
        "description_ar": "بوت واحد، ٢٥٦ ميجا رام، بدون تاريخ انتهاء، حسب موارد السيرفر المتاحة.",
        "price_cents": 0,
        "duration_days": None,
        "max_bots": 1,
        "max_ram_mb": 256,
        "max_cpu": 0.5,
        "max_storage_mb": 100,
        "sort_order": 1,
    },
    {
        "code": "daily",
        "name_ar": "باقة ٢٤ ساعة",
        "name_en": "Daily",
        "description_ar": "بوتان، ٥١٢ ميجا رام لكل بوت، لمدة ٢٤ ساعة.",
        "price_cents": 0,
        "duration_days": 1,
        "max_bots": 2,
        "max_ram_mb": 512,
        "max_cpu": 1.0,
        "max_storage_mb": 300,
        "sort_order": 2,
    },
    {
        "code": "monthly",
        "name_ar": "الباقة الشهرية",
        "name_en": "Monthly",
        "description_ar": "٣ بوتات، ٥١٢ ميجا رام، لمدة ٣٠ يوم.",
        "price_cents": 0,
        "duration_days": 30,
        "max_bots": 3,
        "max_ram_mb": 512,
        "max_cpu": 1.0,
        "max_storage_mb": 500,
        "sort_order": 3,
    },
    {
        "code": "yearly",
        "name_ar": "الباقة السنوية",
        "name_en": "Yearly",
        "description_ar": "٥ بوتات، ١ جيجا رام، لمدة ٣٦٥ يوم.",
        "price_cents": 0,
        "duration_days": 365,
        "max_bots": 5,
        "max_ram_mb": 1024,
        "max_cpu": 2.0,
        "max_storage_mb": 1024,
        "sort_order": 4,
    },
]


def seed_plans(db: Session) -> None:
    existing = {p.code for p in db.scalars(select(Plan)).all()}
    for spec in DEFAULT_PLANS:
        if spec["code"] in existing:
            continue
        db.add(Plan(**spec))
    db.commit()


def get_plan(db: Session, code: str) -> Plan | None:
    return db.scalar(select(Plan).where(Plan.code == code))


def active_subscription(db: Session, user_id: str) -> Subscription | None:
    now = utcnow()
    subs = db.scalars(
        select(Subscription)
        .where(Subscription.user_id == user_id, Subscription.status == "active")
        .order_by(Subscription.created_at.desc())
    ).all()
    for sub in subs:
        if sub.ends_at is None or sub.ends_at > now:
            return sub
    return None


def ensure_free_subscription(db: Session, user: User) -> Subscription:
    sub = active_subscription(db, user.id)
    if sub is not None:
        return sub
    plan = get_plan(db, "free")
    if plan is None:
        raise RuntimeError("free plan missing; seed plans first")
    sub = Subscription(user_id=user.id, plan_id=plan.id, status="active", source="free", starts_at=utcnow(), ends_at=None)
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def start_trial(db: Session, user: User, install_id: str | None = None) -> Subscription | None:
    """Grant the one-time trial, or record why it was refused.

    Guards, in order: one trial per account, one per device hash, a per-subnet ceiling
    and a per-IP ceiling in a rolling window. Every decision is written to
    ``trial_attempts`` with its reason so the admin can see attempts. A refusal falls
    back to the free plan; an expired trial never blocks a reinstall, because expiry is
    a different case from a repeat request.
    """
    now = utcnow()
    subnet = _subnet(user.signup_ip)
    reason = ""

    def record(outcome: str, why: str) -> None:
        db.add(
            TrialAttempt(
                user_id=user.id,
                device_hash=user.device_id,
                install_id=install_id,
                ip=user.signup_ip,
                subnet=subnet,
                outcome=outcome,
                reason=why,
            )
        )
        db.commit()

    existing = db.scalar(
        select(Subscription).where(Subscription.user_id == user.id, Subscription.source == "trial")
    )
    if existing is not None:
        reason = "account_already_used"
    elif user.device_id and db.scalar(
        select(TrialAttempt).where(
            TrialAttempt.device_hash == user.device_id,
            TrialAttempt.outcome == "granted",
        )
    ) is not None:
        reason = "device_already_used"
    elif subnet and len(
        db.scalars(
            select(TrialAttempt).where(
                TrialAttempt.subnet == subnet,
                TrialAttempt.outcome == "granted",
                TrialAttempt.created_at >= now - timedelta(days=7),
            )
        ).all()
    ) >= settings.trial_max_per_subnet_7d:
        reason = "subnet_ceiling"
    elif user.signup_ip and len(
        db.scalars(
            select(TrialAttempt).where(
                TrialAttempt.ip == user.signup_ip,
                TrialAttempt.outcome == "granted",
                TrialAttempt.created_at >= now - timedelta(hours=24),
            )
        ).all()
    ) >= settings.trial_max_per_ip_24h:
        reason = "ip_ceiling"

    if reason:
        record("refused", reason)
        return None

    plan = get_plan(db, "trial")
    if plan is None:
        record("refused", "trial_plan_missing")
        return None
    subscription = grant_subscription(db, user, plan, source="trial", note="auto trial")
    record("granted", "ok")
    return subscription


def grant_subscription(
    db: Session,
    user: User,
    plan: Plan,
    duration_days: int | None = None,
    source: str = "admin",
    note: str = "",
    duration_minutes: int | None = None,
) -> Subscription:
    """Replace the user's current active subscription with a new one."""
    now = utcnow()
    for old in db.scalars(
        select(Subscription).where(Subscription.user_id == user.id, Subscription.status == "active")
    ).all():
        old.status = "cancelled"
        old.notes = (old.notes + " replaced").strip()
    minutes = duration_minutes
    days = duration_days if duration_days is not None else (plan.duration_days if minutes is None else None)
    if days is not None:
        ends_at = now + timedelta(days=days)
    elif minutes is not None:
        ends_at = now + timedelta(minutes=minutes)
    elif plan.duration_minutes:
        ends_at = now + timedelta(minutes=plan.duration_minutes)
    else:
        ends_at = None
    sub = Subscription(
        user_id=user.id,
        plan_id=plan.id,
        status="active",
        source=source,
        starts_at=now,
        ends_at=ends_at,
        notes=note,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def expire_subscriptions(db: Session) -> list[Subscription]:
    """Flip expired subscriptions to 'expired'.

    The caller stops the affected containers; this function only records the state
    change so a bot is never marked stopped while its container keeps running.
    """
    now = utcnow()
    expired: list[Subscription] = []
    for sub in db.scalars(select(Subscription).where(Subscription.status == "active")).all():
        if sub.ends_at is not None and sub.ends_at <= now:
            sub.status = "expired"
            expired.append(sub)
    if expired:
        db.commit()
    return expired


def redeem_code(db: Session, user: User, raw_code: str) -> Subscription:
    code = db.scalar(select(ActivationCode).where(ActivationCode.code == raw_code.strip().upper()))
    if code is None or not code.is_active:
        raise ValueError("invalid code")
    now = utcnow()
    if code.expires_at is not None and code.expires_at <= now:
        raise ValueError("code expired")
    if code.used_count >= code.max_uses:
        raise ValueError("code already used")
    already = db.scalar(
        select(ActivationCodeRedemption).where(
            ActivationCodeRedemption.code_id == code.id, ActivationCodeRedemption.user_id == user.id
        )
    )
    if already is not None:
        raise ValueError("code already redeemed by this account")

    plan = db.get(Plan, code.plan_id)
    if plan is None:
        raise ValueError("plan missing")
    code.used_count += 1
    db.add(ActivationCodeRedemption(code_id=code.id, user_id=user.id))
    db.commit()
    return grant_subscription(
        db,
        user,
        plan,
        duration_days=code.duration_days,
        duration_minutes=code.duration_minutes,
        source="code",
        note=f"code {code.code}",
    )


def quota_for(db: Session, user: User) -> tuple[Plan, Subscription]:
    sub = active_subscription(db, user.id)
    if sub is None:
        raise PermissionError(RENEWAL_MESSAGE)
    plan = db.get(Plan, sub.plan_id)
    if plan is None:
        raise RuntimeError("subscription plan missing")
    return plan, sub


def check_can_create_bot(db: Session, user: User) -> Plan:
    plan, _sub = quota_for(db, user)
    count = len(
        db.scalars(
            select(Bot).where(Bot.user_id == user.id, Bot.status != BotStatus.DELETED)
        ).all()
    )
    if count >= plan.max_bots:
        raise PermissionError(f"plan limit reached: {plan.max_bots} bots")
    return plan


def storage_used(db: Session, user: User) -> int:
    bots = db.scalars(select(Bot).where(Bot.user_id == user.id, Bot.status != BotStatus.DELETED)).all()
    return sum(b.storage_bytes or 0 for b in bots)


def check_storage(db: Session, user: User, extra_bytes: int) -> Plan:
    plan, _sub = quota_for(db, user)
    used = storage_used(db, user)
    if used + extra_bytes > plan.max_storage_mb * 1024 * 1024:
        raise PermissionError(f"storage limit reached: {plan.max_storage_mb} MB")
    return plan
