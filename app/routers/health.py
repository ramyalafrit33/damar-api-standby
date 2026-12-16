"""Liveness and readiness probes."""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..services.runtime.manager import RuntimeManager

router = APIRouter(tags=["health"])
settings = get_settings()


def _manager() -> RuntimeManager:
    from ..main import runtime_manager

    return runtime_manager


def build_id() -> str:
    """The identifier of the running build: explicit env first, then the platform's sha."""
    explicit = (os.environ.get("DAMAR_BUILD") or settings.build or "").strip()
    if explicit:
        return explicit
    for name in ("RAILWAY_GIT_COMMIT_SHA", "GIT_COMMIT_SHA", "SOURCE_VERSION", "GIT_SHA"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value[:12]
    return settings.version


@router.get("/healthz")
def healthz() -> dict:
    return {
        "status": "ok",
        "version": settings.version,
        "build": build_id(),
        # The hash of the supervisor file this process actually imported. A patch is only
        # live if this matches the file it was written to, so the running app says which
        # copy of the code it is executing instead of leaving it to inference.
        "supervisor_sha256_16": _supervisor_digest(),
    }


def _supervisor_digest() -> str:
    from ..services.runtime import manager as runtime_manager_module

    path = getattr(runtime_manager_module, "__file__", "") or ""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
    except OSError:
        return "unreadable"


@router.get("/readyz")
def readyz(db: Session = Depends(get_db)) -> dict:
    db.execute(text("SELECT 1"))
    disk = shutil.disk_usage(str(settings.data_dir))
    manager = _manager()
    return {
        "status": "ready",
        "database": "ok",
        "runtime": manager.runner.name,
        "disk_free_mb": round(disk.free / (1024 * 1024), 1),
        # Bots that build audio (WAV -> Telegram voice note) rely on the image's ffmpeg.
        # A file called ffmpeg on PATH proves nothing; report whether it actually runs.
        "ffmpeg": _ffmpeg_works(),
    }


_FFMPEG_PROBE: dict = {"at": 0.0, "ok": False}


def _ffmpeg_works() -> bool:
    """True only when ffmpeg runs, not when a binary of that name exists.

    This host once had /usr/bin/ffmpeg present and unable to map its own libraries, so
    readiness said ready while every conversion failed. Probed at most once a minute,
    because readyz is polled and the box has a small CPU budget.
    """
    import subprocess
    import time

    now = time.monotonic()
    if now - float(_FFMPEG_PROBE.get("at") or 0) < 60:
        return bool(_FFMPEG_PROBE.get("ok"))
    exe = shutil.which("ffmpeg")
    ok = False
    if exe:
        try:
            proc = subprocess.run([exe, "-version"], capture_output=True, timeout=15)
            ok = proc.returncode == 0
        except Exception:  # noqa: BLE001 - a probe must never break readiness
            ok = False
    _FFMPEG_PROBE.update({"at": now, "ok": ok})
    return ok
