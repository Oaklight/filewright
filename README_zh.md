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
  <a href="README_zh.md">中文</a> |
  <a href="README.md">English</a>
</p>

**为 LLM Agent 打造的文件原子操作工具 —— 默认安全。**

Filewright 为 agent 提供六个文件系统工具，覆盖跨平台原子文本写入、编码感知编辑，以及符号链接与路径加固。

## 安装

```bash
pip install filewright
# PDF/图片扩展
pip install filewright[reader]        # pypdf
pip install filewright[reader_image]  # Pillow
pip install filewright[toolregistry]  # ToolRegistry 适配器
pip install "filewright[server-all]"  # OpenAPI + MCP 服务（网关 + admin 面板）
```

## 快速开始

```python
from filewright import Filewright

# 读取 → 编辑（digest 防止并发修改被覆盖）
info = Filewright.read("app.py")
Filewright.edit("app.py", old_string="foo", new_string="bar", digest=info["digest"])

# 区间读取（适合 agent 分页）
Filewright.read("app.py", offset=100, limit=50)

# 写入（新文件无需 digest）
Filewright.write("new.py", content="print('hi')")

# 追加并保留原编码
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
# 多文件补丁（各项独立执行，不是全有或全无的事务）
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

# 分块二进制读写（sha256 校验，覆盖保护）
Filewright.read("big.bin", format="bytes", offset=0, limit=1024)
Filewright.write("out.bin", content="...", mode="bytes", offset=0, sha256="...")
Filewright.manage("move", "out.bin", "renamed.bin")
```


### 分页与字节上限

文本读取返回 `total_lines` 与 `next_offset`；传入 `max_bytes` 时，返回的
`content` 被硬性限制在指定 UTF-8 字节数内，分页在会超限的行之前停止，
`next_offset` 指向第一条未返回的行（单行过长时会截断该行以保证分页前进）。
字节读取（`format="bytes"`）按 0 起的字节偏移分块，并返回 `file_size`、
`next_offset` 与 `has_more`；`max_bytes` 限制单块长度。

```python
page = Filewright.read("app.py", offset=1, limit=100, max_bytes=8192)
while page.get("next_offset") is not None:
    page = Filewright.read(
        "app.py", offset=page["next_offset"], limit=100, max_bytes=8192
    )

chunk = Filewright.read("big.bin", format="bytes", offset=0, limit=4096)
print(chunk["next_offset"], chunk["has_more"], chunk["file_size"])
```

## Agent 工具面

只注册 `Filewright` 类即可；独立服务会自动完成注册。

| 工具 | 操作 |
| --- | --- |
| `read` | 带 digest 与分页的文本读取，PDF、notebook、图片、二进制分块 |
| `write` | 新建、覆盖、追加，或写入二进制分块 |
| `edit` | 精确替换或批量补丁（逐项检查状态） |
| `search` | 文件名匹配、正则 grep、目录树 |
| `info` | 路径元数据与可选的文件校验和 |
| `manage` | 复制、移动、删除 |

六个工具都是 eager 注册，不需要 discovery 调用。旧版 Python 导入
（`FileOps`、`FileReader`、`FileSearch`、`PathInfo`）仍然兼容，但不应再额外注册。
独立服务原有的工具名已替换为 `filewright-read`、`filewright-write`、
`filewright-edit`、`filewright-search`、`filewright-info`、`filewright-manage`。

## 特性

- 跨平台原子写入（目标目录内随机 `mkstemp`、保留权限、`os.replace`，无降级路径）
- 编码/BOM/换行符保留（utf-8/utf-16 检测、CRLF 处理、空文件回退 utf-8）
- 符号链接与块设备加固（`BLOCKED_DEVICE_PATHS`、父级符号链接逐级检查）
- 区间读取（`offset`/`limit`）与二进制扩展名白名单
- 文本读取支持字节硬上限 `max_bytes`，`format="bytes"` 分块返回 `file_size`、`next_offset`、`has_more` 元数据
- 多文件补丁（`edit(edits=[...])`——增删改移、保留换行符、diff 约 4 KB 上限）
- 分块二进制传输（`read`/`write` 支持字节偏移，`info` 校验和，`manage` 操作）
- 受保护根目录与不存在目标加固（`isProtectedPath`/`resolveDeepestExistingAncestor`，识别符号链接父级）
- 可选 ToolRegistry 集成 `filewright[toolregistry]`，独立服务使用 `filewright[server-all]`（`filewright-server openapi|mcp|gateway`）；admin 面板由网关提供（`filewright-server gateway --admin --admin-token-file PATH`）

## Docker

```bash
# 从已发布版本构建；Dockerfile 会复制 dist/
mkdir -p dist
docker build -f docker/Dockerfile --build-arg PACKAGE_VERSION=0.14.0 \
  -t oaklight/filewright-server:0.14.0 .
# 或直接拉取
docker pull oaklight/filewright-server:latest
```

镜像建立在 `oaklight/toolregistry-server` 之上，只安装 `filewright`。默认命令在
端口 8000 上运行统一网关：

```bash
docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest
```

入口：

- OpenAPI 文档：http://localhost:8000/openapi/docs
- OpenAPI 文档 JSON：http://localhost:8000/openapi/openapi.json
- MCP streamable HTTP：http://localhost:8000/mcp
- MCP SSE：http://localhost:8000/sse
- admin 面板：http://localhost:8000/admin（需手动开启）

也可以只运行单个前端：

```bash
docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server openapi --host=0.0.0.0 --port=8000

docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server mcp --transport=streamable-http --host=0.0.0.0 --port=8000
```

通过操作令牌开启 admin 面板（网关在缺少令牌时会拒绝 `--admin`）：

```bash
docker run --rm -p 8000:8000 -v "$PWD/data:/data" \
  oaklight/filewright-server:latest \
  filewright-server gateway --host=0.0.0.0 --port=8000 \
    --admin --admin-token-file=/config/admin-token
```

### Docker Compose（单网关服务）

```bash
cd docker
cp .env.sample .env  # 设置 API_BEARER_TOKEN
IMAGE_TAG=0.14.0 docker compose up -d
```

- 网关：http://localhost:8000
- OpenAPI 文档：http://localhost:8000/openapi/docs
- OpenAPI 文档 JSON：http://localhost:8000/openapi/openapi.json
- MCP streamable HTTP：http://localhost:8000/mcp
- MCP SSE：http://localhost:8000/sse
- admin 面板：http://localhost:8000/admin（需开启，令牌保护）

可通过 `PORT` 修改发布端口（默认 `8000`），通过 `IMAGE_TAG` 固定镜像版本
（默认 `latest`）。`compose.dev.yaml` 从本地源码构建，端口为 `8000`。

TestPyPI 预发布版本和本地 wheel 的构建参数见
[`docker/README_zh.md`](docker/README_zh.md)。

## License

MIT
