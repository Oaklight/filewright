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
pip install filewright[server]       # + OpenAPI/MCP exposure via toolregistry-server
pip install filewright[server-openapi] # + OpenAPI/gateway transport (feature extra)
pip install filewright[server-mcp]   # + MCP transports (feature extra)
pip install "filewright[server-all]" # OpenAPI + MCP server (gateway + admin panel)
```

`server-openapi` and `server-mcp` are feature-marker extras: the OpenAPI and
MCP servers run on `toolregistry-server`'s vendored native implementations,
so they install no third-party packages beyond `toolregistry-server`. They are
kept so each transport stays visible in the dependency list.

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


### Paging and byte caps

Text reads return `total_lines` and `next_offset`; with `max_bytes` the
returned `content` is hard-capped to that many UTF-8 bytes, paging stops
before a line that would cross the cap, and `next_offset` points at the
first unreturned line (a single over-long line is cut so paging advances).
Bytes reads (`format="bytes"`) are 0-based byte chunks and report
`file_size`, `next_offset` and `has_more`; `max_bytes` caps the chunk length.

```python
page = Filewright.read("app.py", offset=1, limit=100, max_bytes=8192)
while page.get("next_offset") is not None:
    page = Filewright.read(
        "app.py", offset=page["next_offset"], limit=100, max_bytes=8192
    )

chunk = Filewright.read("big.bin", format="bytes", offset=0, limit=4096)
print(chunk["next_offset"], chunk["has_more"], chunk["file_size"])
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
- Hard byte caps (`max_bytes`) on text reads and byte-chunk paging metadata (`file_size`, `next_offset`, `has_more`) on `format="bytes"` reads
- Multi-file patches (`edit(edits=[...])` — add/update/delete/move, EOL-preserving, diff capped ~4 KB)
- Chunked binary transfer (`read`/`write` with byte offsets, `info` checksums, `manage` operations)
- Protected-root & nonexistent-target hardening (`isProtectedPath`/`resolveDeepestExistingAncestor`, symlinked-parent aware)
- Optional ToolRegistry integration via `filewright[toolregistry]` and standalone server via `filewright[server-all]` (`filewright-server openapi|mcp|gateway`); the admin panel is served by the gateway (`filewright-server gateway --admin --admin-token-file PATH`)

## Docker

```bash
# Build from a published version; the Dockerfile copies dist/
mkdir -p dist
docker build -f docker/Dockerfile --build-arg PACKAGE_VERSION=0.14.0 \
  -t oaklight/filewright-server:0.14.0 .
# Or pull
docker pull oaklight/filewright-server:latest
```

The image is built on `oaklight/toolregistry-server` and installs only
`filewright`. Its default command runs the unified gateway on port 8000:

```bash
docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest
```

Endpoints:

- OpenAPI docs: http://localhost:8000/openapi/docs
- OpenAPI document: http://localhost:8000/openapi/openapi.json
- MCP streamable HTTP: http://localhost:8000/mcp
- MCP SSE: http://localhost:8000/sse
- Admin panel: http://localhost:8000/admin (opt-in)

Run a single frontend instead of the gateway:

```bash
docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server openapi --host=0.0.0.0 --port=8000

docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server mcp --transport=streamable-http --host=0.0.0.0 --port=8000
```

Enable the admin panel with an operator token (the gateway rejects `--admin`
without one):

```bash
docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server gateway --host=0.0.0.0 --port=8000 \
    --admin --admin-token-file=/config/admin-token
```

### Docker Compose (single gateway service)

```bash
cd docker
cp .env.sample .env  # set API_BEARER_TOKEN
IMAGE_TAG=0.14.0 docker compose up -d
```

- Gateway: http://localhost:8000
- OpenAPI docs: http://localhost:8000/openapi/docs
- OpenAPI document: http://localhost:8000/openapi/openapi.json
- MCP streamable HTTP: http://localhost:8000/mcp
- MCP SSE: http://localhost:8000/sse
- Admin panel: http://localhost:8000/admin (opt-in, token-protected)

Set `PORT` to change the published port (default `8000`) and `IMAGE_TAG` to
pin the image version (default `latest`). `compose.dev.yaml` builds from local
source on port `8000`.

Build arguments for TestPyPI pre-releases and local wheels are in
[`docker/README.md`](docker/README.md) (English) and
[`docker/README_zh.md`](docker/README_zh.md) (中文).

## License

MIT
