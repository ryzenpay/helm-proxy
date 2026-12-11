<div align="center">

# helm-proxy

**Turn any Git repository into a standard Helm HTTP repository on demand.**

[![CI](https://github.com/ryzenpay/helm-proxy/actions/workflows/ci.yml/badge.svg)](https://github.com/ryzenpay/helm-proxy/actions/workflows/ci.yml)
[![Docker](https://github.com/ryzenpay/helm-proxy/actions/workflows/docker-build.yml/badge.svg)](https://github.com/ryzenpay/helm-proxy/pkgs/container/helm-proxy)
[![Helm Chart](https://github.com/ryzenpay/helm-proxy/actions/workflows/helm-build.yml/badge.svg)](https://github.com/ryzenpay/helm-proxy/pkgs/container/charts%2Fhelm-proxy)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)](pyproject.toml)

Serve `index.yaml` + `.tgz` charts directly from Git branches, tags, or commits—no ChartMuseum, no GitHub Pages, no chart-publishing CI required. Built for k3s/Rancher [`HelmChart`](https://docs.k3s.io/add-ons/helm), Flux, Argo CD, and standard `helm` CLI.

**[Use the Public Hosted Instance → `https://helm-proxy.ryzen.me`](https://helm-proxy.ryzen.me)** · [Self-Host Guide](#option-2--self-host)

</div>

---

## Why `helm-proxy`?

Most Kubernetes tools (`helm repo add`, k3s `HelmChart`, Flux `HelmRepository`) expect a classic HTTP Helm repository (`index.yaml` + `.tgz` archives), while most teams keep their charts as source directories in Git.

`helm-proxy` bridges that gap dynamically—just encode the Git repo and ref in the URL:

```text
https://helm-proxy.ryzen.me/git/github.com/org/charts@main
```

- **Zero registration** — any allowed Git host/org/repo works immediately via URL path.
- **Built-in Web UI & URL Generator** — visit `/` on any instance to generate copy-paste Helm, k3s, Flux, and Argo CD configs and inspect a repo's live `index.yaml` right in the browser.
- **Auto-detects chart layouts** — packages top-level `Chart.yaml` directories (skipping nested vendored subcharts) *and* indexes committed `*.tgz` archives.
- **Private repo support** — forwards client HTTP Basic Auth (e.g. k3s `authSecret`) or falls back to proxy-configured per-host credentials.
- **Hardened by default** — fail-closed `ALLOWED_HOSTS`, credential-scoped cache isolation, `GIT_CONFIG_*` env-based auth (never in `argv`, URLs, or logs), atomic package swaps, and non-root container execution (`UID 1001`).

---

## Architecture

```text
Helm / k3s HelmChart / Flux / Argo CD
        │  GET /git/<host>/<org>/<repo>@<ref>/index.yaml
        ▼
   helm-proxy ──► git clone --depth 1 (TTL-cached, credential-scoped)
        │         helm package (top-level Chart.yaml dirs)
        │         + committed *.tgz files
        │         helm repo index --url <proxy-base>
        ▼
   index.yaml + <chart>-<version>.tgz  ──► Helm client
```

---

## Quick Start: Use Hosted or Self-Host

### Option 1 — Use the Public Hosted Instance (Zero Setup)

Don't want to self-host? You can point directly at the public instance at **[`https://helm-proxy.ryzen.me`](https://helm-proxy.ryzen.me)**—open it in a browser to use the **interactive Repo URL Generator & Live Index Inspector**, or point Helm straight at it:

```bash
helm repo add demo https://helm-proxy.ryzen.me/git/github.com/ryzenpay/helm-proxy@main
helm repo update
helm search repo demo
```

For private Git repositories, pass your Git username and Personal Access Token via standard HTTP Basic Auth—credentials are forwarded directly to Git, never stored or logged, and cached artifacts are isolated per credential scope:

```bash
helm repo add private https://helm-proxy.ryzen.me/git/github.com/myorg/charts@main \
  --username x-access-token \
  --password "$GITHUB_TOKEN"
```

> **Tip:** Prefer full control, internal Git hosts, or air-gapped clusters? Self-host your own instance below—it includes the exact same web UI at `/`.

### Option 2 — Self-Host

Self-host in your own cluster or server when you need internal Git hosts (Gitea, Forgejo, self-managed GitLab), air-gapped networks, or pre-configured org credentials. Every self-hosted instance also serves the web UI at `/`.

#### Kubernetes (Helm OCI Chart)

```bash
helm install helm-proxy oci://ghcr.io/ryzenpay/charts/helm-proxy \
  --version 0.1.3 \
  --namespace helm-proxy --create-namespace \
  --set config.allowedHosts='{github.com,gitlab.com}' \
  --set config.externalBaseUrl=https://helm-proxy.example.com \
  --set ingress.enabled=true \
  --set ingress.hosts[0].host=helm-proxy.example.com
```

#### Docker

```bash
docker run -d --name helm-proxy \
  -p 7713:7713 \
  -e ALLOWED_HOSTS="github.com,gitlab.com" \
  -e CACHE_TTL=300 \
  ghcr.io/ryzenpay/helm-proxy:latest
```

#### Docker Compose

```bash
git clone https://github.com/ryzenpay/helm-proxy.git
cd helm-proxy
docker compose up -d
```

#### Local Python (requires `git` and `helm` on `PATH`)

```bash
pip install -r requirements.txt
ALLOWED_HOSTS="github.com,gitlab.com" python -m app
# Web UI & proxy available at http://localhost:7713
```

---

## Client Examples

### k3s / Rancher `HelmChart`

See [`examples/helmchart.yaml`](examples/helmchart.yaml) for a complete manifest (including private repo `authSecret` setup):

```yaml
apiVersion: helm.cattle.io/v1
kind: HelmChart
metadata:
  name: helm-proxy-test
spec:
  targetNamespace: helm-proxy
  repo: http://helm-proxy.helm-proxy.svc.cluster.local/git/github.com/ryzenpay/helm-proxy@main
  chart: test
```

### Flux CD `HelmRepository`

```yaml
apiVersion: source.toolkit.fluxcd.io/v1
kind: HelmRepository
metadata:
  name: my-charts
  namespace: flux-system
spec:
  interval: 5m
  url: https://helm-proxy.example.com/git/github.com/org/charts@main
```

---

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/` | Interactive web UI & URL generator (`Accept: text/plain` returns CLI hint) |
| `GET` | `/api/info` | Non-sensitive instance metadata (version, TTL, allowed hosts) |
| `GET` | `/health` | Liveness/readiness probe (suppressed from access logs) |
| `GET, HEAD` | `/git/{host}/{org}/{repo}@{ref}/index.yaml` | Synthesized Helm repository index |
| `GET, HEAD` | `/git/{host}/{org}/{repo}@{ref}/{chart}-{version}.tgz` | Packaged Helm chart archive |
| `POST` | `/refresh?repo={host}/{org}/{repo}@{ref}` | Invalidate cache for a repo |

---

## Configuration

All settings are configured via **unprefixed** environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `7713` | TCP port the server binds to |
| `CACHE_TTL` | `300` | Seconds before Git is re-fetched |
| `CACHE_DIR` | `/var/cache/helm-proxy` | Clone and package storage directory |
| `DEFAULT_REF` | `main` | Git ref used when `@ref` is omitted |
| `CLONE_DEPTH` | `1` | `git clone --depth` (`0` = full clone) |
| `GIT_TIMEOUT` | `120` | Timeout (seconds) for individual `git`/`helm` commands |
| `EXTERNAL_BASE_URL` | *(empty)* | Public base URL; empty derives from request (`X-Forwarded-*` honored) |
| `ALLOWED_HOSTS` | *(empty)* | Comma-separated allowlist of `host` or `host/org`. **Empty = deny all**; `*` allows any host |
| `GIT_CREDENTIALS` | `{}` | JSON map: `{"host/org": {"username": "...", "password"\|"token": "..."}}` |
| `REFRESH_TOKEN` | *(empty)* | If set, `POST /refresh` requires `Authorization: Bearer <token>` |
| `LOG_LEVEL` | `info` | Uvicorn and application log level |

---

## Security Model

- **Fail-closed SSRF protection** — an empty `ALLOWED_HOSTS` denies all `/git` requests (`403`). Scope entries to specific hosts (`github.com`) or orgs (`github.com/myorg`).
- **Strict input validation** — hosts, paths, and Git refs are validated against argument injection (`--...`), path traversal (`..`), and userinfo/query injection.
- **Credential isolation** — cached clones and packaged charts are keyed by `(repo, ref, credentials_fingerprint)` so authenticated private repos can never be served from cache to unauthenticated callers. Authenticated responses include `Cache-Control: private, no-store`.
- **No secret leakage** — Git credentials are passed via `GIT_CONFIG_*` environment variables (never in clone URLs or process `argv`) and scrubbed from error output.
- **Constant-time refresh auth** — `REFRESH_TOKEN` verification uses `hmac.compare_digest`.

---

## Development & Tests

```bash
pip install -e '.[test]'
pytest -v
```

Chart packaging tests automatically run when the `helm` CLI is available on `PATH` and skip otherwise.

## License

[Apache-2.0](LICENSE)
