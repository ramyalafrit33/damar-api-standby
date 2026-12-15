"""Registration, login, refresh, logout and password recovery."""
from __future__ import annotations

from datetime import datetime, timedelta

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import client_ip, get_current_user
from ..models import PasswordResetToken, Plan, RefreshToken, User, utcnow
from ..schemas import (
    ChangePasswordRequest,
    GoogleAuthRequest,
    GoogleAuthResponse,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    RegisterResponse,
    ResetPasswordRequest,
    TokenPair,
    UserOut,
)
from ..security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    needs_rehash,
    new_opaque_token,
    sha256,
    verify_password,
)
from ..services import accounts, maintenance, telegram_login
from ..services.activity import log_activity
from ..services.google_auth import (
    NO_PASSWORD,
    GoogleAccountConflict,
    GoogleTokenError,
    verify_id_token,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# One calm line for both "no such admin" and "not an admin": never leaks which.
GOOGLE_ADMIN_DENIED = "حساب جوجل ده مش حساب أدمن على المنصة. سجّل دخول بالبريد وكلمة المرور."
settings = get_settings()


def _issue_tokens(db: Session, user: User, request: Request) -> TokenPair:
    access, _ajti, _aexp = create_access_token(user.id, user.role)
    refresh, jti, expires_at = create_refresh_token(user.id)
    db.add(
        RefreshToken(
            user_id=user.id,
            jti=jti,
            token_hash=sha256(refresh),
            user_agent=request.headers.get("user-agent", "")[:255],
            expires_at=expires_at,
        )
    )
    db.commit()
    return TokenPair(access_token=access, refresh_token=refresh, expires_in=settings.access_token_minutes * 60)


def _trial_minutes(db: Session, sub) -> int:
    plan = db.get(Plan, sub.plan_id)
    if plan is not None and plan.duration_minutes:
        return plan.duration_minutes
    if sub.starts_at and sub.ends_at:
        return max(0, int((sub.ends_at - sub.starts_at).total_seconds() // 60))
    return 0


@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest, request: Request, db: Session = Depends(get_db)) -> RegisterResponse:
    closed = maintenance.block(db)
    if closed is not None:
        raise HTTPException(status_code=503, detail=closed)
    email = payload.email.lower()
    existing = db.scalar(select(User).where(or_(User.email == email, User.username == payload.username)))
    if existing is not None:
        field = "email" if existing.email == email else "username"
        raise HTTPException(status_code=409, detail=f"{field} already registered")
    user = User(
        email=email,
        username=payload.username,
        password_hash=hash_password(payload.password),
        display_name=payload.display_name or payload.username,
        device_id=(payload.device_id or None),
        signup_ip=client_ip(request),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    trial = accounts.start_trial(db, user)
    if trial is None:
        accounts.ensure_free_subscription(db, user)
    log_activity(db, user, "account.created", "registered", client_ip(request))
    pair = _issue_tokens(db, user, request)
    return RegisterResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type=pair.token_type,
        expires_in=pair.expires_in,
        trial_granted=trial is not None,
        trial_message=(
            accounts.TRIAL_GRANTED_MESSAGE.format(minutes=_trial_minutes(db, trial))
            if trial is not None
            else accounts.TRIAL_USED_MESSAGE
        ),
    )


@router.post("/login", response_model=TokenPair)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)) -> TokenPair:
    email = payload.email.lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="wrong email or password")
    if user.is_banned:
        raise HTTPException(status_code=403, detail="account banned")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="account disabled")
    closed = maintenance.block(db)
    if closed is not None and user.role != "admin":
        raise HTTPException(status_code=503, detail=closed)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(payload.password)
    user.last_login_at = utcnow()
    db.commit()
    log_activity(db, user, "auth.login", "", client_ip(request))
    return _issue_tokens(db, user, request)


def _username_from_email(db: Session, email: str) -> str:
    base = "".join(ch for ch in email.split("@")[0].lower() if ch.isalnum() or ch in "._")[:30] or "user"
    if len(base) < 3:
        base = f"{base}user"[:40]
    candidate = base
    suffix = 1
    while db.scalar(select(User).where(User.username == candidate)) is not None:
        suffix += 1
        candidate = f"{base[:30]}{suffix}"
    return candidate


def _user_from_google(db: Session, payload: dict) -> tuple[User, bool]:
    """Find or create the local account for a verified Google identity.

    Collision rules (explicit, no silent takeover):
    - same Google subject -> that account;
    - email already on a password account -> conflict, the user must sign in with the
      password and link Google from settings;
    - email already linked to a different Google subject -> conflict;
    - email on a password-less account with no subject -> link it;
    - otherwise create a new password-less account.
    """
    sub = str(payload["sub"])
    email = str(payload["email"]).lower()

    linked = db.scalar(select(User).where(User.google_sub == sub))
    if linked is not None:
        return linked, False

    existing = db.scalar(select(User).where(User.email == email))
    if existing is not None:
        if existing.google_sub and existing.google_sub != sub:
            raise GoogleAccountConflict("هذا البريد مرتبط بحساب جوجل آخر")
        if existing.password_hash != NO_PASSWORD:
            raise GoogleAccountConflict(
                "هذا البريد مسجل بكلمة مرور. سجّل بالبريد وكلمة المرور ثم اربط جوجل من الإعدادات."
            )
        existing.google_sub = sub
        db.commit()
        db.refresh(existing)
        return existing, False

    user = User(
        email=email,
        username=_username_from_email(db, email),
        password_hash=NO_PASSWORD,
        display_name=str(payload.get("name") or "")[:80],
        google_sub=sub,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    if accounts.start_trial(db, user) is None:
        accounts.ensure_free_subscription(db, user)
    return user, True


@router.post("/telegram/start")
def telegram_start(request: Request, db: Session = Depends(get_db)) -> dict:
    """Hand the dashboard a one-time code and the bot link to send it to."""
    settings = get_settings()
    row, expires_in = telegram_login.create_code(db)
    username = (settings.telegram_bot_username or "").strip().lstrip("@")
    return {
        "code": row.code,
        "expires_in": expires_in,
        "bot_url": f"https://t.me/{username}" if username else "",
        "bot_username": username,
        "configured": bool(username and settings.telegram_bot_secret),
    }


@router.post("/telegram/confirm")
def telegram_confirm(payload: dict, request: Request, db: Session = Depends(get_db)) -> dict:
    """Called by the bot itself: binds the code to the Telegram id it saw."""
    settings = get_settings()
    if not settings.telegram_bot_secret:
        raise HTTPException(status_code=503, detail=telegram_login.BOT_NOT_CONFIGURED)
    if request.headers.get("x-bot-secret", "") != settings.telegram_bot_secret:
        raise HTTPException(status_code=401, detail="bot secret missing or wrong")
    code = str(payload.get("code") or "")
    telegram_id = str(payload.get("telegram_id") or "")
    row = telegram_login.confirm(db, code, telegram_id)
    if row is None:
        # Same answer for a bad code, an expired one, and a non-admin id.
        return {"ok": False, "message": telegram_login.DENIED}
    return {"ok": True, "message": "تم التأكيد، كمّل من المتصفح."}


@router.get("/telegram/poll")
def telegram_poll(code: str, request: Request, db: Session = Depends(get_db)) -> dict:
    """The dashboard polls this; a confirmed code hands over a normal session once."""
    status, user = telegram_login.poll(db, code)
    if status != "confirmed" or user is None:
        return {"status": status}
    pair = _issue_tokens(db, user, request)
    log_activity(db, user, "auth.telegram", "", client_ip(request))
    return {
        "status": "confirmed",
        "access_token": pair.access_token,
        "refresh_token": pair.refresh_token,
        "token_type": pair.token_type,
        "expires_in": pair.expires_in,
    }


@router.get("/google/status")
def google_status() -> dict:
    """Whether the app can offer Google sign-in right now.

    The button is only useful when the server can complete the flow: an ID token can be
    verified today, but the WebView (authorization-code) path needs a client secret.
    """
    settings = get_settings()
    return {
        "configured": bool(settings.google_client_ids and settings.google_client_secret),
        "id_token_only": bool(settings.google_client_ids) and not bool(settings.google_client_secret),
    }


@router.post("/google", response_model=GoogleAuthResponse)
def google_sign_in(payload: GoogleAuthRequest, request: Request, db: Session = Depends(get_db)) -> GoogleAuthResponse:
    try:
        claims = verify_id_token(payload.id_token)
    except GoogleTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    try:
        user, created = _user_from_google(db, claims)
    except GoogleAccountConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if user.is_banned:
        raise HTTPException(status_code=403, detail="account banned")
    user.last_login_at = utcnow()
    db.commit()
    log_activity(db, user, "auth.google", "account created" if created else "signed in", client_ip(request))
    pair = _issue_tokens(db, user, request)
    return GoogleAuthResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type=pair.token_type,
        expires_in=pair.expires_in,
        created=created,
        user=UserOut.model_validate(user),
    )


@router.post("/google/admin", response_model=GoogleAuthResponse)
def google_admin_sign_in(
    payload: GoogleAuthRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> GoogleAuthResponse:
    """Google sign-in for the admin app: never creates, never upgrades, admin role only."""
    try:
        claims = verify_id_token(payload.id_token)
    except GoogleTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    sub = str(claims["sub"])
    email = str(claims.get("email") or "").lower()
    user = db.scalar(select(User).where(User.google_sub == sub)) if sub else None
    if user is None and email:
        # Only match an account that already exists; nothing is created here.
        user = db.scalar(select(User).where(User.email == email))
    if user is None:
        raise HTTPException(status_code=403, detail=GOOGLE_ADMIN_DENIED)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail=GOOGLE_ADMIN_DENIED)
    if user.is_banned or not user.is_active:
        raise HTTPException(status_code=403, detail="الحساب موقوف")
    user.last_login_at = utcnow()
    db.commit()
    log_activity(db, user, "auth.google_admin", "", client_ip(request))
    pair = _issue_tokens(db, user, request)
    return GoogleAuthResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type=pair.token_type,
        expires_in=pair.expires_in,
        created=False,
        user=UserOut.model_validate(user),
    )


@router.post("/google/link", response_model=UserOut)
def google_link(
    payload: GoogleAuthRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    try:
        claims = verify_id_token(payload.id_token)
    except GoogleTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    sub = str(claims["sub"])
    other = db.scalar(select(User).where(User.google_sub == sub, User.id != user.id))
    if other is not None:
        raise HTTPException(status_code=409, detail="حساب جوجل هذا مرتبط بحساب آخر")
    if user.google_sub and user.google_sub != sub:
        raise HTTPException(status_code=409, detail="حسابك مرتبط بحساب جوجل مختلف")
    user.google_sub = sub
    db.commit()
    db.refresh(user)
    log_activity(db, user, "auth.google_link", "", client_ip(request))
    return user


@router.post("/refresh", response_model=TokenPair)
def refresh_token(payload: RefreshRequest, request: Request, db: Session = Depends(get_db)) -> TokenPair:
    try:
        decoded = decode_token(payload.refresh_token, expected_type="refresh")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="refresh token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="invalid refresh token")

    record = db.scalar(select(RefreshToken).where(RefreshToken.jti == decoded.get("jti")))
    if record is None or record.revoked_at is not None or record.token_hash != sha256(payload.refresh_token):
        raise HTTPException(status_code=401, detail="refresh token revoked")
    if record.expires_at <= utcnow():
        raise HTTPException(status_code=401, detail="refresh token expired")

    user = db.get(User, record.user_id)
    if user is None or user.is_banned or not user.is_active:
        raise HTTPException(status_code=403, detail="account unavailable")

    record.revoked_at = utcnow()
    pair = _issue_tokens(db, user, request)
    new_record = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == sha256(pair.refresh_token)))
    if new_record is not None:
        record.replaced_by = new_record.jti
        db.commit()
    return pair


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(payload: LogoutRequest, db: Session = Depends(get_db)) -> None:
    record = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == sha256(payload.refresh_token)))
    if record is not None and record.revoked_at is None:
        record.revoked_at = utcnow()
        db.commit()
    return None


@router.post("/forgot-password", response_model=ForgotPasswordResponse)
def forgot_password(payload: ForgotPasswordRequest, request: Request, db: Session = Depends(get_db)) -> ForgotPasswordResponse:
    user = db.scalar(select(User).where(User.email == payload.email.lower()))
    generic = ForgotPasswordResponse(message="If the email exists, a reset code has been created.")
    if user is None or user.is_banned:
        return generic
    raw = new_opaque_token(32)
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=sha256(raw),
            expires_at=utcnow() + timedelta(minutes=settings.reset_token_minutes),
        )
    )
    db.commit()
    log_activity(db, user, "auth.forgot_password", "", client_ip(request))
    if settings.dev_return_reset_token:
        generic.reset_token = raw
        generic.expires_in_minutes = settings.reset_token_minutes
        generic.message = (
            "No mail server is configured, so the reset token is returned here. "
            "Set DAMAR_DEV_RETURN_RESET_TOKEN=false once SMTP is configured."
        )
    return generic


@router.post("/reset-password", status_code=status.HTTP_200_OK)
def reset_password(payload: ResetPasswordRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    record = db.scalar(
        select(PasswordResetToken).where(
            PasswordResetToken.token_hash == sha256(payload.token), PasswordResetToken.used_at.is_(None)
        )
    )
    if record is None or record.expires_at <= utcnow():
        raise HTTPException(status_code=400, detail="invalid or expired reset token")
    user = db.get(User, record.user_id)
    if user is None:
        raise HTTPException(status_code=400, detail="invalid reset token")
    user.password_hash = hash_password(payload.new_password)
    record.used_at = utcnow()
    for token in db.scalars(
        select(RefreshToken).where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
    ).all():
        token.revoked_at = utcnow()
    db.commit()
    log_activity(db, user, "auth.reset_password", "", client_ip(request))
    return {"message": "password updated"}


@router.post("/change-password", status_code=status.HTTP_200_OK)
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if user.password_hash != NO_PASSWORD and not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="current password is wrong")
    user.password_hash = hash_password(payload.new_password)
    for token in db.scalars(
        select(RefreshToken).where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
    ).all():
        token.revoked_at = utcnow()
    db.commit()
    log_activity(db, user, "auth.change_password", "", client_ip(request))
    return {"message": "password updated; sign in again"}
