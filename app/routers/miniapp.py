# -*- coding: utf-8 -*-
"""Mini App gateway.

The bot keeps its own logic and its own state; it also serves the Mini App UI and
its JSON API on a loopback port inside the same container. This router makes that
listener reachable from Telegram through the platform's public HTTPS host, so the
Mini App talks to the bot's real endpoints and not to a copy of them.

Nothing here touches bot data: the bot's own server authenticates every call with
Telegram's initData HMAC, exactly as it would behind any reverse proxy.
"""
from __future__ import annotations

import os
import urllib.error
import urllib.request
from pathlib import Path

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..config import get_settings
from ..db import get_db
from ..models import Bot, BotStatus, User
from ..ratelimit import SlidingWindowLimiter
from ..security import decode_token

router = APIRouter(prefix="/miniapp", tags=["miniapp"])
settings = get_settings()

DEFAULT_PORT = int(os.getenv("MINIAPP_PORT", "8791"))
TIMEOUT = float(os.getenv("MINIAPP_TIMEOUT", "180"))
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}
FRAME_ANCESTORS = (
    "frame-ancestors https://web.telegram.org https://*.telegram.org https://t.me"
)
NOT_READY = "الواجهة مش جاهزة دلوقتي. اقفل الرسالة وافتحها تاني بعد شوية."
MAX_BODY = 2 * 1024 * 1024
# The bot may only point the proxy at a port in this band, never at the platform's own.
PORT_MIN = int(os.getenv("MINIAPP_PORT_MIN", "8790"))
PORT_MAX = int(os.getenv("MINIAPP_PORT_MAX", "8999"))
_miniapp_limiter = SlidingWindowLimiter(int(os.getenv("MINIAPP_RATE_PER_MINUTE", "120")))


def _bot_for(bot_id: str, request: Request, db: Session) -> Bot:
    """The bot this request may reach: it must exist, and a signed-in caller must own it.

    Telegram itself sends no platform token (the bot authenticates its own Mini App with
    initData HMAC), so an anonymous call is allowed only for a bot that really exists and
    is running. A caller who does present a token must own the bot.
    """
    safe = "".join(ch for ch in bot_id if ch.isalnum() or ch in "-_")
    if not safe or safe != bot_id:
        raise HTTPException(status_code=404, detail="Not found")
    bot = db.get(Bot, safe)
    if bot is None:
        raise HTTPException(status_code=404, detail="Not found")

    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        try:
            payload = decode_token(token, expected_type="access")
        except jwt.InvalidTokenError:
            raise HTTPException(status_code=401, detail="Not authenticated")
        user = db.get(User, payload.get("sub"))
        if user is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        if user.role != "admin" and bot.user_id != user.id:
            raise HTTPException(status_code=403, detail="Not your bot")

    if bot.status not in BotStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=NOT_READY)
    return bot


def _port_for(bot: Bot) -> int:
    """Each bot writes its own listener port next to its source; fall back to the default."""
    marker = Path(settings.data_dir) / "bots" / bot.id / "src" / "miniapp.port"
    try:
        port = int(marker.read_text(encoding="utf-8").strip())
    except Exception:
        return DEFAULT_PORT
    if not (PORT_MIN <= port <= PORT_MAX):
        raise HTTPException(status_code=409, detail=NOT_READY)
    platform_port = int(os.getenv("PORT", "8000") or 8000)
    if port == platform_port:
        raise HTTPException(status_code=409, detail=NOT_READY)
    return port


def _forward(bot_id: str, path: str, request: Request, body: bytes, db: Session) -> Response:
    bot = _bot_for(bot_id, request, db)
    allowed, retry_after = _miniapp_limiter.check(f"miniapp:{bot.id}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="too many requests",
            headers={"Retry-After": str(retry_after)},
        )
    port = _port_for(bot)
    url = f"http://127.0.0.1:{port}/{path.lstrip('/')}"
    if request.url.query:
        url += f"?{request.url.query}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
    upstream = urllib.request.Request(url, data=body or None, headers=headers, method=request.method)
    try:
        with urllib.request.urlopen(upstream, timeout=TIMEOUT) as response:
            payload = response.read()
            media = response.headers.get("content-type", "application/octet-stream")
            status = response.status
    except urllib.error.HTTPError as exc:
        payload = exc.read() or b"{}"
        media = exc.headers.get("content-type", "application/json")
        status = exc.code
    except Exception:
        raise HTTPException(status_code=502, detail=NOT_READY)

    out = Response(content=payload, status_code=status, media_type=media.split(";")[0])
    out.headers["Content-Security-Policy"] = FRAME_ANCESTORS
    out.headers["Permissions-Policy"] = "microphone=(self)"
    out.headers["Cache-Control"] = "no-store"
    return out


@router.api_route("/{bot_id}", methods=["GET", "HEAD"], include_in_schema=False)
@router.api_route("/{bot_id}/", methods=["GET", "HEAD"], include_in_schema=False)
async def miniapp_index(bot_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    return await run_in_threadpool(_forward, bot_id, "", request, b"", db)


@router.api_route("/{bot_id}/{path:path}", methods=["GET", "POST", "HEAD"], include_in_schema=False)
async def miniapp_proxy(bot_id: str, path: str, request: Request, db: Session = Depends(get_db)) -> Response:
    if ".." in path:
        raise HTTPException(status_code=404, detail="Not found")
    body = b"" if request.method in ("GET", "HEAD") else await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413, detail="payload too large")
    return await run_in_threadpool(_forward, bot_id, path, request, body, db)
