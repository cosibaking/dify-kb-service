# Dify 知识库网关服务 - API 接口文档

> 版本：1.2.0
> 基础路径：`http://localhost:8000`
> 在线 Swagger 文档：`http://localhost:8000/docs`
> 管理界面：`http://localhost:8000/admin`
>
> **文档权限功能（网关侧）已实现**：本文中标注 🔐 *权限扩展* 的接口与参数由网关代码提供
> （实施拆分与状态见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md) §6）；
> 其中工作流画布侧过滤需按 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md) 手动配置。

---

## 目录

- [概述](#概述)
- [通用说明](#通用说明)
- [1. 健康检查与运行指标](#1-健康检查与运行指标)
  - [1.1 运行指标（Prometheus）](#11-运行指标prometheus)
- [2. 服务信息](#2-服务信息)
- [3. 知识库管理](#3-知识库管理)
  - [3.1 创建知识库](#31-创建知识库)
  - [3.2 列出知识库](#32-列出知识库)
- [4. 文档管理](#4-文档管理)
  - [4.1 上传文件（自动 Embedding + 向量保存）](#41-上传文件自动-embedding--向量保存)
  - [4.2 上传纯文本](#42-上传纯文本)
  - [4.3 查询索引进度](#43-查询索引进度)
  - [4.4 列出文档](#44-列出文档)
  - [4.5 删除文档](#45-删除文档)
- [5. 查询召回](#5-查询召回)
  - [5.1 直接检索模式](#51-直接检索模式)
  - [5.2 工作流检索模式](#52-工作流检索模式)
- [6. 文档权限管理 🔐 权限扩展](#6-文档权限管理-权限扩展)
  - [6.1 初始化知识库权限字段](#61-初始化知识库权限字段)
  - [6.2 读取文档权限](#62-读取文档权限)
  - [6.3 更新文档权限](#63-更新文档权限)
- [统一错误响应](#统一错误响应)
- [完整调用示例](#完整调用示例)

---

## 概述

本服务是基于 Dify 的知识库 HTTP 网关，提供文件上传（自动完成解析、分段、Embedding 向量化、向量入库）和查询召回能力。查询支持两种模式：直接检索和 Dify 工作流检索（可在 Dify 画布中可视化配置检索流水线）。

文档权限功能（网关侧已实现）：保存文档时写入权限元数据（密级/归属范围/用户白名单），查询时接收用户权限上下文，**仅在权限范围内完成预过滤、Rerank 排序与召回**，并在网关层做兜底二次校验。

## 通用说明

### 请求格式

- GET/DELETE 请求：参数通过 Query String 传递
- POST 请求：JSON 格式（`Content-Type: application/json`）或 multipart/form-data（文件上传）

### 响应格式

所有接口统一返回 JSON。成功时 HTTP 状态码为 200；**失败一律返回对应 4xx/5xx 状态码**，响应体为 `{"detail": "..."}`，详见 [统一错误响应](#统一错误响应)。

`/metrics` 例外：返回 Prometheus 文本格式（`text/plain; version=0.0.4`）。

### 请求追踪（X-Request-ID）

**每个响应都带 `X-Request-ID` 响应头**，网关的访问日志与错误日志使用同一个 ID，报障时提供该头即可定位单次请求。

- 调用方可自带 `X-Request-ID` 请求头做链路串联；只接受 `[A-Za-z0-9._-]{1,64}`，含空格、换行、非 ASCII 等非法字符的值**一律由网关重新生成**（既不原样回写，也不写入日志，防止日志注入与响应头拆分）。
- `LOG_FORMAT=json` 时，日志为单行 JSON，字段固定包含 `ts` / `level` / `logger` / `request_id` / `message`，并附带结构化上下文（访问日志的 `evt=access`、`route`、`status`、`duration_ms`、`client`）。

### 认证方式

除 `/health`、`/ready`、`/`、`/admin` 静态资源外，其余接口（含 `/api/v1/**` 与 `/metrics`）全部需要网关凭据（注意：**这不是 Dify 的 Key，调用方拿不到也不该拿到**）：

```
Authorization: Bearer <网关签发的 API Key 或 JWT>
```

- `AUTH_MODE=api_key`（默认）：校验 `GATEWAY_API_KEYS` 中配置的 Key；终端用户身份由可信上游透传 `X-End-User-Id`（可选 `X-End-User-Level`、`X-End-User-Scopes`）。
- `AUTH_MODE=jwt`：验签 JWT（`JWT_SECRET` 或 `JWT_PUBLIC_KEY`），身份与可访问知识库从 claim 读取（`sub` / `perm_level` / `perm_scopes` / `datasets`）。
- `AUTH_ENABLED=false`：仅用于本地开发。开启 `PERMISSION_ENABLED` 时检索会因缺失可信身份统一返回 403（fail-closed），禁止此组合上线。

未携带或凭据错误返回 401，凭据无权访问目标知识库返回 403。

### 知识库 ID 说明

大部分接口支持 `dataset_id` 参数。若未传入，则使用服务端 `.env` 中配置的 `DEFAULT_DATASET_ID`。

---

## 1. 健康检查与运行指标

探针拆成两个，避免"Dify 抖动 → 编排系统误杀健康的网关进程"：

| 接口 | 用途 | 是否访问 Dify | 状态码 |
|------|------|---------------|--------|
| `GET /health` | 存活探针（liveness） | 否 | 进程存活即 200 |
| `GET /ready` | 就绪探针（readiness） | 是（结果带缓存） | 可用 200 / 不可用 503 |

两者都**无需网关凭据**，可直接被负载均衡与容器编排调用。

**存活探针响应示例**

```json
{
  "status": "ok",
  "version": "1.2.0"
}
```

**就绪探针响应示例**

```json
{
  "status": "ready",
  "dify_connected": true,
  "dify_base_url": "http://host.docker.internal/v1",
  "reason": "ok",
  "version": "1.2.0"
}
```

Dify 不可用时 HTTP 503 + `status: "not_ready"`，示例：

```json
{
  "status": "not_ready",
  "dify_connected": false,
  "dify_base_url": "http://host.docker.internal/v1",
  "reason": "Dify 拒绝了网关的服务端凭据",
  "version": "1.2.0"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `ok` / `ready` / `not_ready` |
| version | string | 网关版本 |
| dify_connected | boolean | Dify 是否可用（判据见下表） |
| dify_base_url | string | 当前配置的 Dify API 地址 |
| reason | string | 固定文案，不含上游响应原文 |

**判据（按语义，不再"没 5xx 就算健康"）**

| 探测 `GET {DIFY_BASE_URL}/datasets` | dify_connected | 说明 |
|-------------------------------------|----------------|------|
| 2xx | `true` | 凭据有效、地址正确 |
| 401 / 403 | `false` | 网关持有的服务端密钥被拒，需运维介入 |
| 404 | `false` | `DIFY_BASE_URL` 前缀或版本不对（应为 OpenAPI 前缀，通常以 `/v1` 结尾） |
| 429 / 其他 4xx | `true` | 上游可达且请求已进入业务层 |
| 5xx / 连接失败 / 超时 | `false` | 依赖不可用 |

探测结果按 `HEALTH_PROBE_TTL_SECONDS`（默认 5 秒）缓存，高频探针不会放大上游压力。

### 1.1 运行指标（Prometheus）

**请求**

```
GET /metrics
Authorization: Bearer <网关 API Key>
```

返回 Prometheus 文本格式（`text/plain; version=0.0.4; charset=utf-8`），**需要网关凭据**：
指标不含密钥，但会反映内部路由与流量规模，因此不做匿名暴露。抓取端点自身也计入指标。

**指标清单**

| 指标 | 类型 | 说明 |
|------|------|------|
| `kb_uptime_seconds` | gauge | 进程启动至今秒数 |
| `kb_http_requests_total{route,status}` | counter | 请求数；`route` 为**路由模板**（如 `/api/v1/documents/{document_id}`），未匹配路径折叠为 `unmatched`，避免扫描器撑爆基数 |
| `kb_http_request_duration_seconds_bucket/sum/count` | histogram | 耗时分布，桶边界 0.05~60 秒（累积） |
| `kb_error_logs_total` | counter | ERROR 及以上日志条数，适合做告警 |
| `kb_tagging_queue_enabled` | gauge | 补偿队列是否启动，`0` 表示打标失败只能人工补标 |
| `kb_tagging_submitted_total` / `succeeded_total` | counter | 入队 / 补偿成功数 |
| `kb_tagging_abandoned_total` / `dropped_total` | counter | **非零即代表有人工补标欠账**（超过 `TAGGING_MAX_ATTEMPTS` 被放弃 / 队列已满被丢弃），建议直接告警 |
| `kb_tagging_pending` | gauge | 队列当前待处理任务数 |
| `kb_tagging_breaker_open` / `consecutive_failures` | gauge | 打标熔断状态与连续失败计数 |

抓取示例：

```bash
curl -s -H "Authorization: Bearer $GATEWAY_API_KEY" http://localhost:8000/metrics | head
```

---

## 2. 服务信息

获取服务基本信息和可用接口列表。

**请求**

```
GET /
```

**响应示例**

```json
{
  "service": "Dify KB Gateway",
  "version": "1.2.0",
  "admin_ui": "/admin",
  "docs": "/docs",
  "endpoints": {
    "upload": "POST /api/v1/documents/upload",
    "upload_text": "POST /api/v1/documents/upload-text",
    "query": "POST /api/v1/query",
    "datasets": "GET/POST /api/v1/datasets",
    "documents": "GET /api/v1/documents",
    "permissions_init": "POST /api/v1/datasets/{dataset_id}/permissions/init",
    "document_permissions": "GET/PUT /api/v1/documents/{document_id}/permissions",
    "health": "GET /health",
    "ready": "GET /ready",
    "metrics": "GET /metrics"
  }
}
```

`/metrics` 需网关凭据，`/health` 与 `/ready` 不需要。

`admin_ui` / `docs` 在对应开关关闭（默认）时为 `null`。

---

## 3. 知识库管理

### 3.1 创建知识库

创建一个空知识库，返回知识库 ID 用于后续上传文档。

**请求**

```
POST /api/v1/datasets
Content-Type: application/json
```

**请求体**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| name | string | 是 | 知识库名称 |
| description | string | 否 | 知识库描述，默认空字符串 |

**请求示例**

```json
{
  "name": "产品手册知识库",
  "description": "存储公司产品相关的手册和FAQ文档"
}
```

**响应示例**

```json
{
  "id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "name": "产品手册知识库",
  "description": "存储公司产品相关的手册和FAQ文档",
  "document_count": 0
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| id | string | 知识库 ID，后续接口使用 |
| name | string | 知识库名称 |
| description | string | 知识库描述 |

---

### 3.2 列出知识库

分页获取当前租户下的所有知识库。

**请求**

```
GET /api/v1/datasets?page=1&limit=20&keyword=
```

**查询参数**

| 参数 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| page | integer | 否 | 1 | 页码，从 1 开始 |
| limit | integer | 否 | 20 | 每页数量，范围 1-100 |
| keyword | string | 否 | 空 | 按名称关键词搜索 |

**响应示例**

```json
{
  "page": 1,
  "limit": 20,
  "total": 2,
  "has_more": false,
  "data": [
    {
      "id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
      "name": "产品手册知识库",
      "description": "存储公司产品相关的手册和FAQ文档",
      "document_count": 5,
      "word_count": 12500,
      "created_at": "2026-08-21T10:00:00Z"
    },
    {
      "id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
      "name": "客服知识库",
      "description": "",
      "document_count": 12,
      "word_count": 38000,
      "created_at": "2026-08-20T08:30:00Z"
    }
  ]
}
```

---

## 4. 文档管理

### 4.1 上传文件（自动 Embedding + 向量保存）

上传文件到指定知识库，Dify 自动完成：文件解析 → 文本清洗 → 智能分段 → Embedding 向量化 → 写入向量数据库。

支持格式：PDF、Word(.doc/.docx)、Excel(.xls/.xlsx)、PPT(.ppt/.pptx)、TXT、Markdown(.md)、HTML、CSV、EML、JSON 等。

**请求**

```
POST /api/v1/documents/upload
Content-Type: multipart/form-data
```

**表单字段**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| file | file | 是 | - | 要上传的文件 |
| dataset_id | string | 否 | 环境变量默认值 | 知识库 ID，不传则使用默认知识库 |
| indexing_technique | string | 否 | high_quality | 索引方式：`high_quality`（高质量，使用 Embedding 模型）/ `economy`（经济，使用关键词索引） |
| max_tokens | integer | 否 | 500 | 每个文本分段的最大 Token 数 |
| separator | string | 否 | \n | 文本分段分隔符 |
| permissions | string(JSON) | 否🔐 | - | **权限扩展**：文档权限信息，见下文示例。权限开关打开且未提供时按 `PERMISSION_UNTAGGED_POLICY` 处理（默认拒绝） |

**permissions 字段结构 🔐 权限扩展**

```json
{
  "level": 2,
  "scope": "dept:rd",
  "users": ["alice", "bob"]
}
```

| 子字段 | 类型 | 说明 |
|--------|------|------|
| level | integer 1-5 | 密级，1=全员可见，5=最高密 |
| scope | string | 归属部门/组（单值），如 `dept:rd` |
| users | string[] | 用户白名单（密级不够但定向授权可见） |

> 实现说明（规划）：Dify 的 `create-by-file` 接口不接受元数据入参，网关在文档创建成功后自动调用 Dify 文档元数据接口（`POST /datasets/{id}/documents/metadata`）补写权限标签，对调用方表现为一步完成。权限以文档级元数据（`perm_level`/`perm_scope`/`perm_users`）存储，修改权限无需重建索引。

**请求示例（cURL）**

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -F "file=@./产品手册.pdf" \
  -F "dataset_id=f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d" \
  -F "indexing_technique=high_quality" \
  -F "max_tokens=500"
```

**响应示例**

```json
{
  "document_id": "doc-abc123-def456",
  "batch": "batch-20240101-0001",
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "name": "产品手册.pdf",
  "indexing_status": "waiting",
  "permissions": {"level": 2, "scope": "dept:rd", "users": null},
  "permissions_tagged": true,
  "permissions_queued": false,
  "permissions_error": null
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| document_id | string | 文档 ID，可用于查询权限与删除 |
| batch | string | 索引批次号，用于「查询索引进度」接口 |
| dataset_id | string | 所属知识库 ID |
| name | string | 文件名 |
| indexing_status | string | 索引状态：`waiting`/`parsing`/`splitting`/`indexing`/`completed`/`error` |
| permissions | object | 实际写入的权限标签（未开启权限且未传时为 null） |
| permissions_tagged | boolean | 权限标签是否写入成功 |
| permissions_queued | boolean | 标签写入失败后是否已交给网关后台补偿队列（`true` 表示稍后可能自动转好） |
| permissions_error | string | 标签写入失败的安全摘要，成功时为 null |

> **部分成功语义**：HTTP 200 表示**文档已提交入库**。若 `permissions_tagged=false`，说明文档建了但权限标签没写上（该文档会退回未打标策略）。此时网关会把打标动作放进**进程内后台补偿队列**自动重放（`permissions_queued=true`），但队列重启即清空，因此调用方**仍须**按 `permissions_error` 提示稍后用 `PUT /api/v1/documents/{id}/permissions` 核对结果，不能默认它已生效；`permissions_queued=false` 表示补偿不可用（队列未启动或已满），需立即人工补标。上传整体失败一律返回非 2xx（见 [统一错误响应](#统一错误响应)），不再以 200 + `success=false` 回吐。

> **为什么标签可能写失败**：Dify 对同一文档的元数据操作持有 redis 锁，锁冲突时返回 500。网关只在 `METADATA_RETRY_BUDGET_SECONDS`（默认 2 秒）的**总时长预算**内做同步重试，超预算立即转后台补偿；连续失败达到 `TAGGING_BREAKER_FAILURE_THRESHOLD` 次后熔断 `TAGGING_BREAKER_COOLDOWN_SECONDS` 秒，期间上传不再同步等待 Dify。参数含义见 [.env.example](.env.example)。

> **注意**：上传成功仅表示文件已提交，Embedding 是异步过程。需通过「查询索引进度」接口确认状态为 `completed` 后才能检索到。

---

### 4.2 上传纯文本

直接上传文本内容，适合接口推送的结构化文本或短内容。

**请求**

```
POST /api/v1/documents/upload-text
Content-Type: application/x-www-form-urlencoded
```

**表单字段**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| name | string | 是 | 文档名称 |
| text | string | 是 | 文档文本内容 |
| dataset_id | string | 否 | 知识库 ID，不传则使用默认知识库 |
| permissions | string(JSON) | 否🔐 | **权限扩展**：同 [4.1](#41-上传文件自动-embedding--向量保存) 的 `permissions` 结构 |

**请求示例（cURL）**

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload-text \
  -d "name=FAQ-退款政策" \
  -d "text=用户在购买后7天内可申请无理由退款，退款将在3-5个工作日内原路返回..." \
  -d "dataset_id=f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d"
```

**响应示例**

```json
{
  "document_id": "doc-xyz789-abc012",
  "batch": "batch-xxx",
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "name": "FAQ-退款政策",
  "indexing_status": "waiting",
  "permissions": null,
  "permissions_tagged": true,
  "permissions_queued": false,
  "permissions_error": null
}
```

> 字段语义与部分成功规则同 [4.1](#41-上传文件自动-embedding--向量保存)。

---

### 4.3 查询索引进度

查询文档的 Embedding 索引处理进度。上传文件后需轮询此接口，直到状态为 `completed`。

**请求**

```
GET /api/v1/documents/{batch}/status?dataset_id=xxx
```

**路径参数**

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| batch | string | 是 | 上传返回的 document_id（作为 batch 使用） |

**查询参数**

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| dataset_id | string | 否 | 知识库 ID，不传则使用默认知识库 |

**响应示例**

```json
{
  "data": [
    {
      "id": "doc-abc123-def456",
      "indexing_status": "completed",
      "processing_started_at": "2026-08-21T10:01:00Z",
      "processing_completed_at": "2026-08-21T10:01:30Z",
      "word_count": 2500,
      "chunk_count": 12,
      "error": null
    }
  ]
}
```

**索引状态说明**

| 状态 | 说明 |
|------|------|
| waiting | 等待处理 |
| parsing | 文件解析中 |
| splitting | 文本分段中 |
| indexing | Embedding 向量化中 |
| completed | 处理完成，可检索 |
| error | 处理失败 |

---

### 4.4 列出文档

分页获取指定知识库下的所有文档。

**请求**

```
GET /api/v1/documents?dataset_id=xxx&page=1&limit=20&keyword=
```

**查询参数**

| 参数 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| dataset_id | string | 否 | 环境变量默认值 | 知识库 ID |
| page | integer | 否 | 1 | 页码 |
| limit | integer | 否 | 20 | 每页数量，范围 1-100 |
| keyword | string | 否 | 空 | 按文件名关键词搜索 |

**响应示例**

```json
{
  "page": 1,
  "limit": 20,
  "total": 2,
  "data": [
    {
      "id": "doc-abc123-def456",
      "name": "产品手册.pdf",
      "indexing_status": "completed",
      "word_count": 2500,
      "chunk_count": 12,
      "created_at": "2026-08-21T10:00:00Z"
    },
    {
      "id": "doc-xyz789-abc012",
      "name": "FAQ-退款政策",
      "indexing_status": "indexing",
      "word_count": 0,
      "chunk_count": 0,
      "created_at": "2026-08-21T10:05:00Z"
    }
  ]
}
```

---

### 4.5 删除文档

从知识库中删除指定文档及其所有向量数据。

**请求**

```
DELETE /api/v1/documents/{document_id}?dataset_id=xxx
```

**路径参数**

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| document_id | string | 是 | 要删除的文档 ID |

**查询参数**

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| dataset_id | string | 否 | 知识库 ID，不传则使用默认知识库 |

**响应示例**

```json
{
  "document_id": "doc-abc123-def456",
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "data": {
    "result": "success"
  }
}
```

> `data` 是 Dify 删除接口的原始返回。删除失败（文档不存在、凭据被拒等）以非 2xx 表达。

---

## 5. 查询召回

知识库查询接口，支持两种检索模式，通过 `use_workflow` 参数切换。

### 5.1 直接检索模式

直接调用 Dify 知识库检索 API，适合简单的向量/关键词召回场景。

**请求**

```
POST /api/v1/query
Content-Type: application/json
```

**请求体**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| query | string | 是 | - | 查询内容 |
| use_workflow | boolean | 否 | false | 设为 `false` 使用直接检索 |
| dataset_id | string | 否 | 环境变量默认值 | 知识库 ID |
| top_k | integer | 否 | 5 | 召回数量，范围 1-100 |
| score_threshold | float | 否 | 0.0 | 相似度阈值，范围 0-1，低于此值的结果被过滤 |
| search_method | string | 否 | hybrid_search | 检索方式：`semantic_search`（向量）/ `keyword_search`（关键词）/ `hybrid_search`（混合） |
| reranking_enable | boolean | 否 | true | 是否启用 Rerank 重排序 |
| reranking_model | object | 否 | null | Rerank 模型配置，格式 `{"reranking_provider_name":"","reranking_model_name":""}`，不传使用知识库默认配置 |
| metadata_filter | object | 否 | null | 元数据过滤条件 |
| user_permissions | object | 否 | null | **权限扩展（已废弃为身份来源）**：可选；仅在 `TRUST_CLIENT_PERMISSIONS=true` 时用于**收窄**本次查询的可见范围，不能放大凭据本身的权限 |

**user_permissions 字段结构（仅作收窄用）**

```json
{
  "user_permissions": {
    "user_id": "alice",
    "level": 3,
    "scopes": ["dept:rd", "dept:pm"]
  }
}
```

> **可信身份来源**：查询者的 `user_id` / `level` / `scopes` 由网关凭据派生 —— JWT 模式取 token 的 claim，API Key 模式取可信上游透传的请求头（见 [通用说明](#通用说明)）。`PERMISSION_ENABLED=true` 而凭据未携带终端用户身份时返回 403（拒绝而非放开）。请求体 `user_permissions.user_id` 与凭据身份不一致时同样返回 403。

**权限召回行为**：

1. 网关将**可信权限上下文**编译为 Dify 检索接口的 `retrieval_model.metadata_filtering_conditions`（逻辑 `or`）：
   - `perm_level` `≤` `user.level`（密级达标）
   - `perm_scope` `in` `user.scopes`（本部门文档）
   - `perm_users` `contains` `,u:<user_id>,`（白名单授权）
2. **过滤先于向量召回与 Rerank 发生**（Dify 预过滤），即 top_k、相似度排序只在权限范围内的文档集合中生效；
3. 网关对返回 records 依据 `doc_metadata` 做兜底二次校验（未打标文档默认不可见），再截断至 `top_k`。Dify 预过滤只是优化，**网关兜底层是唯一权威层**；
4. 自定义 `metadata_filter` 若无法安全下发（与权限条件组冲突、Dify 仅支持单层 and/or），由网关在兜底过滤层执行；无法本地求值时返回 400。

**请求示例**

```json
{
  "query": "如何申请退款？",
  "use_workflow": false,
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "top_k": 5,
  "score_threshold": 0.3,
  "search_method": "hybrid_search",
  "reranking_enable": true
}
```

**响应示例**

```json
{
  "query": "如何申请退款？",
  "records": [
    {
      "content": "用户在购买后7天内可申请无理由退款，需在订单详情页点击「申请退款」按钮，选择退款原因并提交。退款将在3-5个工作日内原路返回至支付账户。",
      "score": 0.92,
      "title": "FAQ-退款政策",
      "metadata": {
        "doc_id": "doc-xyz789",
        "source": "upload",
        "chunk_index": 0
      },
      "segment_id": "seg-001"
    },
    {
      "content": "特殊商品（如定制商品、虚拟商品）不支持7天无理由退款，但如存在质量问题可申请售后退款。",
      "score": 0.78,
      "title": "产品手册.pdf",
      "metadata": {
        "doc_id": "doc-abc123",
        "source": "upload",
        "chunk_index": 3
      },
      "segment_id": "seg-045"
    }
  ],
  "total": 2,
  "workflow_output": null
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| query | string | 原始查询内容 |
| records | array | 召回结果列表，按相似度降序排列 |
| records[].content | string | 文本片段内容 |
| records[].score | float | 相似度分数，范围 0-1 |
| records[].title | string | 来源文档标题 |
| records[].metadata | object | 片段元数据 |
| records[].segment_id | string | 片段 ID |
| total | integer | 召回结果总数（权限过滤后、截断至 top_k 的数量） |
| workflow_output | object | 工作流模式下的输出（记录数组已剥离），直接检索时为 null |

> 检索失败（上游不可用、凭据被拒、权限通道缺失等）**不再返回 200 + `success=false`**，而是返回对应的 4xx/5xx 与 `{detail}`，见 [统一错误响应](#统一错误响应)。`records` 为空数组表示"检索成功但未命中"，与失败可区分。

---

### 5.2 工作流检索模式

调用 Dify 工作流应用进行检索。工作流内部可自由编排：知识检索 → Rerank → LLM 总结/改写 → 代码节点后处理等。修改 Dify 工作流画布即可改变检索流水线，无需修改代码。

**请求**

```
POST /api/v1/query
Content-Type: application/json
```

**请求体**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| query | string | 是 | - | 查询内容 |
| use_workflow | boolean | 是 | - | 设为 `true` 使用工作流检索 |
| workflow_app_id | string | 否 | 环境变量默认值 | Dify 工作流应用 ID（app-xxx） |
| workflow_inputs | object | 否 | {"query": query} | 工作流输入变量，需与工作流开始节点定义的变量对应 |
| user_permissions | object | 条件必填🔐 | null | **权限扩展**：同 5.1，结构一致 |

**工作流模式权限行为 🔐 权限扩展**：

1. 网关在调用工作流前，向 `workflow_inputs` **覆盖式注入**以下键（同名键强制覆写，防止调用方伪造）：
   - `user_id` — 用户 ID
   - `user_level` — 用户密级（对应文档元数据 `perm_level ≤ user_level` 过滤）
   - `user_token` — 白名单匹配 token，形如 `,u:alice,`（对应 `perm_users contains` 过滤）
2. **Dify 工作流画布需配套配置（非代码）**：开始节点声明上述变量；知识检索节点开启元数据过滤（手动模式），条件 value 以变量方式引用 `{{#开始.user_level#}}` / `{{#开始.user_token#}}`。详见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md) 第 6 章执行方案 B 线（B1-B4）。
3. `scopes` 多值过滤在当前 Dify 变量模板机制下不做预过滤保证，由网关对 records 的 `doc_metadata` 兜底校验；建议对"必须严格 AND 语义"的场景采用知识库隔离（每部门一个 dataset）。

**请求示例**

```json
{
  "query": "如何申请退款？",
  "use_workflow": true,
  "workflow_app_id": "app-abc123def456",
  "workflow_inputs": {
    "query": "如何申请退款？"
  }
}
```

**响应示例**

```json
{
  "query": "如何申请退款？",
  "records": [
    {
      "content": "用户在购买后7天内可申请无理由退款...",
      "score": 0.95,
      "title": "FAQ-退款政策",
      "metadata": null,
      "segment_id": null
    }
  ],
  "total": 1,
  "workflow_output": {
    "answer": "申请退款的步骤如下：1. 进入订单详情页；2. 点击「申请退款」；3. 选择退款原因并提交。退款将在3-5个工作日内原路返回。"
  }
}
```

> **说明**：工作流模式下，`records` 从工作流输出中自动提取（兼容 `records`、`retrieval_result`、`result` 等字段名）。权限模式下，`workflow_output` 会**剥离其中的记录数组**——未过滤的原文若原样回传会绕过网关兜底层造成越权外泄；LLM 回答等非记录字段正常保留。

---

## 6. 文档权限管理 🔐 权限扩展

> 本章接口已实现（网关侧）；依赖的 Dify 平台能力（元数据字段、文档元数据批量更新、检索元数据过滤）均已在当前 Dify 版本存在，无需平台二次开发。工作流画布侧的权限过滤配置见 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md)。

### 6.1 初始化知识库权限字段

为指定知识库幂等创建 3 个权限元数据字段（`perm_level`/number、`perm_scope`/string、`perm_users`/string）。上传接口在权限开关打开时会自动触发同等逻辑，本接口用于显式预建与存量库回填。

**请求**

```
POST /api/v1/datasets/{dataset_id}/permissions/init
```

**响应示例**

```json
{
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "fields": [
    {"id": "m-001", "name": "perm_level", "type": "number", "created": true},
    {"id": "m-002", "name": "perm_scope", "type": "string", "created": true},
    {"id": "m-003", "name": "perm_users", "type": "string", "created": false}
  ]
}
```

> `created=false` 表示字段已存在，跳过创建。本接口幂等，可重复调用；失败以非 2xx 表达（见 [统一错误响应](#统一错误响应)）。

---

### 6.2 读取文档权限

查询指定文档当前的权限标签（来自 Dify 文档元数据）。

**请求**

```
GET /api/v1/documents/{document_id}/permissions?dataset_id=xxx
```

**响应示例**

```json
{
  "document_id": "doc-abc123-def456",
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "permissions": {
    "level": 2,
    "scope": "dept:rd",
    "users": ["alice", "bob"]
  }
}
```

> 未打权限标签的文档返回 `permissions: null`。

---

### 6.3 更新文档权限

修改单篇文档的权限标签。**仅更新 Dify 文档元数据，不触碰分段与向量，即时生效于后续检索，无需重建索引。**

**请求**

```
PUT /api/v1/documents/{document_id}/permissions?dataset_id=xxx
Content-Type: application/json
```

**请求体**

```json
{
  "level": 4,
  "scope": "dept:finance",
  "users": ["cfo"]
}
```

**响应示例**

```json
{
  "document_id": "doc-abc123-def456",
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "permissions": {"level": 4, "scope": "dept:finance", "users": ["cfo"]}
}
```

> 标签写入失败不再返回 200 + `success=false`：知识库未初始化权限字段时返回 400 并在 `detail` 中给出需要调用的 `permissions/init` 地址，其余上游失败按 502/503 归位（见 [统一错误响应](#统一错误响应)）。

**可见性判定规则**（与 5.1/5.2 查询侧一致，满足任一即可见）：

| 规则 | 元数据条件 |
|------|-----------|
| 密级达标 | `perm_level ≤ user.level` |
| 本部门 | `perm_scope ∈ user.scopes` |
| 白名单 | `perm_users contains ",u:" + user.user_id + ","` |

> 未打标签文档默认不可见（`PERMISSION_UNTAGGED_POLICY=deny`）。

---

## 统一错误响应

网关的所有失败都用 HTTP 状态码表达，**不存在"HTTP 200 + `success=false`"的业务失败**。响应体统一为：

```json
{
  "detail": "未指定 dataset_id 且未配置默认知识库"
}
```

> 安全约定：`detail` 是固定文案或安全摘要，**不包含 Dify 上游响应原文、不包含任何密钥**；上游原文只写入服务端日志（审计项 P1#7）。

### 上游（Dify）错误归位

网关调用 Dify 失败时，由全局异常处理器统一翻译，映射规则如下：

| Dify 返回 | 网关返回 | 说明 |
|-----------|----------|------|
| 401 / 403 | **503** | 被拒的是网关持有的服务端密钥，调用方无法自救，按"依赖不可用"暴露 |
| 404 | **404** | 语义可直接透传（知识库/文档不存在） |
| 429 | **429** | 上游限流，透传给调用方以便退避重试 |
| 其他 4xx / 5xx | **502** | 网关替上游转发了一个失败 |
| 连接失败 / 超时 / 非 HTTP 状态 | **503** | Dify 服务不可用或请求超时 |

### 网关自身状态码

| HTTP 状态码 | 说明 | 常见场景 |
|-------------|------|----------|
| 200 | 成功 | 请求正常处理；上传接口的"部分成功"也以 200 返回，用 `permissions_tagged` / `permissions_queued` 区分 |
| 400 | 请求参数错误 | 未指定 dataset_id 且未配置默认值；use_workflow=true 但未配置 workflow_app_id；目标知识库未初始化权限元数据字段 |
| 401 | 未授权 | 调用方未携带或携带了错误的网关凭据（`Authorization`） |
| 403 | 禁止访问 | 凭据无权访问目标知识库；上传时权限策略要求提供标签而未提供 |
| 404 | 资源不存在 | 路由不存在，或上游返回 404 |
| 413 | 请求体过大 | 上传文件超过 `MAX_UPLOAD_BYTES`，或纯文本超过 `MAX_TEXT_UPLOAD_BYTES` |
| 415 | 媒体类型不支持 | 上传文件扩展名不在白名单内 |
| 422 | 请求体验证失败 | 缺少必填字段或字段类型错误（Pydantic 校验） |
| 429 | 请求过于频繁 | 网关侧限流命中，或 Dify 上游限流透传 |
| 502 | 上游错误 | Dify 拒绝了本次请求（见上方映射表） |
| 503 | 依赖不可用 | Dify 不可达/超时、服务端凭据被拒、权限模式下工作流未输出可校验的记录数组（fail-closed） |

---

## 完整调用示例

以下是一个从创建知识库到查询召回的完整流程示例（PowerShell）：

```powershell
$BASE = "http://localhost:8000"
$env:GATEWAY_KEY = "your-gateway-api-key"   # 网关凭据，不是 Dify 的 Key
$H = @{ Authorization = "Bearer $env:GATEWAY_KEY" }

# 1. 创建知识库
$ds = Invoke-RestMethod -Method POST -Uri "$BASE/api/v1/datasets" `
  -Headers $H -ContentType "application/json" `
  -Body '{"name":"测试知识库","description":"API测试"}'
$datasetId = $ds.id
Write-Host "知识库ID: $datasetId"

# 2. 上传文件
$upload = Invoke-RestMethod -Method POST -Uri "$BASE/api/v1/documents/upload" `
  -Headers $H -Form @{
    file = Get-Item -Path "C:\docs\manual.pdf"
    dataset_id = $datasetId
    indexing_technique = "high_quality"
    max_tokens = "500"
  }
$docId = $upload.document_id
Write-Host "文档ID: $docId, 状态: $($upload.indexing_status)"
if ($upload.permissions_tagged -eq $false) {
  # 部分成功：文档已入库但权限标签未写入，退回未打标策略
  # permissions_queued=true 表示网关已放入后台补偿队列，稍后核对即可
  # permissions_queued=false 表示补偿不可用，必须立即人工补标
  Write-Warning $upload.permissions_error
  if ($upload.permissions_queued -eq $false) {
    Invoke-RestMethod -Method PUT `
      -Uri "$BASE/api/v1/documents/$docId/permissions?dataset_id=$datasetId" `
      -Headers $H -ContentType "application/json" -Body '{"level":2,"scope":"dept:rd"}' | Out-Null
  }
}

# 3. 轮询索引状态（进度接口按 batch 查询，直到 completed）
$batch = $upload.batch
do {
  Start-Sleep -Seconds 3
  $status = Invoke-RestMethod -Uri "$BASE/api/v1/documents/$batch/status?dataset_id=$datasetId" `
    -Headers $H
  $curStatus = $status.data[0].indexing_status
  Write-Host "索引状态: $curStatus"
} while ($curStatus -ne "completed" -and $curStatus -ne "error")

# 4. 查询召回（PERMISSION_ENABLED=true 时必须带上可信终端用户身份，否则 403）
$result = Invoke-RestMethod -Method POST -Uri "$BASE/api/v1/query" `
  -ContentType "application/json" `
  -Headers ($H + @{ "X-End-User-Id" = "alice"; "X-End-User-Level" = "3" }) `
  -Body (@{
    query = "如何使用产品？"
    dataset_id = $datasetId
    top_k = 3
    score_threshold = 0.3
    search_method = "hybrid_search"
    reranking_enable = $true
  } | ConvertTo-Json)

Write-Host "召回 $($result.total) 条结果"
$result.records | ForEach-Object {
  Write-Host "[$([math]::Round($_.score*100,1))%] $($_.title): $($_.content.Substring(0, [math]::Min(80, $_.content.Length)))..."
}
```

---

## 附录：检索方式对比

| search_method | 原理 | 适用场景 |
|---------------|------|----------|
| semantic_search | 纯向量检索，基于语义相似度 | 自然语言提问、同义表达匹配 |
| keyword_search | 关键词匹配，基于 BM25 | 精确术语、产品型号、专有名词 |
| hybrid_search | 向量+关键词混合检索，加权融合 | 通用场景，推荐使用 |

## 附录：工作流配置指南

1. 在 Dify 后台导入项目提供的 `dify-workflow-template.yaml` 或 `dify-workflow-with-llm.yaml`
2. 在「知识检索」节点中选择目标知识库，配置 TopK、相似度阈值、Rerank 模型
3. 按需添加 LLM 节点（总结/改写）、代码节点（后处理）、HTTP 节点（外部服务）
4. 在「结束」节点中配置输出变量，至少包含 `records`（检索结果数组）
5. 发布工作流，获取 App ID
6. 查询时传入 `use_workflow: true` 和 `workflow_app_id`

修改工作流画布并重新发布后，检索流水线立即生效，无需重启网关服务。

### 权限过滤的工作流配置步骤 🔐 权限扩展（画布侧需手动配置）

以下均为 **Dify 画布配置操作，不涉及代码**（网关侧注入逻辑见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md) A3.1/A3.2；**可逐步执行的完整操作手册见 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md)**）：

1. **开始节点**新增变量：`user_id`（短文本）、`user_level`（数字或短文本）、`user_token`（短文本，形如 `,u:alice,`）
2. **知识检索节点** → 元数据过滤 → 选择「手动设置」：
   - 条件 1：`perm_level` `≤` `{{#开始.user_level#}}`（值类型切换为**变量**引用）
   - 条件 2：`perm_users` `包含` `{{#开始.user_token#}}`
   - 逻辑关系：或（OR）
3. 确认「结束」节点输出的 `records` 保留各记录的 metadata（供网关兜底校验）
4. 重新发布工作流
