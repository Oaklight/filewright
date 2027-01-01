# Filewright Server Docker

Container image for `filewright-server`, built on the
`oaklight/toolregistry-server` base image. One gateway process exposes
OpenAPI, MCP (streamable HTTP and SSE), and the opt-in admin panel on port
8000.

Image: `oaklight/filewright-server` (Docker Hub).

[中文说明](README_zh.md)

## What is in the image

- Base: `oaklight/toolregistry-server:0.13.0` (Python 3.12); the server runs
  as non-root user `appuser` (UID 10001).
- Package: `filewright[server-all]`, which installs `filewright` plus
  `toolregistry` and `toolregistry-server`.
- Default command:
  `filewright-server gateway --host=0.0.0.0 --port=8000`.
  Pass another subcommand (`openapi`, `mcp`) to override it.
- Port: `8000` for OpenAPI, MCP, SSE, and the admin panel.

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

# Pick another toolregistry-server base image tag
docker build -f docker/Dockerfile --build-arg SERVER_VERSION=0.13.0 ...
```

`PACKAGE_VERSION`, `EXTRA_INDEX_URL`, and `LOCAL_WHEEL` are the same build
arguments used by `.github/workflows/docker.yml`.

## Run

The mounted directory is the shared workspace for the file tools
(`/data:/data` below).

Gateway (image default command):

```bash
docker run --rm -p 8000:8000 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local
```

OpenAPI only:

```bash
docker run --rm -p 8000:8000 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server openapi --host=0.0.0.0 --port=8000
```

MCP over streamable HTTP:

```bash
docker run --rm --name filewright-mcp -p 8000:8000 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server mcp --transport=streamable-http \
    --host=0.0.0.0 --port=8000
```

- MCP endpoint: `http://localhost:8000/mcp`
- MCP over SSE: replace the subcommand options with
  `mcp --transport=sse --host=0.0.0.0 --port=8000`
- MCP over stdio: `docker run -i --rm -v "$PWD/data:/data" IMAGE filewright-server mcp`

Endpoints served by the gateway:

| Path | Frontend |
| --- | --- |
| `/openapi/docs` | OpenAPI documentation |
| `/openapi/openapi.json` | OpenAPI document |
| `/mcp` | MCP streamable HTTP |
| `/sse` | MCP SSE |
| `/admin` | Admin panel (opt-in) |

## Enable the admin panel

Pass `--admin` and an operator token to `gateway`:

```bash
docker run --rm -p 8000:8000 \
  -v "$PWD/data:/data" \
  -v "$PWD/admin-token:/config/admin-token:ro" \
  oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server gateway --host=0.0.0.0 --port=8000 \
    --admin --admin-token-file=/config/admin-token
```

Rules that apply to every mode:

- `gateway --admin` requires `--admin-token` or `--admin-token-file`; the
  server refuses to start the admin frontend without a token.
- The admin panel is served at `http://localhost:<published-port>/admin`.
- Put the token file outside the served workspace (for example
  `/config/admin-token`) and mount it read-only.
- The admin panel can inspect and change tool state. Keep it on a trusted
  network or behind an authenticating reverse proxy.
- `--admin-port` and `--reload` from earlier releases no longer exist. Use
  the `gateway --admin` options and the toolregistry-server subcommands.

## Docker Compose (single gateway service)

`docker/compose.yaml` runs one service on port 8000:

| Service | Role | Published port |
| --- | --- | --- |
| `filewright` | Gateway (OpenAPI + MCP + SSE + opt-in admin) | `8000` |

Start:

```bash
cd docker
cp .env.sample .env          # set API_BEARER_TOKEN
IMAGE_TAG=0.14.0.dev1-local docker compose up -d
```

`IMAGE_TAG` selects the image tag; it defaults to `latest`. Set `PORT` in
`.env` or the environment to change host port 8000 (default `8000`).

Enable the admin panel by adding the flags and token mount to the service:

```yaml
    command:
      [
        "filewright-server",
        "gateway",
        "--host=0.0.0.0",
        "--port=8000",
        "--admin",
        "--admin-token-file=/config/admin-token",
      ]
    volumes:
      - ./admin-token:/config/admin-token:ro
```

Notes:

- `.env` is required by `env_file` in `compose.yaml`; the stack does not start
  without it.
- The old Caddy reverse-proxy stack and its `Caddyfile` are removed. The
  gateway serves every path on one port.

`compose.dev.yaml` builds the image from local source and publishes port
`8000` directly:

```bash
cd docker
cp .env.sample .env
docker compose -f compose.dev.yaml up -d --build
```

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
| `unrecognized arguments: --admin-port` or `--reload` | Removed in the toolregistry-server 0.13 migration. Use `gateway --admin --admin-token-file` and the `openapi` / `mcp` / `gateway` subcommands. |
| `unrecognized arguments: --transport` on the top level | Transport selection moved to the `mcp` subcommand: `filewright-server mcp --transport=...`. |
| Gateway exits with `the admin frontend requires an operator token` | Pass `--admin-token` or `--admin-token-file` with `--admin`. |
| `pip` warns `does not provide the extra 'server_all'` | Built metadata names extras with hyphens. Use `filewright[server-all]`. |
| `compose.yaml` fails on missing `.env` | Run `cp .env.sample .env` first. |
| `filewright-server` command not found in the base image | The downstream image installs filewright; build with `docker/Dockerfile`, not the bare base image. |
