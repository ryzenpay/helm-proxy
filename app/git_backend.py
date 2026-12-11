"""Git clone/fetch backend.

Responsible for turning a ``RepoSpec`` (host + path + ref) into a checked-out working
tree on local disk, using credentials without ever leaking them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .auth import Credentials

logger = logging.getLogger("helm_proxy.git")

# Strict validation patterns to prevent git argument injection and URL confusion.
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
_PATH_SEG_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._+-]*$")
_REF_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


class GitError(RuntimeError):
    """Raised when a git command fails."""


@dataclass(frozen=True)
class RepoSpec:
    """A parsed request target: which git repo and ref to serve."""

    host: str          # e.g. "github.com" (normalized lowercase)
    path: str          # e.g. "org/charts" (no leading slash, no .git)
    ref: str           # branch/tag/sha

    @property
    def clone_url(self) -> str:
        """HTTPS clone URL for this repo."""
        return f"https://{self.host}/{self.path}.git"

    @property
    def cache_key(self) -> str:
        """Stable filesystem-safe key for (url, ref)."""
        raw = f"{self.clone_url}@{self.ref}".encode()
        return hashlib.sha256(raw).hexdigest()[:32]


def _validate_ref(ref: str) -> str:
    """Validate a git ref (branch, tag, or commit SHA) against injection/invalid syntax."""
    if (
        not ref
        or ref.startswith("-")
        or ref.startswith(".")
        or ref.endswith(".")
        or ref.endswith(".lock")
        or ".." in ref
        or "@{" in ref
        or "//" in ref
        or _REF_FORBIDDEN_RE.search(ref)
    ):
        raise ValueError(f"invalid git ref: {ref!r}")
    return ref


def parse_repo_spec(repo_spec: str, default_ref: str) -> RepoSpec:
    """Parse a URL-encoded ``host/org/repo[@ref]`` string into a :class:`RepoSpec`.

    Raises :class:`ValueError` on malformed or unsafe input.
    """
    spec = repo_spec.strip().strip("/")
    if not spec:
        raise ValueError("empty repository spec")

    # Reject schemes, query strings, fragments, and control/whitespace characters.
    if "://" in spec or "?" in spec or "#" in spec or any(ord(c) <= 32 for c in spec):
        raise ValueError("invalid repository spec")

    ref = default_ref
    if "@" in spec:
        spec, _, ref = spec.rpartition("@")
        ref = ref.strip("/")
        if not ref:
            ref = default_ref

    # Reject any remaining '@' (e.g. userinfo injection like user@host).
    if "@" in spec:
        raise ValueError("invalid repository spec")

    spec = spec.strip("/")
    if spec.endswith(".git"):
        spec = spec[: -len(".git")]

    parts = spec.split("/")
    if len(parts) < 2:
        raise ValueError("repository spec must be host/org/repo")

    host = parts[0].lower()
    if not _HOST_RE.match(host):
        raise ValueError(f"invalid git host: {parts[0]!r}")

    path_segments = parts[1:]
    for seg in path_segments:
        if seg in ("", ".", "..") or not _PATH_SEG_RE.match(seg):
            raise ValueError(f"invalid repository path segment: {seg!r}")

    path = "/".join(path_segments)
    _validate_ref(ref)
    return RepoSpec(host=host, path=path, ref=ref)


def _auth_env(creds: Credentials | None) -> dict[str, str]:
    """Return ``GIT_CONFIG_*`` env vars carrying basic-auth, keeping secrets out of argv."""
    if not creds:
        return {}
    username, password = creds
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {token}",
    }


def _scrub(text: str, creds: Credentials | None) -> str:
    """Remove any occurrence of secrets (raw or base64) from surfaced error text."""
    if not creds:
        return text
    username, password = creds
    if password:
        text = text.replace(password, "***")
    if username and password:
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        text = text.replace(token, "***")
    if username and not password:
        text = text.replace(username, "***")
    return text


async def _run_git(
    args: list[str], *, cwd: Path | None, creds: Credentials | None, timeout: int
) -> str:
    """Run a git command, returning stdout; raise :class:`GitError` on failure."""
    cmd = ["git", *args]
    # Never prompt interactively; fail fast instead of hanging.
    # Credentials are injected via GIT_CONFIG_* env vars so they never appear in argv.
    env = {
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "PATH": _default_path(),
        **_auth_env(creds),
    }
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise GitError(f"git command timed out after {timeout}s") from exc

    if proc.returncode != 0:
        detail = _scrub(stderr.decode(errors="replace").strip(), creds)
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return stdout.decode(errors="replace")


def _default_path() -> str:
    import os

    return os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")


async def ensure_repo(
    spec: RepoSpec,
    creds: Credentials | None,
    cache_dir: Path,
    *,
    depth: int,
    timeout: int,
    storage_key: str | None = None,
) -> Path:
    """Clone (or fetch + hard-reset) ``spec`` and return its checkout path.
    Always hits the remote; callers own TTL and locking.
    """
    key = storage_key or spec.cache_key
    repo_path = cache_dir / "repos" / key
    repo_path.parent.mkdir(parents=True, exist_ok=True)

    if (repo_path / ".git").exists():
        await _fetch_existing(repo_path, spec, creds, depth=depth, timeout=timeout)
        return repo_path

    await _clone_fresh(repo_path, spec, creds, depth=depth, timeout=timeout)
    return repo_path


async def _clone_fresh(
    repo_path: Path,
    spec: RepoSpec,
    creds: Credentials | None,
    *,
    depth: int,
    timeout: int,
) -> None:
    if repo_path.exists():
        shutil.rmtree(repo_path)
    args = ["clone"]
    if depth and depth > 0:
        args += ["--depth", str(depth)]
    args += ["--branch", spec.ref, "--", spec.clone_url, str(repo_path)]
    try:
        await _run_git(args, cwd=None, creds=creds, timeout=timeout)
    except GitError:
        # --branch fails if ref is a commit sha; retry with a full clone + checkout.
        logger.info("branch clone failed for %s, retrying full clone", spec.clone_url)
        if repo_path.exists():
            shutil.rmtree(repo_path)
        await _run_git(
            ["clone", "--", spec.clone_url, str(repo_path)],
            cwd=None,
            creds=creds,
            timeout=timeout,
        )
        await _run_git(
            ["checkout", "--detach", spec.ref],
            cwd=repo_path,
            creds=creds,
            timeout=timeout,
        )


async def _fetch_existing(
    repo_path: Path,
    spec: RepoSpec,
    creds: Credentials | None,
    *,
    depth: int,
    timeout: int,
) -> None:
    fetch = ["fetch", "origin"]
    if depth and depth > 0:
        fetch += ["--depth", str(depth)]
    fetch += ["--", spec.ref]
    await _run_git(fetch, cwd=repo_path, creds=creds, timeout=timeout)
    await _run_git(
        ["reset", "--hard", "FETCH_HEAD"], cwd=repo_path, creds=creds, timeout=timeout
    )
