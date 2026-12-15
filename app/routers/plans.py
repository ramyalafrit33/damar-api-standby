"""Public plan catalogue and the user's own subscription."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import client_ip, get_current_user
from ..models import Plan, Subscription, User
from ..schemas import PlanOut, RedeemRequest, SubscriptionOut
from ..services import accounts
from ..services.activity import log_activity

router = APIRouter(prefix="/api/v1", tags=["plans"])


@router.get("/plans", response_model=list[PlanOut])
def list_plans(db: Session = Depends(get_db)) -> list[Plan]:
    return list(db.scalars(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.sort_order)).all())


@router.get("/subscriptions/me", response_model=SubscriptionOut)
def my_subscription(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Subscription:
    """The current subscription, or the most recent one so the app can show "expired"."""
    sub = accounts.active_subscription(db, user.id)
    if sub is not None:
        return sub
    latest = db.scalar(
        select(Subscription)
        .where(Subscription.user_id == user.id)
        .order_by(Subscription.created_at.desc())
        .limit(1)
    )
    if latest is not None:
        return latest
    # legacy account with no subscription row at all
    if accounts.start_trial(db, user) is None:
        return accounts.ensure_free_subscription(db, user)
    sub = accounts.active_subscription(db, user.id)
    assert sub is not None
    return sub


@router.post("/subscriptions/redeem", response_model=SubscriptionOut)
def redeem(
    payload: RedeemRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Subscription:
    try:
        sub = accounts.redeem_code(db, user, payload.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log_activity(db, user, "subscription.redeemed", payload.code.strip().upper()[:32], client_ip(request))
    return sub
