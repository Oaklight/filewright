<p align="center">
  <h1 align="center">filewright</h1>
</p>

<p align="center">
  <a href="https://pypi.org/project/filewright/"><img src="https://img.shields.io/pypi/v/filewright?color=green" alt="PyPI"></a>
  <a href="https://test.pypi.org/project/filewright/"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Ffilewright%2Fjson&query=%24.info.version&label=TestPyPI&color=blue" alt="TestPyPI"></a>
  <a href="https://github.com/Oaklight/filewright/releases/latest"><img src="https://img.shields.io/github/v/release/Oaklight/filewright?color=green" alt="Release"></a>
  <a href="https://github.com/Oaklight/filewright/actions/workflows/ci.yml"><img src="https://github.com/Oaklight/filewright/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://hub.docker.com/r/oaklight/filewright-server"><img src="https://img.shields.io/docker/v/oaklight/filewright-server?label=DockerHub&color=blue" alt="DockerHub"></a>
</p>

<p align="center">
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="MIT"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+">
</p>

<p align="center">
  <a href="README.md">English</a> |
  <a href="README_zh.md">中文</a>
</p>

**Atomic file operations for LLM agents — safe by default.**

Filewright gives agents six filesystem tools with cross-platform atomic text writes, encoding-aware edits, and symlink/path hardening.

## Install

```bash
pip install filewright
# with PDF/image extras
pip install filewright[reader]        # pypdf
pip install filewright[reader_image]  # Pillow
pip install filewright[toolregistry] # ToolRegistry adapter
pip install "filewright[server-all]" # OpenAPI + MCP server (admin support)
```

## Quick start

```python
from filewright import Filewright

# read → edit (digest guards against concurrent changes)
info = Filewright.read("app.py")
Filewright.edit("app.py", old_string="foo", new_string="bar", digest=info["digest"])

# in-range read (agent-friendly pagination)
Filewright.read("app.py", offset=100, limit=50)

# write (new file needs no digest)
Filewright.write("new.py", content="print('hi')")

# append with encoding preservation
Filewright.write(
    "log.txt",
    content="\nmore",
    digest=Filewright.read("log.txt", digest_only=True)["digest"],
    mode="append",
)
```

```python
Filewright.read("README.md", offset=1, limit=100, line_numbers=True)
Filewright.read("paper.pdf", offset=3, limit=5)
Filewright.search("grep", "TODO", path="src/")
Filewright.info("src/filewright/file_ops.py")
```

```python
# Multi-file patch (independent operations, not an all-or-nothing transaction)
Filewright.edit(
    edits=[
        {"path": "a.txt", "action": "add", "new_string": "hello\n"},
        {
            "path": "b.txt",
            "action": "update",
            "old_string": "foo",
            "new_string": "bar",
            "digest": "...",
        },
    ]
)

# Chunked binary (sha256-verified, overwrite-guarded)
Filewright.read("big.bin", format="bytes", offset=0, limit=1024)
Filewright.write("out.bin", content="...", mode="bytes", offset=0, sha256="...")
Filewright.manage("move", "out.bin", "renamed.bin")
```

## Agent tool surface

Register the `Filewright` class alone; the standalone server does this automatically.

| Tool | Operations |
| --- | --- |
| `read` | Text with digest and pagination, PDF, notebook, image, binary chunks |
| `write` | Create, overwrite, append, or write binary chunks |
| `edit` | Exact replacement or batch patch (check per-item status) |
| `search` | Glob, regex grep, tree |
| `info` | Path metadata and optional file checksum |
| `manage` | Copy, move, delete |

The six tools are eager and require no discovery call. Legacy Python imports
(`FileOps`, `FileReader`, `FileSearch`, `PathInfo`) remain compatible but should
not be registered additionally. The standalone server's previous tool names
are replaced by `filewright-read`, `filewright-write`, `filewright-edit`,
`filewright-search`, `filewright-info`, and `filewright-manage`.

## Features

- Cross-platform atomic write (randomised `mkstemp` in target dir, permission preservation, `os.replace`, no non-atomic fallback)
- Encoding/BOM/line-ending preservation (utf-8/utf-16 detection, CRLF handling, empty-file utf-8 fallback)
- Symlink & blocked-device hardening (`BLOCKED_DEVICE_PATHS`, parent-symlink walk)
- In-range reads (`offset`/`limit`) + binary-extension allowlist
- Multi-file patches (`edit(edits=[...])` — add/update/delete/move, EOL-preserving, diff capped ~4 KB)
- Chunked binary transfer (`read`/`write` with byte offsets, `info` checksums, `manage` operations)
- Protected-root & nonexistent-target hardening (`isProtectedPath`/`resolveDeepestExistingAncestor`, symlinked-parent aware)
- Optional ToolRegistry integration via `filewright[toolregistry]` and standalone server via `filewright[server-all]` (`filewright-server openapi|mcp|gateway`); enable the admin panel with `--admin-port`

## Docker

```bash
# Build from a published version; the Dockerfile copies dist/
mkdir -p dist
docker build -f docker/Dockerfile --build-arg PACKAGE_VERSION=0.14.0 \
  -t oaklight/filewright-server:0.14.0 .
# Or pull
docker pull oaklight/filewright-server:latest
```

Run MCP over streamable HTTP with the admin panel enabled:

```bash
docker run --rm -p 8000:8000 -p 8001:8001 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server mcp --transport=streamable-http \
    --host=0.0.0.0 --port=8000 --admin-port=8001
```

- MCP endpoint: http://localhost:8000/mcp
- Admin panel: http://localhost:8001/
- `--admin-port` starts the admin UI/REST API and enables tool-call logging.
- The admin server binds to `--host`. In a container, pass `--host=0.0.0.0`; the `127.0.0.1` default is unreachable through port mapping.
- `filewright-server` has no admin authentication. Keep the admin port on a trusted network or behind an authenticating proxy.

### Docker Compose (OpenAPI + MCP + SSE with Caddy gateway)

```bash
cd docker
cp .env.sample .env  # set API_BEARER_TOKEN
docker run --rm caddy:2-alpine caddy hash-password --plaintext 'YOUR_PASSWORD'
# Replace REPLACE_WITH_BCRYPT_HASH in docker/Caddyfile with the printed hash
IMAGE_TAG=0.14.0 docker compose up -d
```

- Gateway: http://localhost:8080
- OpenAPI docs: http://localhost:8080/docs
- MCP streamable HTTP: http://localhost:8080/mcp
- MCP SSE: http://localhost:8080/sse
- Admin panels (basic-auth gated by Caddy): `/admin/openapi/`, `/admin/mcp-http/`, `/admin/mcp-sse/`

The Compose stack keeps admin ports on the internal network and proxies them through Caddy, so `/admin/*` requires the basic-auth password. `compose.dev.yaml` builds from local source and publishes `8000`/`8001` directly, with an unauthenticated admin panel.

Build arguments for TestPyPI pre-releases and local wheels are in [`docker/README.md`](docker/README.md) (English) and [`docker/README_zh.md`](docker/README_zh.md) (中文). They also cover admin binding rules, permissions, and troubleshooting.

## License

MIT
