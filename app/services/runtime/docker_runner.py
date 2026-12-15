"""Docker runtime: one container per bot, unprivileged, read-only, resource-capped."""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from ...config import get_settings
from .base import BotSpec, ContainerState, ResourceUsage, Runner

settings = get_settings()

DOCKERFILE_TEMPLATES = {
    "python": """FROM {image}
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HOME=/tmp
WORKDIR /app
COPY . /app
RUN useradd -m -u 1000 botuser && chown -R 1000:1000 /app \\
 && if [ -f requirements.txt ]; then pip install --no-cache-dir -r requirements.txt; fi
USER 1000:1000
CMD ["python", "-u", "{entrypoint}"]
""",
    "node": """FROM {image}
ENV NODE_ENV=production NPM_CONFIG_CACHE=/tmp/.npm HOME=/tmp
WORKDIR /app
COPY . /app
RUN useradd -m -u 1000 botuser && chown -R 1000:1000 /app \\
 && if [ -f package.json ]; then npm install --omit=dev --no-audit --no-fund; fi
USER 1000:1000
CMD ["node", "{entrypoint}"]
""",
}


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.replace(tzinfo=timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime | None:
    if not value or value.startswith("0001-01-01"):
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        # Trim nanoseconds to microseconds for fromisoformat on py3.10
        if "." in cleaned:
            head, tail = cleaned.split(".", 1)
            frac = "".join(ch for ch in tail if ch.isdigit())[:6]
            rest = tail[len("".join(ch for ch in tail if ch.isdigit())):]
            cleaned = f"{head}.{frac}{rest}"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except ValueError:
        return None


class DockerError(RuntimeError):
    pass


class DockerRunner(Runner):
    name = "docker"

    def __init__(self, docker_bin: str | None = None) -> None:
        self.docker_bin = docker_bin or settings.docker_bin

    # ---------- helpers ----------
    def _run(self, args: list[str], timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
        try:
            proc = subprocess.run(
                [self.docker_bin, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise DockerError("docker binary not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise DockerError(f"docker {' '.join(args[:2])} timed out after {timeout}s") from exc
        if check and proc.returncode != 0:
            message = (proc.stderr or proc.stdout or "").strip().splitlines()
            detail = message[-1] if message else f"exit {proc.returncode}"
            raise DockerError(f"docker {' '.join(args[:2])} failed: {detail[:400]}")
        return proc

    def available(self) -> bool:
        if shutil.which(self.docker_bin) is None:
            return False
        try:
            return self._run(["info", "--format", "{{.ServerVersion}}"], timeout=15).returncode == 0
        except DockerError:
            return False

    # ---------- build ----------
    def write_dockerfile(self, spec: BotSpec) -> Path:
        template = DOCKERFILE_TEMPLATES.get(spec.language)
        if template is None:
            raise DockerError(f"unsupported language {spec.language}")
        image = settings.docker_python_image if spec.language == "python" else settings.docker_node_image
        content = template.format(image=image, entrypoint=spec.entrypoint)
        path = spec.work_dir / "Dockerfile"
        path.write_text(content, encoding="utf-8")
        return path

    def build(self, spec: BotSpec, log) -> None:
        dockerfile = self.write_dockerfile(spec)
        log("system", f"building image {spec.image_tag} from {spec.language} base")
        proc = self._run(
            ["build", "-t", spec.image_tag, "-f", str(dockerfile), str(spec.src_dir)],
            timeout=settings.docker_build_timeout,
            check=False,
        )
        for line in (proc.stdout or "").splitlines()[-40:]:
            log("system", line)
        if proc.returncode != 0:
            tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-12:])
            raise DockerError(f"image build failed: {tail[:1500]}")
        log("system", "image built")

    # ---------- network ----------
    def prepare_network(self, spec: BotSpec) -> None:
        proc = self._run(
            ["network", "create", "--driver", "bridge", "--label", f"damar.bot={spec.bot_id}", spec.network_name],
            check=False,
        )
        if proc.returncode != 0 and "already exists" not in (proc.stderr or ""):
            raise DockerError(f"network create failed: {(proc.stderr or '').strip()[:300]}")

    # ---------- lifecycle ----------
    def start(self, spec: BotSpec) -> str:
        self.remove(spec)
        args = [
            "run", "-d",
            "--name", spec.container_name,
            "--label", f"damar.bot={spec.bot_id}",
            "--memory", f"{spec.memory_limit_mb}m",
            "--memory-swap", f"{spec.memory_limit_mb}m",
            "--cpus", str(spec.cpu_limit),
            "--pids-limit", "128",
            "--read-only",
            "--tmpfs", "/tmp:rw,exec,size=64m",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--user", "1000:1000",
            "--network", spec.network_name,
            "--restart", "no",
            "-w", "/app",
        ]
        for key, value in (spec.env or {}).items():
            args += ["-e", f"{key}={value}"]
        args.append(spec.image_tag)
        proc = self._run(args, timeout=120)
        return proc.stdout.strip()

    def stop(self, spec: BotSpec, timeout: int = 10) -> None:
        self._run(["stop", "-t", str(timeout), spec.container_name], timeout=timeout + 30, check=False)

    def remove(self, spec: BotSpec) -> None:
        self._run(["rm", "-f", spec.container_name], timeout=60, check=False)

    def remove_network(self, spec: BotSpec) -> None:
        self._run(["network", "rm", spec.network_name], timeout=30, check=False)

    def state(self, spec: BotSpec) -> ContainerState:
        proc = self._run(["inspect", "--format", "{{json .State}}", spec.container_name], timeout=30, check=False)
        if proc.returncode != 0:
            return ContainerState(exists=False, running=False, error=(proc.stderr or "").strip()[:200])
        try:
            data = json.loads(proc.stdout.strip())
        except json.JSONDecodeError:
            return ContainerState(exists=True, running=False, error="unparseable inspect output")
        return ContainerState(
            exists=True,
            running=bool(data.get("Running")),
            exit_code=data.get("ExitCode"),
            started_at=_parse_iso(data.get("StartedAt", "")),
            error=(data.get("Error") or "")[:300],
        )

    # ---------- observability ----------
    def logs(self, spec: BotSpec, since: datetime | None = None, tail: int = 200) -> list[tuple[datetime, str, str]]:
        args = ["logs", "--timestamps", "--tail", str(tail)]
        if since is not None:
            args += ["--since", since.replace(tzinfo=timezone.utc).isoformat()]
        args.append(spec.container_name)
        proc = self._run(args, timeout=60, check=False)
        if proc.returncode != 0:
            return []
        lines: list[tuple[datetime, str, str]] = []
        for raw in (proc.stdout or "").splitlines():
            parts = raw.split(" ", 1)
            ts = _parse_iso(parts[0]) if len(parts) == 2 else None
            text = parts[1] if len(parts) == 2 else raw
            if ts is None:
                ts = datetime.utcnow()
            lines.append((ts, "stdout", text))
        for raw in (proc.stderr or "").splitlines():
            parts = raw.split(" ", 1)
            ts = _parse_iso(parts[0]) if len(parts) == 2 else None
            text = parts[1] if len(parts) == 2 else raw
            lines.append((ts or datetime.utcnow(), "stderr", text))
        lines.sort(key=lambda item: item[0])
        return lines

    def stats(self, spec: BotSpec) -> ResourceUsage:
        proc = self._run(
            ["stats", "--no-stream", "--format", "{{json .}}", spec.container_name], timeout=30, check=False
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return ResourceUsage()
        try:
            data = json.loads(proc.stdout.strip().splitlines()[0])
        except json.JSONDecodeError:
            return ResourceUsage()
        cpu = str(data.get("CPUPerc", "0%")).strip().rstrip("%") or "0"
        mem = str(data.get("MemUsage", "0MiB / 0MiB")).split("/")[0].strip()
        try:
            cpu_val = float(cpu)
        except ValueError:
            cpu_val = 0.0
        mem_mb = _to_mb(mem)
        return ResourceUsage(cpu_percent=cpu_val, memory_mb=mem_mb)


def _to_mb(value: str) -> float:
    value = value.strip()
    units = {"B": 1 / (1024 * 1024), "KIB": 1 / 1024, "MIB": 1.0, "GIB": 1024.0, "KB": 1 / 1024, "MB": 1.0, "GB": 1024.0}
    for unit, factor in sorted(units.items(), key=lambda kv: -len(kv[0])):
        if value.upper().endswith(unit):
            try:
                return round(float(value[: -len(unit)].strip()) * factor, 2)
            except ValueError:
                return 0.0
    return 0.0
