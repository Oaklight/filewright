# Filewright Server Docker

Container image for `filewright-server`: OpenAPI, MCP (streamable HTTP and
SSE), unified gateway, and the ToolRegistry admin panel.

Image: `oaklight/filewright-server` (Docker Hub).

[中文说明](README_zh.md)

## What is in the image

- Base: `python:3.10-slim`; the server runs as non-root user `appuser` (UID
  10001).
- Package: `filewright[server-all]`, which installs `toolregistry`,
  `toolregistry-server[gateway]`, and `toolregistry-server[mcp]`. The
  `[server]` extra alone does **not** install the `mcp` SDK.
- Entrypoint command:
  `filewright-server openapi --host=0.0.0.0 --port=8000 --admin-port=8001`.
  Pass another subcommand (`mcp`, `gateway`) to override it.
- Ports: `8000` for API/MCP traffic, `8001` for the admin panel.

## Build

The Dockerfile copies `dist/` from the repository root, so create it first
even when installing from an index:

```bash
mkdir -p dist
```

From a released version on PyPI:

```bash
docker build -f docker/Dockerfile \
  --build-arg PACKAGE_VERSION=0.14.0 \
  -t oaklight/filewright-server:0.14.0 .
```

From TestPyPI (pre-release such as `0.14.0.dev1`):

```bash
docker build -f docker/Dockerfile \
  --build-arg PACKAGE_VERSION=0.14.0.dev1 \
  --build-arg EXTRA_INDEX_URL=https://test.pypi.org/simple/ \
  -t oaklight/filewright-server:0.14.0.dev1-local .
```

Other modes:

```bash
# Latest release on PyPI
docker build -f docker/Dockerfile -t oaklight/filewright-server:latest .

# Local wheel: put the file in dist/ and name it in LOCAL_WHEEL
python -m build --outdir dist
docker build -f docker/Dockerfile \
  --build-arg LOCAL_WHEEL=filewright-0.14.0.dev1-py3-none-any.whl \
  -t oaklight/filewright-server:local-wheel .

# Optional package index mirror
docker build -f docker/Dockerfile --build-arg PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple ...
```

`PACKAGE_VERSION` and `EXTRA_INDEX_URL` are the same build arguments used by
`.github/workflows/docker.yml`.

## Run

The mounted directory is the shared workspace for the file tools
(`/data:/data` below).

OpenAPI (image default command):

```bash
docker run --rm -p 8000:8000 -p 8001:8001 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local
```

MCP over streamable HTTP:

```bash
docker run --rm --name filewright-mcp -p 8000:8000 -p 8001:8001 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server mcp --transport=streamable-http \
    --host=0.0.0.0 --port=8000 --admin-port=8001
```

- MCP endpoint: `http://localhost:8000/mcp`
- MCP over SSE: replace the subcommand options with
  `mcp --transport=sse --host=0.0.0.0 --port=8000 --admin-port=8001`
- MCP over stdio: `docker run -i --rm -v "$PWD/data:/data" IMAGE filewright-server mcp`

## Enable the admin panel

Passing `--admin-port PORT` to `openapi`, `mcp`, or `gateway` starts the admin
server and enables tool-call logging.

Rules that apply to every mode:

- The admin server binds to the same address as `--host`. Inside a container
  you must pass `--host=0.0.0.0` (not the `127.0.0.1` default); otherwise the
  admin port is unreachable through Docker port mapping.
- The panel UI is served at `http://localhost:<published-port>/`; its REST
  API is under `/api/...`.
- The `filewright-server` CLI has no admin authentication option. A published
  admin port is an unauthenticated local API that can inspect and change tool
  state. Keep it on loopback or a trusted network, or put it behind an
  authenticating reverse proxy.
- For embedded use, `ToolRegistry.enable_admin(host=..., port=...,
  remote=True, auth_token=...)` supports token auth. `FilewrightApp` currently
  forwards only `host` and `port`, not `auth_token`.

## Docker Compose (recommended, admin behind Caddy basic auth)

`docker/compose.yaml` runs four services:

| Service | Role | Published port |
| --- | --- | --- |
| `gateway` | Caddy reverse proxy | `8080` |
| `openapi` | OpenAPI server on `:8000`, admin on `:8001` | none (internal) |
| `mcp-streamable-http` | MCP over streamable HTTP | none (internal) |
| `mcp-sse` | MCP over SSE | none (internal) |

Admin ports are only `expose`d on the Compose network and never published to
the host. Caddy reaches `:8001` for each service and gates `/admin/*` with
HTTP basic auth.

Start:

```bash
cd docker
cp .env.sample .env          # set API_BEARER_TOKEN
docker run --rm caddy:2-alpine caddy hash-password --plaintext 'YOUR_PASSWORD'
# Paste the printed hash into docker/Caddyfile, replacing
# REPLACE_WITH_BCRYPT_HASH in the admin_auth snippet.
IMAGE_TAG=0.14.0.dev1-local docker compose up -d
```

`IMAGE_TAG` selects the image tag; it defaults to `latest`.

Endpoints after startup:

| URL | What |
| --- | --- |
| `http://localhost:8080` | OpenAPI server |
| `http://localhost:8080/docs` | OpenAPI docs |
| `http://localhost:8080/mcp` | MCP streamable HTTP |
| `http://localhost:8080/sse` | MCP SSE |
| `http://localhost:8080/admin/openapi/` | admin panel for OpenAPI (basic auth) |
| `http://localhost:8080/admin/mcp-http/` | admin panel for MCP HTTP (basic auth) |
| `http://localhost:8080/admin/mcp-sse/` | admin panel for MCP SSE (basic auth) |

Notes:

- The hash in `Caddyfile` is a placeholder. Until you replace it, every
  `/admin*` request returns 401.
- `.env` is required by `env_file` in `compose.yaml`; the stack does not start
  without it.
- Set `GATEWAY_PORT` in `.env` or the environment to change host port 8080.

`compose.dev.yaml` builds the image from local source and publishes `8000`
and `8001` directly with no proxy:

```bash
cd docker
cp .env.sample .env
docker compose -f compose.dev.yaml up -d --build
```

In this dev layout the admin panel on `http://localhost:8001/` is
unauthenticated. Use it only on a trusted machine.

## Verify MCP

```bash
curl -sS -D - -X POST http://localhost:8000/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"0.1"}}}'
```

A healthy response returns `200 OK`, header `mcp-session-id`, and a
`serverInfo` object with the package version. Reuse the session id in the
`Mcp-Session-Id` header for `notifications/initialized`, `tools/list`, and
`tools/call`.

## Mounted volumes and file permissions

The server runs as UID 10001. Files created by the file tools start as
`0600` owned by 10001 (existing files keep their mode). If a host user or
process must read them, `chown` the mount or run the container with an
appropriate `--user`.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `ModuleNotFoundError: No module named 'mcp'` on startup | Image installed `filewright[server]` without MCP dependencies. Use `filewright[server-all]` (see `docker/Dockerfile`). |
| `pip` warns `does not provide the extra 'server_all'` | Built metadata names extras with hyphens. Use `filewright[server-all]`. |
| Admin port refused or 404 after port mapping | Admin bound to `127.0.0.1` because `--host=0.0.0.0` was omitted. |
| Admin returns 401 behind Compose | The bcrypt hash in `Caddyfile` is still the placeholder. |
| `compose.yaml` fails on missing `.env` | Run `cp .env.sample .env` first. |
