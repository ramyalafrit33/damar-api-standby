"""Which instance runs the bots: a database lease, renewed every supervisor pass.

Two API containers pointed at the same database must never both spawn a bot process:
two processes polling the same Telegram token answer each other's updates and the bot
breaks. So an instance runs bots only while it holds the ``runtime_leases`` row for the
platform. The lease expires on its own if the holder dies, which is what makes the
second instance take over automatically instead of needing anyone to promote it.

The lease lives in the database both instances already share, so there is one clock
(the database's rows) and one winner. An instance that is disabled with
``DAMAR_BOT_RUNTIME_ENABLED=false`` never asks for it and never runs a bot.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from ...config import get_settings
from ...db import SessionLocal
from ...models import RuntimeLease, utcnow

logger = logging.getLogger("damar.runtime.leadership")
settings = get_settings()

RUNTIME_LEASE_NAME = "bots"


def _lease_setting(name: str) -> str:
    """A lease setting from config when it is declared there, else straight from the
    environment, so this module works on a config.py that predates these settings."""
    value = getattr(settings, name.lower(), "")
    if value:
        return str(value)
    return os.environ.get(f"DAMAR_{name}", "") or ""


def default_holder() -> str:
    """A name no other process can share: host, pid and a random suffix."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Leadership:
    """Take, renew and give back the bot-runtime lease."""

    def __init__(self, session_factory=SessionLocal, name: str | None = None,
                 ttl_seconds: int | None = None, holder: str | None = None,
                 clock=utcnow) -> None:
        self.session_factory = session_factory
        self.name = name or settings.runtime_lease_name or RUNTIME_LEASE_NAME
        self.ttl_seconds = max(5, ttl_seconds if ttl_seconds is not None else settings.runtime_lease_seconds)
        self.holder = holder or default_holder()
        self._clock = clock
        self._leader = False
        self._expires_at: datetime | None = None

    # ---------- state ----------
    @property
    def is_leader(self) -> bool:
        return self._leader

    @property
    def expires_at(self) -> datetime | None:
        return self._expires_at

    def _win(self, until: datetime) -> bool:
        if not self._leader:
            logger.info("acquired the bot runtime lease %r as %s", self.name, self.holder)
        self._leader = True
        self._expires_at = until
        return True

    def _lose(self, reason: str) -> bool:
        if self._leader:
            logger.warning("lost the bot runtime lease %r: %s", self.name, reason)
        self._leader = False
        self._expires_at = None
        return False

    # ---------- lease ----------
    def acquire(self) -> bool:
        """Try to take or renew the lease. True means this instance may run bots."""
        now = self._clock()
        until = now + timedelta(seconds=self.ttl_seconds)
        session = self.session_factory()
        try:
            taken = session.execute(
                update(RuntimeLease)
                .where(RuntimeLease.name == self.name)
                .where(or_(RuntimeLease.holder == self.holder, RuntimeLease.expires_at <= now))
                .values(holder=self.holder, expires_at=until, updated_at=now)
                .execution_options(synchronize_session=False)
            ).rowcount
            if taken:
                session.commit()
                return self._win(until)
            # No row was updated: either another instance holds a live lease, or this is
            # the very first start and the row does not exist yet.
            exists = session.execute(
                select(RuntimeLease.name).where(RuntimeLease.name == self.name)
            ).first()
            if exists is None:
                session.add(RuntimeLease(name=self.name, holder=self.holder, expires_at=until, updated_at=now))
                try:
                    session.commit()
                except IntegrityError:
                    session.rollback()
                    return self._lose("another instance created the lease first")
                return self._win(until)
            session.commit()
            return self._lose("another instance holds the lease")
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def release(self) -> None:
        """Give the lease up now, so the other instance can take over without waiting."""
        session = self.session_factory()
        try:
            session.execute(
                update(RuntimeLease)
                .where(RuntimeLease.name == self.name)
                .where(RuntimeLease.holder == self.holder)
                .values(expires_at=self._clock())
                .execution_options(synchronize_session=False)
            )
            session.commit()
        except Exception:  # noqa: BLE001 - shutdown must never raise
            session.rollback()
            logger.exception("could not release the bot runtime lease")
        finally:
            session.close()
        self._lose("released")

    def holder_of(self) -> str | None:
        """Who holds the lease right now, as recorded in the database."""
        session = self.session_factory()
        try:
            row = session.execute(
                select(RuntimeLease.holder, RuntimeLease.expires_at).where(RuntimeLease.name == self.name)
            ).first()
            if row is None:
                return None
            holder, expires_at = row
            return holder if expires_at > self._clock() else None
        finally:
            session.close()




# --------------------------------------------------------------------------- cloudflare
#
# The lease row in Postgres keeps the database awake: it is renewed every supervisor
# pass, so Neon never sees the five idle minutes it needs to suspend, and a free project
# burns its monthly compute hours in about two thirds of a month. Moving the lease to
# Cloudflare takes the one always-on write off the database, so Neon sleeps whenever
# nobody is using it. Same semantics: one holder, a ~30 s expiry, automatic takeover.
#
# The backend is selectable with DAMAR_LEASE_BACKEND (postgres, the default, or
# cloudflare) so the database lease stays as the fallback if the Cloudflare one misbehaves.


class CloudflareLeadership:
    """The same lease, held by a Cloudflare Durable Object instead of a database row.

    Fails closed: if the lease service cannot be reached, this instance does not run
    bots. Two holders polling one Telegram token break the bot, so an unconfirmed lease
    must never be treated as held.
    """

    def __init__(self, url: str | None = None, secret: str | None = None, name: str | None = None,
                 ttl_seconds: int | None = None, holder: str | None = None, clock=utcnow,
                 timeout: float = 5.0) -> None:
        self.url = (url or _lease_setting("LEASE_URL") or "").rstrip("/")
        self.secret = secret if secret is not None else _lease_setting("LEASE_SECRET")
        self.name = name or settings.runtime_lease_name or RUNTIME_LEASE_NAME
        self.ttl_seconds = max(5, ttl_seconds if ttl_seconds is not None else settings.runtime_lease_seconds)
        self.holder = holder or default_holder()
        self._clock = clock
        self._timeout = timeout
        self._leader = False
        self._expires_at: datetime | None = None

    @property
    def is_leader(self) -> bool:
        return self._leader

    @property
    def expires_at(self) -> datetime | None:
        return self._expires_at

    def _call(self, action: str, **extra) -> dict | None:
        if not self.url:
            logger.warning("the Cloudflare lease is selected but DAMAR_LEASE_URL is empty")
            return None
        body = json.dumps({"action": action, "name": self.name, "holder": self.holder,
                           "ttl": self.ttl_seconds, **extra}).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={"content-type": "application/json", "x-damar-lease": self.secret or ""},
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return json.loads(response.read().decode() or "{}")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logger.warning("the Cloudflare lease is unreachable: %s", exc)
            return None

    def _win(self, expires_at: datetime | None) -> bool:
        if not self._leader:
            logger.info("acquired the bot runtime lease %r as %s", self.name, self.holder)
        self._leader = True
        self._expires_at = expires_at or (self._clock() + timedelta(seconds=self.ttl_seconds))
        return True

    def _lose(self, reason: str) -> bool:
        if self._leader:
            logger.warning("lost the bot runtime lease %r: %s", self.name, reason)
        self._leader = False
        self._expires_at = None
        return False

    def acquire(self) -> bool:
        answer = self._call("acquire")
        if answer is None:
            # Fail closed: no confirmation, no bots.
            return self._lose("the lease service could not be reached")
        if not answer.get("granted"):
            holder = answer.get("holder") or "another instance"
            return self._lose(f"another instance holds the lease ({holder})")
        expires = answer.get("expires_at")
        until = None
        if isinstance(expires, (int, float)):
            until = datetime.fromtimestamp(float(expires), tz=timezone.utc).replace(tzinfo=None)
        return self._win(until)

    def release(self) -> None:
        self._call("release")
        self._lose("released")

    def holder_of(self) -> str | None:
        answer = self._call("holder")
        return (answer or {}).get("holder") or None


def make_leadership(backend: str | None = None, **kwargs):
    """Pick the lease backend. Postgres stays the default; Cloudflare is opt-in."""
    choice = (backend or _lease_setting("LEASE_BACKEND") or "postgres").strip().lower()
    logger.info("bot runtime lease backend selected: %s", choice)
    if choice == "cloudflare":
        return CloudflareLeadership(**kwargs)
    if choice != "postgres":
        logger.warning("unknown DAMAR_LEASE_BACKEND %r; using the database lease", choice)
    return Leadership(**kwargs)


class RuntimeGate:
    """Whether this process may run bots at all, and whether it currently holds the lease."""

    def __init__(self, leadership: Leadership | CloudflareLeadership | None = None, enabled: bool | None = None) -> None:
        self.leadership = leadership or make_leadership()
        self.enabled = settings.bot_runtime_enabled if enabled is None else enabled

        # A bot runtime must never run on a database the other instances do not share.
        # Two local sqlite files mean two separate 'bots' lease rows, so both instances
        # believe they are the holder and the same bot runs twice. Refuse loudly instead.
        _db = (settings.database_url or "").strip()
        _allow_sqlite = (os.environ.get("DAMAR_ALLOW_SQLITE") or os.environ.get("ALLOW_SQLITE") or "").strip().lower() in ("1", "true", "yes")
        if self.enabled and _db.lower().startswith("sqlite") and not _allow_sqlite:
            logger.error(
                "REFUSING TO RUN BOTS: DATABASE_URL is not set, so this instance is on a local "
                "sqlite file (%s). Bots on a local database are invisible to the other instances "
                "and would run twice. Set DAMAR_DATABASE_URL to the shared database, or set "
                "DAMAR_ALLOW_SQLITE=1 for local development.",
                _db,
            )
            self.enabled = False
        _expected = (os.environ.get("DAMAR_EXPECTED_DB_HOST") or os.environ.get("EXPECTED_DB_HOST") or "").strip()
        if self.enabled and _expected and _expected not in _db:
            logger.error(
                "REFUSING TO RUN BOTS: this instance is on a database that does not match "
                "DAMAR_EXPECTED_DB_HOST=%r, so its lease would not exclude the other hosts.",
                _expected,
            )
            self.enabled = False

    @property
    def can_run_bots(self) -> bool:
        return self.enabled and self.leadership.is_leader

    def refresh(self) -> bool:
        if not self.enabled:
            return False
        return self.leadership.acquire()

    def release(self) -> None:
        if self.enabled:
            self.leadership.release()


runtime_gate = RuntimeGate()
