# 权限过滤工作流 — 配置方案（可执行操作手册）

> 配套文档：权限模型与总体方案见 [PERMISSION-DESIGN.md](PERMISSION-DESIGN.md)（本手册对应其中 **§6.2 B 线**）。
> 本手册是**控制台画布操作指南**：全程零代码、零 Dify 源码改动；按步骤执行即可得到"带文档权限预过滤"的知识检索工作流。

---

## 0. 前置条件（开工前逐项确认）

| # | 条件 | 如何确认 |
|---|------|----------|
| P1 | 网关权限写入链路已上线（PERMISSION-DESIGN 里程碑 M1，任务 A1.2/A1.3 完成） | 调用 `POST /api/v1/datasets/{id}/permissions/init` 返回成功 |
| P2 | 目标知识库已存在 3 个权限元数据字段：`perm_level`(number)、`perm_scope`(string)、`perm_users`(string) | Dify → 知识库 → 文档列表 → 元数据面板，可见 3 字段且类型正确 |
| P3 | 至少有 2 篇**已打权限标签**的测试文档（一篇低密级、一篇高密级） | 文档行上可见标签，如 `perm_level: 3`、`perm_users: ,u:alice,` |
| P4 | 具备该 Dify 工作空间的应用编辑/发布权限 | 能打开工作室并保存应用 |

> P2/P3 未满足时**不要继续**——B 线配置依赖字段已存在；未打标文档在过滤下必然不可见（fail-closed），先造好测试数据。

## 1. 工作流总体设计

配置完成后的画布形态（两个版本共用同一套权限变量与过滤规则）：

```
版本一：基础检索版（对应 dify-workflow-template.yaml）
  开始(query, user_level, user_token, user_id)
    → 知识检索（选知识库 + 手动元数据过滤：perm_level ≤ 变量 OR perm_users 包含 变量）
    → 结束(输出 result ← 知识检索/result)

版本二：检索+LLM总结版（对应 dify-workflow-with-llm.yaml）
  开始(同上) → 知识检索(同上) → LLM整理 → 结束(输出 answer, result)
```

### 变量契约（网关联调后自动注入，画布只消费）

| 开始节点变量 | 类型 | 必填 | 默认值 | 网关注入值 | 用途 |
|--------------|------|------|--------|------------|------|
| `query` | 短文本 | 是 | — | 用户查询串 | 检索输入（原有） |
| `user_level` | **数字** | 是 | `1` | `user_permissions.level`（数字） | `perm_level ≤ user_level` 预过滤 |
| `user_token` | 短文本 | 是 | `,u:,` | `,u:<user_id>,`（包裹式 token） | `perm_users contains user_token` 预过滤 |
| `user_id` | 短文本 | 是 | `unknown` | `user_permissions.user_id` | 审计/日志用，画布不参与过滤 |

设计要点：

- **默认值 = 最低权限**：即使网关漏传变量，工作流"运行"或异常调用也召回最少内容（fail-closed）。
- **`perm_scope` 故意不配入画布**：多部门 scopes 的"数组 in + 变量"组合行为未经 Dify 验证（见 PERMISSION-DESIGN §6.3-C2），由网关兜底过滤层负责，画布不做不确定的事。
- 网关调用工作流时 `user` 参数传真实 `user_id`，工作流运行日志可与业务系统对账。

---

## 2. 操作步骤

### 步骤一：准备应用（二选一）

- **新建**：工作室 → 创建应用 → Workflow → 名称建议 `KB-Retrieval-Pipeline-Perm`。
- **基于模板**：创建应用 → **导入 DSL** → 选择本仓库 `dify-workflow-template.yaml`（或 `-with-llm` 版）。
  - 若模板尚未按附录 A 更新（A4.1 未完成），导入后按本手册步骤二、三手工补齐——**这正是首次人工配置**。
  - 若模板已含权限配置（附录 A 已实施），步骤二/三仅作核对，跳过即可。

> 已上线的应用**不需要新建**：直接在原画布上增加变量与过滤条件，重新发布即可；App API Key 不变。

### 步骤二：开始节点 —— 添加 3 个权限变量

1. 点击画布上的「开始」节点。
2. 在「变量」区依次点「添加」，按下表填写（`query` 已存在，不动）：

| 序号 | 参数名 | 类型 | 必填 | 最大值/长度 | 默认值 |
|------|--------|------|------|-------------|--------|
| 1 | `user_level` | 数字 Number | ✅ | — | `1` |
| 2 | `user_token` | 短文本 String | ✅ | 48 | `,u:,` |
| 3 | `user_id` | 短文本 String | ✅ | 48 | `unknown` |

⚠️ `user_level` 必须选「数字」类型——`≤` 比较依赖数字语义；网关侧会保证注入 JSON 数字而非字符串。

### 步骤三：知识检索节点 —— 开启手动元数据过滤

1. 点击「知识检索」节点。
2. **知识库**：勾选目标知识库（可多选；导入的模板在此处必须重选，`dataset_ids` 跨环境会失效）。
3. **查询变量**：确认已引用 `开始 / query`。
4. 检索设置按需配置（多路召回、TopK、Rerank 模型等）——建议 TopK 适当放大（如 10~15），弥补网关兜底剔除的余量。
5. 找到「**元数据过滤**」下拉，选择「**手动**」。
6. 添加两条条件，**条件间逻辑选「或」**：

| # | 字段 | 运算符 | 值 |
|---|------|--------|-----|
| 1 | `perm_level` | `≤`（小于等于） | **引用变量** `开始 / user_level`（点输入框旁的 `{x}` 变量按钮选择，不要手敲常量） |
| 2 | `perm_users` | `包含 (contains)` | **引用变量** `开始 / user_token` |

预期语义：`perm_level ≤ 用户密级` **或** `perm_users 含该用户 token` 的文档进入召回候选；其余文档在向量召回/Rerank **之前**被排除——即"权限范围内排序召回"。

3️⃣ 常见配错自查：
- 逻辑选成了「与」→ 白名单用户将召回不到高密文档，必须为「或」；
- 值写成了常量 → 变量改了不生效，必须用变量引用；
- 字段下拉里找不到 `perm_level` → 回到前置条件 P2，字段尚未创建。

### 步骤四：（仅版本二）LLM 节点

无需改动。现有提示词引用 `{{#knowledge-retrieval.result#}}`，过滤发生在检索节点内部，LLM 天然只看到权限范围内的片段。

### 步骤五：结束节点 —— 输出必须带上检索结果 `result`

1. 知识检索节点的输出变量**只有 `result`**（类型 `array[object]`，每条片段携带
   `metadata.doc_metadata`）；画布上找不到 `records` 输出是正常的。
2. 确认结束节点有一个输出变量引用 `知识检索 / result`，变量名用 `result` 或 `records` 均可
   （网关按 `records → retrieval_result → result` 顺序探测）。
   - **这是网关兜底过滤的数据通道**：每条需携带 `metadata.doc_metadata`，网关据此复验。
     删掉该输出 = 兜底层失明，禁止。
3. `answer` 等其他输出维持现状。

### 步骤六：试运行验证（发布前必做）

点右上角「运行」，按下表填变量逐组执行，核对召回结果：

| 用例 | user_level | user_token | 期望 |
|------|-----------|------------|------|
| T1 低权限普通用户 | `1` | `,u:nobody,` | 仅召回 `perm_level ≤ 1` 的文档片段；高密/白名单文档 0 命中 |
| T2 中密级用户 | `3` | `,u:nobody,` | 召回范围扩大至 level≤3；对比 T1 命中数应 ≥ T1 |
| T3 白名单越级 | `1` | `,u:alice,` | level 3 且 `perm_users` 含 `,u:alice,` 的文档**可见**（OR 生效），level 5 仍不可见 |
| T4 未打标文档 | `5` | `,u:alice,` | 无任何 `perm_*` 标签的文档**不可见**（NULL 语义 fail-closed） |
| T5 漏传变量 | 不填（用默认值） | 不填 | 结果同 T1，且运行不报错 |

打开每次运行的节点详情，确认检索节点日志中过滤条件已生效（候选文档数明显小于库内总数）。

### 步骤七：发布并与网关联调

1. 右上角「**发布**」→「更新」。
2. 网关侧配置核对（`.env`，已上线应用 Key 不变）：`DIFY_APP_API_KEY`、`DEFAULT_WORKFLOW_APP_ID` 指向本应用。
3. 端到端冒烟（网关 `PERMISSION_ENABLED=true`）：

```bash
curl -X POST http://<gateway>/api/v1/query \
  -H "Content-Type: application/json" \
  -d '{
    "query": "产品发布流程",
    "use_workflow": true,
    "user_permissions": {"user_id": "alice", "level": 3, "scopes": ["dept:rd"]}
  }'
```

验收：返回 records 全部满足可见性规则；T1~T5 在网关链路复现同结果。

---

## 3. 人工操作范围界定（本手册的边界）

| 环节 | 是否人工 | 频次 |
|------|----------|------|
| 步骤二~五（变量、过滤、输出配置） | ✅ 人工（模板更新 A4.1 后降级为"核对"） | 每个工作流应用一次 |
| 步骤三第 2 点（勾选知识库） | ✅ **必须人工** | 每次导入/迁移 |
| 步骤七发布 | ✅ 人工 | 每次画布变更后 |
| 查询时传权限变量 | ❌ 网关注入（A3.1） | 每次请求自动 |
| 元数据字段创建、文档打标、权限修改 | ❌ 网关 API（A1 线） | — |
| Dify 源码/插件 | ❌ 不涉及 | — |

维护规则：**任何画布改动后必须重新发布并复跑 T1~T5**；变量重命名会破坏网关注入契约，禁止改 `user_level` / `user_token` 的名称。

---

## 附录 A：DSL 字段级写法（供 A4.1 模板维护 / 导出比对）

开始节点 `variables` 追加：

```yaml
- variable: user_level
  label: user_level
  type: number          # 数字类型
  required: true
  default: "1"
- variable: user_token
  label: user_token
  type: text-input
  required: true
  max_length: 48
  default: ",u:,"
- variable: user_id
  label: user_id
  type: text-input
  required: true
  max_length: 48
  default: "unknown"
```

知识检索节点 `data` 追加（与 `retrieval_config` 同级）：

```yaml
metadata_filtering_mode: manual
metadata_filtering_conditions:
  logical_operator: or
  conditions:
    - name: perm_level
      comparison_operator: "≤"
      value: "{{#start.user_level#}}"
    - name: perm_users
      comparison_operator: contains
      value: "{{#start.user_token#}}"
```

> ⚠️ 生成模板的推荐流程：**先在画布按本手册步骤二/三手工配好 → 导出 DSL → 以导出结果为蓝本回填模板**，而不是照抄本附录手写（Dify 各版本 DSL 字段有差异，导出即合法）。

## 附录 B：画布安全红线

1. 不在画布添加"用代码节点判断权限"的逻辑——身份判定唯一可信点在网关，画布只是召回加速器。
2. 不把 `user_level` 等变量透传到 LLM 提示词（避免泄露权限信息给模型输出）。
3. 结束节点不得移除引用 `知识检索/result` 的输出（兜底过滤依赖；知识检索节点没有 `records` 输出，变量名就是 `result`）。

## 附录 C：本机环境快速配置单（2026-08-31 实测值，照抄即可）

> 本附录是正文步骤在你当前这套环境（宿主机 Windows + Docker 部署的 Dify）下的**实例化版本**，
> 前置条件 P1~P4 已全部实测通过，可直接从"C1 创建应用"开始。

### C0. 环境事实速查

| 项 | 值 |
|----|----|
| Dify 控制台 | `http://localhost`（nginx :80） |
| 知识库 | "Dify知识库Agent本地导出+服务器纯后端部署全套最终版文档"，ID `d19a17d3-a20c-440c-8a77-7422db7f4949` |
| 权限元数据字段（已由网关 init 创建） | `perm_level`(number) ID `8dff2db7-f70c-4273-85fd-ef133c65a0a0`；`perm_scope`(string) ID `f5af35e4-8552-4343-a405-b33f573b4b4b`；`perm_users`(string) ID `cee6204a-bf11-4373-8816-06e75f9517aa` |
| 已打标测试文档 | `perm-test-low`：level=2 / scope=internal / users=alice,bob；`perm-test-high`：level=4 / scope=secret / users=dave |
| 未打标老文档 | 库内原有部署文档（用于验证 fail-closed 不可见） |
| 网关容器 | `http://localhost:8000`（2026-08-31 已重建为带权限逻辑的新代码） |
| 检索配置 | hybrid_search + bge-m3 向量 + qwen3-reranker 重排（知识库默认） |

### C1. 创建应用

浏览器打开 `http://localhost` → 登录 → **工作室 → 创建空白应用 → Workflow** →
名称填 `KB-Retrieval-Pipeline-Perm` → 创建。

### C2. 开始节点变量（原有的 `query` 不动，添加以下 3 个）

| 参数名 | 类型 | 必填 | 长度/默认值 |
|--------|------|------|-------------|
| `user_level` | 数字 Number | ✅ | 默认 `1` |
| `user_token` | 短文本 | ✅ | 最长 48，默认 `,u:,` |
| `user_id` | 短文本 | ✅ | 最长 48，默认 `unknown` |

### C3. 知识检索节点

1. **知识库**：勾选 "Dify知识库Agent本地导出+服务器纯后端部署全套最终版文档"。
2. **查询变量**：引用 `开始 / query`。
3. 检索设置：混合检索，TopK 改为 **10**（留兜底余量），Rerank 开启（qwen3-reranker）。
4. **元数据过滤** → 选「手动」→ 添加两条条件，逻辑选「**或**」：

| 字段 | 运算符 | 值（必须用 `{x}` 变量引用，不要手敲常量） |
|------|--------|------|
| `perm_level` | `小于等于 (≤)` | `开始 / user_level` |
| `perm_users` | `包含 (contains)` | `开始 / user_token` |

### C4. 结束节点

输出变量 `result`，引用 `知识检索 / result`（知识检索节点的输出就叫 `result`，没有 `records`）。不新增、不删除。

### C5. 试运行矩阵（点「运行」，依次 5 组；查询词统一填 `PERMTEST`）

| # | user_level | user_token | user_id | 期望 |
|---|-----------|------------|---------|------|
| T1 | 1 | `,u:nobody,` | nobody | **0 条**（老文档未打标也不可见） |
| T2 | 3 | `,u:nobody,` | nobody | 仅 `perm-test-low`（level 2≤3） |
| T3 | 1 | `,u:alice,` | alice | 仅 `perm-test-low`（白名单命中；`perm-test-high` 不可见） |
| T4 | 5 | `,u:dave,` | dave | `perm-test-high` + `perm-test-low`；**老部署文档仍不可见** |
| T5 | 清空三格（自动用默认值） | | | 同 T1，运行不报错 |

### C6. 发布并回填网关

1. 右上角 **发布 → 更新**。
2. 左侧「**访问 API**」页：复制 **API Key**（`app-xxx`）；浏览器地址栏 `/app/<这个ID>/workflow` 里的 ID 即 **APP ID**。
3. 编辑 `h:\dify\dify-kb-service\.env`：
   ```
   DIFY_APP_API_KEY=app-你复制的key
   DEFAULT_WORKFLOW_APP_ID=你复制的APP_ID
   PERMISSION_ENABLED=true
   ```
4. 在 `h:\dify\dify-kb-service` 执行 `docker compose up -d`（env 变更会自动重建容器）。
5. 端到端冒烟（PowerShell）：
   ```powershell
   Invoke-RestMethod -Uri http://localhost:8000/api/v1/query -Method Post -ContentType 'application/json' -Body (@{
     query = "PERMTEST"; use_workflow = $true
     user_permissions = @{ user_id = "dave"; level = 5; scopes = @("secret") }
   } | ConvertTo-Json -Depth 5)
   ```
   验收：`records` 只含 perm-test-high / perm-test-low；换成 `level=1, user_id=nobody` 应返回空。
