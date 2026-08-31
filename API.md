# Dify 知识库网关服务 - API 接口文档

> 版本：1.1.0（草案）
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
- [1. 健康检查](#1-健康检查)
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
- [错误码说明](#错误码说明)
- [完整调用示例](#完整调用示例)

---

## 概述

本服务是基于 Dify 的知识库 HTTP 网关，提供文件上传（自动完成解析、分段、Embedding 向量化、向量入库）和查询召回能力。查询支持两种模式：直接检索和 Dify 工作流检索（可在 Dify 画布中可视化配置检索流水线）。

文档权限功能（规划）：保存文档时写入权限元数据（密级/归属范围/用户白名单），查询时接收用户权限上下文，**仅在权限范围内完成预过滤、Rerank 排序与召回**，并在网关层做兜底二次校验。

## 通用说明

### 请求格式

- GET/DELETE 请求：参数通过 Query String 传递
- POST 请求：JSON 格式（`Content-Type: application/json`）或 multipart/form-data（文件上传）

### 响应格式

所有接口统一返回 JSON。成功时 HTTP 状态码为 200，业务错误时返回对应状态码并包含 `detail` 字段。

### 知识库 ID 说明

大部分接口支持 `dataset_id` 参数。若未传入，则使用服务端 `.env` 中配置的 `DEFAULT_DATASET_ID`。

---

## 1. 健康检查

检查网关服务状态及与 Dify 的连通性。

**请求**

```
GET /health
```

**响应示例**

```json
{
  "status": "ok",
  "dify_connected": true,
  "dify_base_url": "http://host.docker.internal/v1"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | 服务状态，固定为 `ok` |
| dify_connected | boolean | 是否成功连接到 Dify |
| dify_base_url | string | 当前配置的 Dify API 地址 |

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
  "version": "1.0.0",
  "admin_ui": "/admin",
  "docs": "/docs",
  "endpoints": {
    "upload": "POST /api/v1/documents/upload",
    "upload_text": "POST /api/v1/documents/upload-text",
    "query": "POST /api/v1/query",
    "datasets": "GET/POST /api/v1/datasets",
    "documents": "GET /api/v1/documents",
    "health": "GET /health"
  }
}
```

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
  "success": true,
  "document_id": "doc-abc123-def456",
  "dataset_id": "f47a1c2e-8b3d-4a5f-9c1e-2b3d4a5f6c7d",
  "name": "产品手册.pdf",
  "indexing_status": "waiting",
  "error": null
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| success | boolean | 是否提交成功 |
| document_id | string | 文档 ID，可用于查询索引进度 |
| dataset_id | string | 所属知识库 ID |
| name | string | 文件名 |
| indexing_status | string | 索引状态：`waiting`/`parsing`/`splitting`/`indexing`/`completed`/`error` |
| error | string | 失败时的错误信息，成功时为 null |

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
  "success": true,
  "data": {
    "document": {
      "id": "doc-xyz789-abc012",
      "name": "FAQ-退款政策",
      "indexing_status": "waiting"
    },
    "batch": "batch-xxx"
  }
}
```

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
  "success": true,
  "data": {
    "result": "success"
  }
}
```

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
| user_permissions | object | 条件必填🔐 | null | **权限扩展**：查询者权限上下文。`PERMISSION_ENABLED=true` 时必传，缺失返回 403 |

**user_permissions 字段结构 🔐 权限扩展**

```json
{
  "user_permissions": {
    "user_id": "alice",
    "level": 3,
    "scopes": ["dept:rd", "dept:pm"]
  }
}
```

**权限召回行为（规划）**：

1. 网关将 `user_permissions` 编译为 Dify 检索接口的 `retrieval_model.metadata_filtering_conditions`（逻辑 `or`）：
   - `perm_level` `≤` `user.level`（密级达标）
   - `perm_scope` `in` `user.scopes`（本部门文档）
   - `perm_users` `contains` `,u:<user_id>,`（白名单授权）
2. **过滤先于向量召回与 Rerank 发生**（Dify 预过滤），即 top_k、相似度排序只在权限范围内的文档集合中生效；
3. 网关对返回 records 依据 `doc_metadata` 做兜底二次校验（未打标文档默认不可见），再截断至 `top_k`；
4. 附带修正（规划）：当前 `metadata_filter` 参数未正确映射到 Dify 请求体（Dify 识别的是 `retrieval_model.metadata_filtering_conditions`），实施时一并修复。注意 Dify 过滤条件**仅支持单层 and/or、不支持嵌套**，权限条件组（or）与自定义 `metadata_filter` 同时存在时：优先下发权限条件组，`metadata_filter` 由网关在兜底过滤层执行。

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
  "success": true,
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
  "workflow_output": null,
  "error": null
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| success | boolean | 查询是否成功 |
| query | string | 原始查询内容 |
| records | array | 召回结果列表，按相似度降序排列 |
| records[].content | string | 文本片段内容 |
| records[].score | float | 相似度分数，范围 0-1 |
| records[].title | string | 来源文档标题 |
| records[].metadata | object | 片段元数据 |
| records[].segment_id | string | 片段 ID |
| total | integer | 召回结果总数 |
| workflow_output | object | 工作流模式下的原始输出，直接检索时为 null |
| error | string | 错误信息，成功时为 null |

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
  "success": true,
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
    "answer": "申请退款的步骤如下：1. 进入订单详情页；2. 点击「申请退款」；3. 选择退款原因并提交。退款将在3-5个工作日内原路返回。",
    "records": [
      {"content": "...", "score": 0.95, "title": "FAQ-退款政策"}
    ]
  },
  "error": null
}
```

> **说明**：工作流模式下，`records` 字段会尝试从工作流输出中自动提取（兼容 `records`、`retrieval_result`、`result` 等字段名）。`workflow_output` 包含工作流的完整原始输出，可从中获取 LLM 生成的回答等额外信息。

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
  "success": true,
  "fields": [
    {"id": "m-001", "name": "perm_level", "type": "number", "created": true},
    {"id": "m-002", "name": "perm_scope", "type": "string", "created": true},
    {"id": "m-003", "name": "perm_users", "type": "string", "created": false}
  ]
}
```

> `created=false` 表示字段已存在，跳过创建。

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
  "success": true,
  "document_id": "doc-abc123-def456",
  "permissions": {"level": 4, "scope": "dept:finance", "users": ["cfo"]}
}
```

**可见性判定规则**（与 5.1/5.2 查询侧一致，满足任一即可见）：

| 规则 | 元数据条件 |
|------|-----------|
| 密级达标 | `perm_level ≤ user.level` |
| 本部门 | `perm_scope ∈ user.scopes` |
| 白名单 | `perm_users contains ",u:" + user.user_id + ","` |

> 未打标签文档默认不可见（`PERMISSION_UNTAGGED_POLICY=deny`）。

---

## 错误码说明

| HTTP 状态码 | 说明 | 常见场景 |
|-------------|------|----------|
| 200 | 成功 | 请求正常处理 |
| 400 | 请求参数错误 | 未指定 dataset_id 且未配置默认值；use_workflow=true 但未配置 workflow_app_id |
| 401 | 未授权 | Dify API Key 无效或未配置 |
| 403 | 权限上下文缺失 🔐 | 开启 PERMISSION_ENABLED 后，查询未携带 user_permissions，或上传未提供 permissions 且默认策略为 deny |
| 404 | 资源不存在 | 知识库或文档不存在 |
| 422 | 请求体验证失败 | 缺少必填字段或字段类型错误 |
| 500 | 服务内部错误 | Dify 连接失败或处理异常 |

**错误响应格式**

```json
{
  "detail": "未指定 dataset_id 且未配置默认知识库"
}
```

---

## 完整调用示例

以下是一个从创建知识库到查询召回的完整流程示例（PowerShell）：

```powershell
$BASE = "http://localhost:8000"

# 1. 创建知识库
$ds = Invoke-RestMethod -Method POST -Uri "$BASE/api/v1/datasets" `
  -ContentType "application/json" `
  -Body '{"name":"测试知识库","description":"API测试"}'
$datasetId = $ds.id
Write-Host "知识库ID: $datasetId"

# 2. 上传文件
$upload = Invoke-RestMethod -Method POST -Uri "$BASE/api/v1/documents/upload" `
  -Form @{
    file = Get-Item -Path "C:\docs\manual.pdf"
    dataset_id = $datasetId
    indexing_technique = "high_quality"
    max_tokens = "500"
  }
$docId = $upload.document_id
Write-Host "文档ID: $docId, 状态: $($upload.indexing_status)"

# 3. 轮询索引状态（直到 completed）
do {
  Start-Sleep -Seconds 3
  $status = Invoke-RestMethod -Uri "$BASE/api/v1/documents/$docId/status?dataset_id=$datasetId"
  $curStatus = $status.data[0].indexing_status
  Write-Host "索引状态: $curStatus"
} while ($curStatus -ne "completed" -and $curStatus -ne "error")

# 4. 查询召回
$result = Invoke-RestMethod -Method POST -Uri "$BASE/api/v1/query" `
  -ContentType "application/json" `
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
