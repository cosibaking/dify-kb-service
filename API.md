# Dify 知识库网关服务 - API 接口文档

> 版本：1.0.0
> 基础路径：`http://localhost:8000`
> 在线 Swagger 文档：`http://localhost:8000/docs`
> 管理界面：`http://localhost:8000/admin`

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
- [错误码说明](#错误码说明)
- [完整调用示例](#完整调用示例)

---

## 概述

本服务是基于 Dify 的知识库 HTTP 网关，提供文件上传（自动完成解析、分段、Embedding 向量化、向量入库）和查询召回能力。查询支持两种模式：直接检索和 Dify 工作流检索（可在 Dify 画布中可视化配置检索流水线）。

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

## 错误码说明

| HTTP 状态码 | 说明 | 常见场景 |
|-------------|------|----------|
| 200 | 成功 | 请求正常处理 |
| 400 | 请求参数错误 | 未指定 dataset_id 且未配置默认值；use_workflow=true 但未配置 workflow_app_id |
| 401 | 未授权 | Dify API Key 无效或未配置 |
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
