# 变更日志

版本号单一来源为 `app/__init__.py` 的 `__version__`（同时用于 FastAPI 元信息、`GET /`、`GET /health`、`GET /ready`）。

## Unreleased

部署与运维文档、跨平台自动化脚本。运行时代码（`app/**`）无变更。

### 新增

- **`DEPLOYMENT.md`**：完整部署与运维手册——依赖环境（Dify / Ollama / 向量库）拓扑与端口、逐平台部署步骤、
  55 项配置详解、使用指南、权限上线、生产加固、备份升级回滚、故障排查、脚本参考。
- **`scripts/kb.py`（+ `kb.sh` / `kb.ps1` 入口）**：Linux / macOS / Windows 三端通用的部署运维脚本，
  覆盖 `check` / `init` / `key` / `venv` / `dev` / `test` / `build` / `up` / `down` / `restart` / `logs` / `ps` /
  `wait` / `smoke` / `perm-init` / `perm-backfill` / `ollama` / `dify` / `deploy`；
  自动探测 Python 解释器与 Docker Compose v1/v2，Windows 下修正控制台编码。`kb.ps1` 需保留 UTF-8 BOM。

### 修复

- `compose_run` 未把 `--env-file` 传给 Docker Compose，导致 `kb up --env-file .env.dev` 只影响脚本自身、容器仍读 `.env`。
- `kb up` / `kb deploy` 的 `--build` 恒为真（无法关闭），改为 `--build/--no-build`；
  `--no-cache`、`--pypi-official` 此前在 `up` / `deploy` 上被静默忽略，现在会先执行一次 `compose build` 再启动。
- `gateway_url` 读取的 `KB_PUBLIC_URL` 并非配置项（`app/config.py` 与 `.env.example` 均无此键），移除该回退分支。

## 1.2.0

安全与可靠性整改版本。对存量部署**有破坏性变更**，升级前先读下面两节。

### 破坏性变更（升级必读）

1. **网关鉴权默认开启**（`AUTH_ENABLED=true`）
   - 所有 `/api/v1/**` 与 `/metrics` 需要 `Authorization: Bearer <网关凭据>`，缺失/错误返回 401；
     凭据无权访问目标知识库返回 403。
   - `AUTH_ENABLED=true` 而 `GATEWAY_API_KEYS`（或 JWT 密钥）为空时，进程**拒绝启动**（`ConfigError`）。
   - 生成 Key：`python -c "import secrets;print(secrets.token_urlsafe(32))"`。
2. **失败不再返回 200**
   - 检索/上传失败统一返回 4xx/5xx + `{"detail": "..."}`，不再有 `success: false` 的 200 响应；
     按状态码判成败的客户端行为会改变（此前会误判为成功）。
   - `detail` 为固定语义文案，不再回吐 `str(e)` 与上游响应原文（原文仅进日志）。
   - 上游 401/403（被拒的是网关自身密钥）归位为 **503**（依赖不可用）而非 502，避免调用方无意义重试。
3. **探针语义拆分**：`/health` 只做存活判断（不访问 Dify），上游连通性判定移到 `/ready`（不可用返回 503）。
   仍把 `/health` 当就绪探针的编排需要改配置。
4. **暴露面收紧**：`API_DOCS_ENABLED`、`ADMIN_UI_ENABLED` 默认 `false`（`/docs`、`/admin` 路由不再存在）；
   `/metrics` 需网关凭据。
5. **上传闸门**：默认 `MAX_UPLOAD_BYTES=15MiB`、`MAX_TEXT_UPLOAD_BYTES=2MiB`、后缀白名单，
   超限 413、不支持的后缀 415。
6. **限流**：按凭据维度的固定窗口限流，默认读 120/min、写 30/min，命中返回 429（带 `Retry-After`）。
   计数为进程内，多实例部署不做全局协调。

### 新增

- **网关凭据与终端用户身份**（`app/auth.py`）：API Key 与 JWT 两种模式；API Key 模式下终端用户身份由可信上游经
  `X-End-User-Id/Level/Scopes` 透传，JWT 模式下从 claim 取。请求体自报的 `user_permissions` 不再被采信，
  仅可用于收窄（`TRUST_CLIENT_PERMISSIONS=true`）。
- **权限 fail-closed**（`app/permission.py`）：未打标签文档默认不可见；权限模式下缺可信身份返回 403；
  工作流未回传可判定记录数组时返回 503，绝不返回未校验内容。
- **打标补偿**（`app/tagging.py`）：上传路径内的标签写入重试受 `METADATA_RETRY_BUDGET_SECONDS` 预算约束，
  超限转后台补偿队列 + 熔断器；响应新增 `permissions_tagged` / `permissions_queued` / `permissions_error`。
- **可观测性**（`app/observability.py`）：`LOG_FORMAT=json` 单行结构化日志、`X-Request-ID` 全链路、
  统一访问日志中间件、`GET /metrics`（Prometheus 文本）。
- **配置 fail-fast**（`app/config.py`）：启动期校验凭据、JWT 算法（禁 `none`、HS256 密钥长度）、权限字段名冲突、
  上传上限与后缀格式、CORS 通配符混用等，并输出脱敏配置摘要。
- **知识库白名单**：`ALLOWED_DATASET_IDS` 非空时收敛可访问范围（防横向越权）。
- **工程化**：`requirements.txt` 精确锁版本；新增 `requirements-dev.txt`（ruff / mypy / pytest / pytest-timeout）
  与 `pyproject.toml`（lint、类型、pytest 配置）。
- **CI**（`.github/workflows/ci.yml`）：Python 3.11/3.12 双版本执行 `ruff check`、`ruff format --check`、`mypy`、`pytest`，
  并校验 `docker compose config -q` 与镜像构建。
- **测试**：离线用例扩充至 191 个（鉴权、错误归位、探针、权限、补偿队列与 lifespan 集成、可观测性、路由安全不变量）。

### 变更

- **DifyClient 改为进程级单例**：由 lifespan 创建、经 `app/deps.py` 注入，消除"每请求新建 `AsyncClient`"造成的连接池泛滥与句柄泄漏。
- **上游超时拆分**：连接/读/写/pool 独立配置（`DIFY_*_TIMEOUT`），并新增连接池上限。
- **镜像加固**：基础镜像固定 `python:3.12-slim-bookworm`；非 root 运行（uid/gid `10001`）；内置 `HEALTHCHECK`（打 `/health`）；
  PyPI 源改为可覆盖的 `ARG PIP_INDEX_URL`；新增 `.dockerignore`，避免 `.env`、`.git` 进入构建上下文。
- **编排收敛**：`docker-compose.yml` 移除废弃的 `version:` 字段、补齐环境变量透传（敏感项不给默认值，
  让配置错误在启动瞬间暴露）、容器内默认 `LOG_FORMAT=json`、新增 `security_opt: no-new-privileges:true` 与 `cap_drop: ALL`。

## 1.1.0 及更早

未保留变更日志。对应仓库初始提交与接口文档补充（`ec030d5`、`1825ec8`、`f196633`）：
知识库/文档/查询召回基础网关、Dify 工作流检索模板与文档权限设计方案。
