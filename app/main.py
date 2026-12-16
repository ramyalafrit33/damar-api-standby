"""FastAPI application entrypoint."""
from __future__ import annotations

import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from .config import get_settings
from .db import SessionLocal, init_db
from .models import User
from .ratelimit import SlidingWindowLimiter
from .routers import admin, auth, bots, health, miniapp, plans, system, users
from .security import hash_password
from .services import accounts
from .services.runtime.manager import RuntimeManager
from .services.runtime.leadership import runtime_gate

settings = get_settings()

logging.basicConfig(
    level=os.environ.get("DAMAR_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

# Before anything else can fail: put the reason for a death on disk, where the panel
# can read it after the fact. Never raises; a diagnostics problem must not stop boot.
from .diagnostics import install as _install_diagnostics  # noqa: E402

_install_diagnostics()

logger = logging.getLogger("damar")


def _log_toolchain() -> None:
    """Say once, at boot, whether the bot runtime has the tools bots expect."""
    import shutil as _shutil

    for tool in ("ffmpeg", "python3", "node"):
        found = _shutil.which(tool)
        if found:
            logger.info("bot toolchain: %s at %s", tool, found)
        else:
            logger.warning("bot toolchain: %s NOT FOUND - bots needing it will fail", tool)

runtime_manager = RuntimeManager()
_general_limiter = SlidingWindowLimiter(settings.rate_limit_per_minute)
_auth_limiter = SlidingWindowLimiter(settings.auth_rate_limit_per_minute)
_watchdog_stop = threading.Event()
_watchdog_thread: threading.Thread | None = None


def _seed() -> None:
    """Seed the default plan catalogue on first boot."""
    db = SessionLocal()
    try:
        accounts.seed_plans(db)
    finally:
        db.close()


def _bootstrap_admin() -> None:
    """Create the first admin exactly once, with a generated password on disk (0600)."""
    db = SessionLocal()
    try:
        if db.scalar(select(User).where(User.role == "admin")) is not None:
            return
        email = (settings.admin_email or "admin@damar-hosting.com").lower()
        if db.scalar(select(User).where(User.email == email)) is not None:
            return
        password = settings.admin_password or secrets.token_urlsafe(15)
        admin_user = User(
            email=email,
            username=settings.admin_username or "admin",
            password_hash=hash_password(password),
            display_name="Platform Admin",
            role="admin",
        )
        db.add(admin_user)
        db.commit()
        db.refresh(admin_user)
        accounts.ensure_free_subscription(db, admin_user)
        target = settings.data_dir / "initial_admin.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "DAMAR BOT HOSTING - initial admin\n"
            f"email: {email}\n"
            f"username: {admin_user.username}\n"
            f"password: {password}\n"
            "Change this password after the first login, then delete this file.\n",
            encoding="utf-8",
        )
        os.chmod(target, 0o600)
        logger.warning("initial admin created (%s); password written to %s", email, target)
    finally:
        db.close()


def _watchdog_loop() -> None:
    while not _watchdog_stop.wait(settings.watchdog_interval_seconds):
        try:
            runtime_manager.tick()
        except Exception:  # noqa: BLE001 - supervision must keep running
            logger.exception("watchdog tick failed")


def _log_build_identity() -> None:
    """Say at boot which files on disk this process is actually executing.

    A patch is only live if the interpreter imported the file it was written to. Editing a
    file proves nothing about the running app, so the app names its own modules, their
    paths and their hashes instead of leaving that to inference.
    """
    import hashlib
    import subprocess
    import sys

    from .services.runtime import manager as runtime_manager_module

    def describe(module) -> str:
        path = getattr(module, "__file__", "") or "?"
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
        except OSError:
            digest = "unreadable"
        return f"{path} sha256:{digest}"

    root = Path(__file__).resolve().parent.parent
    commit = ""
    try:
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = ""
    logger.warning("boot identity: app.main = %s", describe(sys.modules[__name__]))
    logger.warning("boot identity: supervisor = %s", describe(runtime_manager_module))
    logger.warning(
        "boot identity: build=%s git=%s executable=%s cwd=%s sys.path[0]=%s",
        os.environ.get("DAMAR_BUILD") or settings.version,
        commit or "no-git",
        sys.executable,
        os.getcwd(),
        (sys.path[0] if sys.path else ""),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _log_build_identity()
    init_db()
    _seed()
    _bootstrap_admin()
    global _watchdog_thread
    if runtime_gate.enabled:
        if runtime_gate.refresh():
            try:
                runtime_manager.reconcile()
            except Exception:  # noqa: BLE001
                logger.exception("runtime reconcile failed at startup")
            if settings.run_watchdog:
                _watchdog_thread = threading.Thread(target=_watchdog_loop, daemon=True, name="damar-watchdog")
                _watchdog_thread.start()
            logger.info(
                "this instance runs the bots (lease %r, runtime %s, watchdog every %ss)",
                runtime_gate.leadership.name, runtime_manager.runner.name, settings.watchdog_interval_seconds,
            )
        else:
            logger.info(
                "bot runtime is held by another instance (%s); this one serves the API and takes over when the lease frees",
                runtime_gate.leadership.holder_of() or "unknown",
            )
        # The supervisor keeps asking for the lease either way: that is the takeover path.
        threading.Thread(target=_supervisor_loop, daemon=True, name="damar-supervisor").start()
    else:
        logger.info("bot runtime disabled on this instance (DAMAR_BOT_RUNTIME_ENABLED=false); API only")
    _log_toolchain()
    yield
    _watchdog_stop.set()
    runtime_gate.release()
    runtime_manager.shutdown()


def _watchdog_loop() -> None:
    while not _watchdog_stop.wait(settings.watchdog_interval_seconds):
        if not runtime_gate.can_run_bots:
            continue
        try:
            runtime_manager.tick()
        except Exception:  # noqa: BLE001 - supervision must keep running
            logger.exception("watchdog tick failed")


def _supervisor_loop() -> None:
    """Fast pass: hold the lease, and a bot that should be running is back within seconds."""
    leading = runtime_gate.can_run_bots  # startup already reconciled when this instance leads
    while not _watchdog_stop.wait(max(1, settings.supervisor_interval_seconds)):
        try:
            if not runtime_gate.refresh():
                leading = False
                continue
            if not leading:
                leading = True
                logger.info("this instance now runs the bots (lease %r)", runtime_gate.leadership.name)
                runtime_manager.reconcile()
            runtime_manager.supervise()
        except Exception:  # noqa: BLE001 - supervision must keep running
            logger.exception("supervisor pass failed")


app = FastAPI(
    title=settings.app_name,
    version=settings.version,
    description="Backend for the DAMAR BOT HOSTING platform: accounts, bot uploads, isolated runtimes, logs and plans.",
    lifespan=lifespan,
)

origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    is_miniapp = path == "/miniapp" or path.startswith("/miniapp/")
    if path not in {"/healthz", "/readyz"} and not is_miniapp:
        ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() if settings.trust_proxy_headers else ""
        ip = ip or (request.client.host if request.client else "unknown")
        limiter = _auth_limiter if path.startswith("/api/v1/auth") else _general_limiter
        allowed, retry_after = limiter.check(ip)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "too many requests"},
                headers={"Retry-After": str(retry_after)},
            )
        length = request.headers.get("content-length")
        if length is not None and length.isdigit():
            if int(length) > (settings.max_upload_mb + 5) * 1024 * 1024:
                return JSONResponse(status_code=413, content={"detail": "payload too large"})
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if is_miniapp:
        # a Telegram Mini App runs inside Telegram's own frame and asks for the mic
        response.headers["Content-Security-Policy"] = (
            "frame-ancestors https://web.telegram.org https://*.telegram.org https://t.me"
        )
        response.headers["Permissions-Policy"] = "microphone=(self)"
    else:
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(plans.router)
app.include_router(bots.router)
app.include_router(miniapp.router)
app.include_router(admin.router)
app.include_router(system.router)
app.include_router(system.public_router)


# ---------- admin dashboard (built React app) ----------
STATIC_DIR = Path(__file__).resolve().parent / "static"
_RESERVED_PREFIXES = ("api/", "miniapp", "docs", "openapi.json", "redoc", "healthz", "readyz")

if (STATIC_DIR / "index.html").is_file():
    assets_dir = STATIC_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/", include_in_schema=False)
    def dashboard_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/{full_path:path}", include_in_schema=False)
    def dashboard_routes(full_path: str) -> FileResponse:
        if full_path.startswith(_RESERVED_PREFIXES):
            raise HTTPException(status_code=404, detail="Not found")
        candidate = (STATIC_DIR / full_path).resolve()
        if STATIC_DIR in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(STATIC_DIR / "index.html")
else:  # API-only mode (dashboard not built into the image)

    @app.get("/", include_in_schema=False)
    def root() -> dict:
        return {
            "service": settings.app_name,
            "version": settings.version,
            "runtime": runtime_manager.runner.name,
            "docs": "/docs",
        }


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), reload=False)
