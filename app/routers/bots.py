"""Bot CRUD, file upload, deploy and runtime control."""
from __future__ import annotations

import logging

import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import client_ip, get_current_user, require_bot_runtime
from ..models import Bot, BotLog, BotStatus, User
from ..schemas import (
    BotCreate,
    BotLogOut,
    BotOut,
    BotStats,
    BotUpdate,
    DeployResponse,
    UploadResult,
)
from ..services import accounts, detector, storage
from ..services.objectstore import get_store
from ..services import maintenance
from ..services.activity import log_activity
from ..services.runtime.manager import RuntimeManager

logger = logging.getLogger("damar.bots")

router = APIRouter(prefix="/api/v1/bots", tags=["bots"])
settings = get_settings()

UPLOAD_SUFFIXES = {".zip", ".py", ".js", ".mjs", ".cjs"}


def _manager() -> RuntimeManager:
    from ..main import runtime_manager

    return runtime_manager


def _own_bot(db: Session, user: User, bot_id: str) -> Bot:
    bot = db.get(Bot, bot_id)
    if bot is None or bot.status == BotStatus.DELETED:
        raise HTTPException(status_code=404, detail="bot not found")
    if bot.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=404, detail="bot not found")
    return bot


def _safe_entrypoint(value: str) -> str:
    value = (value or "").strip().replace("\\", "/")
    if not value:
        raise HTTPException(status_code=400, detail="entrypoint is required")
    parts = value.split("/")
    if value.startswith("/") or ".." in parts:
        raise HTTPException(status_code=400, detail="entrypoint must be a relative path inside the bot folder")
    return value


@router.post("", response_model=BotOut, status_code=status.HTTP_201_CREATED)
def create_bot(
    payload: BotCreate,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Bot:
    try:
        plan = accounts.check_can_create_bot(db, user)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if payload.language not in (plan.allowed_languages or []):
        raise HTTPException(status_code=403, detail=f"{payload.language} is not allowed on your plan")
    bot = Bot(
        user_id=user.id,
        name=payload.name,
        language=payload.language,
        entrypoint=payload.entrypoint or "",
        status=BotStatus.DRAFT,
        status_message="created; upload files next",
        memory_limit_mb=plan.max_ram_mb,
        cpu_limit=plan.max_cpu,
        image_tag="",
        container_name="",
        network_name="",
    )
    db.add(bot)
    db.commit()
    db.refresh(bot)
    bot.image_tag = f"damar-bot-{bot.id}:latest"
    bot.container_name = f"damar-bot-{bot.id[:12]}"
    bot.network_name = f"damar-net-{bot.id[:12]}"
    db.commit()
    db.refresh(bot)
    log_activity(db, user, "bot.created", f"{bot.name} ({bot.language})", client_ip(request))
    return bot


@router.get("", response_model=list[BotOut])
def list_bots(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[Bot]:
    return list(
        db.scalars(
            select(Bot).where(Bot.user_id == user.id, Bot.status != BotStatus.DELETED).order_by(Bot.created_at.desc())
        ).all()
    )


@router.get("/{bot_id}", response_model=BotOut)
def get_bot(bot_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Bot:
    return _own_bot(db, user, bot_id)


@router.patch("/{bot_id}", response_model=BotOut)
def update_bot(
    bot_id: str,
    payload: BotUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Bot:
    bot = _own_bot(db, user, bot_id)
    if payload.name is not None:
        bot.name = payload.name.strip()
    if payload.entrypoint is not None:
        bot.entrypoint = _safe_entrypoint(payload.entrypoint)
    if payload.env_vars is not None:
        cleaned = {}
        for key, value in payload.env_vars.items():
            key = str(key).strip()
            if not key or not key.replace("_", "").isalnum() or len(key) > 64:
                raise HTTPException(status_code=400, detail=f"invalid env var name: {key}")
            cleaned[key] = str(value)[:2000]
        bot.env_vars = cleaned
    if payload.auto_restart is not None:
        bot.auto_restart = payload.auto_restart
    db.commit()
    db.refresh(bot)
    return bot


@router.post("/{bot_id}/files", response_model=UploadResult)
async def upload_files(
    bot_id: str,
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UploadResult:
    bot = _own_bot(db, user, bot_id)
    if bot.status in BotStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="stop the bot before uploading new files")

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in UPLOAD_SUFFIXES:
        raise HTTPException(status_code=400, detail="upload a .zip archive or a single .py/.js file")

    try:
        accounts.check_storage(db, user, 0)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    try:
        saved = storage.save_upload(file.filename or "upload", file.file, bot_id)
    except storage.UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    store = get_store()
    archive_key = f"bots/{bot_id}/{int(__import__('time').time())}-{Path(file.filename or 'upload').name}"
    try:
        store.put_file(saved, archive_key)
        bot.archive_key = archive_key
        db.commit()
    except Exception:  # noqa: BLE001 - archiving is best effort, the upload still works
        pass

    src = storage.reset_bot_src(bot_id)
    try:
        if suffix == ".zip":
            result = storage.extract_zip(saved, src)
        else:
            result = storage.save_single_file(saved, src)
    except storage.UploadError as exc:
        shutil.rmtree(src, ignore_errors=True)
        src.mkdir(parents=True, exist_ok=True)
        saved.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        saved.unlink(missing_ok=True)

    findings = detector.scan_tree(src)
    blocked = detector.is_blocked(findings)
    bot.scan_findings = detector.as_dicts(findings)
    bot.storage_bytes = storage.dir_size(src)

    try:
        accounts.check_storage(db, user, bot.storage_bytes)
    except PermissionError as exc:
        shutil.rmtree(src, ignore_errors=True)
        src.mkdir(parents=True, exist_ok=True)
        bot.storage_bytes = 0
        bot.status = BotStatus.DRAFT
        bot.status_message = "upload rejected: storage limit"
        db.commit()
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    # Keep the durable copy in the database: any host can rebuild this bot from it,
    # which is what lets a standby with an empty disk start the existing bots.
    if not blocked:
        try:
            from ..services import bundles

            bundles.save_bundle(db, bot.id)
        except Exception as exc:  # noqa: BLE001 - the upload itself already succeeded
            logger.warning("could not store the bot bundle for %s: %s", bot.id, exc)

    candidates = storage.find_entrypoints(src, bot.language)
    if blocked:
        shutil.rmtree(src, ignore_errors=True)
        src.mkdir(parents=True, exist_ok=True)
        bot.storage_bytes = 0
        bot.status = BotStatus.ERROR
        bot.status_message = "upload blocked by the security scan"
        db.commit()
        try:
            store.delete(archive_key)
        except Exception:  # noqa: BLE001
            pass
        log_activity(db, user, "bot.upload_blocked", bot.name, client_ip(request))
        return UploadResult(
            bot_id=bot.id,
            files=0,
            bytes=0,
            entrypoint=bot.entrypoint,
            candidates=candidates,
            findings=bot.scan_findings,
            blocked=True,
        )

    if not bot.entrypoint:
        bot.entrypoint = candidates[0] if candidates else ""
    elif not (src / bot.entrypoint).is_file() and candidates:
        bot.entrypoint = candidates[0]
    bot.status = BotStatus.DRAFT
    bot.status_message = "files uploaded; deploy to run"
    bot.last_error = ""
    db.commit()
    db.refresh(bot)
    log_activity(db, user, "bot.uploaded", f"{bot.name}: {result.files} files", client_ip(request))
    return UploadResult(
        bot_id=bot.id,
        files=result.files,
        bytes=result.bytes,
        entrypoint=bot.entrypoint,
        candidates=candidates,
        findings=bot.scan_findings,
        blocked=False,
    )


@router.post("/{bot_id}/deploy", response_model=DeployResponse, status_code=status.HTTP_202_ACCEPTED)
def deploy_bot(
    bot_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _runtime: None = Depends(require_bot_runtime),
) -> DeployResponse:
    closed = maintenance.block(db)
    if closed is not None:
        raise HTTPException(status_code=503, detail=closed)
    bot = _own_bot(db, user, bot_id)
    if bot.status in BotStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="bot is already active")
    src = storage.bot_src_dir(bot.id)
    if not any(src.iterdir()) and bot.archive_key:
        # Local copy is gone (fresh volume, cleaned disk): restore from object storage.
        restored = storage.bot_dir(bot.id) / "restore.zip"
        if get_store().get_file(bot.archive_key, restored):
            try:
                storage.extract_zip(restored, src)
            except storage.UploadError:
                pass
            finally:
                restored.unlink(missing_ok=True)
    if not any(src.iterdir()):
        raise HTTPException(status_code=400, detail="upload the bot files first")
    if not bot.entrypoint or not (src / bot.entrypoint).is_file():
        raise HTTPException(status_code=400, detail="entrypoint file is missing; set a valid entrypoint")
    if any(f.get("severity") == "block" for f in (bot.scan_findings or [])):
        raise HTTPException(status_code=400, detail="uploaded files are flagged by the security scan")
    if accounts.active_subscription(db, user.id) is None:
        raise HTTPException(status_code=403, detail=accounts.RENEWAL_MESSAGE)

    plan, _sub = accounts.quota_for(db, user)
    bot.memory_limit_mb = min(bot.memory_limit_mb or plan.max_ram_mb, plan.max_ram_mb)
    bot.cpu_limit = min(bot.cpu_limit or plan.max_cpu, plan.max_cpu)
    bot.status = BotStatus.QUEUED
    bot.status_message = "queued for deploy"
    db.commit()
    started = _manager().submit_deploy(bot.id)
    if not started:
        raise HTTPException(status_code=409, detail="a deploy is already running for this bot")
    log_activity(db, user, "bot.deploy", bot.name, client_ip(request))
    return DeployResponse(bot_id=bot.id, status=BotStatus.QUEUED, message="deploy queued")


@router.post("/{bot_id}/start", response_model=DeployResponse)
def start_bot(
    bot_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _runtime: None = Depends(require_bot_runtime),
) -> DeployResponse:
    closed = maintenance.block(db)
    if closed is not None:
        raise HTTPException(status_code=503, detail=closed)
    bot = _own_bot(db, user, bot_id)
    if bot.status in BotStatus.ACTIVE:
        return DeployResponse(bot_id=bot.id, status=bot.status, message="already active")
    if not bot.entrypoint:
        raise HTTPException(status_code=400, detail="set an entrypoint first")
    if accounts.active_subscription(db, user.id) is None:
        raise HTTPException(status_code=403, detail=accounts.RENEWAL_MESSAGE)
    result = _manager().start_existing(bot.id)
    db.refresh(bot)
    return DeployResponse(bot_id=bot.id, status=bot.status, message=result)


@router.post("/{bot_id}/stop", response_model=DeployResponse)
def stop_bot(
    bot_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _runtime: None = Depends(require_bot_runtime),
) -> DeployResponse:
    bot = _own_bot(db, user, bot_id)
    result = _manager().stop(bot.id)
    db.refresh(bot)
    return DeployResponse(bot_id=bot.id, status=bot.status, message=result)


@router.post("/{bot_id}/restart", response_model=DeployResponse)
def restart_bot(
    bot_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _runtime: None = Depends(require_bot_runtime),
) -> DeployResponse:
    bot = _own_bot(db, user, bot_id)
    if accounts.active_subscription(db, user.id) is None:
        raise HTTPException(status_code=403, detail="no active subscription")
    result = _manager().restart(bot.id)
    db.refresh(bot)
    if result != "running":
        # Never answer 200 for a restart that did not produce a live process.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"تعذّر تشغيل البوت: {result}",
        )
    return DeployResponse(bot_id=bot.id, status=bot.status, message=result)


@router.get("/{bot_id}/logs", response_model=list[BotLogOut])
def bot_logs(
    bot_id: str,
    limit: int = 200,
    after_id: int = 0,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[BotLog]:
    bot = _own_bot(db, user, bot_id)
    _manager().collect_logs(bot.id)
    limit = max(1, min(limit, 1000))
    query = select(BotLog).where(BotLog.bot_id == bot.id)
    if after_id:
        query = query.where(BotLog.id > after_id)
    return list(db.scalars(query.order_by(BotLog.id.desc()).limit(limit)).all())[::-1]


@router.get("/{bot_id}/stats", response_model=BotStats)
def bot_stats(bot_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> BotStats:
    bot = _own_bot(db, user, bot_id)
    manager = _manager()
    usage = manager.stats(bot.id)
    state = manager.state(bot.id)
    uptime = None
    if state.running and state.started_at is not None:
        from ..models import utcnow

        uptime = int((utcnow() - state.started_at).total_seconds())
    return BotStats(
        bot_id=bot.id,
        status=bot.status,
        cpu_percent=usage.cpu_percent,
        memory_mb=usage.memory_mb,
        memory_limit_mb=bot.memory_limit_mb,
        storage_bytes=bot.storage_bytes,
        uptime_seconds=uptime,
        restart_count=bot.restart_count,
    )


@router.delete("/{bot_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_bot(
    bot_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _runtime: None = Depends(require_bot_runtime),
) -> None:
    bot = _own_bot(db, user, bot_id)
    name = bot.name
    _manager().remove(bot.id)
    log_activity(db, user, "bot.deleted", name, client_ip(request))
    return None
