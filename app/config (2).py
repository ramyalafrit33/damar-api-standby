"""Runtime configuration, read once from environment variables (prefix DAMAR_)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(f"DAMAR_{name}", default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(f"DAMAR_{name}")
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(f"DAMAR_{name}")
    if raw is None:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(f"DAMAR_{name}")
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Libraries installed once into a shared environment on the data volume, so a bot that
# imports a common package runs without a requirements.txt of its own. Override with
# DAMAR_BOT_SHARED_PACKAGES (comma separated; an empty value disables the shared env).

@dataclass(frozen=True)
class Settings:
    app_name: str = "DAMAR BOT HOSTING API"
    version: str = "1.0.0"

    # One place that changes per build: set DAMAR_BUILD (any string, e.g. the commit or
    # deploy id) and it shows up in /healthz and the admin stats. Falls back to the git
    # sha the platform exposes, then to the constant version.
    build: str = field(default_factory=lambda: _env("BUILD", ""))

    # Storage
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///./damar.db"))
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "./data")).resolve())

    # Auth
    jwt_secret: str = field(default_factory=lambda: _env("JWT_SECRET", ""))
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = field(default_factory=lambda: _env_int("ACCESS_TOKEN_MINUTES", 60))
    refresh_token_days: int = field(default_factory=lambda: _env_int("REFRESH_TOKEN_DAYS", 30))
    reset_token_minutes: int = field(default_factory=lambda: _env_int("RESET_TOKEN_MINUTES", 30))
    # When no SMTP is configured the reset token is returned in the API response so the
    # free-tier install is still usable. Must be False on a public deployment.
    dev_return_reset_token: bool = field(default_factory=lambda: _env_bool("DEV_RETURN_RESET_TOKEN", True))

    # Free trial granted once per account at registration (editable per plan afterwards)
    trial_minutes: int = field(default_factory=lambda: _env_int("TRIAL_MINUTES", 30))
    trial_max_per_ip_24h: int = field(default_factory=lambda: _env_int("TRIAL_MAX_PER_IP_24H", 3))
    trial_max_per_subnet_7d: int = field(default_factory=lambda: _env_int("TRIAL_MAX_PER_SUBNET_7D", 8))

    # Google Sign-In: comma-separated OAuth client IDs (Android + web if any)
    google_client_ids: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_IDS", ""))
    # Needed only for the server-side authorization-code flow (WebView sign-in).
    google_client_secret: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_SECRET", ""))

    # Telegram sign-in for the admin dashboard: the bot username the app links to and the
    # shared secret the bot presents when it confirms a code.
    telegram_bot_username: str = field(default_factory=lambda: _env("TELEGRAM_BOT_USERNAME", ""))
    telegram_bot_secret: str = field(default_factory=lambda: _env("TELEGRAM_BOT_SECRET", ""))
    telegram_code_minutes: int = field(default_factory=lambda: _env_int("TELEGRAM_CODE_MINUTES", 5))
    google_allow_unverified_email: bool = field(default_factory=lambda: _env_bool("GOOGLE_ALLOW_UNVERIFIED_EMAIL", False))

    # Bootstrap admin (only used when no admin exists yet)
    admin_email: str = field(default_factory=lambda: _env("ADMIN_EMAIL", ""))
    admin_password: str = field(default_factory=lambda: _env("ADMIN_PASSWORD", ""))
    admin_username: str = field(default_factory=lambda: _env("ADMIN_USERNAME", "admin"))

    # Object storage for uploaded archives: local | s3
    storage_backend: str = field(default_factory=lambda: _env("STORAGE_BACKEND", "local"))
    s3_bucket: str = field(default_factory=lambda: _env("S3_BUCKET", ""))
    s3_prefix: str = field(default_factory=lambda: _env("S3_PREFIX", "damar-bots"))
    s3_region: str = field(default_factory=lambda: _env("S3_REGION", ""))

    # Uploads
    max_upload_mb: int = field(default_factory=lambda: _env_int("MAX_UPLOAD_MB", 50))
    # Volume budget: 2 kept APKs x 40 MB x 2 platforms = 160 MB worst case, under the
    # 320 MB free on the 434 MB volume, leaving room for bot files and logs.
    max_release_mb: int = field(default_factory=lambda: _env_int("MAX_RELEASE_MB", 40))
    release_keep: int = field(default_factory=lambda: _env_int("RELEASE_KEEP", 2))
    max_uncompressed_mb: int = field(default_factory=lambda: _env_int("MAX_UNCOMPRESSED_MB", 300))
    max_zip_entries: int = field(default_factory=lambda: _env_int("MAX_ZIP_ENTRIES", 2000))
    max_file_mb: int = field(default_factory=lambda: _env_int("MAX_FILE_MB", 25))
    max_compression_ratio: int = field(default_factory=lambda: _env_int("MAX_COMPRESSION_RATIO", 120))

    # Runtime
    runtime: str = field(default_factory=lambda: _env("RUNTIME", "auto"))  # docker | local | auto
    docker_bin: str = field(default_factory=lambda: _env("DOCKER_BIN", "docker"))
    docker_python_image: str = field(default_factory=lambda: _env("DOCKER_PYTHON_IMAGE", "python:3.11-slim"))
    docker_node_image: str = field(default_factory=lambda: _env("DOCKER_NODE_IMAGE", "node:20-slim"))
    docker_build_timeout: int = field(default_factory=lambda: _env_int("DOCKER_BUILD_TIMEOUT", 900))
    watchdog_interval_seconds: int = field(default_factory=lambda: _env_int("WATCHDOG_INTERVAL_SECONDS", 20))
    max_restart_attempts: int = field(default_factory=lambda: _env_int("MAX_RESTART_ATTEMPTS", 5))
    log_lines_per_bot: int = field(default_factory=lambda: _env_int("LOG_LINES_PER_BOT", 2000))

    # Database resilience: a suspended serverless Postgres must be a wait, not a failure.
    # Runner pool: a JSON list of hosts that can run bots. Empty means this host alone.
    runner_hosts: str = field(default_factory=lambda: _env("RUNNER_HOSTS", ""))
    host_memory_mb: int = field(default_factory=lambda: _env_int("HOST_MEMORY_MB", 512))
    host_cpu: float = field(default_factory=lambda: float(_env("HOST_CPU", "1.0") or 1.0))

    db_connect_timeout_seconds: int = field(default_factory=lambda: _env_int("DB_CONNECT_TIMEOUT_SECONDS", 10))
    db_statement_timeout_ms: int = field(default_factory=lambda: _env_int("DB_STATEMENT_TIMEOUT_MS", 20000))

    # Local runtime process limits for a bot child process. NPROC counts threads across
    # the whole container for this uid, so a small value starves a bot that opens
    # sockets; 0 means "do not set RLIMIT_NPROC at all".
    bot_max_processes: int = field(default_factory=lambda: _env_int("BOT_MAX_PROCESSES", 0))
    bot_max_files: int = field(default_factory=lambda: _env_int("BOT_MAX_FILES", 1024))

    # Bring back bots that were running when the backend restarted (a deploy, not a crash).
    bot_restart_on_boot: bool = field(default_factory=lambda: _env("BOT_RESTART_ON_BOOT", "1") == "1")
    bot_restart_cap: int = field(default_factory=lambda: _env_int("BOT_RESTART_CAP", 3))
    bot_restart_delay_seconds: int = field(default_factory=lambda: _env_int("BOT_RESTART_DELAY_SECONDS", 5))
    # A start/restart that has not finished in this many seconds becomes a hard failure.
    restart_timeout_seconds: int = field(default_factory=lambda: _env_int("RESTART_TIMEOUT_SECONDS", 90))
    # Fast supervision loop: how often the supervisor checks that wanted bots are alive.
    supervisor_interval_seconds: int = field(default_factory=lambda: _env_int("SUPERVISOR_INTERVAL_SECONDS", 2))
    restart_backoff_start: int = field(default_factory=lambda: _env_int("RESTART_BACKOFF_START", 2))
    restart_backoff_max: int = field(default_factory=lambda: _env_int("RESTART_BACKOFF_MAX", 60))
    # How long a bot must stay up before its failure count is forgiven. This box runs at
    # 25% CPU and a bot can take over a minute to reach its first network call, so a
    # 60-second window forgave a bot that died at 90s and the ceiling never applied.
    healthy_uptime_reset: int = field(default_factory=lambda: _env_int("HEALTHY_UPTIME_RESET", 300))
    # A bot is not "running" because its process exists: on this host a bot can spend
    # over a minute importing before it does anything. The row stays in "starting"
    # until the process has survived this long, so a start that dies inside the window
    # never claims to be running. 120s covers the 77s import measured on the box.
    startup_grace_seconds: int = field(default_factory=lambda: _env_int("STARTUP_GRACE_SECONDS", 120))
    # A failure a retry could plausibly fix may loop, but not forever: after this many
    # consecutive failed starts the bot is parked with one line the owner can act on.
    bot_failure_ceiling: int = field(default_factory=lambda: _env_int("BOT_FAILURE_CEILING", 8))

    # Rate limiting
    rate_limit_per_minute: int = field(default_factory=lambda: _env_int("RATE_LIMIT_PER_MINUTE", 240))
    auth_rate_limit_per_minute: int = field(default_factory=lambda: _env_int("AUTH_RATE_LIMIT_PER_MINUTE", 20))
    trust_proxy_headers: bool = field(default_factory=lambda: _env_bool("TRUST_PROXY_HEADERS", False))

    # Misc
    cors_origins: str = field(default_factory=lambda: _env("CORS_ORIGINS", "*"))
    run_watchdog: bool = field(default_factory=lambda: _env_bool("RUN_WATCHDOG", True))

    # Bot runtime placement across instances. Every instance serves the API; only the
    # holder of the database lease runs bot processes, so a second container can stand
    # behind the failover Worker without ever spawning a duplicate bot. Set
    # BOT_RUNTIME_ENABLED=false to make an instance API-only on purpose.
    bot_runtime_enabled: bool = field(default_factory=lambda: _env_bool("BOT_RUNTIME_ENABLED", True))
    runtime_lease_name: str = field(default_factory=lambda: _env("RUNTIME_LEASE_NAME", "bots"))
    runtime_lease_seconds: int = field(default_factory=lambda: _env_int("RUNTIME_LEASE_SECONDS", 30))

    def secret(self) -> str:
        """JWT secret; generated per process only when explicitly allowed for dev."""
        if self.jwt_secret:
            return self.jwt_secret
        if _env_bool("ALLOW_EPHEMERAL_SECRET", True):
            return _EPHEMERAL_SECRET
        raise RuntimeError("DAMAR_JWT_SECRET is not set")


_EPHEMERAL_SECRET = secrets.token_urlsafe(48)


def get_settings() -> Settings:
    return Settings()
