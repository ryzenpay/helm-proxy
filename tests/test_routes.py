"""Route tests using a fake cache (no real git/helm needed)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.cache import RepoArtifacts
from app.main import app


class FakeCache:
    """Stand-in for RepoCache that serves a prebuilt package dir."""

    def __init__(self, package_dir: Path, index_bytes: bytes) -> None:
        self.artifacts = RepoArtifacts(package_dir=package_dir, index_bytes=index_bytes)
        self.calls: list = []

    async def get(self, spec, creds, base_url):
        self.calls.append((spec, creds, base_url))
        return self.artifacts

    def invalidate(self, spec) -> bool:
        return True


@pytest.fixture
def client(tmp_path: Path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "web-1.0.0.tgz").write_bytes(b"tgz-bytes")
    index = b"apiVersion: v1\nentries:\n  web:\n  - version: 1.0.0\n"
    fake = FakeCache(pkg, index)
    with TestClient(app) as c:
        app.state.cache = fake
        c.fake = fake  # type: ignore[attr-defined]
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_index_yaml(client):
    r = client.get("/git/github.com/org/charts@main/index.yaml")
    assert r.status_code == 200
    assert b"entries" in r.content
    # base_url passed to the packager includes the full repo_spec path.
    _, _, base_url = client.fake.calls[-1]
    assert base_url.endswith("/git/github.com/org/charts@main")


def test_download_tgz(client):
    r = client.get("/git/github.com/org/charts@main/web-1.0.0.tgz")
    assert r.status_code == 200
    assert r.content == b"tgz-bytes"


def test_head_tgz(client):
    # helm probes a chart URL with HEAD before downloading it; a GET-only route
    # answers that probe with 405.
    r = client.head("/git/github.com/org/charts@main/web-1.0.0.tgz")
    assert r.status_code == 200
    assert r.content == b""
    assert r.headers["content-length"] == str(len(b"tgz-bytes"))


def test_head_index_yaml(client):
    r = client.head("/git/github.com/org/charts@main/index.yaml")
    assert r.status_code == 200
    assert r.content == b""


def test_head_disallowed_host_is_403(client):
    r = client.head("/git/bitbucket.org/org/charts@main/index.yaml")
    assert r.status_code == 403


def test_missing_tgz_is_404(client):
    r = client.get("/git/github.com/org/charts@main/nope-9.9.9.tgz")
    assert r.status_code == 404


def test_disallowed_host_is_403(client):
    # bitbucket.org is not in the test allowlist (github.com,gitlab.com).
    r = client.get("/git/bitbucket.org/org/charts@main/index.yaml")
    assert r.status_code == 403


def test_bad_spec_is_400(client):
    r = client.get("/git/singleword/index.yaml")
    assert r.status_code == 400


def test_refresh(client):
    r = client.post("/refresh", params={"repo": "github.com/org/charts@main"})
    assert r.status_code == 200
    assert r.json()["invalidated"] is True


def test_refresh_disallowed_host_is_403(client):
    r = client.post("/refresh", params={"repo": "bitbucket.org/org/charts@main"})
    assert r.status_code == 403


def test_refresh_token_enforced(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("REFRESH_TOKEN", "s3cr3t")
    get_settings.cache_clear()
    r_missing = client.post("/refresh", params={"repo": "github.com/org/charts@main"})
    assert r_missing.status_code == 401
    r_wrong = client.post(
        "/refresh",
        params={"repo": "github.com/org/charts@main"},
        headers={"Authorization": "Bearer nope"},
    )
    assert r_wrong.status_code == 401
    r_ok = client.post(
        "/refresh",
        params={"repo": "github.com/org/charts@main"},
        headers={"Authorization": "Bearer s3cr3t"},
    )
    assert r_ok.status_code == 200


def test_authenticated_responses_are_private(client):
    import base64

    token = base64.b64encode(b"alice:secret").decode()
    r_idx = client.get(
        "/git/github.com/org/charts@main/index.yaml",
        headers={"Authorization": f"Basic {token}"},
    )
    assert r_idx.status_code == 200
    assert r_idx.headers["cache-control"] == "private, no-store"

    r_tgz = client.get(
        "/git/github.com/org/charts@main/web-1.0.0.tgz",
        headers={"Authorization": f"Basic {token}"},
    )
    assert r_tgz.status_code == 200
    assert r_tgz.headers["cache-control"] == "private, no-store"


def test_homepage_serves_html_and_plain_text(client):
    r_html = client.get("/", headers={"Accept": "text/html"})
    assert r_html.status_code == 200
    assert "text/html" in r_html.headers["content-type"]
    assert "helm-proxy" in r_html.text

    r_txt = client.get("/", headers={"Accept": "text/plain"})
    assert r_txt.status_code == 200
    assert "text/plain" in r_txt.headers["content-type"]
    assert "helm repo add" in r_txt.text


def test_api_info_excludes_secrets(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("REFRESH_TOKEN", "top-secret")
    monkeypatch.setenv("GIT_CREDENTIALS", '{"github.com": {"username": "u", "token": "ghp_secret"}}')
    get_settings.cache_clear()
    r = client.get("/api/info")
    assert r.status_code == 200
    data = r.json()
    assert "version" in data
    assert "allowed_hosts" in data
    assert "top-secret" not in r.text
    assert "ghp_secret" not in r.text


def test_cache_scopes_entries_by_credentials(tmp_path: Path):
    from app.cache import RepoCache
    from app.git_backend import parse_repo_spec

    spec = parse_repo_spec("github.com/org/private@main", "main")
    k_anon = RepoCache._scoped_key(spec, None)
    k_alice = RepoCache._scoped_key(spec, ("alice", "tok1"))
    k_bob = RepoCache._scoped_key(spec, ("bob", "tok2"))
    assert len({k_anon, k_alice, k_bob}) == 3
