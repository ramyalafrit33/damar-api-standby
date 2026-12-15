"""Bot files kept in the database, so any host can rebuild a bot from scratch."""
from __future__ import annotations

import hashlib
import io
import logging
import zipfile
from pathlib import Path

from ..config import get_settings
from ..models import BotBundle
from .storage import bot_src_dir

logger = logging.getLogger("damar.bundles")
settings = get_settings()

MAX_BUNDLE_BYTES = 25 * 1024 * 1024


class BundleTooLarge(RuntimeError):
    """The bot's files exceed the stored-bundle limit."""


def zip_directory(src: Path) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(src.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(src).as_posix())
    return buffer.getvalue()


def save_bundle(db, bot_id: str) -> int:
    """Store the bot's current files as a compressed blob. Returns the byte size."""
    src = bot_src_dir(bot_id)
    if not src.exists():
        return 0
    payload = zip_directory(src)
    if len(payload) > MAX_BUNDLE_BYTES:
        raise BundleTooLarge(
            f"the bot's files are {len(payload) // (1024 * 1024)} MB compressed; "
            f"the limit for stored files is {MAX_BUNDLE_BYTES // (1024 * 1024)} MB"
        )
    digest = hashlib.sha256(payload).hexdigest()
    row = db.get(BotBundle, bot_id)
    if row is None:
        row = BotBundle(bot_id=bot_id, content=payload, size_bytes=len(payload), sha256=digest)
        db.add(row)
    else:
        row.content = payload
        row.size_bytes = len(payload)
        row.sha256 = digest
    db.commit()
    return len(payload)


def has_bundle(db, bot_id: str) -> bool:
    return db.get(BotBundle, bot_id) is not None


def materialise(db, bot_id: str, dest: Path | None = None) -> int:
    """Rebuild the bot's files from the database. Returns how many files were written."""
    row = db.get(BotBundle, bot_id)
    if row is None:
        return 0
    target = dest or bot_src_dir(bot_id)
    target.mkdir(parents=True, exist_ok=True)
    written = 0
    with zipfile.ZipFile(io.BytesIO(row.content)) as archive:
        for info in archive.infolist():
            name = info.filename
            if name.startswith("/") or ".." in Path(name).parts:
                continue
            path = target / name
            if info.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.read(info))
            written += 1
    logger.info("materialised bot %s from the database (%s files)", bot_id, written)
    return written


def restore_if_missing(db, bot_id: str) -> bool:
    """If the host has lost the bot's files, put them back from the database."""
    src = bot_src_dir(bot_id)
    if src.exists() and any(p.is_file() for p in src.rglob("*")):
        return False
    return materialise(db, bot_id) > 0
