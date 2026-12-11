"""FastAPI application: serve git-backed Helm repositories.

Route summary::

    GET       /                               -> usage info
    GET       /health                         -> liveness (access-log suppressed)
    GET/HEAD  /git/{repo_spec:path}/index.yaml
    GET/HEAD  /git/{repo_spec:path}/{filename}   (serves *.tgz)
    POST      /refresh?repo=<repo_spec>       -> invalidate cache for a repo

The two ``/git`` routes answer ``HEAD`` as well as ``GET`` because helm probes a chart
URL with ``HEAD`` before downloading it; a GET-only route answers that probe with 405.
"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response

from . import __version__
from .auth import host_allowed, resolve_credentials
from .cache import RepoCache
from .config import Settings, get_settings
from .git_backend import GitError, RepoSpec, parse_repo_spec
from .packager import PackagingError

logger = logging.getLogger("helm_proxy")
_STATIC_DIR = Path(__file__).resolve().parent / "static"


def describe_allowlist(allowed_hosts: list[str]) -> str:
    """Describe the allowlist state for the startup log.

    An **empty** allowlist denies every host (see :func:`app.auth.host_allowed`), so it
    must never be reported as allow-all. Only an explicit ``*`` entry opens the proxy up.
    """
    if "*" in allowed_hosts:
        return f"ALLOW-ALL (via '*' in {allowed_hosts})"
    if not allowed_hosts:
        return "DENY-ALL (ALLOWED_HOSTS is empty)"
    return str(allowed_hosts)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the shared repo cache on startup."""
    settings = get_settings()
    cache_dir = Path(settings.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    app.state.cache = RepoCache(
        cache_dir,
        ttl=settings.cache_ttl,
        clone_depth=settings.clone_depth,
        timeout=settings.git_timeout,
    )
    logger.info(
        "helm-proxy %s started (cache_dir=%s ttl=%ss allowlist=%s)",
        __version__,
        cache_dir,
        settings.cache_ttl,
        describe_allowlist(settings.allowed_hosts),
    )
    if not settings.allowed_hosts:
        logger.warning(
            "ALLOWED_HOSTS is empty: every /git request will be rejected with 403. "
            "Set ALLOWED_HOSTS to the git hosts you want proxied, or '*' to allow any."
        )
    yield


app = FastAPI(title="helm-proxy", version=__version__, lifespan=lifespan)


def public_base(request: Request, settings: Settings) -> str:
    """Return the externally-visible base URL (scheme://host), honoring proxies."""
    if settings.external_base_url:
        return settings.external_base_url.rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = (
        request.headers.get("x-forwarded-host", request.headers.get("host", ""))
        .split(",")[0]
        .strip()
    )
    if not host:
        host = request.url.netloc
    return f"{proto}://{host}"


def _parse_or_400(repo_spec: str, settings: Settings) -> RepoSpec:
    try:
        return parse_repo_spec(repo_spec, settings.default_ref)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """Liveness/readiness probe."""
    return JSONResponse({"status": "ok"})


@app.get("/api/info", include_in_schema=True)
async def api_info(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """Return non-sensitive instance metadata for the web UI and clients."""
    return JSONResponse(
        {
            "version": __version__,
            "public_base_url": public_base(request, settings),
            "default_ref": settings.default_ref,
            "cache_ttl": settings.cache_ttl,
            "allowed_hosts": settings.allowed_hosts,
            "allow_all": "*" in settings.allowed_hosts,
        }
    )


@app.get("/", include_in_schema=False)
async def index(request: Request, settings: Settings = Depends(get_settings)) -> Response:
    """Serve the interactive web UI for browsers, or a plain-text usage hint."""
    accept = request.headers.get("accept", "")
    index_html = _STATIC_DIR / "index.html"
    if index_html.is_file() and "text/plain" not in accept:
        return HTMLResponse(content=index_html.read_text(encoding="utf-8"))

    base = public_base(request, settings)
    return PlainTextResponse(
        "helm-proxy: serve Helm repositories backed by git.\n\n"
        "Add a repo with:\n"
        f"  helm repo add myrepo {base}/git/<git-host>/<org>/<repo>@<ref>\n\n"
        "Example:\n"
        f"  {base}/git/github.com/ryzenpay/helm-proxy@main\n"
    )


@app.api_route("/git/{repo_spec:path}/index.yaml", methods=["GET", "HEAD"])
async def get_index(
    request: Request,
    repo_spec: str,
    settings: Settings = Depends(get_settings),
) -> Response:
    """Serve the synthesized index.yaml for a git repo."""
    spec = _parse_or_400(repo_spec, settings)
    if not host_allowed(spec.host, spec.path, settings):
        raise HTTPException(status_code=403, detail=f"host not allowed: {spec.host}")

    creds = resolve_credentials(request, spec.host, spec.path, settings)
    clean_spec = repo_spec.strip("/")
    base_url = f"{public_base(request, settings)}/git/{clean_spec}"
    cache: RepoCache = request.app.state.cache
    try:
        artifacts = await cache.get(spec, creds, base_url)
    except GitError as exc:
        raise HTTPException(status_code=502, detail=f"git error: {exc}") from exc
    except PackagingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    cache_control = (
        "private, no-store"
        if creds is not None
        else f"public, max-age={settings.cache_ttl}"
    )
    return Response(
        content=artifacts.index_bytes,
        media_type="application/x-yaml",
        headers={"Cache-Control": cache_control},
    )


@app.api_route("/git/{repo_spec:path}/{filename}", methods=["GET", "HEAD"])
async def get_chart(
    request: Request,
    repo_spec: str,
    filename: str,
    settings: Settings = Depends(get_settings),
) -> Response:
    """Serve a packaged chart (.tgz) for a git repo."""
    if not filename.endswith(".tgz") or "/" in filename or filename.startswith("."):
        raise HTTPException(status_code=404, detail="not found")

    spec = _parse_or_400(repo_spec, settings)
    if not host_allowed(spec.host, spec.path, settings):
        raise HTTPException(status_code=403, detail=f"host not allowed: {spec.host}")

    creds = resolve_credentials(request, spec.host, spec.path, settings)
    clean_spec = repo_spec.strip("/")
    base_url = f"{public_base(request, settings)}/git/{clean_spec}"
    cache: RepoCache = request.app.state.cache
    try:
        artifacts = await cache.get(spec, creds, base_url)
    except GitError as exc:
        raise HTTPException(status_code=502, detail=f"git error: {exc}") from exc
    except PackagingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    package_root = artifacts.package_dir.resolve()
    tgz_path = (package_root / filename).resolve()
    # Ensure the resolved path stays inside the package dir (defense in depth).
    if not tgz_path.is_relative_to(package_root):
        raise HTTPException(status_code=404, detail="not found")
    if not tgz_path.is_file():
        raise HTTPException(status_code=404, detail=f"chart not found: {filename}")

    headers = {"Cache-Control": "private, no-store"} if creds is not None else {}
    return FileResponse(
        tgz_path, media_type="application/gzip", filename=filename, headers=headers
    )


@app.post("/refresh", include_in_schema=True)
async def refresh(
    request: Request,
    repo: str = Query(..., description="repo_spec to invalidate, e.g. host/org/repo@ref"),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """Invalidate the cache for a repo so the next request re-fetches git."""
    if settings.refresh_token:
        auth = request.headers.get("authorization", "")
        expected = f"Bearer {settings.refresh_token}"
        if not hmac.compare_digest(auth, expected):
            raise HTTPException(status_code=401, detail="invalid refresh token")

    spec = _parse_or_400(repo, settings)
    if not host_allowed(spec.host, spec.path, settings):
        raise HTTPException(status_code=403, detail=f"host not allowed: {spec.host}")

    cache: RepoCache = request.app.state.cache
    invalidated = cache.invalidate(spec)
    return JSONResponse({"invalidated": invalidated, "repo": f"{spec.host}/{spec.path}@{spec.ref}"})
