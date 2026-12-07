"""A worker pool that never dispatches, for the tests that build the app with create_app."""

from __future__ import annotations

from carter_omp.config import Settings
from carter_omp.db import Database
from carter_omp.github_backend import GitHubBackend
from carter_omp.proxy_client import ProxyGitTransport
from carter_omp.sandbox import SandboxManager


class PausedPool:
    def __init__(self, inflight: list[str] | None = None) -> None:
        self.started = False
        self.stopped = False
        self.inflight = list(inflight or [])

    async def start(self) -> None:
        self.started = True

    async def stop(self, *, drain_timeout: float = 25.0, kill_timeout: float = 5.0) -> None:
        self.stopped = True

    def wake(self) -> None:
        pass

    async def cancel_event(self, delivery_id: str) -> bool:
        return False

    async def inflight_snapshot(self) -> list[str]:
        return list(self.inflight)


class PausedPoolFactory:
    def __init__(self, inflight: list[str] | None = None) -> None:
        self.pools: list[PausedPool] = []
        self.inflight = list(inflight or [])

    def __call__(
        self,
        settings: Settings,
        db: Database,
        github: GitHubBackend,
        sandbox: SandboxManager,
        git_transport: ProxyGitTransport,
    ) -> PausedPool:
        pool = PausedPool(self.inflight)
        self.pools.append(pool)
        return pool
