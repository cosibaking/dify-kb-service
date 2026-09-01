# Dify 知识库网关 — 部署与使用手册

> 适用版本：网关 **1.2.0** / Dify **1.16.1**
> 覆盖平台：Linux、macOS、Windows
> 所有命令在 `dify-kb-service/` 目录下执行

## 目录

- [0. 快速开始](#0-快速开始)
- [1. 架构总览](#1-架构总览)
- [2. 环境准备](#2-环境准备)
- [3. 部署 Dify](#3-部署-dify)
- [4. 部署 Ollama 模型服务](#4-部署-ollama-模型服务)
- [5. 部署网关](#5-部署网关)
- [6. 配置详解](#6-配置详解)
- [7. 使用指南](#7-使用指南)
- [8. 文档权限上线步骤](#8-文档权限上线步骤)
- [9. 生产加固](#9-生产加固)
- [10. 运维手册](#10-运维手册)
- [11. 故障排查](#11-故障排查)
- [12. 自动化脚本参考](#12-自动化脚本参考)

---

## 0. 快速开始

如果你已有运行中的 Dify 实例，一条命令即可拉起网关：

```bash
# Linux / macOS
./scripts/kb.sh deploy

# Windows (PowerShell)
.\scripts\kb.ps1 deploy

# 任意平台（直接调用 Python）
python scripts/kb.py deploy
```

`deploy` 自动完成：生成 `.env`（仅当缺失）→ 环境预检 → 构建镜像并启动容器 → 等待就绪 → 端到端冒烟测试。

- 构建默认开启（内部执行 `docker compose up -d --build`）；镜像没有变更时走 Docker 层缓存，代价很小。
- 常用开关：`--no-build` 跳过构建直接起、`--skip-check` 跳过预检、`--no-smoke` 只起服务不做冒烟、`--no-cache` 无缓存重建、`--pypi-official` 构建走官方 PyPI 源。

从零开始（还没有 Dify 和 Ollama）请按顺序走 [§2](#2-环境准备) → [§3](#3-部署-dify) → [§4](#4-部署-ollama-模型服务) → [§5](#5-部署网关)。

---

## 1. 架构总览

```
┌────────────────────────────────────────────────────────────────────────────┐
│                            部署拓扑                                         │
├────────────────────────────────────────────────────────────────────────────┤
│                                                                            │
│  业务系统 / 客户端                                                          │
│       │  HTTP + Bearer 凭据                                                │
│       ▼                                                                    │
│  ┌──────────────────┐                                                      │
│  │  dify-kb-gateway │  :8000                                               │
│  │  (本项目网关)     │                                                      │
│  └────────┬─────────┘                                                      │
│           │  Dify Dataset / App API                                        │
│           ▼                                                                │
│  ┌──────────────────────────────────────────────────┐                      │
│  │  Dify Platform (docker compose)                  │                      │
│  │  nginx :80 ─┬─ api :5001 ─┬─ postgres :5432     │                      │
│  │             │             ├─ redis   :6379       │                      │
│  │             │             └─ weaviate :8080      │                      │
│  │             ├─ web :3000                         │                      │
│  │             ├─ plugin_daemon :5002               │                      │
│  │             └─ sandbox :8194                     │                      │
│  └──────────────────────┬───────────────────────────┘                      │
│                         │  Ollama / OpenAI-compatible API                  │
│                         ▼                                                  │
│              ┌────────────────────┐                                        │
│              │  Ollama :11434     │  ← LLM / Embedding / Rerank            │
│              │  (宿主机或独立服务)  │                                        │
│              └────────────────────┘                                        │
└────────────────────────────────────────────────────────────────────────────┘
```

### 组件职责

| 组件 | 职责 | 必须？ |
|------|------|--------|
| **dify-kb-gateway**（本项目） | 鉴权、权限裁剪、上传/查询代理、补偿队列、可观测性 | ✅ 是 |
| **Dify Platform** | 知识库管理、文档解析、向量化、检索、工作流 | ✅ 是 |
| **Ollama** | 提供 LLM / Embedding / Rerank 模型推理 | ⬜ 可选，也可用 OpenAI 等云端 API |
| **PostgreSQL** | Dify 元数据存储 | ✅ 随 Dify 启动 |
| **Redis** | Dify 任务队列 & 缓存 | ✅ 随 Dify 启动 |
| **Weaviate**（或其他向量库） | Dify 向量检索存储 | ✅ 随 Dify 启动 |
| **Nginx** | Dify 反向代理入口 | ✅ 随 Dify 启动 |

### 端口速查

| 服务 | 宿主端口 | 容器内端口 | 协议 |
|------|----------|-----------|------|
| 网关 | 8000 | 8000 | HTTP |
| Dify (nginx) | 80 / 443 | 80 / 443 | HTTP / HTTPS |
| Dify API（调试用） | — | 5001 | HTTP |
| Dify Web | — | 3000 | HTTP |
| Plugin Daemon | 5003（调试） | 5002 | HTTP |
| Sandbox | — | 8194 | HTTP |
| Ollama | 11434 | 11434 | HTTP |
| PostgreSQL | — | 5432 | TCP |
| Redis | — | 6379 | TCP |
| Weaviate | — | 8080 | HTTP/gRPC |

> 网关对外只有 **8000** 一个端口；Dify 组件间通信走 Docker 内部网络，除 nginx 的 80/443 外无需对外暴露。

---

## 2. 环境准备

### 2.1 系统要求

| 项 | 最低配置（开发验证） | 推荐（生产） |
|----|---------------------|-------------|
| CPU | 2 核 | 4+ 核 |
| 内存 | 4 GiB | 8+ GiB |
| 磁盘 | 20 GiB 可用 | 50+ GiB（Docker 镜像 + 向量库 + 文档存储） |
| GPU | 不需要（用云端 LLM） | 跑本地 Ollama 模型时建议 8GB+ VRAM |
| 操作系统 | 任意能运行 Docker 的 Linux / macOS 13+ / Windows 10+（WSL2 后端） | 同左 |

### 2.2 软件依赖

| 软件 | 版本要求 | 用途 | 安装验证 |
|------|---------|------|---------|
| Docker | 需带 Docker Compose **v2.24.0+**（Docker Desktop 或 Docker Engine + compose 插件均可） | 容器运行时与编排 | `docker compose version` |
| Git | 2.x | 克隆代码 | `git --version` |
| Python | **3.9+**（自动化脚本）/ **3.11 或 3.12**（源码运行网关） | 脚本 / 网关进程 | `python --version` |
| Ollama（可选） | 最新版 | 本地模型推理 | `ollama --version` |

> 脚本仅使用 Python 标准库（`urllib`、`json`、`subprocess`），**不需要**先安装 `requirements.txt` 即可运行 `check`、`init`、`key` 等命令。

### 2.3 跨平台自动化脚本

所有部署步骤均有对应脚本命令。脚本入口按平台选择：

```
dify-kb-service/
├── scripts/
│   ├── kb.py      # 核心实现（Python 3.9+，标准库）
│   ├── kb.sh      # Linux / macOS shell 入口
│   └── kb.ps1     # Windows PowerShell 入口
```

**使用约定**（后续文档中 `kb` 代指以下任一入口）：

```bash
# Linux / macOS
./scripts/kb.sh <子命令> [选项]

# Windows PowerShell
.\scripts\kb.ps1 <子命令> [选项]

# 任意平台（确保 Python 3.9+ 在 PATH 上）
python scripts/kb.py <子命令> [选项]
```

**Python 解释器选择优先级**（wrapper 自动按序探测）：
1. 环境变量 `KB_PYTHON` 指定的路径
2. 当前虚拟环境 `$VIRTUAL_ENV`（Windows: `%VIRTUAL_ENV%\Scripts\python.exe`）
3. 当前 conda 环境 `$CONDA_PREFIX`
4. 系统 `python3`（macOS/Linux）/ `py -3`（Windows）/ `python`

如果找不到满足 3.9+ 的解释器，脚本会给出分平台安装指引后退出（不会执行后续逻辑）。

**让 `kb` 成为一个真正的命令**（可选，本文档后续命令都写成 `kb xxx`，配好别名后可直接粘贴执行）：

```bash
# Linux / macOS —— 追加到 ~/.bashrc 或 ~/.zshrc
printf '%s\n' 'alias kb="'"$PWD"'/scripts/kb.sh"' >> ~/.bashrc && source ~/.bashrc

# 或者放进 PATH（对多个仓库/服务更通用）
chmod +x scripts/kb.sh
sudo ln -s "$PWD/scripts/kb.sh" /usr/local/bin/kb
```

```powershell
# Windows PowerShell —— 当前会话生效
Set-Alias kb "$PWD\scripts\kb.ps1"

# 永久生效：写入 $PROFILE
Add-Content -Path $PROFILE -Value "Set-Alias kb `"$PWD\scripts\kb.ps1`""
. $PROFILE
```

> `kb.sh` 需要可执行位；从 Windows 拷到 Linux 的仓库若丢了执行权限，补一次 `chmod +x scripts/kb.sh` 即可。

### 2.4 获取代码

网关是 `dify-kb-service/` 这个自包含目录，不依赖 Dify 源码即可构建。拿到代码后进入该目录：

```bash
# 从 Dify 仓库的工作树里直接取，或单独拷贝整个目录
cd dify-kb-service
```

目录内与部署相关的文件：

| 文件 | 用途 |
|------|------|
| `Dockerfile` | 构建镜像（`python:3.12-slim-bookworm`，非 root 运行，内置 `/health` 健康检查） |
| `docker-compose.yml` | 单服务编排，全部配置项以 `${VAR:-默认}` 透传自 `.env` |
| `.env.example` | 配置模板，复制为 `.env` 后填写 |
| `requirements.txt` / `requirements-dev.txt` | 运行时 / 开发依赖锁定版本 |
| `scripts/kb.py` + `kb.sh` + `kb.ps1` | 跨平台自动化脚本（本文档所有 `kb` 命令的实体） |

> 本文档后续以 `dify-kb-service/` 为工作目录。

### 2.5 预检环境

在开始部署前，运行预检命令确认 Docker、Python、网络等基础条件就绪：

```bash
kb check
```

`check` 会逐项检测（✓/⚠/✗）：
- Python 版本、Docker daemon、docker compose
- `.env` 存在性与必填项
- 鉴权配置（`AUTH_ENABLED` / `GATEWAY_API_KEYS`）
- Dify 上游端口可达性（有则探、无则 warn）
- Ollama 在线模型清单
- 网关容器健康状态

`--json` 可输出机器可读结果，适合接入 CI/CD pipeline。

---

## 3. 部署 Dify

> 如果已有运行中的 Dify 实例，跳到 [§5 部署网关](#5-部署网关)。

### 3.1 脚本一键部署（推荐）

```bash
kb dify --deploy --yes
# 可选：指定落地目录
kb dify --deploy --yes --dir /opt/dify
```

脚本行为：`git clone --depth 1` Dify 仓库 → `docker/.env` **仅在不存在时**从 `.env.example` 复制 → 在该目录执行 `docker compose up -d`。目标目录非空时直接报错退出，不会覆盖已有部署。

### 3.2 手动部署

#### 3.2.1 克隆 Dify

```bash
# Linux / macOS
git clone https://github.com/langgenius/dify.git
cd dify/docker

# Windows PowerShell（相同）
git clone https://github.com/langgenius/dify.git
cd dify/docker
```

#### 3.2.2 配置环境变量

```bash
# Linux / macOS
cp .env.example .env

# Windows PowerShell
Copy-Item .env.example .env
```

> **注意**：`docker/docker-compose.yaml` 是 `generate_docker_compose` 从 `docker-compose-template.yaml` 生成的文件（文件头有 WARNING 注释），**不要手动编辑**——重新生成时会被无条件覆盖。如需自定义，改 `.env` / `envs/*.env`，或在同目录创建 `docker-compose.override.yml`。

`.env` 中关键默认值：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SECRET_KEY` | （空） | **生产必须设置随机串**，用于加密凭据 |
| `VECTOR_STORE` | `weaviate` | 向量库类型；决定 compose profile |
| `DB_TYPE` | `postgresql` | 数据库类型 |
| `COMPOSE_PROFILES` | `${VECTOR_STORE},${DB_TYPE},collaboration` | 启用哪些可选服务 |
| `NGINX_CLIENT_MAX_BODY_SIZE` | `100M` | Dify 反向代理上传上限 |
| `EXPOSE_NGINX_PORT` | `80` | Dify Web/API 对外入口端口 |
| `SSRF_PROXY_ALLOW_PRIVATE_IPS` | （空） | SSRF 代理白名单（见 §4.4） |
| `STORAGE_TYPE` | `opendal` | 文件存储驱动 |

设置 `SECRET_KEY`：

```bash
# Linux / macOS
sed -i "s/^SECRET_KEY=.*/SECRET_KEY=$(openssl rand -base64 42)/" .env

# Windows PowerShell
$secret = [convert]::ToBase64String((1..42 | ForEach-Object { Get-Random -Max 256 } | ForEach-Object { [byte]$_ }))
(Get-Content .env) -replace '^SECRET_KEY=.*', "SECRET_KEY=$secret" | Set-Content .env
```

或使用网关脚本生成通用随机串：

```bash
kb key --count 1
```

#### 3.2.3 启动

```bash
docker compose up -d
```

首次启动会执行数据库迁移（`MIGRATION_ENABLED=true`），需等迁移任务跑完再访问安装页。查看状态：

```bash
docker compose ps
docker compose logs -f api
```

#### 3.2.4 初始化安装

浏览器访问 `http://localhost/install`，创建管理员账号。

#### 3.2.5 验证

```bash
curl http://localhost/apps   # 或浏览器访问 http://localhost
```

### 3.3 Dify 组件一览

| 服务 | 容器名（默认） | 说明 |
|------|---------------|------|
| api | `docker-api-1` | FastAPI 主服务（:5001） |
| web | `docker-web-1` | Next.js 前端（:3000） |
| worker | `docker-worker-1` | Celery 异步任务（文档解析、embedding） |
| worker_beat | `docker-worker_beat-1` | Celery 定时调度 |
| nginx | `docker-nginx-1` | 反向代理（唯一对外入口 :80/:443） |
| db_postgres | `docker-db_postgres-1` | PostgreSQL（库 `dify` + `dify_plugin`） |
| redis | `docker-redis-1` | 缓存 + 消息队列 |
| weaviate | `docker-weaviate-1` | 向量存储（profile 按需启用） |
| sandbox | `docker-sandbox-1` | 代码执行沙箱（工作流代码节点） |
| plugin_daemon | `docker-plugin_daemon-1` | 模型/工具插件运行时（:5002） |
| ssrf_proxy | `docker-ssrf_proxy-1` | Squid SSRF 防护代理（:3128） |
| agent_backend | `docker-agent_backend-1` | Agent 后端服务（:5050） |

---

## 4. 部署 Ollama 模型服务

> 如果 Dify 已接入 OpenAI、Azure OpenAI 等云端模型 API，可跳过本章。

### 4.1 安装 Ollama

#### Linux

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

#### macOS

```bash
# 方式一：Homebrew
brew install ollama

# 方式二：官网下载 Universal 安装包
# https://ollama.com/download/macOS
```

#### Windows

1. 从 [ollama.com/download/windows](https://ollama.com/download/windows) 下载 `OllamaSetup.exe` 并安装。
2. 安装完成后 Ollama 自动启动为系统托盘服务，监听 `127.0.0.1:11434`。

#### 验证

```bash
ollama --version
curl http://127.0.0.1:11434/api/tags
```

### 4.2 拉取模型

脚本可自动核对推荐模型并拉取缺失项：

```bash
kb ollama --auto-pull
```

默认推荐清单（对话 + 向量 + 重排）：`qwen3:4b`、`bge-m3`、`bge-reranker-v2-m3`。
指定自定义模型清单：

```bash
kb ollama --recommended qwen3:8b nomic-embed-text bge-reranker-v2-m3
```

手动拉取：

```bash
ollama pull qwen3:4b
ollama pull bge-m3
ollama pull bge-reranker-v2-m3
```

> 模型体积：`qwen3:4b` ≈ 2.5 GB，`bge-m3` ≈ 1.2 GB，`bge-reranker-v2-m3` ≈ 1.1 GB。

### 4.3 让 Docker 内的 Dify 访问宿主机 Ollama

Ollama 默认只监听 `127.0.0.1`，Docker 容器内的 `127.0.0.1` 是容器自身。需要两步：

#### 4.3.1 让 Ollama 监听所有地址

**Linux**：创建 systemd override：

```bash
sudo systemctl edit ollama.service
```

写入：

```ini
[Service]
Environment="OLLAMA_HOST=0.0.0.0:11434"
Environment="OLLAMA_ORIGINS=*"
```

重启服务：

```bash
sudo systemctl daemon-reload && sudo systemctl restart ollama
```

**macOS**：

```bash
# 如果用 brew services 管理的
launchctl setenv OLLAMA_HOST "0.0.0.0:11434"
launchctl setenv OLLAMA_ORIGINS "*"
# 重启 Ollama 应用
```

**Windows**：系统环境变量中新增：

| 变量 | 值 |
|------|----|
| `OLLAMA_HOST` | `0.0.0.0:11434` |
| `OLLAMA_ORIGINS` | `*` |

设置后右键托盘图标 → Quit Ollama → 重新打开。

#### 4.3.2 容器内访问宿主机的地址

| 平台 | 推荐地址 | 依据 |
|------|---------|------|
| Docker Desktop（macOS / Windows） | `http://host.docker.internal:11434` | Docker Desktop 内置该域名的解析 |
| Linux（Docker Engine） | `http://localhost:11434` | Dify 的 `plugin_daemon` 服务已配 `extra_hosts: ["localhost:host-gateway"]`，容器内的 `localhost` 被映射到宿主机 |
| Ollama 在独立机器 | `http://<该机器内网IP>:11434` | 需 `OLLAMA_HOST=0.0.0.0` |

> Linux 上 `host.docker.internal` 默认**不解析**（除非自行添加 `extra_hosts`）；
> Dify 官方 compose 只给 `plugin_daemon` 加了 `localhost:host-gateway`，所以走 `localhost`。
> 网关自身的 `docker-compose.yml` 则显式配了 `host.docker.internal:host-gateway`（三端通用）。

### 4.4 SSRF 代理放行

Dify 用 `ssrf_proxy`（Squid，容器内 `:3128`）代理出站 HTTP 请求，**默认拦截私网地址**。上游注释明确列出会走这条链路的三类调用：HTTP 请求节点、工具、插件。因此当模型（Ollama）、或网关指向的是内网地址时，需要在 `docker/.env` 放行：

```bash
# 按域名放行（Docker Desktop 上的 host.docker.internal）
SSRF_PROXY_ALLOW_PRIVATE_DOMAINS=host.docker.internal

# 按网段放行（Linux 下 localhost 被映射成宿主机网关 IP，通常是 172.17.0.1）
SSRF_PROXY_ALLOW_PRIVATE_IPS=172.17.0.1,127.0.0.1
```

修改后重建容器：`docker compose up -d`。

> 只放行确实需要的那台地址/网段，不要为了方便直接放开 `10.0.0.0/8`、`172.16.0.0/12` 全段——
> 这等于把 SSRF 防护关掉。判断是否被 SSRF 拦截：`docker compose logs ssrf_proxy` 里会出现 `TCP_DENIED/403`。

### 4.5 在 Dify 中安装 Ollama 插件

Dify 1.x 模型供应商完全插件化，没有内置的 `OLLAMA_*` 环境变量。安装步骤：

1. Dify 后台 → **设置** → **模型供应商** → **Marketplace**
2. 搜索 `Ollama`（作者 `langgenius`）→ 安装
3. 安装完成后在 **模型供应商** 页面出现 Ollama 卡片

### 4.6 添加模型（逐模型配置凭据）

> **关键概念**：Dify 1.x 的模型凭据是**每个模型单独填一份**，不存在 provider 级别的全局 `base_url`。
> 三类模型（对话 / 向量 / 重排）要分别点"添加模型"各配一次。

进入 **设置 → 模型供应商 → Ollama → 本地模型**，按下表填写（字段名与 `langgenius/ollama` 插件的
`model_credential_schema` 一致）：

| 字段 | 变量名 | 必填 | 默认 | 填法 |
|------|--------|------|------|------|
| 基础 URL | `base_url` | ✅ | — | **只填主机根**，如 `http://host.docker.internal:11434`；**不要**带 `/api`（插件自己拼 `/api/chat`、`/api/generate`、`/api/embed`） |
| API 密钥 | `api_key` | — | 空 | 本地 Ollama 留空；Ollama 云端（`https://ollama.com`）必填 |
| 模型类型 | `mode` | ✅（仅 LLM） | `chat` | `chat` 或 `completion`；embedding/rerank 不出现此字段 |
| 模型上下文长度 | `context_size` | ✅ | `4096` | 按模型真实窗口填，过小会静默截断 |
| 最大 token 上限 | `max_tokens` | ✅（仅 LLM） | `4096` | — |
| 是否支持 Vision | `vision_support` | —（仅 LLM） | `false` | — |
| 是否支持函数调用 | `function_call_support` | —（仅 LLM） | `false` | 仅对支持工具调用的模型（如 `qwen3`）选 `true` |

本手册推荐的最小三件套：

| 用途 | 模型名（`Model Name` 填 `ollama list` 里的名字） | 网关/工作流用在哪 |
|------|-----------------------------------------------|------------------|
| 对话 LLM | `qwen3:4b` | 工作流的 LLM 节点（总结/改写） |
| Embedding | `bge-m3` | **知识库创建时必须选定**，之后不可更换（换模型=重建索引） |
| Rerank | `bge-reranker-v2-m3` | `reranking_enable=true` 的检索、工作流 Rerank 节点 |

> 如果你本机已有的模型和上面不一致（例如用 `qwen3-embedding` 代替 `bge-m3`），
> 直接用你现有的名字：`kb ollama` 会列出实际清单，`kb ollama --recommended <...>` 换成你的清单。

### 4.7 验证 Dify 能调用 Ollama

Dify 后台 → 知识库 → 创建测试知识库 → 上传一个文本文件 → 索引方式选"高质量" → 选择 `bge-m3` 作为 embedding 模型 → 等待 `completed`。

或使用脚本：

```bash
kb smoke --write --dataset <test-dataset-id>
```

---

## 5. 部署网关

### 5.1 脚本一键部署（推荐）

```bash
# 最简方式：交互式生成 .env → 预检 → 构建 → 启动 → 等待就绪 → 冒烟
kb deploy

# 指定 Dify 地址和知识库
kb deploy --dify-url http://localhost/v1 --dataset d19a17d3-xxxx

# 本地源码运行（不走 Docker）
kb deploy --target local --dev

# 跳过冒烟（纯 CI/CD 中后续另行验证）
kb deploy --no-smoke
```

### 5.2 手动分步部署

#### 5.2.1 生成配置

```bash
# 方式一：用脚本（自动填随机凭据）
kb init

# 方式二：手动复制
cp .env.example .env
# Windows PowerShell:
Copy-Item .env.example .env
```

#### 5.2.2 编辑 `.env` — 必填项

```ini
# ===== 必填 =====
DIFY_BASE_URL=http://localhost/v1
DIFY_DATASET_API_KEY=dataset-你的知识库API密钥
GATEWAY_API_KEYS=你的随机网关密钥

# ===== 选填 =====
DEFAULT_DATASET_ID=你的默认知识库ID
DIFY_APP_API_KEY=app-你的工作流应用密钥      # 使用工作流模式时必填
DEFAULT_WORKFLOW_APP_ID=你的工作流应用ID      # 使用工作流模式时选填
```

获取 Dify API 密钥：
- **知识库 API Key**（`dataset-` 前缀）：Dify 后台 → 知识库 → API 访问 → 创建密钥
- **应用 API Key**（`app-` 前缀）：Dify 后台 → 工作流应用 → 访问 API → 创建密钥

生成网关凭据：

```bash
kb key --count 1 --write-env GATEWAY_API_KEYS
```

#### 5.2.3 预检配置

```bash
kb check
```

确认所有 ✗ 项都已处理。

#### 5.2.4 启动

**Docker 方式（推荐）**：

```bash
kb up                # 等价于 docker compose up -d --build（构建默认开启）
kb up --no-build     # 复用已有镜像，跳过构建
# 或原生 compose 命令
docker compose up -d --build
```

**本地源码方式**：

```bash
kb venv --dev        # 创建虚拟环境 + 安装依赖
kb dev --reload      # 前台启动 uvicorn（开发热重载）
# 或
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

#### 5.2.5 验证

```bash
kb wait              # 等待 /health + /ready 通过
kb smoke             # 端到端冒烟：探针 + 鉴权 + 读接口
```

### 5.3 `DIFY_BASE_URL` 填法参考

网关容器需要能访问 Dify 的 API。根据部署位置选择正确的地址：

| 场景 | `DIFY_BASE_URL` 值 | 说明 |
|------|--------------------|------|
| Dify 与网关在同一台机器的 Docker 中 | `http://host.docker.internal/v1` | 走 nginx :80 |
| 网关跑 Docker、Dify 跑源码 | `http://host.docker.internal:5001/v1` | 直连 api :5001 |
| 网关跑源码、Dify 跑 Docker | `http://localhost/v1` | 宿主机直接访问 nginx |
| Dify 在远程服务器 | `http://<内网IP>/v1` 或 `https://dify.example.com/v1` | 跨机器部署 |
| Dify 云服务 | `https://api.dify.ai/v1` | 无需自建 Dify |

> **注意**：URL 末尾必须包含 `/v1`。`kb check` 会验证地址可达性。

### 5.4 Docker Compose 部署细节

`docker-compose.yml` 要点：

- **变量透传**：`.env` 中所有变量通过 `${VAR:-默认值}` 传入容器。
- **敏感项不给默认值**：`DIFY_DATASET_API_KEY`、`GATEWAY_API_KEYS` 展开为空串时，`app/config.py` 启动校验直接抛 `ConfigError` → 容器 `unhealthy`。
- **安全加固**：`no-new-privileges:true` + `cap_drop: ALL`，进程以 uid 10001 的 `gateway` 用户运行。
- **容器内访问宿主机**：`extra_hosts: host.docker.internal:host-gateway`。
- **日志格式**：容器默认 `LOG_FORMAT=json`（单行 JSON，便于 ELK/Loki 聚合），本地开发用 `text`。
- **镜像构建**：默认走国内清华 PyPI 源；海外环境：

```bash
kb build --pypi-official --no-cache
# 或
docker compose build --build-arg PIP_INDEX_URL=https://pypi.org/simple
```

---

## 6. 配置详解

### 6.1 全量环境变量

> 以下表格覆盖 `.env.example` 中全部 55 个键。标 🔒 的为敏感项（禁止提交真实值）。

#### Dify 上游

| 变量 | 默认值 | 必填 | 说明 |
|------|--------|------|------|
| `DIFY_BASE_URL` | — | ✅ | Dify API 基址，末尾含 `/v1` |
| `DIFY_DATASET_API_KEY` 🔒 | — | ✅ | 知识库 API Key（`dataset-` 前缀） |
| `DIFY_APP_API_KEY` 🔒 | — | 条件 | 工作流检索时必填（`app-` 前缀） |
| `DEFAULT_DATASET_ID` | — | — | 请求未指定 `dataset_id` 时的默认知识库 |
| `DEFAULT_WORKFLOW_APP_ID` | — | — | 工作流模式默认应用 ID |
| `DIFY_CONNECT_TIMEOUT` | `5` | — | 连接超时（秒） |
| `DIFY_READ_TIMEOUT` | `60` | — | 读取超时（秒） |
| `DIFY_WRITE_TIMEOUT` | `60` | — | 写超时（秒） |
| `DIFY_POOL_TIMEOUT` | `10` | — | 连接池等待超时（秒） |
| `DIFY_MAX_CONNECTIONS` | `100` | — | 连接池容量 |
| `DIFY_MAX_KEEPALIVE_CONNECTIONS` | `20` | — | Keep-alive 连接数 |
| `HEALTH_PROBE_TTL_SECONDS` | `5` | — | `/ready` 结果缓存时长，设 `0` 关闭缓存 |

#### 服务监听与日志

| 变量 | 默认值 | 必填 | 说明 |
|------|--------|------|------|
| `HOST` | `0.0.0.0` | — | 监听地址 |
| `PORT` | `8000` | — | 监听端口；仅 `python -m app.main` 读取。容器内 `CMD`/`HEALTHCHECK`/`EXPOSE` 与 compose 的 `ports` 均写死 `8000`，改端口需同步修改这几处 |
| `LOG_LEVEL` | `info` | — | 日志级别：`debug`/`info`/`warning`/`error` |
| `LOG_FORMAT` | `text` | — | `text`（本地可读）/ `json`（容器聚合） |

#### 网关鉴权

| 变量 | 默认值 | 必填 | 说明 |
|------|--------|------|------|
| `AUTH_ENABLED` | `true` | — | 关闭仅限本地开发 |
| `GATEWAY_API_KEYS` 🔒 | — | 条件 | 逗号分隔的 Bearer Key，`AUTH_ENABLED=true` 时必填 |
| `AUTH_MODE` | `api_key` | — | `api_key` / `jwt` |
| `JWT_SECRET` 🔒 | — | 条件 | HS256 等对称算法必填（≥32 字节） |
| `JWT_PUBLIC_KEY` 🔒 | — | 条件 | RS256 等非对称算法必填 |
| `JWT_ALGORITHMS` | `HS256` | — | 禁止 `none` |
| `JWT_ISSUER` | — | — | `iss` claim 校验 |
| `JWT_AUDIENCE` | — | — | `aud` claim 校验 |
| `JWT_CLAIM_USER_ID` | `sub` | — | claims 映射：用户 ID |
| `JWT_CLAIM_LEVEL` | `perm_level` | — | claims 映射：密级 |
| `JWT_CLAIM_SCOPES` | `perm_scopes` | — | claims 映射：范围 |
| `JWT_CLAIM_DATASETS` | `datasets` | — | claims 映射：授权知识库列表 |
| `HEADER_END_USER_ID` | `X-End-User-Id` | — | 终端用户 ID 头名（api_key 模式） |
| `HEADER_END_USER_LEVEL` | `X-End-User-Level` | — | 终端用户密级头名 |
| `HEADER_END_USER_SCOPES` | `X-End-User-Scopes` | — | 终端用户范围头名 |
| `TRUST_CLIENT_PERMISSIONS` | `false` | — | 是否采信请求体自报权限（仅可收窄） |
| `ALLOWED_DATASET_IDS` | — | — | 知识库白名单（逗号分隔，防横向越权） |

#### 对外暴露面

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `CORS_ALLOW_ORIGINS` | — | 允许跨域来源（逗号分隔，空 = 仅同源） |
| `API_DOCS_ENABLED` | `false` | `/docs` 和 `/openapi.json` 是否开放 |
| `ADMIN_UI_ENABLED` | `false` | `/admin` 调试控制台是否挂载 |

#### 上传治理

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `MAX_UPLOAD_BYTES` | `15728640`（15 MiB） | 单文件上限，超限 413 |
| `MAX_TEXT_UPLOAD_BYTES` | `2097152`（2 MiB） | 纯文本接口上限 |
| `ALLOWED_UPLOAD_EXTENSIONS` | `.txt,.md,...` | 扩展名白名单（逗号分隔，留空不限制） |

#### 限流（进程内计数）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `RATE_LIMIT_ENABLED` | `true` | 关闭后无频率限制 |
| `RATE_LIMIT_PER_MINUTE` | `120` | 每凭据每分钟读请求配额 |
| `RATE_LIMIT_WRITE_PER_MINUTE` | `30` | 每凭据每分钟写请求配额 |

> 多实例部署时实际阈值 ≈ 单实例阈值 × 实例数。需要精确全局配额请在网关/负载均衡层做。

#### 文档权限

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PERMISSION_ENABLED` | `true`（compose 默认 `false`） | 权限总开关 |
| `PERMISSION_FIELD_LEVEL` | `perm_level` | 密级字段名 |
| `PERMISSION_FIELD_SCOPE` | `perm_scope` | 范围字段名 |
| `PERMISSION_FIELD_USERS` | `perm_users` | 白名单字段名 |
| `PERMISSION_UNTAGGED_POLICY` | `deny` | 未打标文档策略 |
| `PERMISSION_DEFAULT_LEVEL` | `1` | `default` 策略下的视为密级 |
| `PERMISSION_OVERFETCH_FACTOR` | `4` | 兜底过滤超取系数 |
| `PERMISSION_OVERFETCH_MAX` | `100` | 超取绝对上限 |

> **compose 与进程内置默认差异**：`docker-compose.yml` 给 `PERMISSION_ENABLED` 的默认值是 `false`（升级兼容），
> 而 `.env.example` 和进程内置默认都是 `true`。显式设置可消除歧义。

#### 打标补偿

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `METADATA_RETRY_BUDGET_SECONDS` | `2` | 同步重试总时长，`0` = 首次失败即转后台 |
| `TAGGING_QUEUE_SIZE` | `1000` | 后台补偿队列容量 |
| `TAGGING_MAX_ATTEMPTS` | `5` | 单文档后台最多补偿次数 |
| `TAGGING_BREAKER_FAILURE_THRESHOLD` | `3` | 连续失败触发熔断 |
| `TAGGING_BREAKER_COOLDOWN_SECONDS` | `30` | 熔断冷却时长 |

---

## 7. 使用指南

### 7.1 鉴权方式

所有业务接口（`/api/v1/*`）需在请求头携带 `Authorization: Bearer <GATEWAY_API_KEYS中的某个Key>`。

#### Linux / macOS — curl

```bash
curl -s http://localhost:8000/api/v1/datasets \
  -H "Authorization: Bearer your-gateway-api-key" | jq .
```

#### Windows PowerShell

```powershell
Invoke-RestMethod http://localhost:8000/api/v1/datasets `
  -Headers @{ Authorization = "Bearer your-gateway-api-key" }
```

#### Python 客户端

```python
import httpx

BASE = "http://localhost:8000"
HEADERS = {"Authorization": "Bearer your-gateway-api-key"}

# 列出知识库
r = httpx.get(f"{BASE}/api/v1/datasets", headers=HEADERS)
print(r.json())

# 查询召回
r = httpx.post(f"{BASE}/api/v1/query", headers=HEADERS, json={
    "query": "如何申请退款？",
    "dataset_id": "your-dataset-id",
    "top_k": 5,
    "search_method": "hybrid_search",
})
print(r.json())
```

### 7.2 上传文档

#### 文件上传

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -H "Authorization: Bearer your-gateway-api-key" \
  -F "file=@./产品手册.pdf" \
  -F "dataset_id=your-dataset-id" \
  -F "indexing_technique=high_quality"
```

#### 文本上传

`upload-text` 接收的是**表单字段**（`multipart/form-data` 或 `application/x-www-form-urlencoded`），不是 JSON 请求体：

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload-text \
  -H "Authorization: Bearer your-gateway-api-key" \
  -F 'dataset_id=your-dataset-id' \
  -F 'name=FAQ' \
  -F 'text=Q: 营业时间?
A: 9:00-18:00'
```

Python 客户端里对应 `data=`（表单）而非 `json=`：

```python
httpx.post(
    f"{BASE}/api/v1/documents/upload-text",
    headers=HEADERS,
    data={"dataset_id": "your-dataset-id", "name": "FAQ", "text": "Q: 营业时间?\nA: 9:00-18:00"},
    timeout=60,
)
```

文件上传的可选项：`indexing_technique`（`high_quality`/`economy`，默认前者）、`max_tokens`（默认 `500`）、`separator`（默认换行）、`permissions`（JSON 字符串形式的初始权限标签）。

上传后响应含 `batch` 字段，用 `GET /api/v1/documents/{batch}/status?dataset_id=` 轮询直到 `indexing_status=completed`。

### 7.3 查询召回

#### 直接检索（低延迟）

```bash
curl -X POST http://localhost:8000/api/v1/query \
  -H "Authorization: Bearer your-gateway-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "如何申请退款？",
    "dataset_id": "your-dataset-id",
    "use_workflow": false,
    "top_k": 5,
    "score_threshold": 0.3,
    "search_method": "hybrid_search",
    "reranking_enable": true
  }'
```

#### 工作流模式（流水线可配置）

```bash
curl -X POST http://localhost:8000/api/v1/query \
  -H "Authorization: Bearer your-gateway-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "如何申请退款？",
    "use_workflow": true,
    "workflow_app_id": "your-workflow-app-id"
  }'
```

### 7.4 健康检查与指标

| 端点 | 认证 | 说明 |
|------|------|------|
| `GET /` | 无需 | 返回服务名与版本号 |
| `GET /health` | 无需 | Liveness — 进程存活 |
| `GET /ready` | 无需 | Readiness — Dify 连通性（结果缓存） |
| `GET /metrics` | 需凭据 | Prometheus 格式指标 |

```bash
kb check --base-url http://localhost:8000 --key your-gateway-api-key
```

### 7.5 冒烟测试

```bash
# 只读验证（探针 + 鉴权 + 列知识库）
kb smoke

# 完整写链路（上传→索引→检索→删档）
kb smoke --write --dataset <id>

# 走工作流检索
kb smoke --query "测试问题" --workflow
```

### 7.6 开发环境

```bash
# 创建虚拟环境 + 安装全部依赖（含 dev）
kb venv --dev
# Windows 激活：.venv\Scripts\activate
# Linux/macOS 激活：source .venv/bin/activate

# 本地启动（热重载）
kb dev --reload

# 与 CI 一致的质量闸门
kb test
# 等价于：ruff check . && ruff format --check . && mypy && pytest -q
```

---

## 8. 文档权限上线步骤

> 完整设计见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md)；工作流画布配置见 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md)。

### 8.1 初始化权限字段（幂等）

网关会在 Dify 知识库中创建 `perm_level`（number）、`perm_scope`（string）、`perm_users`（string）三个元数据字段。

```bash
kb perm-init --dataset <your-dataset-id>
```

### 8.2 存量文档回填

对已上传但未打权限标签的文档批量补标：

```bash
# 预览（不写入）
kb perm-backfill --dataset <id> --level 1 --scope dept:public --dry-run

# 执行
kb perm-backfill --dataset <id> --level 1 --scope dept:public

# 全部重写（包括已有标签的）
kb perm-backfill --dataset <id> --level 2 --scope dept:rd --overwrite
```

### 8.3 开启权限过滤

在 `.env` 中设置 `PERMISSION_ENABLED=true`，重启网关：

```bash
kb restart
```

### 8.4 验证权限过滤

```bash
# 以 level=3 用户冒烟
kb smoke --write --level 2 --scope dept:rd --user test-user --user-level 3

# 以 level=1 用户查询同一知识库（应看不到 level=2 文档）
kb smoke --query "测试问题" --user low-user --user-level 1
```

---

## 9. 生产加固

### 9.1 反向代理与 TLS

网关容器只监听 `:8000` HTTP，**生产环境务必在前方放一个 TLS 终结代理**。

#### Nginx 示例

```nginx
upstream kb_gateway {
    server 127.0.0.1:8000;
}

server {
    listen 443 ssl http2;
    server_name kb.example.com;

    ssl_certificate     /etc/letsencrypt/live/kb.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/kb.example.com/privkey.pem;

    # 与 MAX_UPLOAD_BYTES 对齐（默认 15 MiB，留余量设 20m）
    client_max_body_size 20m;

    location / {
        proxy_pass http://kb_gateway;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Request-ID $request_id;

        # 可信代理注入终端用户身份
        # proxy_set_header X-End-User-Id $http_x_authenticated_user_id;
    }
}
```

#### Caddy 示例

```caddyfile
kb.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy 自动申请 Let's Encrypt 证书，适合快速上线。

### 9.2 凭据管理

| 实践 | 命令 |
|------|------|
| 生成 API Key | `kb key --count 4`（一次生成多个用于不同服务实例） |
| 轮换（新旧并存） | `GATEWAY_API_KEYS=new_key,old_key` → 全部切换后移除旧 Key → `kb restart` |
| 写入 .env | `kb key --write-env GATEWAY_API_KEYS` |

> `.env` 已被 `.gitignore` 排除。CI/CD 中通过 Secret 注入环境变量，不要把 `.env` 打进镜像。

### 9.3 最小暴露面

| 措施 | 配置 |
|------|------|
| 关闭 API 文档 | `API_DOCS_ENABLED=false`（默认） |
| 关闭管理控制台 | `ADMIN_UI_ENABLED=false`（默认） |
| CORS 不配通配 | `CORS_ALLOW_ORIGINS` 留空（仅同源） |
| 知识库白名单 | `ALLOWED_DATASET_IDS=id1,id2` |
| Docker 端口只绑回环 | `ports: "127.0.0.1:8000:8000"` |

### 9.4 安全配置速查清单

```bash
# 自动检查
kb check
```

该命令会检测：`AUTH_ENABLED=true` 但 `GATEWAY_API_KEYS` 为空（直接 FAIL）、`DIFY_DATASET_API_KEY` 未填、Dify 端口不可达等。

---

## 10. 运维手册

### 10.1 日常命令

| 操作 | 脚本命令 | 等价 compose 命令 |
|------|---------|------------------|
| 查看容器状态 | `kb ps` | `docker compose ps` |
| 查看日志 | `kb logs --tail 100` | `docker compose logs --tail=100` |
| 实时日志 | `kb logs -f` | `docker compose logs -f` |
| 重启 | `kb restart` | `docker compose restart` |
| 停止 | `kb down` | `docker compose down` |
| 启动（含构建） | `kb up` | `docker compose up -d --build --remove-orphans` |
| 复用镜像直接启动 | `kb up --no-build` | `docker compose up -d` |
| 无缓存彻底重建 | `kb build --no-cache && kb up --no-build` | `docker compose build --no-cache && docker compose up -d` |
| 等待就绪 | `kb wait` | （轮询 /health + /ready） |

### 10.2 健康检查与监控

```bash
curl -s http://localhost:8000/health | jq .
curl -s http://localhost:8000/ready  | jq .
curl -s http://localhost:8000/metrics -H "Authorization: Bearer <key>"
```

建议告警指标：

| 指标 | 含义 | 告警条件 |
|------|------|---------|
| `kb_error_logs_total` | 错误日志计数 | 5 分钟内 > 10 |
| `kb_tagging_abandoned_total` | 打标补偿放弃 | > 0 即告警 |
| `kb_tagging_dropped_total` | 队列满丢弃 | > 0 即告警 |
| `kb_tagging_breaker_open` | 熔断器打开 | = 1 时告警 |

### 10.3 备份

| 内容 | 位置 | 备份方式 |
|------|------|---------|
| 网关配置 | `dify-kb-service/.env` | 文件备份（含密钥，注意权限 `600`） |
| Dify 配置 | `dify/docker/.env` | 文件备份 |
| Dify 数据库 | `dify/docker/volumes/db/` | `pg_dump`（推荐）或冷备卷 |
| 向量库 | `dify/docker/volumes/weaviate/` | 冷备卷 |
| 文档存储 | `dify/docker/volumes/app/storage/` | rsync / 对象存储同步 |
| 插件数据 | `dify/docker/volumes/plugin_daemon/` | 冷备卷 |

Dify PostgreSQL 备份示例（在 `dify/docker` 下执行，用服务名比硬编码容器名稳）：

```bash
# 业务库 + 插件库；用户名/库名取自 .env（默认 DB_USERNAME=postgres，库名 dify / dify_plugin）
docker compose exec -T db_postgres pg_dump -U postgres dify       > dify_backup_$(date +%F).sql
docker compose exec -T db_postgres pg_dump -U postgres dify_plugin > dify_plugin_backup_$(date +%F).sql
```

```powershell
# Windows PowerShell（$(date +%F) 不被识别，用 Get-Date）
$d = Get-Date -Format 'yyyy-MM-dd'
docker compose exec -T db_postgres pg_dump -U postgres dify | Out-File -Encoding utf8 "dify_backup_$d.sql"
```

> 冷备卷（停写后打包 `volumes/`）会包含密钥类文件，归档必须加密并限制读取权限。
> 网关自身**无状态**——所有业务数据都在 Dify 侧，备份 `.env` 即可恢复部署。

### 10.4 升级

#### 网关升级

升级内容 = 代码 + `requirements.txt` 里的依赖版本。若目录由版本库管理，先同步代码；否则直接把新版代码覆盖到部署目录（`.env` 与数据不受影响）。

```bash
cd dify-kb-service
# 1) 同步代码（有版本库时）
git pull

# 2) 给当前镜像留一个可回滚的标签
docker tag dify-kb-service:latest dify-kb-service:prev

# 3) 重建并启动
kb build --no-cache   # 无缓存构建，确保依赖版本与 requirements.txt 一致
kb up --no-build      # 直接用上一步产出的镜像（kb up 默认会再构建一次）
kb wait               # 等待健康检查通过
kb smoke              # 验证上传 + 检索链路通畅
```

升级后务必比对 `.env.example` 与本地 `.env` 的差异，新增必填项要补齐：

```bash
# Linux / macOS
diff <(grep -oE '^[A-Z_]+' .env.example | sort) <(grep -oE '^[A-Z_]+' .env | sort)
```

```powershell
# Windows PowerShell
$old = (Select-String -Path .env.example -Pattern '^[A-Z_]+=' ).Line.Split('=')[0] | Sort-Object
$new = (Select-String -Path .env -Pattern '^[A-Z_]+=' ).Line.Split('=')[0] | Sort-Object
Compare-Object $old $new
```

#### Dify 升级

`docker/.env` 与 `docker/envs/**/*.env` 被 `docker/.gitignore` 忽略，切版本不会丢配置；`docker/docker-compose.yaml` 是纳入版本库的生成文件，不要直接改它（改 `.env` 或用 `docker-compose.override.yml`）。

```bash
cd dify
git fetch --tags                    # 本地可能没有 tag，先拉取
git checkout <目标版本 tag>          # 例如 git checkout 1.16.1
cd docker

# 重新生成 docker-compose.yaml（模板随版本变化，必须重跑）
# 该脚本是无扩展名的 Python 文件，跨平台统一用 python 调用
python generate_docker_compose

docker compose down
docker compose pull   # 拉取新版本镜像
docker compose up -d  # MIGRATION_ENABLED=true 会自动跑数据库迁移
```

> `generate_docker_compose` 的行为：`.env` 与 `envs/**/*.env` **只在缺失时**从 `.example` 复制（已有则打印 `already exists, skipping`），`docker-compose.yaml` **每次都会无条件覆写**。因此自定义配置只能放在 `.env` / `envs/*.env` / override 文件里。
>
> 升级前阅读 Dify 的 CHANGELOG 确认 breaking changes；跨小版本升级前先做一次 `pg_dump`。

### 10.5 回滚

**网关回滚**：优先回滚镜像标签（前提：升级前按 10.4 打了 `prev` 标签）。

```bash
docker tag dify-kb-service:prev dify-kb-service:latest
docker compose up -d --force-recreate
kb wait && kb smoke
```

若没有保留旧镜像，则回滚代码后重新构建：

```bash
git checkout <上一个可用提交>   # 有版本库时
kb build --no-cache && kb up --no-build
```

回滚前确认 `.env` 中没有旧版本不认识的新增变量——配置项通常向后兼容，但新增的必填项在旧版本里可能不存在。

**Dify 回滚**：
- `git checkout <旧版本 tag>` → `python generate_docker_compose` → `docker compose up -d`
- **数据库 migration 通常不可逆**——回滚代码前确认 `pg_dump` 备份可用，必要时从备份恢复，否则新旧 schema 不一致会让 API 直接报错
- 向量库（Weaviate 等）里的索引与 Dify 版本无强绑定，一般无需回滚

### 10.6 日志分析

网关日志结构化字段（`LOG_FORMAT=json`）：

```json
{"ts":"2026-08-31T12:00:00Z","level":"INFO","logger":"app.main","request_id":"abc123","route":"POST /api/v1/query","status":200,"duration_ms":45,"message":"request completed"}
```

快速定位请求：

```bash
# 按 request-id 检索
kb logs -f | grep "abc123"
# Linux
docker compose logs -f | grep "abc123"
# Windows PowerShell
docker compose logs -f | Select-String "abc123"
```

---

## 11. 故障排查

### 11.1 快速诊断

```bash
kb check          # 静态检查（不依赖网关运行）
kb smoke          # 端到端验证（需网关运行）
kb ps             # 容器状态
kb logs --tail 50 # 最近日志
```

### 11.2 常见问题

#### Docker daemon 未运行

**症状**：`kb check` 报 Docker daemon 不可达。

**解决**：
- Linux：`sudo systemctl start docker`
- macOS：打开 Docker Desktop 等待就绪
- Windows：打开 Docker Desktop，确保 WSL2 后端启用

#### 网关启动即 crash：ConfigError

**症状**：`docker compose logs` 显示 `ConfigError: AUTH_ENABLED=true 但无任何凭据`。

**原因**：`GATEWAY_API_KEYS` 为空（设计如此 — fail-fast，拒绝裸奔上线）。

**解决**：

```bash
kb key --count 1 --write-env GATEWAY_API_KEYS
kb restart
```

#### 401 Unauthorized

**可能原因**：
- `Authorization` 头缺失或格式错误
- Key 不在 `GATEWAY_API_KEYS` 列表中
- JWT 验签失败或过期

**排查**：

```bash
curl -v http://localhost:8000/api/v1/datasets -H "Authorization: Bearer <key>"
```

#### 403 Forbidden

**可能原因**：
- 知识库不在 `ALLOWED_DATASET_IDS` 白名单中
- `PERMISSION_ENABLED=true` 但请求未携带终端用户身份头（`X-End-User-Id` + `X-End-User-Level`）
- 上传在 `PERMISSION_UNTAGGED_POLICY=deny` 下未提供 `permissions`

#### 413 / 415 上传被拒

- `413`：超过 `MAX_UPLOAD_BYTES`（15 MiB）或 `MAX_TEXT_UPLOAD_BYTES`（2 MiB）
- `415`：文件后缀不在 `ALLOWED_UPLOAD_EXTENSIONS`
- **注意**：反向代理层（Nginx `client_max_body_size`）也需同步放宽

#### 429 Too Many Requests

按凭据维度限流：读 `RATE_LIMIT_PER_MINUTE`（120），写 `RATE_LIMIT_WRITE_PER_MINUTE`（30）。多实例部署时实际阈值翻倍。

#### Dify 连通性：503 / ready 返回不健康

```bash
# 1) 网关自身视角：ready 会直接报出它连的是哪个地址以及失败原因
curl -s http://localhost:8000/ready | jq .

# 2) 从网关容器内探测 Dify（看 dify_connected 与 reason 字段，而不是只看 HTTP 状态码）
docker exec dify-kb-gateway python -c "import socket,urllib.request as u;\
socket.create_connection(('host.docker.internal', 80), timeout=5); \
print('tcp ok', u.urlopen('http://host.docker.internal/console/api/setup', timeout=5).status)"
```

常见原因：
- `DIFY_BASE_URL` 端口不对（默认部署应填 nginx `:80`，即 `http://<dify-host>/v1`；只有直连 api 容器时才用 `:5001`）
- 网关跑宿主机但 URL 填了 `host.docker.internal`（此域名仅在容器内有效）
- 网关跑容器但 Dify 也在容器里、且不在同一 network —— 此时用 Dify 的网络别名，别绕宿主机

#### Ollama 模型在 Dify 中调用失败

排查步骤：
1. `curl http://127.0.0.1:11434/api/tags` 确认模型已拉取（PowerShell：`Invoke-RestMethod http://127.0.0.1:11434/api/tags`）
2. Dify 后台 → 模型供应商 → Ollama 卡片 → 测试调用
3. 检查 `base_url`：只写主机根、**不要带 `/api`**，且必须是"Dify 容器内可达"的地址（按平台选择见 §4.3.2）
4. 检查 Ollama 是否监听了容器可达的地址（见 §4.3.1）
5. 检查 SSRF 代理是否放行（见 §4.4）
6. 看插件守护进程日志：`docker compose logs plugin_daemon | grep -i ollama`
   （PowerShell：`docker compose logs plugin_daemon | Select-String -Pattern 'ollama' -CaseSensitive:$false`）

#### embedding 模型选择报错（知识库创建/索引失败）

知识库 embedding 模型必须已在 Dify "模型供应商" 中添加且可用。如果选了未配置的模型（如刚拉取但未在 Dify 注册的），上传文档会返回 400。

#### Windows 控制台中文乱码

原因：PowerShell 默认使用系统代码页（GBK），与 Python 的 UTF-8 不一致。

解决：使用 `kb.ps1` 入口（已内置 `PYTHONUTF8=1` + `[Console]::OutputEncoding = UTF8`），或手动设置：

```powershell
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
```

### 11.3 收集诊断信息

报障时提供以下信息可加速定位：

```bash
kb check --json          # 环境快照（JSON 格式，方便贴到工单）
kb logs --tail 200       # 最近日志
curl http://localhost:8000/  # 网关版本号
docker compose version   # Docker 版本
ollama list              # Ollama 模型列表（如适用）
```

每个响应带 `X-Request-ID` 头，报障时给出该 ID 可在日志中精确定位单次请求。

---

## 12. 自动化脚本参考

### 12.1 子命令一览

| 命令 | 用途 | 典型场景 |
|------|------|---------|
| `check` | 环境预检（Python/Docker/网络/配置） | 部署前验证、CI/CD 门禁 |
| `key` | 生成随机凭据 | 初始化、轮换 |
| `init` | 从 `.env.example` 生成 `.env` | 首次部署 |
| `venv` | 创建虚拟环境并安装依赖 | 本地开发 |
| `dev` | 本地 uvicorn 启动（前台） | 开发调试 |
| `test` | 跑与 CI 一致的质量闸门 | 提交前本地验证 |
| `build` | 构建 Docker 镜像 | 部署、CI |
| `up` | Docker compose 启动 | 部署 |
| `down` | Docker compose 停止 | 维护、下线 |
| `restart` | 重启 + 等待就绪 | 配置变更后 |
| `logs` | 查看容器日志 | 排查问题 |
| `ps` | 容器状态 | 快速确认 |
| `wait` | 等待 /health + /ready | 部署后验证 |
| `smoke` | 端到端冒烟（读/写链路） | 上线验证、回归 |
| `perm-init` | 初始化权限元数据字段 | 权限功能上线 |
| `perm-backfill` | 存量文档批量补打标签 | 权限灰度 |
| `ollama` | 检查/拉取 Ollama 模型 | 模型环境维护 |
| `dify` | 检查/部署 Dify 上游 | 依赖环境搭建 |
| `deploy` | 一键全流程（init→check→up→wait→smoke） | 首次部署、全新环境 |

### 12.2 常用参数

| 参数 | 适用命令 | 说明 |
|------|---------|------|
| `--env-file PATH` | check/init/up/smoke/… | 指定配置文件（默认同目录 `.env`） |
| `--base-url URL` | check/smoke/wait | 网关地址；优先级 `--base-url` > 环境变量 `KB_BASE_URL` > `http://127.0.0.1:<.env 的 PORT>` |
| `--key KEY` | check/smoke/wait | 网关凭据；优先级 `--key` > 环境变量 `KB_API_KEY` > `.env` 的 `GATEWAY_API_KEYS` 第一个非空值 |
| `--timeout SEC` | 多命令通用 | HTTP 超时 |
| `--build` / `--no-build` | up/deploy | 启动前是否构建镜像（**默认开启**）；带 `--no-cache` 或 `--pypi-official` 时先单独执行一次 `compose build` 再启动 |
| `--wait/--no-wait` | up/restart/deploy | 启动后是否等待就绪 |
| `--no-cache` | build/up/deploy | 不用 Docker 构建缓存 |
| `--pypi-official` | build/up/deploy | 用官方 PyPI 源（海外环境） |
| `--json` | check | 输出机器可读 JSON |
| `--write` | smoke/deploy | 额外验证写链路 |
| `--dataset ID` | smoke/perm-init/perm-backfill | 知识库 ID |
| `--dry-run` | perm-backfill | 只列出计划不执行 |
| `--force` | init/deploy | 覆盖已有 `.env`（先备份 `.env.bak`） |

### 12.3 示例场景

#### CI/CD Pipeline

CI 环境通常没有真实 Dify 上游，`check` 会把"上游不可达"记为 warn（不失败），但**凭据缺失是 fail**。
因此先注入凭据再跑门禁，并让报告落成制品：

```yaml
# GitHub Actions 示例
env:
  DIFY_BASE_URL: http://dify.internal/v1
  DIFY_DATASET_API_KEY: ${{ secrets.DIFY_DATASET_API_KEY }}
  GATEWAY_API_KEYS: ${{ secrets.GATEWAY_API_KEYS }}

steps:
  - name: Pre-flight check
    run: python scripts/kb.py check --json > check-report.json

  - name: Upload report
    if: always()
    uses: actions/upload-artifact@v4
    with:
      name: check-report
      path: check-report.json

  - name: Deploy
    run: python scripts/kb.py deploy --no-smoke

  - name: Smoke test
    run: python scripts/kb.py smoke --timeout 30 --base-url "$KB_BASE_URL" --key "$KB_API_KEY"
```

> 本仓库自带的 `.github/workflows/ci.yml` 只跑质量闸门 + `docker compose config -q` + 镜像构建，
> 不含部署与冒烟——真实部署门禁请放到自己的发布流水线里。

#### 多环境管理

```bash
# 开发环境
kb init --env-file .env.dev --dify-url http://localhost/v1
kb up --env-file .env.dev

# 预发布环境
kb check --env-file .env.staging --base-url http://staging-gw:8000
kb smoke --env-file .env.staging --write
```

> `--env-file` 指向的非 `.env` 文件不会被 compose 自动加载；`kb up` 会把它转成 compose 的 `--env-file` 参数，
> 手工执行 `docker compose` 时记得带上同样的 `--env-file`。

#### 模型维护

```bash
# 检查当前模型是否齐全
kb ollama

# 拉取缺失模型
kb ollama --auto-pull

# 使用自定义模型清单
kb ollama --recommended llama3.1:8b nomic-embed-text jina-reranker-v2
```

#### 凭据轮换

```bash
# 生成新 Key
kb key --count 1
# 输出: xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# 在 .env 中把新 Key 追加到旧 Key 后面
# GATEWAY_API_KEYS=new_key,old_key

# 重启生效
kb restart

# 等所有客户端切换后，移除旧 Key
# GATEWAY_API_KEYS=new_key
kb restart
```

### 12.4 Windows 编码注意

Windows PowerShell 5.1 读取 `.ps1` 脚本时，对无 BOM 的 UTF-8 按 GBK 解码——中文注释会破坏语法解析。`scripts/kb.ps1` 已带 UTF-8 BOM，开箱可用。**不要**在编辑器中把它另存为"UTF-8 无 BOM"格式。

推荐编码设置（PowerShell profile）：

```powershell
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = '1'
```
