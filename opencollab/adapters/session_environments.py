from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from graphlib import CycleError, TopologicalSorter
from typing import Any

from opencollab.adapters.docker_isolation import DockerIsolationPool
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.vm_isolation import VMIsolationPool
from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.isolation import isolation_name
from opencollab.application.ports import EnvironmentPort, WorktreePoolPort


@dataclass
class _EnvironmentOwner:
    environment: EnvironmentPort
    pool: WorktreePoolPort
    references: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sources: dict[int, EnvironmentPort] = field(default_factory=dict)


class SessionEnvironmentPool:
    """Own per-run strategy pools; injected factories create a fresh pool per strategy."""

    inherit_parent_environment = True

    def __init__(
        self, workspace: str, *, isolation: str = "worktree",
        base_environment: EnvironmentPort | None = None,
        providers: Mapping[str, Callable[..., WorktreePoolPort]] | None = None,
        roles: Mapping[str, str | None] | None = None,
        owned_save_dir: str | None = None, enable_adoption: bool = False,
        owned_output_paths: Sequence[str] = (),
    ) -> None:
        self._workspace = workspace
        self._default = isolation_name(isolation)
        self._providers = {
            "docker-group": partial(DockerIsolationPool, scope="group"),
            "docker-session": partial(DockerIsolationPool, scope="session"),
            **dict(providers or {}),
        }
        self._roles = dict(roles or {})
        self._options = dict(owned_save_dir=owned_save_dir, enable_adoption=enable_adoption,
                             owned_output_paths=owned_output_paths)
        self._pools: dict[str, WorktreePoolPort] = {}
        self._owners: dict[int, _EnvironmentOwner] = {}
        self._lifecycle = asyncio.Condition()
        self._release_lock = asyncio.Lock()
        self._inflight = 0
        self._closed = False
        for name in (self._default, *self._roles.values()):
            if name is not None:
                self._validate(name)
        self._source = base_environment or LocalEnvironment(workspace)
        self._source_isolation: str | None = None
        self._owned_source = self._source if base_environment is None else None

    @property
    def default_isolation(self) -> str:
        return self._default

    @property
    def strategy_names(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(("shared", "worktree", *self._providers)))

    def _child_isolation(self, environment: EnvironmentPort, role: str) -> str:
        source_isolation = self._source_isolation if environment is self._source else None
        return self._roles.get(role) or source_isolation or self._default

    def describe(self, environment: EnvironmentPort, *, role: str) -> dict[str, Any]:
        return {"default_isolation": self._child_isolation(environment, role),
                "strategies": self.strategy_names}

    def child_pool(self, environment: EnvironmentPort, *, role: str) -> SessionEnvironmentPool:
        return SessionEnvironmentPool(
            self._workspace, isolation=self._child_isolation(environment, role),
            base_environment=environment, providers=self._providers,
        )

    def _validate(self, name: str) -> None:
        isolation_name(name)
        if name not in {"shared", "worktree"} and name not in self._providers:
            if name in {"vm-group", "vm-session"}:
                raise ValueError(
                    f"isolation strategy {name!r} requires VM resources in config.vm or an environment provider"
                )
            raise ValueError(f"isolation strategy {name!r} needs an environment provider")

    def _pool(self, name: str, source: EnvironmentPort) -> WorktreePoolPort:
        self._validate(name)
        key = name
        if key not in self._pools:
            factory = self._providers.get(name)
            kwargs = dict(workspace=self._workspace, base_environment=source, **self._options)
            pool = (factory(**kwargs) if factory is not None else
                    WorktreePool(use_worktrees=name == "worktree", **kwargs))
            self._pools[key] = pool
        return self._pools[key]

    def _borrowable_owner(self, env: EnvironmentPort) -> _EnvironmentOwner | None:
        owner = self._owners.get(id(env))
        if (owner is not None and owner.references == 0) or getattr(env, "revoked", False):
            raise RuntimeError("session environment is unavailable for acquisition")
        return owner

    async def acquire(
        self, role: str, *, source: EnvironmentPort | None = None,
        isolation: str | bool | None = None,
    ) -> Any:
        async with self._lifecycle:
            if self._closed:
                raise RuntimeError("session environment pool is closed")
            self._inflight += 1
        try:
            name = isolation_name(isolation, default=self._roles.get(role) or self._default)
            base = self._source if source is None else source
            self._borrowable_owner(base)
            pool = self._pool(name, base)
            env = await pool.acquire(role, source=base)
            identity = id(env)
            owner = self._borrowable_owner(env)
            if env is not base:
                if owner is None:
                    owner = self._owners[identity] = _EnvironmentOwner(env, pool)
                owner.sources[id(base)] = base
            if owner is not None:
                owner.references += 1
            if self._closed:
                await self.release_env(env)
                raise RuntimeError("session environment pool closed during acquisition")
            return env
        finally:
            async with self._lifecycle:
                self._inflight -= 1
                self._lifecycle.notify_all()

    def set_source(self, environment: EnvironmentPort, *, isolation: str | None = None) -> None:
        self._source = environment
        self._source_isolation = isolation_name(isolation)

    async def adopt(self, patch: str) -> None:
        pool = self._delivery_pool()
        await pool.adopt(patch)

    def _delivery_pool(self):
        key = "_delivery"
        if key not in self._pools:
            self._pools[key] = WorktreePool(
                self._workspace, use_worktrees=True, base_environment=self._source, **self._options,
            )
        return self._pools[key]

    async def adopt_captured(self, patch, physical_paths):
        await self._delivery_pool().adopt_captured(patch, physical_paths)

    async def release_env(self, env: EnvironmentPort) -> None:
        await self._release_env(env)

    async def _release_env(self, env: EnvironmentPort, *, all_references: bool = False) -> None:
        identity = id(env)
        owner = self._owners.get(identity)
        if owner is None:
            return
        async with owner.lock:
            if self._owners.get(identity) is not owner:
                return
            if not all_references and owner.references > 1:
                owner.references -= 1
                return
            # Keep failed cleanups available for retry without lending the workspace again.
            owner.references = 0
            await owner.pool.release_env(env)
            del self._owners[identity]

    async def release(self) -> None:
        self._closed = True
        # A VM capacity wait needs the shutdown signal before we drain acquisitions.
        for pool in self._pools.values():
            if isinstance(pool, VMIsolationPool):
                pool.stop_acquiring()
        async with self._release_lock:
            await await_owned_operation(self._release(), propagate_cancellation=True)

    async def _release(self) -> None:
        async with self._lifecycle:
            while self._inflight:
                await self._lifecycle.wait()
        # A reused environment can depend on a workspace acquired after it.
        owners = dict(reversed(self._owners.items()))
        order = TopologicalSorter({identity: () for identity in owners})
        for identity, owner in owners.items():
            for source in owner.sources:
                if source in owners:
                    order.add(source, identity)

        retained_sources: set[int] = set()
        first_failure: Exception | None = None
        try:
            order.prepare()
        except CycleError:
            first_failure = RuntimeError("session environment cleanup has cyclic source dependencies")
        while order.is_active():
            ready = order.get_ready()
            for identity in ready:
                owner = owners[identity]
                if identity not in retained_sources:
                    try:
                        await self._release_env(owner.environment, all_references=True)
                    except Exception as exc:
                        if first_failure is None:
                            first_failure = exc
                    else:
                        continue
                retained_sources.update(owner.sources)
            order.done(*ready)
        retained_pools = {id(owner.pool) for owner in self._owners.values()}
        failures = []
        for key, pool in reversed(tuple(self._pools.items())):
            if id(pool) in retained_pools:
                continue
            try:
                await pool.release()
            except Exception as exc:
                failures.append(exc)
            else:
                del self._pools[key]
        if first_failure is not None:
            for failure in failures:
                add_exception_note(first_failure, f"another environment pool cleanup failed: {failure}")
            raise first_failure
        if not failures and self._owned_source is not None:
            await self._owned_source.cleanup()
            self._owned_source = None
        if failures:
            raise OSError("session environment cleanup failed: " + "; ".join(map(str, failures)))
        self._owners.clear()
