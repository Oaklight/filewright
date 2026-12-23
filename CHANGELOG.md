# Changelog

All notable changes to **filewright** are documented here. This file is derived from

`toolregistry-hub`'s changelog for the file-tool lineage; hub-only entries are omitted.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

### Added

- Compact `Filewright` class for agent integration: six eager tools cover the existing 18 file operations. Text reading returns paginated content and its whole-file digest from one byte stream; PDF, notebook and image handling is automatic by extension.
- Docker Compose stack with Caddy gateway gating OpenAPI, MCP streamable HTTP, and MCP SSE, plus admin-panel basic auth; `docker/Caddyfile`, `docker/.env.sample`, `docker/compose.dev.yaml`.
- `filewright-server` accepts `--admin-port` on `openapi`, `mcp`, and `gateway` to enable the core admin panel.
- `bench/bench_concurrency.py` (stdlib only): concurrency load benchmark (read/write/edit/search/mixed; p50/p95/p99, ops/s, peak RSS, peak FD; thread or process clients) plus `micro` mode (mmap vs buffered, chunk size).

### Changed

- **Agent API change:** standalone registration exposes only `filewright-read`, `filewright-write`, `filewright-edit`, `filewright-search`, `filewright-info`, and `filewright-manage`. The original Python classes remain available for library compatibility.
- Docker image/docs/badge target `oaklight/filewright-server`.
- See hub `toolregistry-hub` changelog for in-flight file-tool work (vendored from hub).

### Fixed

- Docker image installs `filewright[server-all]` so both the OpenAPI and MCP transports start (previously `filewright[server]` omitted the `mcp` SDK).
- Documented admin panel configuration (`--admin-port`, host binding, no CLI authentication, Caddy basic-auth gating) in both READMEs and in the bilingual `docker/README*.md` files.

### Performance

- `_io.iter_lines` gains an LF-only fast path. Interleaved A/B on the same machine: 2000-line read window ~2x faster, grep over 200 LF files ~1.7x faster. Output and `strict` semantics are identical to the generic path.
- Engine rework: bounded-memory IO with incremental hashing, true streaming mutations, fail-fast bounded locking, and guarded atomic commits.


## Lineage


`filewright` was split from `toolregistry-hub` at hub `v0.13.0`.

File-tool history before the split lives in `toolregistry-hub`:

`docs_en/docs/changelog.md` (and `docs_zh`), starting with:


- **v0.4.x–0.5.x**: `FileSystem` / `FileOps` legacy surface, `FileReader` multi-format, `FileSearch` discovery, `PathInfo` metadata.

- **v0.6.0–0.8.x**: Digest-based `FileOps` read/edit/write, `FileSearch` `.gitignore` support, typed result annotations, MCP output schemas.

- **v0.9.x–0.11.x**: Execution hints, hot-reload removal, vendored httpclient updates.

- **v0.12.x–0.13.0**: Tool preset launcher, preset-driven registration, atomic write / encoding / path hardening (PR #291).


The initial `filewright` release carries hub's `v0.13.0` version number to preserve

the lineage for downstream consumers that pin on `filewright>=0.13.0`.


## [0.13.0] - 2026-12-17


### Added

- Optional server layer (`filewright[server]`): `src/filewright/server.py` exposes FileOps/FileReader/FileSearch/PathInfo over OpenAPI/MCP via `toolregistry-server` with `filewright-server` CLI and `FilewrightApp`.
- Standalone `Dockerfile` now runs `filewright-server openapi` with the `[server]` extra.

- Initial standalone release, split from `toolregistry-hub` v0.13.0.

- Modules: `file_ops`, `file_reader`, `file_search`, `path_info`, `gitignore`.

- Optional `filewright[toolregistry]` adapter and `filewright-server` (`filewright[server]`).
- `ApplyPatch.apply_patch` — batch add/update/delete/move with EOL-preserving diffs.
- `ChunkedOps` — chunked binary stat/read_chunk/write_chunk/copy/move/delete with sha256 + allowlist.
- Protected-root guard and nonexistent-target hardening for symlinked parents.

