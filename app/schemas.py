"""Request and response schemas."""
from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.]{3,40}$")


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------- auth ----------
class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    username: str = Field(min_length=3, max_length=40)
    display_name: str = Field(default="", max_length=80)
    device_id: str | None = Field(default=None, max_length=128)

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        v = v.strip()
        if not USERNAME_RE.match(v):
            raise ValueError("username must be 3-40 chars: letters, digits, dot or underscore")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        if v.strip() != v:
            raise ValueError("password must not start or end with spaces")
        if v.isdigit():
            raise ValueError("password must not be all digits")
        return v


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class GoogleAuthRequest(BaseModel):
    id_token: str = Field(min_length=20, max_length=8192)


class RegisterResponse(TokenPair):
    trial_granted: bool = False
    trial_message: str = ""


class RefreshRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ForgotPasswordResponse(BaseModel):
    message: str
    reset_token: str | None = None
    expires_in_minutes: int | None = None


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


class DeleteAccountRequest(BaseModel):
    password: str | None = None
    google_id_token: str | None = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


# ---------- users ----------
class UserOut(ORMModel):
    id: str
    email: str
    username: str
    display_name: str
    role: str
    is_active: bool
    is_banned: bool
    avatar_path: str | None = None
    created_at: datetime
    last_login_at: datetime | None = None


class GoogleAuthResponse(TokenPair):
    created: bool
    user: UserOut


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=80)
    username: str | None = Field(default=None, min_length=3, max_length=40)

    @field_validator("username")
    @classmethod
    def _username(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not USERNAME_RE.match(v):
            raise ValueError("username must be 3-40 chars: letters, digits, dot or underscore")
        return v


# ---------- plans & subscriptions ----------
class PlanOut(ORMModel):
    id: str
    code: str
    name_ar: str
    name_en: str
    description_ar: str
    price_cents: int
    currency: str
    duration_days: int | None
    duration_minutes: int | None = None
    max_bots: int
    max_ram_mb: int
    max_cpu: float
    max_storage_mb: int
    allowed_languages: list[str]
    is_active: bool
    sort_order: int


class PlanCreate(BaseModel):
    code: str = Field(min_length=2, max_length=32)
    name_ar: str
    name_en: str = ""
    description_ar: str = ""
    price_cents: int = 0
    currency: str = "USD"
    duration_days: int | None = None
    duration_minutes: int | None = None
    max_bots: int = 1
    max_ram_mb: int = 256
    max_cpu: float = 0.5
    max_storage_mb: int = 100
    allowed_languages: list[str] = ["python", "node"]
    is_active: bool = True
    sort_order: int = 0


class PlanUpdate(BaseModel):
    name_ar: str | None = None
    name_en: str | None = None
    description_ar: str | None = None
    price_cents: int | None = None
    currency: str | None = None
    duration_days: int | None = None
    duration_minutes: int | None = None
    max_bots: int | None = None
    max_ram_mb: int | None = None
    max_cpu: float | None = None
    max_storage_mb: int | None = None
    allowed_languages: list[str] | None = None
    is_active: bool | None = None
    sort_order: int | None = None


class SubscriptionOut(ORMModel):
    id: str
    status: str
    source: str
    starts_at: datetime
    ends_at: datetime | None
    plan: PlanOut


class RedeemRequest(BaseModel):
    code: str = Field(min_length=4, max_length=64)


# ---------- bots ----------
class BotCreate(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    language: str = Field(pattern="^(python|node)$")
    entrypoint: str | None = Field(default=None, max_length=255)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name is required")
        return v


class BotUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    entrypoint: str | None = Field(default=None, max_length=255)
    env_vars: dict[str, str] | None = None
    auto_restart: bool | None = None


class BotOut(ORMModel):
    id: str
    name: str
    language: str
    entrypoint: str
    status: str
    status_message: str
    memory_limit_mb: int
    cpu_limit: float
    storage_bytes: int
    auto_restart: bool
    restart_count: int
    last_error: str
    scan_findings: list
    created_at: datetime
    updated_at: datetime
    deployed_at: datetime | None
    stopped_at: datetime | None


class BotLogOut(ORMModel):
    id: int
    ts: datetime
    stream: str
    message: str


class BotStats(BaseModel):
    bot_id: str
    status: str
    cpu_percent: float
    memory_mb: float
    memory_limit_mb: int
    storage_bytes: int
    uptime_seconds: int | None
    restart_count: int


class UploadResult(BaseModel):
    bot_id: str
    files: int
    bytes: int
    entrypoint: str
    candidates: list[str]
    findings: list[dict]
    blocked: bool


class DeployResponse(BaseModel):
    bot_id: str
    status: str
    message: str


# ---------- admin ----------
class AdminStats(BaseModel):
    users_total: int
    users_active_24h: int
    users_banned: int
    bots_total: int
    bots_running: int
    bots_stopped: int
    bots_error: int
    subscriptions_active: int
    subscriptions_expired: int
    trials_active: int
    trials_expired: int
    storage_bytes_total: int
    runtime: str
    host: dict


class AdminUserOut(UserOut):
    plan_code: str | None = None
    bots_count: int = 0
    subscription_ends_at: datetime | None = None


class BanRequest(BaseModel):
    reason: str = Field(default="", max_length=255)


class AdminSubscriptionGrant(BaseModel):
    plan_code: str
    duration_days: int | None = None
    note: str = ""


class ActivationCodeCreate(BaseModel):
    plan_code: str
    quantity: int = Field(default=1, ge=1, le=500)
    duration_days: int | None = None
    duration_minutes: int | None = Field(default=None, ge=30, le=525600)
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_days: int | None = None


class ActivationCodeOut(ORMModel):
    id: str
    code: str
    plan_id: str
    duration_days: int | None
    duration_minutes: int | None = None
    max_uses: int
    used_count: int
    is_active: bool
    expires_at: datetime | None


class AuditLogOut(ORMModel):
    id: int
    actor_id: str | None
    action: str
    target_type: str
    target_id: str
    detail: str
    ip: str
    created_at: datetime


class ActivityOut(ORMModel):
    id: int
    action: str
    detail: str
    ip: str
    created_at: datetime
