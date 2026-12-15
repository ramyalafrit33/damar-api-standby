"""On-server APK storage: upload, hash, prune and serve. No APK ever passes through the app API."""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from fastapi import HTTPException, UploadFile

from ..config import get_settings

settings = get_settings()

CONTENT_TYPE = "application/vnd.android.package-archive"
CHUNK = 1024 * 1024


def releases_dir(platform: str) -> Path:
    folder = Path(settings.data_dir) / "releases" / platform
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def store_upload(platform: str, version_code: int, upload: UploadFile) -> tuple[Path, int, str]:
    """Stream the upload to disk under the size cap and return (path, bytes, sha256)."""
    cap = settings.max_release_mb * 1024 * 1024
    target = releases_dir(platform) / f"{version_code}.apk"
    digest = hashlib.sha256()
    size = 0
    try:
        with target.open("wb") as out:
            while True:
                chunk = upload.file.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > cap:
                    raise HTTPException(status_code=413, detail=f"الملف أكبر من {settings.max_release_mb} ميجا")
                digest.update(chunk)
                out.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="الملف فاضي")
    return target, size, digest.hexdigest()


def prune(platform: str, keep: int | None = None) -> list[str]:
    """Keep only the newest [keep] APK files for a platform; return the names removed."""
    keep = keep if keep is not None else settings.release_keep
    folder = releases_dir(platform)
    files = sorted(
        (p for p in folder.glob("*.apk")),
        key=lambda p: int(p.stem) if p.stem.isdigit() else 0,
        reverse=True,
    )
    removed = []
    for old in files[keep:]:
        try:
            old.unlink()
            removed.append(old.name)
        except OSError:
            pass
    return removed


def release_file(platform: str, filename: str) -> Path | None:
    if "/" in filename or ".." in filename:
        return None
    path = releases_dir(platform) / filename
    return path if path.is_file() else None
