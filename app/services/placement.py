"""Where a bot should run, given the pool of runner hosts.

Today the pool has one member (this host). The same code decides placement once a second
host exists, so nothing here assumes a single runner: it takes the pool, the bot's needs,
and where the bot already runs.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from ..config import get_settings

logger = logging.getLogger("damar.placement")
settings = get_settings()

POOL_FULL_MESSAGE = "المنصة كاملة دلوقتي — جرّب تاني بعد شوية"


class PoolFull(RuntimeError):
    """No host in the pool has room for this bot."""

    def __init__(self, message: str = POOL_FULL_MESSAGE) -> None:
        super().__init__(message)


@dataclass
class Host:
    id: str
    name: str
    memory_mb: int
    used_memory_mb: int = 0
    cpu: float = 1.0
    used_cpu: float = 0.0
    healthy: bool = True
    kind: str = "local"

    @property
    def free_memory_mb(self) -> int:
        return max(0, self.memory_mb - self.used_memory_mb)

    @property
    def free_cpu(self) -> float:
        return max(0.0, self.cpu - self.used_cpu)

    def fits(self, memory_mb: int, cpu: float) -> bool:
        return self.healthy and self.free_memory_mb >= memory_mb and self.free_cpu >= cpu


@dataclass
class Placement:
    host: Host
    moved: bool = False
    reason: str = ""


def parse_hosts(raw: str | None) -> list[Host]:
    """Read the pool from config: a JSON list of {id,name,memory_mb,cpu,kind}."""
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        logger.warning("runner host pool is not valid JSON; ignoring it")
        return []
    hosts: list[Host] = []
    for entry in entries if isinstance(entries, list) else []:
        try:
            hosts.append(
                Host(
                    id=str(entry["id"]),
                    name=str(entry.get("name") or entry["id"]),
                    memory_mb=int(entry.get("memory_mb") or 0),
                    cpu=float(entry.get("cpu") or 0),
                    kind=str(entry.get("kind") or "local"),
                )
            )
        except (KeyError, TypeError, ValueError):
            logger.warning("ignoring a malformed runner host entry: %r", entry)
    return hosts


def pool() -> list[Host]:
    """The configured pool, or this host alone when nothing is configured."""
    hosts = parse_hosts(getattr(settings, "runner_hosts", ""))
    if hosts:
        return hosts
    return [
        Host(
            id="local",
            name="this host",
            memory_mb=int(getattr(settings, "host_memory_mb", 512) or 512),
            cpu=float(getattr(settings, "host_cpu", 1.0) or 1.0),
            kind="local",
        )
    ]


def choose(bot_memory_mb: int, bot_cpu: float, hosts: list[Host], current_host_id: str | None = None) -> Placement:
    """Pick a host for a bot.

    A bot stays where it already runs while that host is healthy and has room: moving a
    bot costs a restart, so it only happens when it has to. Otherwise this is best-fit:
    the smallest host that still fits the bot, which keeps big hosts free for big bots.
    """
    needed_memory = max(1, int(bot_memory_mb))
    needed_cpu = max(0.01, float(bot_cpu))

    if current_host_id:
        for host in hosts:
            if host.id == current_host_id and host.fits(needed_memory, needed_cpu):
                return Placement(host=host, moved=False, reason="already on a host with room")

    candidates = [host for host in hosts if host.fits(needed_memory, needed_cpu)]
    if not candidates:
        raise PoolFull()
    best = min(candidates, key=lambda host: (host.free_memory_mb, host.free_cpu))
    moved = bool(current_host_id and best.id != current_host_id)
    reason = "moving: the current host has no room or is unhealthy" if moved else "best fit in the pool"
    return Placement(host=best, moved=moved, reason=reason)


def capacity(hosts: list[Host]) -> dict:
    """What the pool can hold right now, for the admin view and the plan maths."""
    healthy = [host for host in hosts if host.healthy]
    return {
        "hosts": [
            {
                "id": host.id,
                "name": host.name,
                "kind": host.kind,
                "healthy": host.healthy,
                "memory_mb": host.memory_mb,
                "used_memory_mb": host.used_memory_mb,
                "free_memory_mb": host.free_memory_mb,
                "cpu": host.cpu,
                "used_cpu": host.used_cpu,
            }
            for host in hosts
        ],
        "total_memory_mb": sum(host.memory_mb for host in hosts),
        "free_memory_mb": sum(host.free_memory_mb for host in healthy),
        "total_cpu": round(sum(host.cpu for host in hosts), 2),
        "free_cpu": round(sum(host.free_cpu for host in healthy), 2),
        "healthy_hosts": len(healthy),
    }
