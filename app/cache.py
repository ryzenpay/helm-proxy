"""TTL cache tying git clones to packaged Helm repositories.

One :class:`RepoCache` instance is shared by the app. It guarantees that concurrent
requests for the same ``(repo, ref)`` clone and package only once (per-key lock), and
that git is not re-hit more often than ``cache_ttl``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from .auth import Credentials, credentials_fingerprint
from .git_backend import RepoSpec, ensure_repo
from .packager import build_repository

logger = logging.getLogger("helm_proxy.cache")


@dataclass
class RepoArtifacts:
    """A built repository: the directory of .tgz files and the index.yaml bytes."""

    package_dir: Path
    index_bytes: bytes


@dataclass
class _Entry:
    artifacts: RepoArtifacts
    base_url: str
    built_at: float


class RepoCache:
    """Caches packaged repositories with a TTL and per-key locking."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        ttl: int,
        clone_depth: int,
        timeout: int,
    ) -> None:
        self._cache_dir = cache_dir
        self._ttl = ttl
        self._clone_depth = clone_depth
        self._timeout = timeout
        self._entries: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def _lock_for(self, key: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    def _is_fresh(self, entry: _Entry, base_url: str) -> bool:
        return (
            entry.base_url == base_url
            and (time.monotonic() - entry.built_at) < self._ttl
        )

    @staticmethod
    def _scoped_key(spec: RepoSpec, creds: Credentials | None) -> str:
        """Scope cache entries by both (repo, ref) and credentials fingerprint.

        Prevents an unauthenticated (or differently authenticated) caller from receiving
        cached artifacts cloned with another caller's private credentials.
        """
        return f"{spec.cache_key}-{credentials_fingerprint(creds)}"

    async def get(
        self, spec: RepoSpec, creds: Credentials | None, base_url: str
    ) -> RepoArtifacts:
        """Return packaged artifacts for ``spec``, cloning/packaging if needed."""
        key = self._scoped_key(spec, creds)
        entry = self._entries.get(key)
        if entry and self._is_fresh(entry, base_url):
            return entry.artifacts

        lock = await self._lock_for(key)
        async with lock:
            # Re-check: another coroutine may have built while we waited.
            entry = self._entries.get(key)
            if entry and self._is_fresh(entry, base_url):
                return entry.artifacts
            return await self._build(spec, creds, base_url, key)

    async def _build(
        self, spec: RepoSpec, creds: Credentials | None, base_url: str, key: str
    ) -> RepoArtifacts:
        repo_path = await ensure_repo(
            spec,
            creds,
            self._cache_dir,
            depth=self._clone_depth,
            timeout=self._timeout,
            storage_key=key,
        )
        package_dir = self._cache_dir / "packages" / key
        index_bytes = await build_repository(
            repo_path, package_dir, base_url, timeout=self._timeout
        )
        artifacts = RepoArtifacts(package_dir=package_dir, index_bytes=index_bytes)
        self._entries[key] = _Entry(
            artifacts=artifacts, base_url=base_url, built_at=time.monotonic()
        )
        return artifacts

    def invalidate(self, spec: RepoSpec) -> bool:
        """Drop all cached entries for ``spec`` (across all auth scopes)."""
        prefix = f"{spec.cache_key}-"
        matching = [k for k in self._entries if k == spec.cache_key or k.startswith(prefix)]
        for k in matching:
            self._entries.pop(k, None)
        return bool(matching)
