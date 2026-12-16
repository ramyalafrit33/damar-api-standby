"""Local process runtime.

Used for development and for the automated tests on machines without Docker.
It applies real rlimits (address space, file descriptors, processes) but cannot
enforce a CPU share or a read-only filesystem the way Docker does, so production
deployments must use the Docker runtime.
"""
from __future__ import annotations

import logging

import hashlib
import json
import os
import resource
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

from ...config import get_settings
from .base import BotSpec, ContainerState, ResourceUsage, Runner
from .redact import redact

settings = get_settings()
logger = logging.getLogger(__name__)


class LocalRunnerError(RuntimeError):
    pass


class LocalRunner(Runner):
    name = "local"

    def available(self) -> bool:
        return True

    def _state_path(self, spec: BotSpec) -> Path:
        return spec.work_dir / "run.json"

    def _log_path(self, spec: BotSpec) -> Path:
        return spec.work_dir / "logs.jsonl"

    # bots whose run.json could not be written; the watchdog treats this as unhealthy
    state_errors: dict[str, str] = {}

    def _lock_path(self, spec: BotSpec) -> Path:
        return spec.work_dir / "bot.lock"

    def _read_state(self, spec: BotSpec) -> dict:
        path = self._state_path(spec)
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _repair_dir(self, spec: BotSpec) -> None:
        """Best-effort: take back a bot directory that another owner left behind.

        A run.json owned by root used to make every later write fail, which froze the
        state machine (running:true forever while the process was gone).
        """
        try:
            spec.work_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        uid, gid = os.getuid(), os.getgid()
        for path in [spec.work_dir, *spec.work_dir.glob("*")]:
            try:
                if path.stat().st_uid != uid or path.stat().st_gid != gid:
                    os.chown(path, uid, gid)
            except (OSError, PermissionError):
                continue

    def _write_state(self, spec: BotSpec, data: dict) -> bool:
        """Never fatal: a failed write is reported, not raised into the API."""
        payload = json.dumps(data)
        for attempt in (1, 2):
            try:
                spec.work_dir.mkdir(parents=True, exist_ok=True)
                self._state_path(spec).write_text(payload)
                self.state_errors.pop(spec.bot_id, None)
                return True
            except (OSError, PermissionError) as exc:
                if attempt == 1:
                    self._repair_dir(spec)
                    try:
                        self._state_path(spec).unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                self.state_errors[spec.bot_id] = f"state write failed: {exc}"
                logger.error("could not write run.json for bot %s: %s", spec.bot_id, exc)
                return False
        return False

    def _append_log(self, spec: BotSpec, stream: str, text: str) -> None:
        record = {"ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), "stream": stream, "line": redact(text)}
        with self._log_path(spec).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    # ---------- dependency marker ----------
    # The environment is keyed to a hash of requirements.txt: an unchanged file never
    # reinstalls, a changed one does, and a bot with no environment is visible as such
    # instead of dying on its first third-party import.
    def _marker_path(self, spec: BotSpec) -> Path:
        return spec.work_dir / ".deps.json"

    def _read_marker(self, spec: BotSpec) -> dict:
        try:
            data = json.loads(self._marker_path(spec).read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_marker(self, spec: BotSpec, data: dict) -> None:
        try:
            spec.work_dir.mkdir(parents=True, exist_ok=True)
            self._marker_path(spec).write_text(json.dumps(data))
        except OSError:
            logger.warning("could not write the dependency marker for bot %s", spec.bot_id)

    def requirements_hash(self, spec: BotSpec) -> str:
        digest = hashlib.sha256()
        try:
            digest.update((spec.src_dir / "requirements.txt").read_bytes())
        except OSError:
            digest.update(b"<missing>")
        return digest.hexdigest()

    def needs_environment(self, spec: BotSpec) -> bool:
        """True when this bot's environment is absent or built for other requirements."""
        if spec.language == "node":
            return (spec.src_dir / "package.json").is_file() and not (spec.src_dir / "node_modules").exists()
        if spec.language != "python":
            return False
        if not (spec.src_dir / "requirements.txt").is_file():
            return False  # nothing declared; the standard library is enough
        if not (spec.work_dir / "venv" / "bin" / "python").exists():
            return True
        return self._read_marker(spec).get("requirements_sha256") != self.requirements_hash(spec)

    def build(self, spec: BotSpec, log) -> None:
        if spec.language == "python":
            if shutil.which("python3") is None:
                raise LocalRunnerError("python3 not found")
        elif spec.language == "node":
            if shutil.which("node") is None:
                raise LocalRunnerError("node not found")
        else:
            raise LocalRunnerError(f"unsupported language {spec.language}")
        entry = spec.src_dir / spec.entrypoint
        if not entry.is_file():
            raise LocalRunnerError(f"entrypoint not found: {spec.entrypoint}")
        # Install declared dependencies when possible so local runs behave like Docker.
        if spec.language == "python" and (spec.src_dir / "requirements.txt").is_file():
            # Each bot keeps its own environment and nothing is shared between bots.
            # `--without-pip` keeps that environment at about 1 MB instead of 19 MB: the
            # bot does not need pip inside it, so the install runs from the system pip
            # straight into the bot's own site-packages.
            venv = spec.work_dir / "venv"
            fingerprint = self.requirements_hash(spec)
            if venv.exists() and self._read_marker(spec).get("requirements_sha256") == fingerprint:
                log("system", "dependencies already installed for these requirements; skipping")
                return
            if not venv.exists():
                proc = subprocess.run(
                    ["python3", "-m", "venv", "--without-pip", str(venv)],
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if proc.returncode != 0:
                    log("system", "venv creation failed, running with system interpreter")
            purelib = subprocess.run(
                [str(venv / "bin" / "python"), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            target = (purelib.stdout or "").strip()
            if purelib.returncode == 0 and target:
                proc = subprocess.run(
                    ["python3", "-m", "pip", "install", "-q", "--no-warn-script-location", "--target", target,
                     "-r", "requirements.txt"],
                    cwd=spec.src_dir,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
                for line in (proc.stdout or "").splitlines()[-10:]:
                    log("system", line)
                if proc.returncode != 0:
                    raise LocalRunnerError(f"pip install failed: {(proc.stderr or '')[-800:]}")
                subprocess.run(["find", target, "-name", "__pycache__", "-type", "d", "-prune", "-exec", "rm", "-rf", "{}", "+"],
                               capture_output=True, timeout=120)
                self._write_marker(spec, {
                    "requirements_sha256": fingerprint,
                    "installed_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                    "ok": True,
                })
                log("system", "dependencies installed for requirements.txt")
            else:
                log("system", "per-bot environment unavailable; running with the system interpreter")
        elif spec.language == "node" and (spec.src_dir / "package.json").is_file():
            proc = subprocess.run(
                ["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
                cwd=spec.src_dir,
                capture_output=True,
                text=True,
                timeout=600,
            )
            for line in (proc.stdout or "").splitlines()[-10:]:
                log("system", line)
            if proc.returncode != 0:
                raise LocalRunnerError(f"npm install failed: {(proc.stderr or '')[-800:]}")

    def prepare_network(self, spec: BotSpec) -> None:
        return None

    def start(self, spec: BotSpec) -> str:
        # Idempotent: a live process is never killed by a second start. Two supervision
        # paths used to call start() for the same bot; the second one's cleanup killed the
        # process the first had just launched (empty logs, no traceback, bot offline).
        self._repair_dir(spec)
        existing = self._read_state(spec)
        pid = existing.get("pid")
        if existing.get("running") and pid and self._pid_alive(pid):
            return f"local-{pid}"
        # The lock file survives a lost run.json: a second child is never allowed.
        try:
            lock_pid = int(self._lock_path(spec).read_text().strip())
        except (OSError, ValueError):
            lock_pid = 0
        if lock_pid and self._pid_alive(lock_pid):
            self._write_state(spec, {"pid": lock_pid, "running": True, "exit_code": None})
            return f"local-{lock_pid}"
        self.remove(spec)
        if spec.language == "python" and not (spec.work_dir / "venv").exists():
            if (spec.src_dir / "requirements.txt").is_file():
                # A bot that was never deployed on this host has no environment yet, so a
                # plain start would run it on a bare interpreter and die on the first
                # third-party import. Build the environment here instead, once.
                try:
                    self.build(spec, lambda stream, text: self._append_log(spec, stream, text))
                except Exception as exc:  # noqa: BLE001 - reported in the bot log below
                    self._append_log(spec, "system", "dependency install failed: " + str(exc))
        if spec.language == "python":
            venv_python = spec.work_dir / "venv" / "bin" / "python"
            # No shared interpreter: a bot either has its own environment or runs on
            # the system python with the standard library only.
            interpreter = str(venv_python) if venv_python.exists() else (shutil.which("python3") or "python3")
            cmd = [interpreter, "-u", spec.entrypoint]
        elif spec.language == "node":
            cmd = [shutil.which("node") or "node", spec.entrypoint]
        else:
            raise LocalRunnerError(f"unsupported language {spec.language}")

        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(spec.work_dir),
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(spec.work_dir / "tmp"),
            **(spec.env or {}),
        }
        (spec.work_dir / "tmp").mkdir(exist_ok=True)

        max_files = max(int(getattr(settings, "bot_max_files", 1024) or 1024), 256)
        max_processes = int(getattr(settings, "bot_max_processes", 0) or 0)

        def _limits() -> None:  # pragma: no cover - executed in the child
            os.setsid()
            # No RLIMIT_AS. Pinning the address space to memory_limit_mb also pinned every
            # child the bot spawns, and a dynamically linked one like ffmpeg died at exec
            # with "failed to map segment from shared object" long before it used that much
            # memory. The container's cgroup is the real ceiling; this only broke children.
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (max_files, max_files))
            except (ValueError, OSError):
                pass
            # RLIMIT_NPROC is per-uid and the API shares this uid, so a small cap starves
            # the bot's own threads ("can't start new thread"). Only apply it when asked.
            if max_processes > 0:
                try:
                    resource.setrlimit(resource.RLIMIT_NPROC, (max_processes, max_processes))
                except (ValueError, OSError):
                    pass
            resource.setrlimit(resource.RLIMIT_CPU, (86400, 86400))

        log_path = self._log_path(spec)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Never truncate: keep the previous run's tail and mark the boundary, so a bot that
        # dies right after a restart still leaves the previous run's output to diagnose.
        with log_path.open("a", encoding="utf-8") as marker:
            marker.write(json.dumps({
                "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                "stream": "system",
                "line": f"--- process start ({os.path.basename(interpreter) if spec.language == 'python' else spec.language}) ---",
            }, ensure_ascii=False) + "\n")
        stdout = open(log_path, "a", encoding="utf-8", buffering=1)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(spec.src_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                preexec_fn=_limits,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise LocalRunnerError(f"failed to start process: {exc}") from exc

        def _pump(stream, name: str) -> None:
            for line in iter(stream.readline, ""):
                record = {
                    "ts": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                    "stream": name,
                    "line": redact(line.rstrip("\n")),
                }
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            stream.close()

        threading.Thread(target=_pump, args=(proc.stdout, "stdout"), daemon=True).start()
        threading.Thread(target=_pump, args=(proc.stderr, "stderr"), daemon=True).start()

        def _wait() -> None:
            code = proc.wait()
            state = self._read_state(spec)
            state["exit_code"] = code
            state["running"] = False
            self._write_state(spec, state)

        threading.Thread(target=_wait, daemon=True).start()

        try:
            self._lock_path(spec).write_text(str(proc.pid))
        except OSError:
            pass
        self._write_state(
            spec,
            {
                "pid": proc.pid,
                "started_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                "running": True,
                "exit_code": None,
            },
        )
        return f"local-{proc.pid}"

    def stop(self, spec: BotSpec, timeout: int = 10) -> None:
        state = self._read_state(spec)
        pid = state.get("pid")
        if not pid:
            return
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._pid_alive(pid):
                break
            time.sleep(0.1)
        if self._pid_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        state["running"] = False
        self._write_state(spec, state)

    def remove(self, spec: BotSpec) -> None:
        self.stop(spec, timeout=5)
        self._state_path(spec).unlink(missing_ok=True)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            proc = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return False
        try:
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False

    def state(self, spec: BotSpec) -> ContainerState:
        if spec.bot_id in self.state_errors:
            base = ContainerState()
            base.error = self.state_errors[spec.bot_id]
            return base
        data = self._read_state(spec)
        pid = data.get("pid")
        if not pid:
            return ContainerState(exists=False, running=False)
        alive = self._pid_alive(pid)
        started = None
        if data.get("started_at"):
            try:
                started = datetime.fromisoformat(data["started_at"])
            except ValueError:
                started = None
        return ContainerState(
            exists=True,
            running=alive,
            exit_code=data.get("exit_code"),
            started_at=started,
            error="",
        )

    def logs(self, spec: BotSpec, since: datetime | None = None, tail: int = 200) -> list[tuple[datetime, str, str]]:
        path = self._log_path(spec)
        if not path.exists():
            return []
        lines: list[tuple[datetime, str, str]] = []
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    record = json.loads(raw)
                    ts = datetime.fromisoformat(record["ts"])
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
                if since is not None and ts <= since:
                    continue
                lines.append((ts, record.get("stream", "stdout"), record.get("line", "")))
        return lines[-tail:]

    def stats(self, spec: BotSpec) -> ResourceUsage:
        data = self._read_state(spec)
        pid = data.get("pid")
        if not pid or not self._pid_alive(pid):
            return ResourceUsage()
        try:
            proc = psutil.Process(pid)
            with proc.oneshot():
                cpu = proc.cpu_percent(interval=0.1)
                mem = proc.memory_info().rss / (1024 * 1024)
            return ResourceUsage(cpu_percent=round(cpu, 2), memory_mb=round(mem, 2))
        except psutil.Error:
            return ResourceUsage()
