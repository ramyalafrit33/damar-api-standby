"""Runtime abstraction: Docker in production, local processes for development."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class BotSpec:
    bot_id: str
    language: str
    entrypoint: str
    src_dir: Path
    work_dir: Path
    memory_limit_mb: int
    cpu_limit: float
    env: dict[str, str] = field(default_factory=dict)
    image_tag: str = ""
    container_name: str = ""
    network_name: str = ""

    def __post_init__(self) -> None:
        self.src_dir = Path(self.src_dir)
        self.work_dir = Path(self.work_dir)
        if not self.image_tag:
            self.image_tag = f"damar-bot-{self.bot_id}:latest"
        if not self.container_name:
            self.container_name = f"damar-bot-{self.bot_id[:12]}"
        if not self.network_name:
            self.network_name = f"damar-net-{self.bot_id[:12]}"


@dataclass
class ContainerState:
    exists: bool = False
    running: bool = False
    exit_code: int | None = None
    started_at: datetime | None = None
    error: str = ""


@dataclass
class ResourceUsage:
    cpu_percent: float = 0.0
    memory_mb: float = 0.0


class Runner(ABC):
    name = "base"

    @abstractmethod
    def available(self) -> bool: ...

    @abstractmethod
    def build(self, spec: BotSpec, log) -> None: ...

    @abstractmethod
    def prepare_network(self, spec: BotSpec) -> None: ...

    @abstractmethod
    def start(self, spec: BotSpec) -> str: ...

    @abstractmethod
    def stop(self, spec: BotSpec, timeout: int = 10) -> None: ...

    @abstractmethod
    def remove(self, spec: BotSpec) -> None: ...

    @abstractmethod
    def state(self, spec: BotSpec) -> ContainerState: ...

    @abstractmethod
    def logs(self, spec: BotSpec, since: datetime | None = None, tail: int = 200) -> list[tuple[datetime, str, str]]: ...

    @abstractmethod
    def stats(self, spec: BotSpec) -> ResourceUsage: ...
