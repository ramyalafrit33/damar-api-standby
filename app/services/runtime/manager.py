"""Bot lifecycle orchestration: deploy, start/stop/restart, crash recovery, logs."""
from __future__ import annotations

import logging
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from ...config import get_settings
from ...db import SessionLocal
from ...models import Bot, BotLog, BotStatus, Subscription, User, utcnow
from .. import accounts
from ..storage import bot_dir, bot_src_dir
from .base import BotSpec, ContainerState, ResourceUsage, Runner
from .docker_runner import DockerRunner
from .errors import classify
from .local_runner import LocalRunner
from .redact import redact

logger = logging.getLogger("damar.runtime")
settings = get_settings()


def select_runner() -> Runner:
    docker = DockerRunner()
    mode = (settings.runtime or "auto").lower()
    if mode == "docker":
        return docker
    if mode == "local":
        return LocalRunner()
    if docker.available():
        return docker
    logger.warning("docker unavailable; falling back to the local runtime (development only)")
    return LocalRunner()


class RuntimeManager:
    def __init__(self, runner: Runner | None = None, session_factory=SessionLocal) -> None:
        self.runner = runner or select_runner()
        self.session_factory = session_factory
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._last_log_ts: dict[str, datetime] = {}
        self._pending: set[str] = set()
        self._pending_guard = threading.Lock()
        self._restart_guard = threading.Lock()
        self._restart_timers: dict[str, threading.Timer] = {}
        self._installing: set[str] = set()
        self._installing_guard = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="damar-runtime")
        self._stopping = threading.Event()

    # ---------- helpers ----------
    # ---------- status that does not lie ----------
    def _startup_grace(self) -> int:
        return max(0, int(getattr(settings, "startup_grace_seconds", 120) or 0))

    def _uptime_seconds(self, bot: Bot) -> float:
        started = bot.last_started_at
        if started is None:
            return 0.0
        return max(0.0, (utcnow() - started).total_seconds())

    def _mark_started(self, db, bot: Bot) -> None:
        """A live process is "starting", not "running", until it survives the window.

        The app already knows the starting state, so nothing new is invented: the row
        simply refuses to say running while a slow import could still fail.
        """
        bot.last_started_at = utcnow()
        bot.stopped_at = None
        bot.restarting_since = None
        # A running bot must not carry the previous failure's traceback: in the app and in
        # the row it reads as a live error on a bot that is fine.
        bot.last_error = ""
        grace = self._startup_grace()
        if grace <= 0:
            bot.status = BotStatus.RUNNING
            bot.status_message = "running"
            db.commit()
            self.log(db, bot.id, "system", "bot started")
            return
        bot.status = BotStatus.STARTING
        bot.status_message = f"starting up; watching it for {grace}s before calling it running"
        db.commit()
        self.log(db, bot.id, "system", f"process started; watching it for {grace}s before calling it running")

    def _settle_running(self, db, bot: Bot) -> bool:
        """Promote starting -> running once the process has survived the window."""
        if bot.status == BotStatus.RUNNING:
            return True
        grace = self._startup_grace()
        uptime = self._uptime_seconds(bot)
        if uptime < grace:
            if bot.status != BotStatus.STARTING:
                bot.status = BotStatus.STARTING
                bot.status_message = f"starting up; watching it for {grace}s before calling it running"
                db.commit()
                self.log(db, bot.id, "system", bot.status_message)
            return False
        bot.status = BotStatus.RUNNING
        bot.status_message = "running"
        bot.stopped_at = None
        db.commit()
        self.log(db, bot.id, "system", f"bot is running (up {int(uptime)}s)")
        return True

    def _lock(self, bot_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(bot_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[bot_id] = lock
            return lock

    def spec_for(self, bot: Bot) -> BotSpec:
        return BotSpec(
            bot_id=bot.id,
            language=bot.language,
            entrypoint=bot.entrypoint,
            src_dir=bot_src_dir(bot.id),
            work_dir=bot_dir(bot.id),
            memory_limit_mb=bot.memory_limit_mb,
            cpu_limit=bot.cpu_limit,
            env=dict(bot.env_vars or {}),
            image_tag=bot.image_tag or f"damar-bot-{bot.id}:latest",
            container_name=bot.container_name or f"damar-bot-{bot.id[:12]}",
            network_name=bot.network_name or f"damar-net-{bot.id[:12]}",
        )

    def log(self, db, bot_id: str, stream: str, message: str) -> None:
        # bot_logs is what the owner's log screen shows, so a credential must never reach it.
        message = redact((message or "").rstrip())
        if not message:
            return
        db.add(BotLog(bot_id=bot_id, stream=stream, message=message[:8000]))
        db.commit()

    def _trim_logs(self, db, bot_id: str) -> None:
        ids = db.scalars(
            select(BotLog.id).where(BotLog.bot_id == bot_id).order_by(BotLog.id.desc()).offset(settings.log_lines_per_bot)
        ).all()
        if ids:
            db.execute(delete(BotLog).where(BotLog.id.in_(ids)))
            db.commit()

    def _mark(self, db, bot: Bot, status: str, message: str = "") -> None:
        bot.status = status
        bot.status_message = message[:500]
        bot.updated_at = utcnow()
        db.commit()

    # ---------- deploy ----------
    def submit_deploy(self, bot_id: str) -> bool:
        with self._pending_guard:
            if bot_id in self._pending:
                return False
            self._pending.add(bot_id)
        self._executor.submit(self._deploy_guarded, bot_id)
        return True

    def _deploy_guarded(self, bot_id: str) -> None:
        try:
            self.deploy_blocking(bot_id)
        finally:
            with self._pending_guard:
                self._pending.discard(bot_id)

    def deploy_blocking(self, bot_id: str) -> None:
        with self._lock(bot_id):
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is None:
                    return
                bot.desired_running = True
                spec = self.spec_for(bot)
                try:
                    live = self.runner.state(spec)
                except Exception:  # noqa: BLE001
                    live = ContainerState()
                if live.running:
                    bot.status = BotStatus.RUNNING
                    bot.status_message = "running"
                    db.commit()
                    self.log(db, bot_id, "system", "already running; deploy skipped")
                    return
                # A host that lost this bot's files (a fresh standby, a wiped disk)
                # rebuilds them from the database before anything else happens.
                try:
                    from ..bundles import restore_if_missing

                    if restore_if_missing(db, bot_id):
                        self.log(db, bot_id, "system", "bot files restored from the database")
                except Exception:  # noqa: BLE001 - a restore problem must not block the deploy path
                    logger.warning("could not restore bot %s from the database", bot_id, exc_info=True)
                bot.status = BotStatus.INSTALLING
                bot.status_message = "installing dependencies"
                bot.last_error = ""
                bot.deploy_generation += 1
                db.commit()
                self.log(db, bot_id, "system", "deploy started")

                def log_cb(stream: str, line: str) -> None:
                    self.log(db, bot_id, stream, line)

                try:
                    self.runner.build(spec, log_cb)
                    self.runner.prepare_network(spec)
                    self._mark(db, bot, BotStatus.STARTING, "starting bot process")
                    container_id = self.runner.start(spec)
                    bot.container_id = container_id[:64]
                    bot.image_tag = spec.image_tag
                    bot.container_name = spec.container_name
                    bot.network_name = spec.network_name
                    bot.restart_count = 0
                    db.commit()

                    deadline = time.time() + 20
                    state = ContainerState()
                    while time.time() < deadline:
                        state = self.runner.state(spec)
                        if state.running or (state.exists and not state.running):
                            break
                        time.sleep(0.4)
                    # Give an immediately-crashing process time to fail so the user
                    # sees an error instead of a "running" status that dies a second later.
                    if state.running:
                        settle_until = time.time() + 2.0
                        while time.time() < settle_until:
                            time.sleep(0.3)
                            probe = self.runner.state(spec)
                            if probe.exists and not probe.running:
                                state = probe
                                break
                    if state.running:
                        bot.deployed_at = utcnow()
                        self._mark_started(db, bot)
                        self.log(db, bot_id, "system", f"bot process is up ({self.runner.name} runtime)")
                    else:
                        bot.status = BotStatus.ERROR
                        bot.status_message = "process exited right after start"
                        bot.last_error = (state.error or "exit code %s" % state.exit_code)[:2000]
                        db.commit()
                        self.log(db, bot_id, "stderr", f"start failed: {bot.last_error}")
                        self._collect_logs(db, bot)
                except Exception as exc:  # noqa: BLE001 - surfaced to the user as bot error
                    logger.exception("deploy failed for bot %s", bot_id)
                    bot.status = BotStatus.ERROR
                    bot.status_message = "deploy failed"
                    bot.last_error = str(exc)[:2000]
                    db.commit()
                    self.log(db, bot_id, "stderr", f"deploy failed: {exc}")
                finally:
                    self._trim_logs(db, bot_id)
            finally:
                db.close()

    # ---------- lifecycle ----------
    def start_existing(self, bot_id: str) -> str:
        with self._lock(bot_id):
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is None:
                    return "not found"
                spec = self.spec_for(bot)
                try:
                    live = self.runner.state(spec)
                except Exception:  # noqa: BLE001
                    live = ContainerState()
                if live.running:
                    bot.status = BotStatus.RUNNING
                    bot.status_message = "running"
                    db.commit()
                    return "running"
                bot.desired_running = True
                # A host that never held this bot (a standby taking over, a wiped disk)
                # rebuilds its files from the database before anything starts. Deploy
                # already did this; start must too, or a standby answers "start failed"
                # for a bot whose bytes are sitting in Postgres.
                try:
                    from ..bundles import restore_if_missing

                    if restore_if_missing(db, bot_id):
                        self.log(db, bot_id, "system", "bot files restored from the database before start")
                except Exception:  # noqa: BLE001 - a restore problem must not block the start path
                    logger.warning("could not restore bot %s from the database", bot_id, exc_info=True)
                self.runner.prepare_network(spec)
                if not self._environment_ready(spec):
                    # A bot with no environment runs on a bare interpreter and dies on its
                    # first third-party import. Build it off this thread: pip takes minutes
                    # on a small host and must never block the API or the supervisor.
                    with self._installing_guard:
                        already = bot_id in self._installing
                        if not already:
                            self._installing.add(bot_id)
                    if already:
                        return "installing"
                    bot.desired_running = True
                    self._mark(db, bot, BotStatus.INSTALLING, "installing dependencies")
                    self.log(db, bot_id, "system", "installing dependencies in the background")
                    with self._pending_guard:
                        self._pending.add(bot_id)
                    self._executor.submit(self._install_then_start, bot_id)
                    return "installing"
                self._mark(db, bot, BotStatus.STARTING, "starting")
                try:
                    container_id = self.runner.start(spec)
                except Exception as exc:  # noqa: BLE001
                    bot.status = BotStatus.ERROR
                    bot.status_message = "start failed"
                    bot.last_error = str(exc)[:2000]
                    db.commit()
                    self.log(db, bot_id, "stderr", f"start failed: {exc}")
                    return "error"
                bot.container_id = container_id[:64]
                deadline = time.time() + 15
                while time.time() < deadline:
                    state = self.runner.state(spec)
                    if state.running:
                        # A child that dies within a second must not be reported as started.
                        settle_until = time.time() + 2.0
                        while time.time() < settle_until:
                            time.sleep(0.3)
                            probe = self.runner.state(spec)
                            if probe.exists and not probe.running:
                                state = probe
                                break
                        if state.running:
                            bot.deployed_at = bot.deployed_at or utcnow()
                            self._mark_started(db, bot)
                            # "running" is what the caller hears (a process exists); the row
                            # says starting until the process survives the startup window.
                            return "running"
                        bot.status = BotStatus.ERROR
                        bot.status_message = "process exited right after start"
                        bot.last_error = (state.error or f"exit code {state.exit_code}")[:2000]
                        db.commit()
                        self.log(db, bot_id, "stderr", f"start failed: {bot.last_error}")
                        return "error"
                    time.sleep(0.3)
                bot.status = BotStatus.ERROR
                bot.status_message = "process exited right after start"
                db.commit()
                return "error"
            finally:
                db.close()

    def stop(self, bot_id: str, reason: str = "stopped by user", keep_desired: bool = False) -> str:
        with self._lock(bot_id):
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is None:
                    return "not found"
                spec = self.spec_for(bot)
                self.runner.stop(spec)
                bot.status = BotStatus.STOPPED
                bot.status_message = reason
                bot.stopped_at = utcnow()
                bot.container_id = None
                if not keep_desired:
                    # A user stop (or a delete) ends the intent: the supervisor must not
                    # fight the person who pressed stop.
                    bot.desired_running = False
                db.commit()
                self.log(db, bot_id, "system", reason)
                return "stopped"
            finally:
                db.close()

    def restart(self, bot_id: str) -> str:
        """Replace the child process: stop the old one, wait for it to die, then start.

        "restart" must never be a no-op: pushing new code and restarting has to leave the
        NEW process serving. Two children can still never overlap - the old pid must be
        gone before the new one is spawned.
        """
        db = self.session_factory()
        try:
            bot = db.get(Bot, bot_id)
            if bot is None:
                return "not found"
            spec = self.spec_for(bot)
            bot.status = BotStatus.RESTARTING
            bot.status_message = "restarting"
            bot.restarting_since = utcnow()
            db.commit()
            self.log(db, bot_id, "system", "restart requested: replacing the running process")
        finally:
            db.close()

        try:
            self.runner.stop(spec)  # runner-level stop: desired_running stays true
        except Exception:  # noqa: BLE001 - a stuck stop must still be followed by a wait
            logger.warning("stop during restart failed for bot %s", bot_id, exc_info=True)

        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if not self.runner.state(spec).running:
                    break
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.2)
        else:
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is not None:
                    bot.status = BotStatus.ERROR
                    bot.status_message = "restart failed: the old process did not stop"
                    bot.restarting_since = None
                    db.commit()
                    self.log(db, bot_id, "stderr", bot.status_message)
            finally:
                db.close()
            return "failed to stop the old process"

        return self.start_existing(bot_id)

    def ensure_running(self, bot_id: str) -> str:
        """Idempotent: leave a live process alone, start one if there is none."""
        return self.start_existing(bot_id)

    # ---------- dependency environment ----------
    def _environment_ready(self, spec: BotSpec) -> bool:
        checker = getattr(self.runner, "needs_environment", None)
        if checker is None:
            return True
        try:
            return not bool(checker(spec))
        except Exception:  # noqa: BLE001 - an uninspectable environment is not a reason to refuse
            logger.warning("could not inspect the environment for bot %s", spec.bot_id, exc_info=True)
            return True

    def _install_then_start(self, bot_id: str) -> None:
        """Build a bot's environment away from the API thread, then start it."""
        try:
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is None:
                    return
                spec = self.spec_for(bot)
                self._mark(db, bot, BotStatus.INSTALLING, "installing dependencies")

                def log_cb(stream: str, line: str) -> None:
                    self.log(db, bot_id, stream, line)

                try:
                    self.runner.build(spec, log_cb)
                except Exception as exc:  # noqa: BLE001 - surfaced to the owner as a failed install
                    logger.warning("dependency install failed for bot %s", bot_id, exc_info=True)
                    self.log(db, bot_id, "stderr", f"dependency install failed: {exc}")
                    self._park(db, bot, "dependency install failed; check requirements.txt", str(exc))
                    return
                if not self._environment_ready(spec):
                    # The install reported success but the environment is still not there.
                    # Starting would come straight back here and install forever.
                    self.log(db, bot_id, "stderr", "dependency install finished but the environment is still missing")
                    self._park(
                        db,
                        bot,
                        "dependency install did not complete; check requirements.txt",
                        "the environment is still missing after the install",
                    )
                    return
                self._mark(db, bot, BotStatus.STARTING, "dependencies installed; starting")
            finally:
                db.close()
            self.start_existing(bot_id)
        finally:
            with self._pending_guard:
                self._pending.discard(bot_id)
            with self._installing_guard:
                self._installing.discard(bot_id)

    def remove(self, bot_id: str) -> None:
        with self._lock(bot_id):
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is None:
                    return
                spec = self.spec_for(bot)
                try:
                    self.runner.stop(spec)
                    self.runner.remove(spec)
                    if hasattr(self.runner, "remove_network"):
                        self.runner.remove_network(spec)  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001 - cleanup must not block deletion
                    logger.warning("runtime cleanup failed for bot %s", bot_id, exc_info=True)
                shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
                db.delete(bot)
                db.commit()
            finally:
                db.close()

    # ---------- observability ----------
    def _collect_logs(self, db, bot: Bot) -> int:
        # A fresh container / process writes a fresh log stream, so when there is no
        # in-memory cursor yet we read from the beginning of that stream instead of
        # from the newest DB row (system messages are written after process start).
        since = self._last_log_ts.get(bot.id)
        lines = self.runner.logs(self.spec_for(bot), since=since, tail=500)
        added = 0
        for ts, stream, text in lines:
            if since is not None and ts <= since:
                continue
            db.add(BotLog(bot_id=bot.id, ts=ts, stream=stream, message=redact(text)[:8000]))
            added += 1
            since = ts
        if added:
            db.commit()
            self._last_log_ts[bot.id] = since
            self._trim_logs(db, bot.id)
        return added

    def collect_logs(self, bot_id: str) -> int:
        db = self.session_factory()
        try:
            bot = db.get(Bot, bot_id)
            if bot is None:
                return 0
            return self._collect_logs(db, bot)
        finally:
            db.close()

    def stats(self, bot_id: str) -> ResourceUsage:
        db = self.session_factory()
        try:
            bot = db.get(Bot, bot_id)
            if bot is None:
                return ResourceUsage()
            return self.runner.stats(self.spec_for(bot))
        finally:
            db.close()

    def state(self, bot_id: str) -> ContainerState:
        db = self.session_factory()
        try:
            bot = db.get(Bot, bot_id)
            if bot is None:
                return ContainerState()
            return self.runner.state(self.spec_for(bot))
        finally:
            db.close()

    # ---------- watchdog ----------
    def _backoff_seconds(self, failures: int) -> int:
        """2s, 4s, 8s ... capped. A network blip at boot must never leave a bot down."""
        settings = get_settings()
        start = max(1, int(getattr(settings, "restart_backoff_start", 2) or 2))
        cap = max(start, int(getattr(settings, "restart_backoff_max", 60) or 60))
        return int(min(start * (2 ** max(0, failures)), cap))

    def supervise(self) -> None:
        """Fast liveness pass: honour a stop, and bring back any bot the user wants running.

        Runs every couple of seconds. It used to only ever start things, so pressing Stop
        wrote desired_running=false and left the process running; the stop branch below
        closes that. A bot whose process is gone is restarted with backoff, unless its own
        output says the failure cannot be fixed by retrying, or it has failed too often.
        """
        settings = get_settings()
        db = self.session_factory()
        try:
            self._reconcile_stop(db)
            wanted = db.scalars(select(Bot).where(Bot.desired_running.is_(True))).all()
            now = utcnow()
            for bot in wanted:
                if not bot.auto_restart:
                    # the owner switched automatic restarts off: report the crash, stop wanting it
                    bot.desired_running = False
                    bot.status = BotStatus.ERROR
                    bot.status_message = "process exited; automatic restart is off"
                    bot.last_error = "process exited and auto_restart is disabled"
                    db.commit()
                    self.log(db, bot.id, "system", bot.status_message)
                    continue
                with self._pending_guard:
                    if bot.id in self._pending:
                        continue
                if bot.status in {BotStatus.QUEUED, BotStatus.INSTALLING, BotStatus.STARTING}:
                    continue
                with self._restart_guard:
                    if bot.id in self._restart_timers:
                        continue
                spec = self.spec_for(bot)
                try:
                    state = self.runner.state(spec)
                except Exception:  # noqa: BLE001
                    continue
                if state.running:
                    started = bot.last_started_at or now
                    if bot.consecutive_failures and (now - started).total_seconds() >= settings.healthy_uptime_reset:
                        bot.consecutive_failures = 0
                        bot.status = BotStatus.RUNNING
                        bot.status_message = "running"
                        db.commit()
                        self.log(db, bot.id, "system", "healthy for a minute; restart backoff reset")
                    continue
                # Not running and the owner wants it running. Read what the process said
                # before deciding: a rejected token or a missing package fails the same way
                # every time, so retrying it every few seconds is a broken button with extra
                # steps. Only a failure a retry could plausibly fix may loop, and only to a
                # ceiling.
                lines = self._failure_lines(bot)
                terminal, reason = classify(lines)
                if terminal:
                    self._park(db, bot, reason, "\n".join(lines[-6:]))
                    continue
                ceiling = max(1, int(getattr(settings, "bot_failure_ceiling", 8) or 8))
                if bot.consecutive_failures >= ceiling:
                    self._park(
                        db,
                        bot,
                        f"gave up after {bot.consecutive_failures} failed starts; press start to try again",
                        "\n".join(lines[-6:]),
                    )
                    continue
                delay = self._backoff_seconds(bot.consecutive_failures)
                bot.consecutive_failures += 1
                bot.status = BotStatus.RESTARTING
                bot.status_message = f"auto-restart in {delay}s (failure {bot.consecutive_failures})"
                bot.restarting_since = now
                db.commit()
                self.log(db, bot.id, "system", bot.status_message)
                timer = threading.Timer(delay, self._scheduled_restart, args=(bot.id,))
                timer.daemon = True
                with self._restart_guard:
                    self._restart_timers[bot.id] = timer
                timer.start()
        finally:
            db.close()

    def _failure_lines(self, bot: Bot) -> list[str]:
        """This attempt's own last words, and nothing from an earlier run.

        Two filters, because a park is decided seconds after a start and an old traceback
        must never be read as this attempt's cause: nothing older than the last start we
        observed running, and nothing older than a short window. Only what follows this
        attempt's own start marker counts. An attempt that has written nothing yet is not
        evidence of a terminal failure, so it returns no lines and the failure ceiling
        bounds the silence instead of a guess.
        """
        try:
            entries = list(self.runner.logs(self.spec_for(bot), since=None, tail=80))
        except Exception:  # noqa: BLE001 - diagnostics must never break supervision
            logger.warning("could not read the tail of bot %s logs", bot.id, exc_info=True)
            return []
        window_start = utcnow() - timedelta(seconds=300)
        if bot.last_started_at is not None and bot.last_started_at > window_start:
            window_start = bot.last_started_at
        entries = [entry for entry in entries if entry[0] >= window_start]
        start = -1
        for index, (_, _, text) in enumerate(entries):
            if text.startswith("--- process start"):
                start = index
        if start < 0:
            return []
        return [text for _, _, text in entries[start + 1:]]

    def _park(self, db, bot: Bot, message: str, detail: str = "") -> None:
        """Stop wanting a bot that cannot start, and say why in one line a person can act on."""
        bot.desired_running = False
        bot.status = BotStatus.ERROR
        bot.status_message = message[:250]
        bot.restarting_since = None
        if detail:
            bot.last_error = redact(detail)[:2000]
        db.commit()
        self.log(db, bot.id, "system", message)

    def _reconcile_stop(self, db) -> None:
        """The stop branch: a bot its owner no longer wants must actually end.

        Nothing ever stopped a live process on this path, so the Stop button only changed
        a column while the process kept running.
        """
        bots = db.scalars(
            select(Bot).where(
                Bot.desired_running.is_(False), Bot.status.in_(list(BotStatus.ACTIVE))
            )
        ).all()
        for bot in bots:
            with self._pending_guard:
                if bot.id in self._pending:
                    continue
            with self._restart_guard:
                timer = self._restart_timers.pop(bot.id, None)
            if timer is not None:
                timer.cancel()
            spec = self.spec_for(bot)
            try:
                state = self.runner.state(spec)
            except Exception:  # noqa: BLE001
                continue
            if not state.running:
                # nothing to end; the ordinary pass settles the row
                continue
            try:
                self.runner.stop(spec)
            except Exception as exc:  # noqa: BLE001 - reported, supervision keeps going
                logger.warning("stop reconciliation failed for bot %s", bot.id, exc_info=True)
                self.log(db, bot.id, "system", f"stop requested but the process could not be ended: {exc}")
                continue
            try:
                after = self.runner.state(spec)
            except Exception:  # noqa: BLE001
                after = ContainerState()
            bot.status = BotStatus.STOPPED
            bot.status_message = "stopped"
            bot.stopped_at = utcnow()
            bot.container_id = None
            bot.consecutive_failures = 0
            db.commit()
            if after.running:
                self.log(db, bot.id, "system", "stop requested, but the process is still alive; will retry")
            else:
                self.log(db, bot.id, "system", "stop reconciled: the process has ended")

    def _scheduled_restart(self, bot_id: str) -> None:
        with self._restart_guard:
            self._restart_timers.pop(bot_id, None)
        try:
            result = self.start_existing(bot_id)
        except Exception:  # noqa: BLE001 - one bot must not stop supervision
            logger.exception("scheduled restart failed for bot %s", bot_id)
            return
        db = self.session_factory()
        try:
            bot = db.get(Bot, bot_id)
            if bot is None:
                return
            if result == "running":
                bot.restart_count = (bot.restart_count or 0) + 1
                db.commit()
                return
            # leave it to the next supervision pass, which applies a longer backoff
            if bot.desired_running:
                bot.status = BotStatus.RESTARTING
                bot.status_message = "restart failed; retrying with backoff"
                db.commit()
        finally:
            db.close()

    def tick(self) -> None:
        """One supervision pass: expire subscriptions, recover crashed bots, pull logs."""
        db = self.session_factory()
        try:
            accounts.expire_subscriptions(db)
            bots = db.scalars(
                select(Bot).where(Bot.status.in_(list(BotStatus.ACTIVE)))
            ).all()
            for bot in bots:
                with self._pending_guard:
                    deploying = bot.id in self._pending
                if deploying:
                    continue
                spec = self.spec_for(bot)
                try:
                    state = self.runner.state(spec)
                except Exception:  # noqa: BLE001
                    logger.warning("state check failed for bot %s", bot.id, exc_info=True)
                    continue
                if getattr(self.runner, "state_errors", {}).get(bot.id):
                    message = self.runner.state_errors[bot.id]
                    if bot.status_message != message:
                        bot.status = BotStatus.ERROR
                        bot.status_message = message[:250]
                        bot.last_error = message[:2000]
                        db.commit()
                        self.log(db, bot.id, "stderr", message)
                    continue
                if state.running:
                    if bot.status in {BotStatus.STARTING, BotStatus.RESTARTING}:
                        # Alive, but it may still be importing: starting -> running only
                        # after the startup window, so a start that dies inside it never
                        # showed "running".
                        self._settle_running(db, bot)
                    try:
                        self._collect_logs(db, bot)
                    except Exception:  # noqa: BLE001
                        logger.warning("log pull failed for bot %s", bot.id, exc_info=True)
                    continue

                # a transition that never finished is a hard failure, not a healthy state
                if bot.status in {BotStatus.STARTING, BotStatus.RESTARTING}:
                    started = bot.restarting_since or bot.updated_at or bot.created_at
                    age = (utcnow() - started).total_seconds() if started else 0
                    if age > settings.restart_timeout_seconds:
                        bot.status = BotStatus.ERROR
                        bot.status_message = f"{bot.status} did not complete in {int(age)}s"
                        bot.last_error = (state.error or "restart never finished")[:2000]
                        bot.restarting_since = None
                        db.commit()
                        self.log(db, bot.id, "system", bot.status_message)
                        continue
                    continue
                if bot.status in {BotStatus.QUEUED, BotStatus.INSTALLING}:
                    # deploy is in flight or died mid-way; leave it to the deploy thread
                    continue
                exit_code = state.exit_code
                message = f"process exited (code {exit_code})" if exit_code is not None else "process is not running"
                self.log(db, bot.id, "system", message)
                if bot.desired_running and bot.auto_restart:
                    # The supervisor owns restarts (fast pass, backoff). Never give up here.
                    continue
                bot.status = BotStatus.ERROR
                bot.status_message = "process exited"
                bot.last_error = message
                db.commit()
            # stop bots whose owner has no active subscription left
            for bot in db.scalars(select(Bot).where(Bot.status.in_(list(BotStatus.ACTIVE)))).all():
                if accounts.active_subscription(db, bot.user_id) is None:
                    try:
                        self.stop(bot.id, "subscription expired")
                    except Exception:  # noqa: BLE001 - supervision keeps going
                        logger.warning("could not stop bot %s after expiry", bot.id, exc_info=True)
        finally:
            db.close()

    def _auto_restart(self, bot_id: str) -> None:
        db = self.session_factory()
        try:
            bot = db.get(Bot, bot_id)
            if bot is None:
                return
            user = db.get(User, bot.user_id)
            sub = accounts.active_subscription(db, bot.user_id) if user else None
            if sub is None:
                bot.status = BotStatus.ERROR
                bot.status_message = "subscription expired"
                db.commit()
                return
        finally:
            db.close()
        result = self.start_existing(bot_id)
        if result == "running":
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is not None:
                    bot.restarting_since = None
                    db.commit()
            finally:
                db.close()
        if result != "running":
            db = self.session_factory()
            try:
                bot = db.get(Bot, bot_id)
                if bot is not None and bot.restart_count >= settings.max_restart_attempts:
                    bot.status = BotStatus.ERROR
                    bot.status_message = "stopped after repeated crashes"
                    db.commit()
            finally:
                db.close()

    def reconcile(self) -> None:
        """Align DB status with reality after a backend restart.

        A deploy restarts the backend while bots keep running in their own processes. When
        a bot did not survive, a bot that was running is brought back - capped and delayed
        so a crash-loop cannot hammer the service. A bot that had already crashed on its
        own is ERROR in the database and is never treated as "was running".
        """
        settings = get_settings()
        db = self.session_factory()
        restart_ids: list[str] = []
        try:
            bots = list(
                db.scalars(
                    select(Bot).where(Bot.status.in_([BotStatus.RUNNING, BotStatus.RESTARTING]))
                ).all()
            )
            for bot in bots:
                state = self.runner.state(self.spec_for(bot))
                if state.running:
                    # Do not replay logs written before this backend process started.
                    self._last_log_ts[bot.id] = utcnow()
                    continue
                if settings.bot_restart_on_boot and len(restart_ids) < settings.bot_restart_cap:
                    # One path only: mark RESTARTING (tick skips those) and let the
                    # auto-restart worker bring it back.
                    bot.status = BotStatus.RESTARTING
                    bot.status_message = "backend restarted; restarting the bot"
                    db.commit()
                    self.log(db, bot.id, "system", bot.status_message)
                    restart_ids.append(bot.id)
                else:
                    bot.status = BotStatus.STOPPED
                    bot.status_message = "backend restarted; press start to run it again"
                    db.commit()
                    self.log(db, bot.id, "system", bot.status_message)
        finally:
            db.close()

        for index, bot_id in enumerate(restart_ids):
            delay = max(0, settings.bot_restart_delay_seconds) * (index + 1)
            timer = threading.Timer(delay, self._auto_restart, args=(bot_id,))
            timer.daemon = True
            timer.start()

    def _restart_after_boot(self, bot_id: str) -> None:
        """Kept for callers that used the old boot path; delegates to the one worker."""
        self._auto_restart(bot_id)

    def shutdown(self) -> None:
        self._stopping.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
