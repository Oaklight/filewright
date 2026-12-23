# Filewright Server Docker

`filewright-server` 的容器镜像：支持 OpenAPI、MCP（streamable HTTP 与 SSE）、
统一网关，以及 ToolRegistry admin 面板。

镜像名：`oaklight/filewright-server`（Docker Hub）。

[English](README.md)

## 镜像内容

- 基础镜像：`python:3.10-slim`；服务以非 root 用户 `appuser`（UID 10001）运行。
- 安装包：`filewright[server-all]`，包含 `toolregistry`、
  `toolregistry-server[gateway]` 和 `toolregistry-server[mcp]`。只装
  `[server]` **不会**安装 `mcp` SDK。
- 默认启动命令：
  `filewright-server openapi --host=0.0.0.0 --port=8000 --admin-port=8001`。
  要运行其他模式，在 `docker run` 后传入 `mcp` 或 `gateway` 子命令。
- 端口：`8000` 为 API/MCP 端口，`8001` 为 admin 面板端口。

## 构建

Dockerfile 会从仓库根目录复制 `dist/`，所以即使从软件源安装也要先建目录：

```bash
mkdir -p dist
```

从 PyPI 正式版本构建：

```bash
docker build -f docker/Dockerfile \
  --build-arg PACKAGE_VERSION=0.14.0 \
  -t oaklight/filewright-server:0.14.0 .
```

从 TestPyPI 构建（预发布版本，例如 `0.14.0.dev1`）：

```bash
docker build -f docker/Dockerfile \
  --build-arg PACKAGE_VERSION=0.14.0.dev1 \
  --build-arg EXTRA_INDEX_URL=https://test.pypi.org/simple/ \
  -t oaklight/filewright-server:0.14.0.dev1-local .
```

其他方式：

```bash
# PyPI 最新版本
docker build -f docker/Dockerfile -t oaklight/filewright-server:latest .

# 本地 wheel：把文件放进 dist/，用 LOCAL_WHEEL 指定文件名
python -m build --outdir dist
docker build -f docker/Dockerfile \
  --build-arg LOCAL_WHEEL=filewright-0.14.0.dev1-py3-none-any.whl \
  -t oaklight/filewright-server:local-wheel .

# 可选：软件源镜像
docker build -f docker/Dockerfile --build-arg PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple ...
```

`PACKAGE_VERSION` 与 `EXTRA_INDEX_URL` 和 `.github/workflows/docker.yml`
使用的构建参数相同。

## 运行

挂载目录是文件工具的共享工作区（下面的例子为 `/data:/data`）。

OpenAPI（镜像默认命令）：

```bash
docker run --rm -p 8000:8000 -p 8001:8001 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local
```

MCP streamable HTTP：

```bash
docker run --rm --name filewright-mcp -p 8000:8000 -p 8001:8001 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server mcp --transport=streamable-http \
    --host=0.0.0.0 --port=8000 --admin-port=8001
```

- MCP 端点：`http://localhost:8000/mcp`
- MCP SSE：把子命令参数换成
  `mcp --transport=sse --host=0.0.0.0 --port=8000 --admin-port=8001`
- MCP stdio：`docker run -i --rm -v "$PWD/data:/data" IMAGE filewright-server mcp`

## 开启 admin 面板

给 `openapi`、`mcp` 或 `gateway` 加 `--admin-port PORT` 会启动 admin HTTP 服务，
并开启工具调用日志。

各模式通用规则：

- admin 服务绑定到与 `--host` 相同的地址。在容器内必须显式传
  `--host=0.0.0.0`（默认是 `127.0.0.1`），否则宿主机的端口映射访问不到 admin。
- 面板界面地址为 `http://localhost:<发布端口>/`，REST API 在 `/api/...` 下。
- `filewright-server` CLI 没有 admin 鉴权参数。把 admin 端口直接发布出去，
  等于暴露一个可查看和修改工具状态的本地无鉴权 API。请只绑定本机或可信网络，
  或放在带鉴权的反向代理后面。
- 内嵌使用时，`ToolRegistry.enable_admin(host=..., port=..., remote=True,
  auth_token=...)` 支持令牌鉴权。`FilewrightApp` 目前只转发 `host` 和 `port`，
  不转发 `auth_token`。

## Docker Compose（推荐，admin 由 Caddy basic auth 保护）

`docker/compose.yaml` 运行四个服务：

| 服务 | 作用 | 发布端口 |
| --- | --- | --- |
| `gateway` | Caddy 反向代理 | `8080` |
| `openapi` | OpenAPI 服务 `:8000`，admin `:8001` | 无（仅内部） |
| `mcp-streamable-http` | MCP streamable HTTP | 无（仅内部） |
| `mcp-sse` | MCP SSE | 无（仅内部） |

admin 端口只在 Compose 网络内 `expose`，不发布到宿主机。Caddy 访问各服务的
`:8001`，并对 `/admin/*` 启用 HTTP basic auth。

启动：

```bash
cd docker
cp .env.sample .env          # 设置 API_BEARER_TOKEN
docker run --rm caddy:2-alpine caddy hash-password --plaintext 'YOUR_PASSWORD'
# 把输出的哈希填入 docker/Caddyfile，替换 admin_auth 中的
# REPLACE_WITH_BCRYPT_HASH
IMAGE_TAG=0.14.0.dev1-local docker compose up -d
```

`IMAGE_TAG` 选择镜像 tag，默认是 `latest`。

启动后的地址：

| URL | 用途 |
| --- | --- |
| `http://localhost:8080` | OpenAPI 服务 |
| `http://localhost:8080/docs` | OpenAPI 文档 |
| `http://localhost:8080/mcp` | MCP streamable HTTP |
| `http://localhost:8080/sse` | MCP SSE |
| `http://localhost:8080/admin/openapi/` | OpenAPI 的 admin 面板（basic auth） |
| `http://localhost:8080/admin/mcp-http/` | MCP HTTP 的 admin 面板（basic auth） |
| `http://localhost:8080/admin/mcp-sse/` | MCP SSE 的 admin 面板（basic auth） |

注意：

- `Caddyfile` 里的哈希是占位符。替换前所有 `/admin*` 请求都返回 401。
- `compose.yaml` 的 `env_file` 依赖 `.env`，没有这个文件整个栈起不来。
- 可在 `.env` 或环境变量里设置 `GATEWAY_PORT` 修改宿主机 8080 端口。

`compose.dev.yaml` 从本地源码构建镜像，并直接发布 `8000` 和 `8001`，不带代理：

```bash
cd docker
cp .env.sample .env
docker compose -f compose.dev.yaml up -d --build
```

这种开发布局下 `http://localhost:8001/` 的 admin 面板没有鉴权，只应在可信机器上使用。

## 验证 MCP

```bash
curl -sS -D - -X POST http://localhost:8000/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"0.1"}}}'
```

正常返回 `200 OK`、响应头 `mcp-session-id`，以及带包版本的 `serverInfo`。
后续 `notifications/initialized`、`tools/list`、`tools/call` 请求要在
`Mcp-Session-Id` 头里复用该 session id。

## 挂载目录与文件权限

服务以 UID 10001 运行。文件工具创建的新文件初始权限为 `0600`，属主为
10001；已存在的文件保留原权限。如果宿主机用户或进程需要读取这些文件，请调整
挂载目录属主，或用合适的 `--user` 运行容器。

## 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 启动时报 `ModuleNotFoundError: No module named 'mcp'` | 镜像只装了 `filewright[server]`，缺少 MCP 依赖。改用 `filewright[server-all]`（见 `docker/Dockerfile`）。 |
| `pip` 警告 `does not provide the extra 'server_all'` | 构建元数据里的 extra 名用连字符。请写 `filewright[server-all]`。 |
| 端口映射后 admin 端口拒绝连接或 404 | 漏了 `--host=0.0.0.0`，admin 绑定到了 `127.0.0.1`。 |
| Compose 下 admin 返回 401 | `Caddyfile` 里仍是占位哈希。 |
| `compose.yaml` 因缺少 `.env` 报错 | 先执行 `cp .env.sample .env`。 |
