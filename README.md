# Dify 知识库网关服务

基于 Dify 的知识库 HTTP 服务，封装文件上传（自动 embedding + 向量保存）和查询召回接口，支持通过 Dify 工作流可视化配置检索流水线。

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
| 健康检查 | `GET /health` | 检查服务与 Dify 连通性 |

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
# DEFAULT_DATASET_ID     默认知识库 ID（可选，接口也可动态指定）
# DEFAULT_WORKFLOW_APP_ID 默认工作流应用 ID（可选）
```

### 3. 启动

**方式一：Docker（推荐）**

```bash
docker-compose up -d --build
```

**方式二：本地运行**

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

启动后访问 `http://localhost:8000/docs` 查看 Swagger 文档。

## 接口使用示例

### 上传文件（自动 embedding + 向量保存）

```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -F "file=@./产品手册.pdf" \
  -F "dataset_id=your-dataset-id" \
  -F "indexing_technique=high_quality" \
  -F "max_tokens=500"
```

响应：
```json
{
  "success": true,
  "document_id": "xxx-xxx-xxx",
  "dataset_id": "your-dataset-id",
  "name": "产品手册.pdf",
  "indexing_status": "waiting"
}
```

> `indexing_status` 为 `waiting`/`parsing`/`splitting`/`indexing`/`completed`/`error`，可通过状态接口轮询。

### 查询召回（直接检索模式）

```bash
curl -X POST http://localhost:8000/api/v1/query \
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

### 查询召回（工作流模式 - 流水线可配置）

```bash
curl -X POST http://localhost:8000/api/v1/query \
  -H "Content-Type: application/json" \
  -d '{
    "query": "如何申请退款？",
    "use_workflow": true,
    "workflow_app_id": "your-workflow-app-id",
    "workflow_inputs": {"query": "如何申请退款？"}
  }'
```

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

## 文档权限（设计方案 📋 规划中）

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

> 权限只存元数据、不进向量，改权限即时生效、无需重新 embedding。默认 `PERMISSION_ENABLED=false`，向后兼容现有部署。

## 支持的文件格式

Dify 原生支持：PDF、Word(.doc/.docx)、Excel(.xls/.xlsx)、PPT(.ppt/.pptx)、TXT、Markdown(.md)、HTML、CSV、EML、JSON 等。

## 检索方式说明

| search_method | 说明 |
|---------------|------|
| `semantic_search` | 纯向量检索，适合语义匹配 |
| `keyword_search` | 关键词检索，适合精确术语匹配 |
| `hybrid_search` | 混合检索，向量+关键词加权（推荐） |

## 项目结构

```
dify-kb-service/
├── app/
│   ├── main.py              # FastAPI 入口
│   ├── config.py            # 配置管理
│   ├── models.py            # 请求/响应模型
│   ├── dify_client.py       # Dify API 客户端封装
│   └── routes/
│       ├── documents.py     # 文件上传/文档管理接口
│       └── query.py         # 查询召回接口
├── dify-workflow-template.yaml    # Dify 工作流模板（基础检索）
├── dify-workflow-with-llm.yaml    # Dify 工作流模板（检索+LLM）
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
├── .env.example
├── README.md
├── API.md                       # 接口文档
├── PERMISSION-DESIGN.md         # 文档权限功能设计方案（规划）
└── WORKFLOW-CONFIG.md           # 带权限工作流配置手册（规划）
```

## 常见问题

**Q: 上传后多久可以检索到？**
A: 取决于文件大小和 embedding 模型速度。小文件通常几秒到几十秒。可通过 `GET /api/v1/documents/{batch}/status` 轮询，`indexing_status=completed` 即可检索。

**Q: 可以指定自定义的 embedding 模型吗？**
A: 在 Dify 后台 → 模型供应商 中配置 embedding 模型，然后在知识库设置中选择。本服务透传 Dify 的能力。

**Q: 工作流模式和直接检索模式怎么选？**
A: 简单召回用直接检索（延迟低）；需要 Rerank、LLM 总结、多库聚合、自定义后处理等复杂流水线用工作流模式。

**Q: 支持多知识库吗？**
A: 支持。直接检索模式每次指定一个 `dataset_id`；工作流模式的知识检索节点可选择多个知识库。
