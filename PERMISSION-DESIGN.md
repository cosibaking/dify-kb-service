# 文档权限功能 — 设计方案与实施规划

> 状态：**A 线（网关代码）已实现**（✅ 标记，单测 `tests/test_permission.py` 全绿）；B 线（Dify 工作流画布）按 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md) 人工配置；A4.1/A4.2/A5.2 见 §6.1 备注
> 适用模块：`dify-kb-service`（Dify 知识库网关服务）
> 目标：知识库文档保存时携带权限信息；查询时接收用户权限上下文，仅在权限范围内完成过滤、排序（Rerank）与召回。

---

## 1. 现有设计回顾

`dify-kb-service` 是一个 FastAPI 网关，封装 Dify 知识库与应用 API：

| 环节 | 现状 | 关键代码 |
|------|------|----------|
| 保存（写入） | `POST /documents/upload` / `upload-text` → Dify `create-by-file/text`，自动解析→分段→Embedding→向量入库 | [documents.py](app/routes/documents.py)、[dify_client.py](app/dify_client.py) |
| 召回（读取） | `POST /query` 双模式：直接检索（Dify `/datasets/{id}/retrieve`）/ 工作流检索（Dify `/workflows/run`，流水线在画布配置） | [query.py](app/routes/query.py) |
| 权限 | **无任何权限概念**。所有文档对所有查询者可见 | — |
| 元数据 | `QueryRequest.metadata_filter` 字段存在，但 [dify_client.retrieve](app/dify_client.py) 将其作为顶层 `metadata_filter` 传给 Dify —— **Dify 并不识别该字段，当前是无效参数（死代码）**，实际要求 `retrieval_model.metadata_filtering_conditions` | 需修正 |

## 2. Dify 平台能力核对（已在本仓库 `api/` 源码确认）

权限功能的全部落地手段依赖 Dify 的**文档级自定义元数据（doc_metadata）**能力：

| # | 能力 | 结论 | 依据（相对 `h:\dify`） |
|---|------|------|------|
| 1 | 为知识库定义元数据字段 | ✅ `POST /datasets/{id}/metadata`，body `{"type":"string|number|time","name":"..."}`；类型仅 3 种，**无数组/枚举** | [api/controllers/service_api/dataset/metadata.py](../api/controllers/service_api/dataset/metadata.py) L54 |
| 2 | 上传时直接携带元数据 | ❌ `create-by-file` / `create-by-text` **不接受**任何 metadata 入参 | [api/controllers/service_api/dataset/document.py](../api/controllers/service_api/dataset/document.py) |
| 3 | 创建后补写文档元数据 | ✅ `POST /datasets/{id}/documents/metadata`，operations 内含 `document_id` + `metadata_list[{id,name,value}]`（**需先查字段 id**）+ `partial_update` | [metadata.py](../api/controllers/service_api/dataset/metadata.py) L283、[knowledge_entities.py](../api/services/entities/knowledge_entities/knowledge_entities.py) L295-313 |
| 4 | `/retrieve` 按元数据过滤 | ✅ `retrieval_model.metadata_filtering_conditions = {logical_operator:"and|or", conditions:[{name, comparison_operator, value}]}`；操作符 18 个（`is / contains / in / ≤ / ≥ ...`）；**value 只能是常量**，不支持变量 | [knowledge_entities.py](../api/services/entities/knowledge_entities/knowledge_entities.py) L172、[metadata_entities.py](../api/core/rag/entities/metadata_entities.py) |
| 5 | 过滤发生时机 | **预过滤**：先按元数据筛出 document_ids，再做向量召回 + Rerank + top_k —— 天然满足"权限范围内排序召回" | [api/services/hit_testing_service.py](../api/services/hit_testing_service.py) L124-163 |
| 6 | 工作流知识检索节点元数据过滤 | ✅ 节点配置 `metadata_filtering_mode: "manual"` + `metadata_filtering_conditions`，**条件 value 支持 `{{#start.xxx#}}` 运行时变量引用**（可实现动态权限过滤） | [knowledge_retrieval/entities.py](../api/core/workflow/nodes/knowledge_retrieval/entities.py) L46-48、[knowledge_retrieval_node.py](../api/core/workflow/nodes/knowledge_retrieval/knowledge_retrieval_node.py) L296-340 |
| 7 | 过滤粒度 | **仅文档级**，无分段（segment）级元数据 | [api/models/dataset.py](../api/models/dataset.py) `DatasetMetadataBinding` 仅 `document_id` |
| 8 | 召回结果回传权限信息 | ✅ records 内含 `segment.document.doc_metadata`（直接检索）/ `_source_metadata.doc_metadata`（工作流），网关可做**兜底二次校验** | [api/fields/hit_testing_fields.py](../api/fields/hit_testing_fields.py) L19 |

**由 2 得出关键设计约束：权限写入必须"先建文档、再补元数据"两步走，由网关封装成一步。**

## 3. 权限模型设计

### 3.1 文档权限（保存时写入，存于 Dify doc_metadata）

每个知识库定义 3 个标准元数据字段（字段名可配置）：

| 元数据字段 | 类型 | 含义 | 示例 |
|-----------|------|------|------|
| `perm_level` | number | 密级 1-5（1=全员可见，5=最高密） | `3` |
| `perm_scope` | string | 归属部门/组，**单值**（多部门请用 `perm_users` 或多个知识库） | `dept:rd` |
| `perm_users` | string | 用户白名单，逗号包裹 token（防子串误匹配） | `,u:alice,u:bob,` |

### 3.2 用户权限上下文（查询时传入）

```json
{
  "user_permissions": {
    "user_id": "alice",
    "level": 3,
    "scopes": ["dept:rd", "dept:pm"]
  }
}
```

### 3.3 可见性判定（授权并集，可扁平 OR 表达）

文档对某用户**可见**，当满足以下**任一**条件：

1. `perm_level ≤ user.level` （密级达标）
2. `perm_scope ∈ user.scopes` （本部门文档）
3. `perm_users contains ",u:" + user.id + ","` （白名单授权）

> 选"并集"而非"密级 AND 范围"的原因：Dify 元数据过滤**只支持单层 and/or，不支持嵌套**。若业务需要更严格语义（如"密级不达标时本部门也不可见"），通过运营规约实现（高密文档不挂部门 scope），或由网关兜底过滤层实现（见 3.4 第 2 层）。

未打任何权限标签的文档：按策略 `PERMISSION_UNTAGGED_POLICY` 处理，默认 **`deny`（fail-closed，不可见）**——这与 Dify 的 NULL 语义一致（缺失字段的文档在任何正向条件下都不命中），安全兜底天然成立。

### 3.4 双层执行架构

```
第 1 层 预过滤（权限范围内召回，影响 top_k/Rerank 候选集）
 ├─ 直接检索模式：网关把 user_permissions 编译成
 │   retrieval_model.metadata_filtering_conditions（常量，OR 三条件）→ 传给 Dify /retrieve
 └─ 工作流模式：网关把 user_level / user_token 作为工作流输入变量传入，
     知识检索节点 metadata_filtering_mode=manual，条件 value 引用 {{#start.xxx#}}

第 2 层 兜底过滤（权威校验，网关代码实现，两种模式统一）
 └─ 对返回 records[].doc_metadata 按 3.3 规则逐条复验，剔除越权结果；
     预过滤存在漏网（如工作流 mode 下 scope 多值变量受限）时由本层保证正确性
```

召回超取（over-fetch）：直检模式下网关以 `min(top_k × PERMISSION_OVERFETCH_FACTOR, 100)` 请求 Dify，兜底过滤后再截断至 `top_k`，避免过滤后条数不足。

## 4. 接口契约变更（目标态）

完整参数表见 [API.md](API.md) 中标注"权限扩展（规划）"的章节，此处摘要：

| 接口 | 变更 |
|------|------|
| `POST /api/v1/documents/upload` | 新增表单字段 `permissions`（JSON：`{"level":2,"scope":"dept:rd","users":["alice"]}`）；网关在文档创建成功后自动补写元数据（含元数据字段自动初始化 + 名称→ID 解析 + 失败重试） |
| `POST /api/v1/documents/upload-text` | 同上 |
| `POST /api/v1/query` | 新增 `user_permissions` 对象；`metadata_filter` 语义修正为映射到 `retrieval_model.metadata_filtering_conditions`；两种模式下均执行兜底过滤；`use_workflow=true` 时网关注入 `user_level`/`user_token` 输入变量，并以 `user_id` 作为工作流 `user` 参数 |
| `PUT /api/v1/documents/{doc_id}/permissions` | **新增**：修改单文档权限（内部走 batch metadata 接口，`partial_update=true`） |
| `GET /api/v1/documents/{doc_id}/permissions` | **新增**：读取文档权限标签 |
| `POST /api/v1/datasets/{id}/permissions/init` | **新增**：幂等初始化知识库的 3 个权限元数据字段 |

## 5. 配置项（.env 新增）

> 以下为**实现后的实际取值**（`app/config.py`）；`.env.example` 同步给出。

```env
PERMISSION_ENABLED=true               # 总开关；进程内置默认与 .env.example 均为 true，
                                      # docker-compose.yml 显式给 ${PERMISSION_ENABLED:-false} 以保持旧部署行为
PERMISSION_FIELD_LEVEL=perm_level     # 密级字段名
PERMISSION_FIELD_SCOPE=perm_scope     # 范围字段名
PERMISSION_FIELD_USERS=perm_users     # 白名单字段名
PERMISSION_UNTAGGED_POLICY=deny       # 未标注文档策略: deny / allow / default
PERMISSION_DEFAULT_LEVEL=1            # 上传未传 permissions 且策略为 default 时的默认密级
PERMISSION_OVERFETCH_FACTOR=4         # 直检模式超取倍数（兜底过滤后截回 top_k）
PERMISSION_OVERFETCH_MAX=100          # 超取后的绝对条数上限
```

---

## 6. 执行方案（双轨并行：A 线代码开发 ∥ B 线 Dify 工作流配置）

> 组织方式：两条相互独立的工作线，各自可独立排期、由不同角色执行；仅在里程碑 M1/M2 汇合联调。全程开关 `PERMISSION_ENABLED=false`，A 线开发不阻塞现网。

### 6.0 总览

```
A 线【代码开发】 dify-kb-service 仓库（后端工程师，单人在网关仓库内即可完成 90% 工作量）
  A0 配置地基 ─→ A1 权限写入链路 ─→ A2 直检召回链路 ─┐
                        │                            ├─→ M2 工作流联调 ─→ A5 测试收尾 ─→ 上线
                        └────────→ A3 工作流输入注入 ─┤
                        │                            │
                        └────────→ A4 仓库资产（DSL/前端/文档） 

B 线【Dify 工作流配置】 Dify 控制台/画布（Dify 管理员，零代码；仅画布与界面操作）
  B0 前置核验（依赖 A1 产出）─→ B1 开始节点变量 ─→ B2 检索节点过滤 ─→ B3 输出映射 ─→ B4 发布（M2 的 B 线就绪条件）

里程碑：
  M1 = A1 完成 → B 线才能开始（知识库中已有权限元数据字段与示例标签）
  M2 = A3 完成 ∩ B4 发布 → 工作流模式端到端联调
  M3 = 上线门禁：A5 全部通过 + 存量文档权限回填（跑 A1 的 init/PUT 接口）+ 灰度开启开关
```

> 注：A2（直检模式）**不依赖 B 线任何配置**，M1 之后即可单独端到端验证并先行交付；B 线只服务于工作流模式。

---

### 6.1 A 线 —— 代码开发（全部位于 `dify-kb-service/`，无 Dify 源码改动）

| # | 任务 | 改动落点（文件 → 函数/位置） | 内容与要点 | 验收标准 |
|---|------|------------------------------|------------|----------|
| ✅ A0.1 | 新增权限配置项 | [config.py](app/config.py) `Settings.__init__`；`.env.example` | 增加 §5 的 7 个 `PERMISSION_*` 字段，全部带默认值、缺省关闭 | 不配置任何 env 时行为与 v1.0.0 完全一致 |
| ✅ A0.2 | 权限核心模块（新增） | 新文件 `app/permission.py` | `UserPermissions` / `DocumentPermissions` Pydantic 模型；`to_tokens(user)` 生成 `,u:<id>,`；`is_visible(doc_metadata, user, policy)` 判定函数（§3.3 并集规则）；`build_filtering_conditions(user, fields)` 编译器 | 单测通过（A5.1 覆盖），模型被其余任务复用 |
| ✅ A1.1 | 元数据 API 封装 | [dify_client.py](app/dify_client.py) 新增方法 | `list_metadata_fields` / `create_metadata_field` / `update_document_metadata`；name→id 解析并按 dataset 缓存；409/锁冲突（`document_metadata_lock`）在 `METADATA_RETRY_BUDGET_SECONDS` **总时长预算**内指数退避重试，超预算即放弃同步重试并抛 `UpstreamTaggingFailed`，由 [tagging.py](app/tagging.py) 的后台补偿队列重放 | 对同一文档重复补写标签幂等，无重复字段；上游锁竞争不会拖住上传请求 |
| ✅ A1.2 | 权限字段幂等初始化 | 同上新增 `ensure_permission_fields(dataset_id)`；[documents.py](app/routes/documents.py) 新增 `POST /datasets/{id}/permissions/init` | 检查后缺哪个建哪个（number/string/string 三字段，名称取配置值） | 连续调用两次无副作用；Dify 控制台元数据面板可见 3 字段 |
| ✅ A1.3 | 上传携带权限（两步写入） | [documents.py](app/routes/documents.py) `upload` / `upload_text`；[models.py](app/models.py) 表单/响应模型 | 创建成功后取 `document.id` → ensure 字段 → 补写 `perm_*` 三元标签；`permissions` 为可选 JSON 字段，缺省按 `PERMISSION_UNTAGGED_POLICY`/`DEFAULT_LEVEL` 处理 | 上传响应可回读标签；Dify 控制台文档行显示元数据（=B0 前置条件） |
| ✅ A1.4 | 权限读写管理接口 | [documents.py](app/routes/documents.py) 新增 `GET/PUT /documents/{id}/permissions` | PUT 内部走 batch metadata `partial_update=true`；GET 反解析 doc_metadata → JSON | 改标签后 GET 立即回读新值 |
| ✅ A2.1 | 查询请求扩展与校验 | [models.py](app/models.py) `QueryRequest` 新增 `user_permissions`；[query.py](app/routes/query.py) 入口校验 | `PERMISSION_ENABLED=true` 且缺失 → 403；`false` 时字段可传可不传（忽略） | 开关语义两态均正确 |
| ✅ A2.2 | 直检条件编译 | [query.py](app/routes/query.py) 调用 `permission.build_filtering_conditions` | 生成单层 OR 条件组：`perm_level ≤` / 每个 scope 一条 `perm_scope is` / `perm_users contains`（§3.3；仅 `PERMISSION_UNTAGGED_POLICY=deny` 时下发，allow/default 策略下 NULL 语义无法表达、纯靠兜底层） | 编译产物符合 Dify `metadata_filtering_conditions` 结构 |
| ✅ A2.3 | 修复死参数并下发 | [dify_client.py](app/dify_client.py) `retrieve()` | 删除顶层 `metadata_filter`（现网缺陷），改注入 `retrieval_model.metadata_filtering_conditions`；`top_k` 改为超取 `min(top_k×factor, 100)` | 抓包/Dify 日志确认预过滤生效；原有 `metadata_filter` 显式调用方行为变更需在 API.md 声明（已在 §5.1 记录） |
| ✅ A2.4 | 兜底过滤 + 截断 | `permission.is_visible`；[query.py](app/routes/query.py) 直检响应组装处 | 对 records 逐条复验 doc_metadata，剔除后截断至原 `top_k`；doc_metadata 缺失按 untagged 策略 | 构造漏网数据（直接改库绕过预过滤）时结果仍不越权 |
| ✅ A3.1 | 工作流输入注入 | [query.py](app/routes/query.py) `use_workflow=true` 分支；[dify_client.py](app/dify_client.py) `run_workflow` | `workflow_inputs` 注入 `user_level`(number)、`user_token`(`,u:<id>,`)、`user_id`；网关注入值**覆盖**调用方同名键（防伪造）；`user` 参数改传真实 `user_id` | Dify 画布"运行"调试面板可见三变量入参 |
| ✅ A3.2 | 工作流结果兜底过滤 | [query.py](app/routes/query.py) 工作流 records 解析处 | 复用 A2.4 过滤器，读取 `_source_metadata.doc_metadata`（缺失时同 untagged 策略） | 与工作流画布内过滤结果口径一致 |
| A4.1 | DSL 模板同步 | `dify-workflow-template.yaml` / `dify-workflow-with-llm.yaml` | 开始节点加 3 变量、检索节点 `metadata_filtering_mode: manual` + 变量引用条件、输出保留 metadata；与 B1-B3 画布操作等价，供新部署"导入即用" | 导入模板后可直接跑通 M2 用例，无需手工配置 |
| A4.2 | 管理界面支持（可选） | [index.html](app/static/index.html) | 上传表单加权限三输入；查询表单加 user_id/level/scopes | 界面可完成带权限的上传与查询 |
| ✅ A5.1 | 单元测试 | 新增 `tests/test_permission.py` | 编译器输出结构、`is_visible` 全分支、token 拼接防子串注入、untagged 三策略 | pytest 全绿（29 passed） |
| 🔶 A5.2 | 集成与安全用例 | 新增/扩展网关测试 | 写→读→查闭环；403；未打标不可见；伪造覆盖（A3.1）；开关关闭时向后兼容 | **直检链路已实机通过**（2026-08-31，真实 Dify + 容器/宿主双环境：闭环/403/400/未打标 deny/开关关闭兼容全绿；"伪造覆盖"待 B 线工作流配置后随 `use_workflow=true` 复验） |

**A 线实施状态（网关代码，已全部落地并单测验证）**：除 A4.1（DSL 模板回填——由使用方按 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md) 手动配置画布替代）、A4.2（可选项，未做）外，其余任务均已完成，A5.2 直检链路已实机通过。实现差异：`UserPermissions`/`DocumentPermissions` 模型落在 [models.py](app/models.py)（与请求/响应模型同处），`app/permission.py` 保持零依赖纯函数。联调发现的 Dify `/retrieve` 契约要点（已在代码中修正）：`retrieval_model` 必须携带 `score_threshold_enabled`（缺失即 400）；数值比较操作符为 Unicode `≤/≥/=/≠`（`"<="` 被 pydantic Literal 拒绝）；`metadata_filtering_mode` 不是该接口字段，服务端检测到 `metadata_filtering_conditions` 即按 manual 执行。

**A 线关键实现约定**
- 兜底过滤（A2.4）是**唯一权威层**：Dify 预过滤（A2.2/A3.1+B 线）只视为性能优化，任何预过滤失败/漏网不得导致越权。
- `app/permission.py` 不依赖 FastAPI 路由，纯函数，便于单测。

---

### 6.2 B 线 —— Dify 工作流配置（控制台/画布操作，零代码）

> 执行人：Dify 管理员。前置：M1（A1.2/A1.3 已在目标知识库建好 `perm_*` 字段并写入示例文档标签）。
> 下表为任务清单；**逐步操作手册（含变量契约、试运行用例 T1-T5、发布联调、DSL 附录）见 [WORKFLOW-CONFIG.md](WORKFLOW-CONFIG.md)**。

| # | 画布位置 | 操作 | 验收标准 |
|---|----------|------|----------|
| B0 | 知识库 → 元数据面板 / 文档列表 | 核验 A 线写入：3 个字段存在、类型正确（number/string/string）、示例文档标签可见；用一条手工检索确认字段可被过滤条件选用 | 字段与标签在控制台可见，无红色报错 |
| B1 | 工作流 → 开始节点 | 新增输入变量：`user_level`（数字，默认 1）、`user_token`（短文本，默认 `,u:,`）、`user_id`（短文本，默认 `unknown`）。默认值取"最低权限"，保证漏传时 fail-closed | 画布"运行"面板可手工填三变量试运行 |
| B2 | 知识检索节点 | 开启"元数据过滤"→ 模式=手动 → 逻辑=**或**，添加两条条件：`perm_level ≤ 变量 user_level`、`perm_users 包含 变量 user_token`；条件值切换为"引用变量"而非常量。`perm_scope` **不**配入画布（多值 in+变量行为未经证实，留给网关兜底层，见 §6.3-C2） | 试运行：高 level 能召回高密文档，低 level 召回集缩小；画布运行日志显示过滤条件生效 |
| B3 | 结束节点 / 输出变量 | 检查 `records` 输出映射保留每条记录元数据（`_source_metadata.doc_metadata`）；LLM 总结版模板确认引用字段不丢 metadata | 运行结果 JSON 中每条记录含 doc_metadata |
| B4 | 右上角"发布" | 发布新版本；确认网关所用 App API Key 仍指向该应用（同应用发布不更换 Key） | 用旧 Key 从 API 调用能命中新画布逻辑 |
| B5 | （回归入口） | 后续每次改动检索节点/变量命名后须重新发布，并复跑 M2 用例 | — |

**B 线不做的事**：不改 Dify 源码、不部署额外插件、不在画布写鉴权代码节点（身份判定统一在网关，画布只消费传入变量）。

---

### 6.3 汇合点与执行顺序

| 里程碑 | 条件 | 内容 |
|--------|------|------|
| M1 | A1.2 + A1.3 完成 | 通知 B 线开工；同时直检链路（A2）可独立推进，不等 B 线 |
| M2 | A3.1 + A3.2 完成 ∩ B1-B4 完成 | **工作流模式端到端联调**：网关带 `user_permissions` 调 `use_workflow=true`，验证预过滤 + 兜底双重生效 |
| C1 | M2 期间重点验证项 | Dify 对"检索节点条件引用变量 + `contains`"的真实行为（画布运行日志核对过滤 SQL）；不通过则降级：B2 只保留 `perm_level` 一条，正确性完全由 A3.2 兜底保证 |
| C2 | M2 期间重点验证项 | `perm_scope` 多值方案验证（`in` + 变量）；不通过则 scope 不进预过滤，仅由兜底层过滤（召回量靠 over-fetch 缓解） |
| M3 | A5.1/A5.2 全绿 + 存量回填完成 | 上线门禁：对生产知识库跑 `permissions/init` + 批量 `PUT permissions` 回填存量文档，再灰度开启 `PERMISSION_ENABLED=true` |

**推荐排期顺序**（两条线并行）：

```
A 线： A0 → A1（到 M1）→ A2（可先行交付直检）→ A3 → A4 → A5
B 线： （等待 M1）→ B0 → B1 → B2 → B3 → B4（到 M2）
联调： M2（含 C1/C2 行为验证）→ 回填存量 → M3 开关联度上线
```

### 6.4 工作量归属汇总

- **代码开发（A 线，全部在 `dify-kb-service/` 网关仓库）**：A0-A5 共 17 项，其中唯一新增文件为 `app/permission.py` 与其测试；核心改动集中在 `dify_client.py`（metadata API + retrieve 修复）、`routes/documents.py`（写入/管理）、`routes/query.py`（校验/编译/注入/兜底）。
- **Dify 工作流配置（B 线，纯画布操作）**：仅 B1-B4 四项，全部服务于工作流模式的预过滤加速；直检模式零画布改动。
- **联调与验证（A、B 共同）**：M2、C1、C2；B 线管理员在 M2 后进入维护态（B5）。
- **无需 Dify 平台二次开发**：所有能力走 Dify 现有公开 API 与画布配置。

---

## 7. 已知限制与安全注意事项

1. **粒度为文档级**：同一文档内不同段落无法设置不同权限（Dify 无 segment 元数据）。需要段落级控制时，按权限拆分为多个文档上传。
2. **`/retrieve` 不支持变量**：直检模式的条件值必须由网关拼成字面量 —— 这正是把"用户→权限 token"解析放在网关的原因。
3. **身份可信边界**：`user_permissions` 由调用方业务系统传入时等同于"业务系统担保"。生产环境应在网关增加服务鉴权（API Key / JWT 校验），或按部署约定由可信业务系统调用；网关自身不接入 IDP 时，本设计的安全边界是"防越权召回，不防业务系统伪造"。
4. **类型限制**：元数据无数组类型，多值只能存 token 串并用 `contains`（须带分隔符 `,` 防子串误匹配，如 `u:ali` 命中 `u:alice`——已用包裹式 token 规避）。
5. **NULL 语义**：未打标签文档在所有正向条件下都不命中（fail-closed 与默认策略一致）；上线前需对存量文档跑一次权限初始化回填。
6. **top_k 不补量**：过滤先于召回，权限命中不足的文档不会挤占排名 —— 符合"权限范围内排序召回"要求；兜底层剔除后可能少于 top_k，用超取缓解。
7. **改密级即改元数据**：`PUT /documents/{id}/permissions` 生效于后续检索，无需重新 embedding（doc_metadata 不参与向量，只参与预过滤 SQL），这是本方案性能上的关键优势。

## 8. 验收标准（Definition of Done）

- [ ] 上传（文件/文本）可携带权限，Dify 控制台元数据面板可见对应标签
- [ ] 不带 `user_permissions` 的查询在权限开关打开时被拒绝（403）
- [ ] 直接检索：用户 A（level 2, dept:rd）查询结果中不含 level≥3、非本部门、非白名单文档的任何片段；Rerank 与相似度排名只在可见集合内发生
- [ ] 工作流检索：同数据集同 query 的结果与直接检索一致（口径对齐），越权片段为 0
- [ ] 修改文档权限标签后，无需重建索引即影响下次检索结果
- [ ] `PERMISSION_ENABLED=false` 时所有旧接口行为与 v1.0.0 完全兼容
