# Dify 知识库网关服务

基于 Dify 的知识库 HTTP 服务，封装文件上传（自动 embedding + 向量保存）和查询召回接口，支持通过 Dify 工作流可视化配置检索流水线。

> 当前版本：**1.2.0**（与 `app/__init__.py` 的 `__version__` 一致，运行时可通过 `GET /` 与 `GET /health` 返回值核对）。
>
> **完整部署与运维手册见 [DEPLOYMENT.md](DEPLOYMENT.md)**：依赖环境（Dify / Ollama / 向量库）、三端（Linux / macOS / Windows）
> 自动化脚本 `kb`、配置详解、生产加固、备份升级、故障排查。本节只是最小可用路径。

## 架构

```
┌─────────────┐     HTTP      ┌──────────────────────┐     API      ┌──────────────┐
│  业务系统    │ ────────────> │  FastAPI 网关服务     │ ───────────> │    Dify      │
│  / 客户端    │               │  (本项目 :8000)       │              │  (:5001)     │
└─────────────┘               └──────────────────────┘              └──────┬───────┘
                                                                          │
                                            ┌─────────────────────────────┼─────────────┐
                                            ▼                             ▼             ▼
                                      知识库(Dataset)               工作流(Workflow)  向量数据库
                                   文件解析→分段→Embedding        检索→Rerank→LLM→   (Weaviate/
                                        →向量入库                  后处理(可拖拽配置)  Qdrant等)
```

## 核心能力

| 能力 | 接口 | 说明 |
|------|------|------|
| 文件上传 + Embedding | `POST /api/v1/documents/upload` | 上传 PDF/Word/Excel/TXT 等，Dify 自动完成解析、分段、向量化、入库；可携带权限信息 🔐 |
| 文本上传 + Embedding | `POST /api/v1/documents/upload-text` | 直接推送文本内容；可携带权限信息 🔐 |
| 查询召回 | `POST /api/v1/query` | 支持直接检索 和 工作流检索 两种模式；可传用户权限上下文，只在权限范围内排序召回 🔐 |
| 知识库管理 | `GET/POST /api/v1/datasets` | 创建、列出知识库 |
| 文档管理 | `GET/DELETE /api/v1/documents` | 列出、删除文档 |
| 文档权限管理 🔐 | `POST /api/v1/datasets/{id}/permissions/init`、`GET/PUT /api/v1/documents/{id}/permissions` | 初始化权限字段、读取/修改文档权限标签，改权限无需重建索引 |
| 索引进度 | `GET /api/v1/documents/{batch}/status` | 查询 embedding 进度 |
| 存活探针 | `GET /health` | 只判断网关进程是否存活，不访问 Dify |
| 就绪探针 | `GET /ready` | 检查 Dify 连通性，不可用返回 503（结果带缓存） |
| 运行指标 | `GET /metrics` | Prometheus 文本格式：请求量/耗时、错误日志数、打标补偿水位 |

> 🔐 标注项为**文档权限功能**，网关侧代码已实现（配置项 `PERMISSION_*`，见 `.env.example`）；
> 方案与实施状态见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md)，接口契约见 [API.md](API.md) 第 6 章，
> 工作流画布侧的权限过滤需按 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md) 手动配置。

## 快速开始

### 1. 前置条件

- 已部署 Dify（本地或云服务）
- 获取 Dify API Key：
  - **知识库 API Key**：Dify 后台 → 知识库 → 选择知识库 → API 访问 → 创建密钥（前缀 `dataset-`）
  - **应用 API Key**：Dify 后台 → 工作流应用 → 访问 API → 创建密钥

### 2. 配置

```bash
cp .env.example .env
# 编辑 .env 填入以下配置：
# DIFY_BASE_URL          Dify 服务地址，如 http://localhost:5001/v1
# DIFY_DATASET_API_KEY   知识库 API Key
# DIFY_APP_API_KEY       应用 API Key（工作流模式需要）
# GATEWAY_API_KEYS       网关对外凭据（必填，见下）
# DEFAULT_DATASET_ID     默认知识库 ID（可选，接口也可动态指定）
# DEFAULT_WORKFLOW_APP_ID 默认工作流应用 ID（可选）
```

**网关凭据是必填项，不是可选项。** `AUTH_ENABLED=true`（默认）而 `GATEWAY_API_KEYS` 为空时，服务在启动阶段直接抛
`ConfigError` 拒绝启动——宁可起不来，也不允许"鉴权开着但谁都进得来"的裸奔状态。生成一个足够随机的 Key：

```bash
python -c "import secrets;print(secrets.token_urlsafe(32))"
```

多个 Key 用逗号分隔（用于轮换期新旧并存）。改用 JWT 时把 `AUTH_MODE=jwt` 并配 `JWT_SECRET`/`JWT_PUBLIC_KEY`。

### 3. 启动

**方式一：Docker（推荐）**

```bash
docker compose up -d --build
```

**方式二：本地运行**

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

启动后访问 `http://localhost:8000/docs` 查看 Swagger 文档（`API_DOCS_ENABLED=false` 时该路由不存在，需先在 `.env` 里打开）。

## 部署与安全加固

### 镜像

`Dockerfile` 基于 `python:3.12-slim-bookworm`（基础镜像固定到发行版、依赖按 `requirements.txt` 精确锁版本，便于复现构建），并做了以下处理：

- **非 root 运行**：固定 uid/gid `10001` 的 `gateway` 账户（`USER gateway`），容器被攻破时不具备提权面。
- **内置 `HEALTHCHECK`**：探测 `GET /health`（liveness，只判断进程存活，不访问 Dify），编排层可据 `unhealthy` 重启；
  就绪判断请用 `GET /ready`，不要把两者混成一个探针。
- **`.dockerignore`**：`.env`、`.git`、测试与文档均不进入构建上下文，避免真实密钥被烤进镜像层。
- **国内网络构建**：默认走清华 PyPI 源，海外环境覆盖即可
  `docker build --build-arg PIP_INDEX_URL=https://pypi.org/simple .`。

### 编排

`docker-compose.yml` 把 `.env.example` 中的关键变量全部透传（`${VAR:-默认}` 形式），并额外加了两条约束：
`security_opt: no-new-privileges:true` 与 `cap_drop: ALL`。敏感项**故意不给默认值**（展开为空串），
让配置错误在启动瞬间暴露，而不是带着隐式默认值上线。

两处默认值差异需要留意：

| 变量 | 进程内置默认（`app/config.py`） | `docker-compose.yml` 默认 |
|------|--------------------------------|---------------------------|
| `PERMISSION_ENABLED` | `true` | `false`（沿用历史行为，避免旧部署升级后召回结果突然被裁剪） |
| `LOG_FORMAT` | `text` | `json`（容器内统一单行 JSON，便于日志平台聚合） |

需要文档级权限过滤时，显式设置 `PERMISSION_ENABLED=true`，并按
[WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md) 配好画布侧过滤、按
[PERMISSION-DESIGN.md](PERMISSION-DESIGN.md) 完成存量文档回填后再灰度开启。

### 上线检查清单

1. `.env` 中 `DIFY_DATASET_API_KEY`、`GATEWAY_API_KEYS` 已填真实值，且 `.env` 未提交仓库（已在 `.gitignore`）。
2. `curl http://<host>:8000/health` 返回 200；`curl http://<host>:8000/ready` 能反映 Dify 连通性。
3. 无凭据访问业务接口返回 401（`curl -o /dev/null -w '%{http_code}' http://<host>:8000/api/v1/datasets`）。
4. 反向代理只转发必要路径；`/docs`、`/admin` 在生产保持关闭，如必须开放则限制来源。
5. 监控至少对 `kb_error_logs_total`、`kb_tagging_abandoned_total`、`kb_tagging_dropped_total`、`kb_tagging_breaker_open` 配告警。

## 接口使用示例

### 上传文件（自动 embedding + 向量保存）

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -H "Authorization: Bearer your-gateway-api-key" \
  -F "file=@./产品手册.pdf" \
  -F "dataset_id=your-dataset-id" \
  -F "indexing_technique=high_quality" \
  -F "max_tokens=500"
```

响应：
```json
{
  "document_id": "xxx-xxx-xxx",
  "batch": "20260831-aaaa-bbbb",
  "dataset_id": "your-dataset-id",
  "name": "产品手册.pdf",
  "indexing_status": "waiting",
  "permissions": null,
  "permissions_tagged": true,
  "permissions_queued": false,
  "permissions_error": null
}
```

> `indexing_status` 为 `waiting`/`parsing`/`splitting`/`indexing`/`completed`/`error`，索引进度用 `batch` 调 `GET /api/v1/documents/{batch}/status` 轮询。
> 上传整体失败一律返回非 2xx + `{"detail": "..."}`；HTTP 200 表示**文档已入库**，若 `permissions_tagged=false` 说明权限标签写入失败：网关会在 `METADATA_RETRY_BUDGET_SECONDS` 预算内同步重试，仍失败则放入后台补偿队列（`permissions_queued=true`）。补偿是尽力而为，调用方仍需按 `permissions_error` 提示用 `PUT /api/v1/documents/{id}/permissions` 核对结果。

### 查询召回（直接检索模式）

```bash
curl -X POST http://localhost:8000/api/v1/query \
  -H "Authorization: Bearer your-gateway-api-key" \
  -H "X-End-User-Id: alice" -H "X-End-User-Level: 3" \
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

`X-End-User-*` 仅在 `PERMISSION_ENABLED=true` 时需要（由可信上游透传，缺失返回 403）。

### 查询召回（工作流模式 - 流水线可配置）

```bash
curl -X POST http://localhost:8000/api/v1/query \
  -H "Authorization: Bearer your-gateway-api-key" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "如何申请退款？",
    "use_workflow": true,
    "workflow_app_id": "your-workflow-app-id",
    "workflow_inputs": {"query": "如何申请退款？"}
  }'
```

响应统一为 `{query, records, total, workflow_output}`；检索失败返回 4xx/5xx + `{"detail": "..."}`，不再以 200 + `success=false` 回吐。

## 通过 Dify 工作流配置检索流水线

本服务的核心设计：**检索流水线不在代码中写死，而是在 Dify 工作流画布中可视化配置**。

### 步骤

1. **导入工作流模板**
   - Dify 后台 → 工作室 → 创建应用 → 导入 DSL
   - 选择本项目提供的 `dify-workflow-template.yaml`（基础检索）或 `dify-workflow-with-llm.yaml`（检索+LLM总结）

2. **配置知识检索节点**
   - 点击「知识检索」节点
   - 选择要检索的知识库（可多选）
   - 设置 TopK、相似度阈值、Rerank 模型、检索方式（向量/关键词/混合）
   - 可选配置元数据过滤条件

3. **扩展流水线（按需拖拽节点）**
   - **LLM 节点**：对召回结果进行总结、改写、翻译、格式化
   - **代码节点**：自定义后处理逻辑（去重、排序、过滤）
   - **HTTP 请求节点**：调用外部服务补充信息
   - **条件分支节点**：根据检索结果质量走不同流程
   - **迭代节点**：对多个知识库批量检索
   - **变量聚合/赋值节点**：数据转换

4. **配置结束节点输出**
   - 将检索结果 `records` 和 LLM 输出 `text` 映射为工作流输出变量

5. **发布工作流**
   - 点击右上角「发布」
   - 在应用详情页获取 `App ID` 和 API Key

6. **调用**
   - 将 `workflow_app_id` 配置到 `.env` 的 `DEFAULT_WORKFLOW_APP_ID`
   - 或在查询接口中动态传入 `workflow_app_id`

### 修改流水线 = 修改 Dify 画布

无需重启服务、无需改代码。在 Dify 工作流中：
- 增加一个 Rerank 节点 → 保存发布 → 立即生效
- 把 LLM 从 gpt-4o-mini 换成 deepseek → 保存发布 → 立即生效
- 增加一个代码节点做结果去重 → 保存发布 → 立即生效

## 文档权限（网关侧已实现）

为知识库引入**文档级权限**：保存时携带权限信息，查询时接收用户权限上下文，只在权限范围内做预过滤、Rerank 排序与召回。完整设计与双轨执行方案（代码开发 A 线 / 工作流配置 B 线）见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md)；带权限工作流的逐步配置手册见 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md)。

### 权限模型

| 维度 | 存储（Dify 文档元数据） | 类型 | 示例 |
|------|------------------------|------|------|
| 密级 | `perm_level` | number 1-5 | `3` |
| 归属部门/组 | `perm_scope` | string | `dept:rd` |
| 用户白名单 | `perm_users` | string（包裹式 token） | `,u:alice,u:bob,` |

可见性 = 满足任一：`perm_level ≤ 用户level`、`perm_scope ∈ 用户scopes`、白名单命中。未打标签文档默认不可见（fail-closed）。

### 执行链路（双层）

1. **预过滤（权限范围内排序召回）**：
   - 直接检索模式：网关将用户权限编译为 Dify `retrieval_model.metadata_filtering_conditions` 下发（仅 `PERMISSION_UNTAGGED_POLICY=deny` 时；Dify 无法表达 NULL→默认值语义）【代码开发】
   - 工作流模式：网关注入 `user_level`/`user_token` 输入变量，知识检索节点用**变量引用**做元数据过滤【Dify 工作流配置 + 代码开发】
2. **兜底过滤**：网关依据召回结果自带的 `doc_metadata` 逐条复验后截断 top_k（唯一权威层）【代码开发】
   工作流模式下若画布未回传可判定的记录数组，网关直接返回 503（fail-closed），绝不吐未校验内容。

> 权限只存元数据、不进向量，改权限即时生效、无需重新 embedding。
> 开关默认值分两层：进程内置默认与 `.env.example` 均为 `PERMISSION_ENABLED=true`，
> `docker-compose.yml` 显式给 `${PERMISSION_ENABLED:-false}` 以保持旧部署升级后的召回行为（详见上文"部署与安全加固"）。

## 支持的文件格式

Dify 原生支持：PDF、Word(.doc/.docx)、Excel(.xls/.xlsx)、PPT(.ppt/.pptx)、TXT、Markdown(.md)、HTML、CSV、EML、JSON 等。

## 检索方式说明

| search_method | 说明 |
|---------------|------|
| `semantic_search` | 纯向量检索，适合语义匹配 |
| `keyword_search` | 关键词检索，适合精确术语匹配 |
| `hybrid_search` | 混合检索，向量+关键词加权（推荐） |

## 日志、请求追踪与指标

- **格式**：`LOG_FORMAT=text`（本地开发，单行可读）或 `LOG_FORMAT=json`（容器/日志平台，单行 JSON）。
  `json` 下每条日志固定含 `ts`/`level`/`logger`/`request_id`/`message`，另有 `evt`、`route`、`status`、`duration_ms` 等结构化字段。
- **请求追踪**：每个响应带 `X-Request-ID`；调用方可自带（仅接受 `[A-Za-z0-9._-]{1,64}`，非法值由网关重新生成）。
  访问日志与错误日志用同一个 ID，报障时给出该 ID 即可定位单次请求。上游响应原文只进日志、不进响应体，且写入前压成单行并截断。
- **访问日志由中间件统一产出**（`uvicorn.access` 已关闭），`/health`、`/ready`、`/metrics` 不写访问日志但仍计入指标。
- **指标抓取**：`GET /metrics` 需网关凭据（内部路由与流量规模不做匿名暴露）。
  建议对 `kb_error_logs_total`、`kb_tagging_abandoned_total`、`kb_tagging_dropped_total`、`kb_tagging_breaker_open` 配告警。
  完整指标清单见 [API.md](API.md) §1.1。

## 项目结构

```
dify-kb-service/
├── app/
│   ├── main.py              # FastAPI 入口（lifespan、探针、/metrics、异常归位）
│   ├── config.py            # 配置管理与启动期 fail-fast 校验
│   ├── auth.py              # 网关凭据（API Key / JWT）与终端用户身份解析
│   ├── deps.py              # 进程级共享客户端与补偿队列的依赖入口
│   ├── models.py            # 请求/响应模型
│   ├── dify_client.py       # Dify API 客户端封装（超时拆分、探针、重试预算）
│   ├── observability.py     # 结构化日志、request-id 中间件、指标注册表
│   ├── permission.py        # 权限编译与召回兜底过滤（唯一权威层）
│   ├── tagging.py           # 打标补偿队列 + 熔断器
│   ├── static/index.html    # /admin 调试控制台（默认不挂载）
│   └── routes/
│       ├── documents.py     # 文件上传/文档管理接口
│       └── query.py         # 查询召回接口
├── scripts/
│   ├── kb.py               # 跨平台运维脚本主体（Python 3.9+，仅标准库）
│   ├── kb.sh               # Linux / macOS 薄壳入口
│   └── kb.ps1              # Windows PowerShell 薄壳入口（UTF-8 BOM）
├── tests/                   # pytest 用例（鉴权、错误归位、探针、权限、补偿、可观测性）
├── dify-workflow-template.yaml    # Dify 工作流模板（基础检索）
├── dify-workflow-with-llm.yaml    # Dify 工作流模板（检索+LLM）
├── docker-compose.yml       # 单机编排（变量透传 + no-new-privileges + cap_drop ALL）
├── Dockerfile               # python:3.12-slim-bookworm，非 root，内置 HEALTHCHECK
├── .dockerignore            # 阻止 .env/.git 进入构建上下文
├── requirements.txt         # 运行时依赖（精确锁版本）
├── requirements-dev.txt     # 开发依赖（ruff / mypy / pytest / pytest-timeout）
├── pyproject.toml           # ruff、mypy、pytest 配置
├── .github/workflows/ci.yml # CI：lint + 格式化检查 + 类型检查 + 测试 + 镜像构建
├── .env.example
├── README.md
├── API.md                       # 接口文档
├── CHANGELOG.md                 # 版本变更（破坏性变更与升级注意事项）
├── DEPLOYMENT.md                # 部署与运维手册（依赖环境、三端自动化脚本、故障排查）
├── PERMISSION-DESIGN.md         # 文档权限设计方案与实施拆分
└── WORKFLOW-CONFIG.md           # 带权限工作流配置手册
```

## 开发工具链

安装开发依赖（含运行时依赖）：

```bash
pip install -r requirements-dev.txt
```

本地检查（与 CI 完全一致，CI 见 `.github/workflows/ci.yml`）：

```bash
ruff check .              # 静态规则（配置见 pyproject.toml [tool.ruff]）
ruff format --check .     # 格式检查；提交前可直接执行 ruff format .
mypy                      # 类型检查（app + tests + scripts）
pytest -q                 # 单元测试，全部离线、不访问真实 Dify
```

四条命令也可以用跨平台脚本一次跑完（三端同一入口，Windows 用 `kb.ps1`）：

```bash
./scripts/kb.sh test        # Linux / macOS
.\scripts\kb.ps1 test       # Windows PowerShell
python scripts/kb.py test   # 任意平台
```

CI 在 Python 3.11（`pyproject.toml` 声明的目标版本）与 3.12（`Dockerfile` 基础镜像）两个版本上跑上述四步，
并额外执行 `docker compose config -q` 与镜像构建，保证部署资产本身不会悄悄失效。

## 常见问题

**Q: 上传后多久可以检索到？**
A: 取决于文件大小和 embedding 模型速度。小文件通常几秒到几十秒。可通过 `GET /api/v1/documents/{batch}/status` 轮询，`indexing_status=completed` 即可检索。

**Q: 可以指定自定义的 embedding 模型吗？**
A: 在 Dify 后台 → 模型供应商 中配置 embedding 模型，然后在知识库设置中选择。本服务透传 Dify 的能力。

**Q: 工作流模式和直接检索模式怎么选？**
A: 简单召回用直接检索（延迟低）；需要 Rerank、LLM 总结、多库聚合、自定义后处理等复杂流水线用工作流模式。

**Q: 支持多知识库吗？**
A: 支持。直接检索模式每次指定一个 `dataset_id`；工作流模式的知识检索节点可选择多个知识库。

**Q: 上传被拒（413 / 415）怎么排查？**
A: 两者都是网关侧闸门，不会打到 Dify。`413` = 超过 `MAX_UPLOAD_BYTES`（文件，默认 15MiB）或
`MAX_TEXT_UPLOAD_BYTES`（纯文本，默认 2MiB）；`415` = 后缀不在 `ALLOWED_UPLOAD_EXTENSIONS`。
调大限制时记得同步放宽反向代理的 body 上限，否则请求在代理层就被截断。

**Q: 频繁调用返回 429？**
A: 网关按凭据（Principal）维度限流：读 `RATE_LIMIT_PER_MINUTE`（默认 120），写 `RATE_LIMIT_WRITE_PER_MINUTE`（默认 30）。
计数是**进程内**的，多实例部署时实际阈值 ≈ 单实例阈值 × 实例数，需要精确全局配额请放在网关/负载均衡层做。

**Q: 401 和 403 分别意味着什么？**
A: `401` = 网关凭据缺失或不合法（`Authorization: Bearer` 没带、Key 不在 `GATEWAY_API_KEYS`、JWT 验签/过期失败）；
`403` = 身份成立但没权限——目标知识库不在凭据授权范围（`ALLOWED_DATASET_IDS` 或 JWT `datasets` claim）、
开启 `PERMISSION_ENABLED` 却没有可信终端用户身份、或上传在 `PERMISSION_UNTAGGED_POLICY=deny` 下未携带 `permissions`。
