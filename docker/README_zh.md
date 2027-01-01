# Filewright Server Docker

`filewright-server` 的容器镜像，建立在 `oaklight/toolregistry-server` 基镜像
之上。单个网关进程在端口 8000 上同时提供 OpenAPI、MCP（streamable HTTP 与
SSE）以及可选的管理面板。

镜像名：`oaklight/filewright-server`（Docker Hub）。

[English](README.md)

## 镜像内容

- 基础镜像：`oaklight/toolregistry-server:0.13.0`（Python 3.12）；服务以非
  root 用户 `appuser`（UID 10001）运行。
- 安装包：`filewright[server-all]`，包含 `filewright` 以及 `toolregistry`、
  `toolregistry-server`。
- 默认启动命令：
  `filewright-server gateway --host=0.0.0.0 --port=8000`。
  要运行其他模式，在 `docker run` 后传入 `openapi` 或 `mcp` 子命令。
- 端口：`8000` 同时提供 OpenAPI、MCP、SSE 与 admin 面板。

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

# 选择其他 toolregistry-server 基镜像 tag
docker build -f docker/Dockerfile --build-arg SERVER_VERSION=0.13.0 ...
```

`PACKAGE_VERSION`、`EXTRA_INDEX_URL` 与 `LOCAL_WHEEL` 和
`.github/workflows/docker.yml` 使用的构建参数相同。

## 运行

挂载目录是文件工具的共享工作区（下面的例子为 `/data:/data`）。

网关（镜像默认命令）：

```bash
docker run --rm -p 8000:8000 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local
```

仅 OpenAPI：

```bash
docker run --rm -p 8000:8000 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server openapi --host=0.0.0.0 --port=8000
```

MCP streamable HTTP：

```bash
docker run --rm --name filewright-mcp -p 8000:8000 \
  -v "$PWD/data:/data" oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server mcp --transport=streamable-http \
    --host=0.0.0.0 --port=8000
```

- MCP 端点：`http://localhost:8000/mcp`
- MCP SSE：把子命令参数换成
  `mcp --transport=sse --host=0.0.0.0 --port=8000`
- MCP stdio：`docker run -i --rm -v "$PWD/data:/data" IMAGE filewright-server mcp`

网关提供的入口：

| 路径 | 前端 |
| --- | --- |
| `/openapi/docs` | OpenAPI 文档 |
| `/openapi/openapi.json` | OpenAPI 文档 JSON |
| `/mcp` | MCP streamable HTTP |
| `/sse` | MCP SSE |
| `/admin` | admin 面板（需手动开启） |

## 开启 admin 面板

给 `gateway` 传入 `--admin` 与操作令牌：

```bash
docker run --rm -p 8000:8000 \
  -v "$PWD/data:/data" \
  -v "$PWD/admin-token:/config/admin-token:ro" \
  oaklight/filewright-server:0.14.0.dev1-local \
  filewright-server gateway --host=0.0.0.0 --port=8000 \
    --admin --admin-token-file=/config/admin-token
```

各模式通用规则：

- `gateway --admin` 必须配合 `--admin-token` 或 `--admin-token-file`；缺少
  令牌时服务会拒绝启动 admin 前端。
- 面板地址为 `http://localhost:<发布端口>/admin`。
- 令牌文件不要放在共享工作区里（例如放在 `/config/admin-token`），并以只读
  方式挂载。
- admin 面板可查看和修改工具状态。请限制在可信网络内，或放在带鉴权的反向
  代理后面。
- 旧版本的 `--admin-port` 与 `--reload` 已移除，请改用 `gateway --admin`
  选项与 toolregistry-server 的子命令。

## Docker Compose（单网关服务）

`docker/compose.yaml` 只运行一个服务，发布端口 8000：

| 服务 | 作用 | 发布端口 |
| --- | --- | --- |
| `filewright` | 网关（OpenAPI + MCP + SSE + 可选 admin） | `8000` |

启动：

```bash
cd docker
cp .env.sample .env          # 设置 API_BEARER_TOKEN
IMAGE_TAG=0.14.0.dev1-local docker compose up -d
```

`IMAGE_TAG` 选择镜像 tag，默认是 `latest`。可在 `.env` 或环境变量里设置
`PORT` 修改宿主机端口（默认 `8000`）。

要开启 admin 面板，在服务中追加参数与令牌挂载：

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

注意：

- `compose.yaml` 的 `env_file` 依赖 `.env`，没有这个文件整个栈起不来。
- 旧的 Caddy 反向代理栈与 `Caddyfile` 已移除，所有路径都由网关在单个端口
  上提供。

`compose.dev.yaml` 从本地源码构建镜像，并直接发布 `8000` 端口：

```bash
cd docker
cp .env.sample .env
docker compose -f compose.dev.yaml up -d --build
```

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
| `unrecognized arguments: --admin-port` 或 `--reload` | 在迁移到 toolregistry-server 0.13 时已移除。改用 `gateway --admin --admin-token-file` 与 `openapi` / `mcp` / `gateway` 子命令。 |
| 顶层出现 `unrecognized arguments: --transport` | 传输方式已移到 `mcp` 子命令：`filewright-server mcp --transport=...`。 |
| 网关报 `the admin frontend requires an operator token` | `--admin` 需要配合 `--admin-token` 或 `--admin-token-file`。 |
| `pip` 警告 `does not provide the extra 'server_all'` | 构建元数据里的 extra 名用连字符。请写 `filewright[server-all]`。 |
| `compose.yaml` 因缺少 `.env` 报错 | 先执行 `cp .env.sample .env`。 |
| 基镜像里找不到 `filewright-server` | 下游镜像负责安装 filewright；请使用 `docker/Dockerfile` 构建，不要直接运行基镜像。 |
