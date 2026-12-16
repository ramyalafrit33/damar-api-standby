"""Database engine, session factory and schema creation."""
from __future__ import annotations

import os
from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

settings = get_settings()


def normalize_database_url(url: str) -> str:
    """Accept the URL shapes hosts hand out (Railway/Heroku style included)."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://") :]
    return url


DATABASE_URL = normalize_database_url(settings.database_url)

_connect_args: dict = {}
if DATABASE_URL.startswith("sqlite"):
    _connect_args = {"check_same_thread": False}
else:
    # A serverless Postgres (Neon) suspends after a few minutes idle, so the first
    # connection of a request can take seconds. Bounded timeouts keep that a wait
    # instead of a hang, and the retry below rides out a cold start.
    _connect_args = {
        "connect_timeout": int(settings.db_connect_timeout_seconds),
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        # statement_timeout cannot ride in the startup packet on a pooled Neon
        # endpoint ("unsupported startup parameter in options"), so it is set per
        # connection by the event listener below instead.
    }


def connect_with_retry(connect, attempts: int = 3, delay: float = 0.5, logger=None):
    """Open a DBAPI connection, retrying a cold or briefly unavailable server.

    ``connect`` is a zero-argument callable that returns a DBAPI connection. The first
    attempt is immediate; later attempts wait 0.5s, then 1.0s. A failure that is not a
    connection problem (a bad password, for example) is raised on the first try rather
    than retried three times.
    """
    import time as _time

    last: Exception | None = None
    for attempt in range(max(1, attempts)):
        try:
            return connect()
        except Exception as exc:  # noqa: BLE001 - re-raised below
            last = exc
            message = str(exc).lower()
            retryable = any(
                token in message
                for token in ("could not connect", "connection refused", "timeout", "timed out",
                              "starting up", "is not yet accepting connections", "connection reset",
                              "server closed the connection", "terminating connection")
            )
            if not retryable or attempt == max(1, attempts) - 1:
                raise
            if logger is not None:
                logger.warning("database connection attempt %s failed (%s); retrying", attempt + 1, exc)
            _time.sleep(delay * (attempt + 1))
    if last is not None:  # pragma: no cover - defensive
        raise last


_creator = None
if not DATABASE_URL.startswith("sqlite"):
    import psycopg2

    # psycopg2 wants a plain DSN: strip the SQLAlchemy dialect marker.
    RAW_DSN = DATABASE_URL.replace("postgresql+psycopg2://", "postgresql://")
    _creator = lambda: connect_with_retry(lambda: psycopg2.connect(RAW_DSN, **_connect_args))

_engine_kwargs: dict = {
    "connect_args": _connect_args if DATABASE_URL.startswith("sqlite") else {},
    "pool_pre_ping": True,
    "future": True,
}
if _creator is not None:
    _engine_kwargs["creator"] = _creator
    # SQLAlchemy defaults to 5 pooled connections plus 10 overflow. Fifteen Neon
    # connections cost tens of MB of client buffers and buy nothing on a single node
    # with a 256 MB cgroup; five is already more than the supervisor needs.
    _engine_kwargs["pool_size"] = int(os.environ.get("DAMAR_DB_POOL_SIZE", "3"))
    _engine_kwargs["max_overflow"] = int(os.environ.get("DAMAR_DB_MAX_OVERFLOW", "2"))
    _engine_kwargs["pool_recycle"] = int(os.environ.get("DAMAR_DB_POOL_RECYCLE", "1800"))

engine: Engine = create_engine(DATABASE_URL, **_engine_kwargs)

if not DATABASE_URL.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _pg_session_timeouts(dbapi_connection, _record):
        """Bound how long one statement may run, on every new connection."""
        try:
            cursor = dbapi_connection.cursor()
            cursor.execute(f"SET statement_timeout = {int(settings.db_statement_timeout_ms)}")
            cursor.close()
        except Exception:  # noqa: BLE001 - a session setting must never block a connection
            pass

if DATABASE_URL.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver hook
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def migrations_enabled() -> bool:
    """Whether this instance may change the schema at boot.

    A standby shares the database with the host that is serving, so it must never be
    the one that runs create_all or adds columns underneath it. Set MIGRATE_ON_BOOT=0
    on a standby; the default keeps the old behaviour everywhere else.
    """
    raw = os.environ.get("MIGRATE_ON_BOOT", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def init_db() -> None:
    """Create every table that does not exist yet.

    For the free-tier deployment this replaces migrations: the schema is created on
    first boot and is safe to re-run. ``schema.sql`` mirrors the same tables for
    operators who prefer to create them by hand.
    """
    if not migrations_enabled():
        import logging

        logging.getLogger("damar.db").warning(
            "MIGRATE_ON_BOOT is off: skipping schema creation and column migrations"
        )
        return

    from . import models  # noqa: F401  (register mappers)

    Base.metadata.create_all(bind=engine)
    _ensure_columns()


def _ensure_columns() -> None:
    """Add columns introduced after a database was first created.

    ``create_all`` never alters an existing table, so deployments that predate Google
    Sign-In need one additive migration. Only nullable columns are added, which both
    PostgreSQL and SQLite support without a table rewrite.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("users")}
    with engine.begin() as conn:
        if "google_sub" not in columns:
            conn.execute(text("ALTER TABLE users ADD COLUMN google_sub VARCHAR(255)"))
        if "device_id" not in columns:
            conn.execute(text("ALTER TABLE users ADD COLUMN device_id VARCHAR(128)"))
        if "telegram_id" not in columns:
            conn.execute(text("ALTER TABLE users ADD COLUMN telegram_id VARCHAR(32)"))
        if "signup_ip" not in columns:
            conn.execute(text("ALTER TABLE users ADD COLUMN signup_ip VARCHAR(64)"))
        if "account_no" not in columns:
            conn.execute(text("ALTER TABLE users ADD COLUMN account_no INTEGER"))
        try:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_device_id ON users (device_id)"))
        except Exception:  # noqa: BLE001
            pass
        bot_columns = {column["name"] for column in inspector.get_columns("bots")}
        if "restarting_since" not in bot_columns:
            conn.execute(text("ALTER TABLE bots ADD COLUMN restarting_since TIMESTAMP"))
        if "desired_running" not in bot_columns:
            conn.execute(text("ALTER TABLE bots ADD COLUMN desired_running BOOLEAN DEFAULT FALSE NOT NULL"))
        if "consecutive_failures" not in bot_columns:
            conn.execute(text("ALTER TABLE bots ADD COLUMN consecutive_failures INTEGER DEFAULT 0 NOT NULL"))
        if "last_started_at" not in bot_columns:
            conn.execute(text("ALTER TABLE bots ADD COLUMN last_started_at TIMESTAMP"))
        code_columns = {column["name"] for column in inspector.get_columns("activation_codes")}
        if "duration_minutes" not in code_columns:
            conn.execute(text("ALTER TABLE activation_codes ADD COLUMN duration_minutes INTEGER"))
        plan_columns = {column["name"] for column in inspector.get_columns("plans")}
        if "duration_minutes" not in plan_columns:
            conn.execute(text("ALTER TABLE plans ADD COLUMN duration_minutes INTEGER"))
        if "app_releases" in inspector.get_table_names():
            release_columns = {column["name"] for column in inspector.get_columns("app_releases")}
            if "sha256" not in release_columns:
                conn.execute(text("ALTER TABLE app_releases ADD COLUMN sha256 VARCHAR(64) DEFAULT '' NOT NULL"))
        try:
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_telegram_id ON users (telegram_id)"))
        except Exception:  # noqa: BLE001
            pass
        try:
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)"))
        except Exception:  # noqa: BLE001 - index may already exist under another name
            pass
        try:
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_account_no ON users (account_no)"))
        except Exception:  # noqa: BLE001
            pass
    _backfill_account_numbers()
    _ensure_account_sequence()


def _backfill_account_numbers() -> None:
    """Give every account that predates account_no a stable number, oldest first.

    Ordering by created_at means the numbers never move afterwards: this only touches
    rows where account_no IS NULL, so a second boot changes nothing.
    """
    from sqlalchemy import text

    session = SessionLocal()
    try:
        missing = session.execute(
            text("SELECT id FROM users WHERE account_no IS NULL ORDER BY created_at ASC, id ASC")
        ).fetchall()
        if not missing:
            return
        current = session.execute(
            text("SELECT COALESCE(MAX(account_no), 1000) FROM users")
        ).scalar() or 1000
        for (user_id,) in missing:
            current += 1
            session.execute(
                text("UPDATE users SET account_no = :n WHERE id = :i"),
                {"n": current, "i": user_id},
            )
        session.commit()
    finally:
        session.close()


def _ensure_account_sequence() -> None:
    """Let the database number new accounts itself, starting after the highest in use.

    Copied from scripts/migrations/2026-12-16_accounts.sql. The sequence is what stops two
    simultaneous registrations from colliding, and setval keeps it above the numbers the
    backfill has just handed out, so a new account never takes a number already in use.
    SQLite has no sequences: there the backfill alone numbers rows, and this does nothing.
    """
    from sqlalchemy import text

    with engine.begin() as conn:
        try:
            conn.execute(text("CREATE SEQUENCE IF NOT EXISTS users_account_no_seq"))
            conn.execute(
                text(
                    "ALTER TABLE users ALTER COLUMN account_no "
                    "SET DEFAULT nextval('users_account_no_seq')"
                )
            )
            conn.execute(
                text(
                    "SELECT setval('users_account_no_seq', "
                    "GREATEST((SELECT COALESCE(MAX(account_no), 1000) FROM users), 1000))"
                )
            )
        except Exception:  # noqa: BLE001 - SQLite: no sequences, the backfill numbers rows
            pass
