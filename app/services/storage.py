"""Upload storage and hardened archive extraction."""
from __future__ import annotations

import os
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from ..config import get_settings

settings = get_settings()

BLOCKED_EXTENSIONS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".msi", ".bat", ".cmd", ".com", ".scr",
    ".apk", ".ipa", ".deb", ".rpm", ".jar", ".war", ".class", ".ps1", ".vbs", ".elf",
    ".img", ".iso", ".dmg", ".pkg",
}
ALLOWED_TEXT_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".json", ".txt", ".md", ".cfg", ".ini", ".toml",
    ".yaml", ".yml", ".env", ".example", ".sh", ".lock", ".csv", ".xml", ".html", ".sql",
}


class UploadError(Exception):
    """Raised when an upload is rejected; message is safe to show to the user."""


@dataclass
class ExtractResult:
    files: int
    bytes: int
    root: Path


def bot_dir(bot_id: str) -> Path:
    path = settings.data_dir / "bots" / bot_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def bot_src_dir(bot_id: str) -> Path:
    path = bot_dir(bot_id) / "src"
    path.mkdir(parents=True, exist_ok=True)
    return path


def reset_bot_src(bot_id: str) -> Path:
    src = bot_dir(bot_id) / "src"
    if src.exists():
        shutil.rmtree(src)
    src.mkdir(parents=True, exist_ok=True)
    return src


def save_upload(filename: str, stream, bot_id: str, max_bytes: int | None = None) -> Path:
    """Stream an UploadFile to disk without trusting its declared size."""
    limit = (max_bytes if max_bytes is not None else settings.max_upload_mb * 1024 * 1024)
    safe_name = Path(filename or "upload.bin").name
    if not safe_name or safe_name in {".", ".."}:
        raise UploadError("invalid file name")
    dest = bot_dir(bot_id) / f"upload-{os.urandom(4).hex()}-{safe_name}"
    written = 0
    with dest.open("wb") as fh:
        while True:
            chunk = stream.read(1024 * 256)
            if not chunk:
                break
            written += len(chunk)
            if written > limit:
                fh.close()
                dest.unlink(missing_ok=True)
                raise UploadError(f"file exceeds {limit // (1024 * 1024)} MB limit")
            fh.write(chunk)
    if written == 0:
        dest.unlink(missing_ok=True)
        raise UploadError("empty file")
    return dest


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == 0o120000


def _safe_target(dest_root: Path, name: str) -> Path:
    # Normalise separators, reject absolute paths and traversal.
    normalised = name.replace("\\", "/")
    if normalised.startswith("/") or normalised.startswith("~"):
        raise UploadError(f"absolute path in archive: {name}")
    if any(part == ".." for part in normalised.split("/")):
        raise UploadError(f"path traversal in archive: {name}")
    target = (dest_root / normalised).resolve()
    root = dest_root.resolve()
    if root != target and root not in target.parents:
        raise UploadError(f"path escapes target directory: {name}")
    return target


def extract_zip(archive: Path, dest_root: Path) -> ExtractResult:
    """Extract a zip with limits on entry count, size, ratio and entry types."""
    dest_root.mkdir(parents=True, exist_ok=True)
    max_total = settings.max_uncompressed_mb * 1024 * 1024
    max_file = settings.max_file_mb * 1024 * 1024
    total = 0
    files = 0
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise UploadError("not a valid zip archive") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > settings.max_zip_entries:
            raise UploadError(f"archive has too many entries (max {settings.max_zip_entries})")
        for info in infos:
            if info.is_dir():
                continue
            if _is_symlink(info):
                raise UploadError(f"symlink entry rejected: {info.filename}")
            if info.flag_bits & 0x1:
                raise UploadError(f"encrypted entry rejected: {info.filename}")
            if info.file_size > max_file:
                raise UploadError(f"entry too large: {info.filename}")
            if info.compress_size > 0 and info.file_size / info.compress_size > settings.max_compression_ratio:
                raise UploadError(f"suspicious compression ratio: {info.filename}")
            target = _safe_target(dest_root, info.filename)
            suffix = target.suffix.lower()
            if suffix in BLOCKED_EXTENSIONS:
                raise UploadError(f"blocked file type: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with zf.open(info) as src, target.open("wb") as out:
                while True:
                    chunk = src.read(1024 * 256)
                    if not chunk:
                        break
                    written += len(chunk)
                    total += len(chunk)
                    if written > max_file:
                        raise UploadError(f"entry too large after extraction: {info.filename}")
                    if total > max_total:
                        raise UploadError(f"archive exceeds {settings.max_uncompressed_mb} MB uncompressed")
                    out.write(chunk)
            files += 1
    if files == 0:
        raise UploadError("archive contains no files")
    return ExtractResult(files=files, bytes=total, root=dest_root)


def save_single_file(upload_path: Path, dest_root: Path) -> ExtractResult:
    dest_root.mkdir(parents=True, exist_ok=True)
    suffix = upload_path.suffix.lower()
    if suffix in BLOCKED_EXTENSIONS:
        raise UploadError(f"blocked file type: {suffix}")
    target = dest_root / Path(upload_path.name.split("-", 2)[-1]).name
    shutil.move(str(upload_path), target)
    size = target.stat().st_size
    return ExtractResult(files=1, bytes=size, root=dest_root)


def dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                continue
    return total


def find_entrypoints(root: Path, language: str) -> list[str]:
    """List plausible entry files, shallowest first."""
    patterns = ["main.py", "bot.py", "app.py", "run.py", "start.py", "index.js", "main.js", "bot.js", "app.js", "index.mjs"]
    suffix = ".py" if language == "python" else ".js"
    found: list[str] = []
    for pattern in patterns:
        for path in root.rglob(pattern):
            if path.is_file():
                found.append(str(path.relative_to(root)))
    if not found:
        for path in sorted(root.rglob(f"*{suffix}")):
            if path.is_file() and "node_modules" not in path.parts and "venv" not in path.parts:
                found.append(str(path.relative_to(root)))
    # A zip usually wraps everything in one top folder; prefer the shallowest file.
    found.sort(key=lambda p: (p.count("/"), len(p)))
    return found
