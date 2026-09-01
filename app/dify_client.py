import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import Settings, get_settings
from app.observability import brief as _brief

logger = logging.getLogger(__name__)

# Dify 元数据接口的 redis 锁冲突特征串（原文为 "Metadata operation is running on redis"，比对时统一小写）
_LOCK_CONFLICT_MARKER = "metadata operation is running"


class DifyError(Exception):
    """Dify 调用失败的统一基类。

    detail 是**可安全回显给调用方**的摘要（不含上游响应体、不含凭据），
    status_code 是网关对外返回的 HTTP 状态；原始上游信息由 app.main 的
    异常处理器写进日志，绝不进响应体（审计项 P1#7）。
    """

    def __init__(self, detail: str, *, status_code: int = 502):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class DocumentNotFound(DifyError):
    """Dify 返回 404：文档或知识库不存在。"""

    def __init__(self, detail: str = "Dify 未找到该文档"):
        super().__init__(detail, status_code=404)


class MetadataFieldsMissing(DifyError):
    """权限元数据字段未初始化：属于服务端配置缺失，需要调用方先执行 init。"""

    def __init__(self, fields: List[str]):
        super().__init__(
            f"权限元数据字段缺失 {fields}，请先调用 POST /api/v1/datasets/{{dataset_id}}/permissions/init",
            status_code=503,
        )


class UpstreamTaggingFailed(DifyError):
    """文档已创建，但权限标签写入失败。"""

    def __init__(self):
        super().__init__("Dify 权限标签写入失败", status_code=502)


def map_upstream_status(upstream: int) -> int:
    """把 Dify 上游状态码翻译成网关对外状态码。

    - 401/403：是网关持有的服务端密钥被拒，调用方无法自救，归为 503（依赖不可用）；
    - 404：语义可直接透传；
    - 429：上游限流，透传给调用方以便退避；
    - 其余 4xx / 5xx：都是"网关替上游转发了一个失败"，归为 502 Bad Gateway；
    - 未知/非 HTTP 状态（0、1xx、3xx）：归为 503。
    """
    if upstream in (401, 403):
        return 503
    if upstream == 404:
        return 404
    if upstream == 429:
        return 429
    if 400 <= upstream < 600:
        return 502
    return 503


def safe_upstream_message(status: int) -> str:
    """对外统一文案（按**已映射**的网关状态码取，不含上游响应体）。"""
    if status == 404:
        return "Dify 未找到该资源"
    if status == 429:
        return "Dify 请求过于频繁，请稍后重试"
    if status == 503:
        return "Dify 服务不可用，请检查服务端凭据与上游状态"
    return "Dify 拒绝了本次请求"


class DifyClient:
    """Dify API 客户端，封装知识库与工作流相关接口"""

    def __init__(self, settings: Optional[Settings] = None):
        # 允许注入 Settings，保证与进程配置同源（单例下不再每请求重读环境）
        self.settings = settings or get_settings()
        self.base_url = self.settings.dify_base_url.rstrip("/")
        self.dataset_key = self.settings.dify_dataset_api_key
        self.app_key = self.settings.dify_app_api_key
        # 超时按阶段拆分：连接快速失败，读取给检索/工作流留足时间
        timeout = httpx.Timeout(
            connect=self.settings.dify_connect_timeout,
            read=self.settings.dify_read_timeout,
            write=self.settings.dify_write_timeout,
            pool=self.settings.dify_pool_timeout,
        )
        limits = httpx.Limits(
            max_connections=self.settings.dify_max_connections,
            max_keepalive_connections=self.settings.dify_max_keepalive_connections,
        )
        self._client = httpx.AsyncClient(timeout=timeout, limits=limits)
        # dataset_id -> {field_name: {"id":..., "name":..., "type":...}}
        # 仅当本对象为进程级单例时缓存才有意义（见 app/deps.py）
        self._metadata_field_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}
        # dataset_id -> 权限字段就绪判定结果：命中即跳过回源校验，避免每篇上传都打元数据接口
        self._permission_fields_ready: Dict[str, List[Dict[str, Any]]] = {}
        # 就绪探测结果缓存：(是否可用, 原因, 过期时刻 monotonic)
        self._health_cache: Optional[Tuple[bool, str, float]] = None

    def _dataset_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.dataset_key}",
        }

    def _app_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.app_key}",
            "Content-Type": "application/json",
        }

    # ========== 知识库管理 ==========

    async def create_dataset(self, name: str, description: str = "") -> Dict[str, Any]:
        """创建空知识库"""
        url = f"{self.base_url}/datasets"
        payload = {"name": name, "description": description}
        resp = await self._client.post(url, json=payload, headers=self._dataset_headers())
        resp.raise_for_status()
        return resp.json()

    async def list_datasets(self, page: int = 1, limit: int = 20, keyword: str = "") -> Dict[str, Any]:
        """列出知识库"""
        url = f"{self.base_url}/datasets"
        params: Dict[str, Any] = {"page": page, "limit": limit}
        if keyword:
            params["keyword"] = keyword
        resp = await self._client.get(url, params=params, headers=self._dataset_headers())
        resp.raise_for_status()
        return resp.json()

    async def get_dataset(self, dataset_id: str) -> Dict[str, Any]:
        """获取知识库详情"""
        url = f"{self.base_url}/datasets/{dataset_id}"
        resp = await self._client.get(url, headers=self._dataset_headers())
        resp.raise_for_status()
        return resp.json()

    # ========== 文档上传（自动 embedding + 向量保存） ==========

    async def create_document_by_file(
        self,
        dataset_id: str,
        file_name: str,
        file_content: bytes,
        indexing_technique: str = "high_quality",
        process_rule: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        通过文件创建文档，Dify 自动完成：
        1. 文件解析（PDF/Word/TXT/Markdown 等）
        2. 文本清洗与分段
        3. Embedding 向量化
        4. 写入向量数据库
        """
        url = f"{self.base_url}/datasets/{dataset_id}/document/create-by-file"

        if process_rule is None:
            process_rule = {
                "rules": {
                    "pre_processing_rules": [
                        {"id": "remove_extra_spaces", "enabled": True},
                        {"id": "remove_urls_emails", "enabled": True},
                    ],
                    "segmentation": {
                        "separator": "\n",
                        "max_tokens": 500,
                    },
                },
                "mode": "custom",
            }

        data = {
            "name": file_name,
            "indexing_technique": indexing_technique,
            "process_rule": process_rule,
        }

        files: Dict[str, Tuple[Optional[str], Any, str]] = {
            "data": (None, json.dumps(data), "application/json"),
            "file": (file_name, file_content, "application/octet-stream"),
        }

        resp = await self._client.post(url, headers=self._dataset_headers(), files=files)
        if resp.status_code >= 400:
            logger.error("Dify 按文件建档失败 %s: %s", resp.status_code, _brief(resp.text), extra={"evt": "upstream"})
        resp.raise_for_status()
        return resp.json()

    async def create_document_by_text(
        self,
        dataset_id: str,
        name: str,
        text: str,
        indexing_technique: str = "high_quality",
        process_rule: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """通过纯文本创建文档"""
        url = f"{self.base_url}/datasets/{dataset_id}/document/create-by-text"

        if process_rule is None:
            process_rule = {
                "rules": {
                    "pre_processing_rules": [
                        {"id": "remove_extra_spaces", "enabled": True},
                        {"id": "remove_urls_emails", "enabled": True},
                    ],
                    "segmentation": {"separator": "\n", "max_tokens": 500},
                },
                "mode": "custom",
            }

        payload = {
            "name": name,
            "text": text,
            "indexing_technique": indexing_technique,
            "process_rule": process_rule,
        }
        headers = {**self._dataset_headers(), "Content-Type": "application/json"}
        resp = await self._client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()

    async def get_document_indexing_status(self, dataset_id: str, batch: str) -> Dict[str, Any]:
        """查询文档索引（embedding）进度"""
        url = f"{self.base_url}/datasets/{dataset_id}/documents/{batch}/indexing-status"
        resp = await self._client.get(url, headers=self._dataset_headers())
        resp.raise_for_status()
        return resp.json()

    async def list_documents(
        self, dataset_id: str, page: int = 1, limit: int = 20, keyword: str = ""
    ) -> Dict[str, Any]:
        """列出知识库下的文档"""
        url = f"{self.base_url}/datasets/{dataset_id}/documents"
        params: Dict[str, Any] = {"page": page, "limit": limit}
        if keyword:
            params["keyword"] = keyword
        resp = await self._client.get(url, params=params, headers=self._dataset_headers())
        resp.raise_for_status()
        return resp.json()

    async def delete_document(self, dataset_id: str, document_id: str) -> Dict[str, Any]:
        """删除文档"""
        url = f"{self.base_url}/datasets/{dataset_id}/documents/{document_id}"
        resp = await self._client.delete(url, headers=self._dataset_headers())
        resp.raise_for_status()
        return resp.json()

    async def get_document(self, dataset_id: str, document_id: str) -> Dict[str, Any]:
        """获取单篇文档详情（含 doc_metadata）"""
        url = f"{self.base_url}/datasets/{dataset_id}/documents/{document_id}"
        resp = await self._client.get(url, headers=self._dataset_headers())
        if resp.status_code == 404:
            raise DocumentNotFound(f"文档不存在: {document_id}")
        resp.raise_for_status()
        return resp.json()

    # ========== 文档元数据（权限打标） ==========

    async def list_metadata_fields(self, dataset_id: str, refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """获取知识库自定义元数据字段，返回 {name: {id, name, type}}（带缓存）"""
        if not refresh and dataset_id in self._metadata_field_cache:
            return self._metadata_field_cache[dataset_id]

        url = f"{self.base_url}/datasets/{dataset_id}/metadata"
        resp = await self._client.get(url, headers=self._dataset_headers())
        resp.raise_for_status()
        data = resp.json()
        fields: Dict[str, Dict[str, Any]] = {}
        for item in data.get("doc_metadata") or []:
            if isinstance(item, dict) and item.get("name"):
                fields[str(item["name"])] = item
        self._metadata_field_cache[dataset_id] = fields
        return fields

    async def create_metadata_field(self, dataset_id: str, name: str, field_type: str) -> Dict[str, Any]:
        """创建元数据字段。field_type: string / number / time。返回 {id, name, type}"""
        url = f"{self.base_url}/datasets/{dataset_id}/metadata"
        payload = {"type": field_type, "name": name}
        headers = {**self._dataset_headers(), "Content-Type": "application/json"}
        resp = await self._client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            logger.error(
                "Dify 创建元数据字段失败 %s: %s", resp.status_code, _brief(resp.text), extra={"evt": "upstream"}
            )
        resp.raise_for_status()
        field = resp.json()
        self._metadata_field_cache.setdefault(dataset_id, {})[name] = field
        return field

    async def ensure_permission_fields(self, dataset_id: str, *, force: bool = False) -> List[Dict[str, Any]]:
        """幂等确保 3 个权限元数据字段存在。

        返回 [{"id","name","type","created"}]，created=false 表示已存在。

        就绪判定按知识库缓存：命中后上传路径不再回源，否则每篇文档都要多打
        1~N 次元数据接口（审计项 P1#11）；字段被判定缺失时由
        forget_permission_fields 作废缓存，下次自动重新校验。
        """
        if not force and dataset_id in self._permission_fields_ready:
            return self._permission_fields_ready[dataset_id]

        wanted = [
            (self.settings.permission_field_level, "number"),
            (self.settings.permission_field_scope, "string"),
            (self.settings.permission_field_users, "string"),
        ]
        existing = await self.list_metadata_fields(dataset_id, refresh=True)
        result: List[Dict[str, Any]] = []
        for name, ftype in wanted:
            if name in existing:
                result.append({"id": existing[name].get("id"), "name": name, "type": ftype, "created": False})
            else:
                field = await self.create_metadata_field(dataset_id, name, ftype)
                result.append({"id": field.get("id"), "name": name, "type": ftype, "created": True})
        self._permission_fields_ready[dataset_id] = result
        return result

    def forget_permission_fields(self, dataset_id: str) -> None:
        """作废某个知识库的字段就绪缓存与字段清单缓存（下次写入前重新校验）。"""
        self._permission_fields_ready.pop(dataset_id, None)
        self._metadata_field_cache.pop(dataset_id, None)

    async def update_document_metadata(
        self,
        dataset_id: str,
        document_id: str,
        values: Dict[str, Any],
        partial_update: bool = True,
        *,
        retry_budget_seconds: Optional[float] = None,
    ) -> None:
        """按字段名写入文档元数据（Dify 批量绑定接口的单文档封装）。

        - values: {field_name: value}，value=None 表示清除该字段
        - name -> id 解析依赖 list_metadata_fields 缓存
        - Dify 对同一文档的元数据操作有 redis 锁，锁冲突返回 500；同步重试受
          retry_budget_seconds（默认 METADATA_RETRY_BUDGET_SECONDS）**总时长**约束，
          预算用尽立即放弃并抛 UpstreamTaggingFailed，由调用方转后台补偿，
          绝不让上传请求被上游锁竞争无限拖住（审计项 P1#11）
        """
        if not values:
            return
        fields = await self.list_metadata_fields(dataset_id)
        missing = [n for n in values if n not in fields]
        if missing:
            fields = await self.list_metadata_fields(dataset_id, refresh=True)
            missing = [n for n in values if n not in fields]
        if missing:
            # 字段确实不在：作废就绪缓存，下一次调用重新校验并补建
            self.forget_permission_fields(dataset_id)
            raise MetadataFieldsMissing(missing)

        metadata_list = [{"id": fields[name]["id"], "name": name, "value": value} for name, value in values.items()]
        payload = {
            "operation_data": [
                {"document_id": document_id, "metadata_list": metadata_list, "partial_update": partial_update}
            ]
        }
        url = f"{self.base_url}/datasets/{dataset_id}/documents/metadata"
        headers = {**self._dataset_headers(), "Content-Type": "application/json"}

        budget = self.settings.metadata_retry_budget if retry_budget_seconds is None else retry_budget_seconds
        deadline = time.monotonic() + max(0.0, budget)
        last_error = ""
        attempt = 0
        while True:
            resp = await self._client.post(url, json=payload, headers=headers)
            if resp.status_code < 400:
                return
            attempt += 1
            # 上游原文只进日志，不外泄给调用方（审计项 P1#7）
            last_error = f"{resp.status_code} {_brief(resp.text)}"
            # Dify 返回的是 "Metadata operation is running on redis"，比对必须忽略大小写
            lock_conflict = resp.status_code >= 500 and _LOCK_CONFLICT_MARKER in resp.text.lower()
            if not lock_conflict:
                break
            wait = min(0.5 * (2 ** (attempt - 1)), budget)
            if time.monotonic() + wait >= deadline:
                logger.warning("Dify 元数据锁冲突，同步重试预算 %.1fs 已用尽，转后台补偿", budget)
                break
            logger.warning("Dify 元数据锁冲突，第 %d 次同步重试，等待 %.2fs", attempt, wait)
            await asyncio.sleep(wait)
        logger.error("Dify 批量绑定文档元数据失败: %s", last_error)
        raise UpstreamTaggingFailed()

    # ========== 检索召回 ==========

    async def retrieve(
        self,
        dataset_id: str,
        query: str,
        top_k: int = 5,
        score_threshold: float = 0.0,
        search_method: str = "hybrid_search",
        reranking_enable: bool = True,
        reranking_model: Optional[Dict[str, str]] = None,
        metadata_filtering_conditions: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        直接检索知识库（不走工作流）
        支持向量检索、关键词检索、混合检索，可选 Rerank

        metadata_filtering_conditions: Dify 元数据预过滤条件
        （{logical_operator, conditions:[{name, comparison_operator, value}]}），
        注入 retrieval_model.metadata_filtering_conditions，过滤先于向量召回与 Rerank。
        """
        url = f"{self.base_url}/datasets/{dataset_id}/retrieve"

        # 字段契约对齐 Dify RetrievalModel（api/services/entities/knowledge_entities）：
        # score_threshold_enabled 为必填；metadata_filtering_mode 不是其字段（服务端检测到
        # metadata_filtering_conditions 即按 manual 执行），多余的顶层键会被 pydantic 静默丢弃。
        retrieval_model = {
            "search_method": search_method,
            "reranking_enable": reranking_enable,
            "reranking_mode": "reranking_model" if reranking_enable else None,
            "weights": None,
            "reranking_model": reranking_model or {"reranking_provider_name": "", "reranking_model_name": ""},
            "top_k": top_k,
            "score_threshold": score_threshold,
            "score_threshold_enabled": bool(score_threshold),
        }
        if metadata_filtering_conditions:
            retrieval_model["metadata_filtering_conditions"] = metadata_filtering_conditions

        payload = {
            "query": query,
            "retrieval_model": retrieval_model,
        }

        headers = {**self._dataset_headers(), "Content-Type": "application/json"}
        resp = await self._client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            logger.error("Dify 检索失败 %s: %s", resp.status_code, _brief(resp.text), extra={"evt": "upstream"})
        resp.raise_for_status()
        return resp.json()

    # ========== 工作流检索（可配置流水线） ==========

    async def run_workflow(
        self,
        workflow_app_id: str,
        inputs: Dict[str, Any],
        response_mode: str = "blocking",
        user: str = "kb-service",
    ) -> Dict[str, Any]:
        """
        调用 Dify 工作流应用。
        工作流内部可自由编排：知识检索节点 → Rerank → LLM 总结/改写 → 代码节点后处理等。
        修改 Dify 工作流画布即可改变检索流水线，无需改代码。
        """
        url = f"{self.base_url}/workflows/run"
        payload = {
            "inputs": inputs,
            "response_mode": response_mode,
            "user": user,
        }
        resp = await self._client.post(url, json=payload, headers=self._app_headers())
        if resp.status_code >= 400:
            logger.error("Dify 工作流执行失败 %s: %s", resp.status_code, _brief(resp.text), extra={"evt": "upstream"})
        resp.raise_for_status()
        return resp.json()

    # ========== 健康检查 ==========

    async def probe(self, *, force: bool = False) -> Tuple[bool, str]:
        """探测 Dify 是否可正常服务，返回 (是否可用, 可安全回显的原因)。

        判据按语义而不是"没 5xx 就算好"（审计项 P1#9）：
        - 2xx：可用；
        - 401/403：被拒的是网关持有的服务端密钥，调用方无法自救 —— 判为不可用；
        - 404：`DIFY_BASE_URL` 前缀或版本不对 —— 判为不可用；
        - 429 / 其他 4xx：上游可达且请求已进入业务层，判为可用（原因里注明限流）；
        - 5xx / 连接失败 / 超时：不可用。

        结果按 `HEALTH_PROBE_TTL_SECONDS` 缓存，避免探针高频打库；原因文案固定，
        不含上游响应体。
        """
        now = time.monotonic()
        ttl = self.settings.health_probe_ttl
        if not force and self._health_cache is not None and now < self._health_cache[2]:
            return self._health_cache[0], self._health_cache[1]

        url = f"{self.base_url}/datasets"
        try:
            resp = await self._client.get(url, params={"page": 1, "limit": 1}, headers=self._dataset_headers())
        except httpx.RequestError as exc:
            logger.warning("Dify 连通性探测失败：%s", exc.__class__.__name__)
            ok, reason = False, "Dify 不可达或请求超时"
        else:
            status = resp.status_code
            if 200 <= status < 300:
                ok, reason = True, "ok"
            elif status in (401, 403):
                logger.error("Dify 凭据被拒（%s），请检查 DIFY_DATASET_API_KEY 是否有效", status)
                ok, reason = False, "Dify 拒绝了网关的服务端凭据"
            elif status == 404:
                logger.error("Dify 探测返回 404，请检查 DIFY_BASE_URL 是否为 OpenAPI 前缀（通常以 /v1 结尾）")
                ok, reason = False, "Dify API 地址不存在"
            elif status == 429:
                ok, reason = True, "Dify 可达但正在限流"
            elif status >= 500:
                ok, reason = False, f"Dify 内部错误（{status}）"
            else:
                ok, reason = True, f"Dify 可达（{status}）"
            logger.debug("Dify 连通性探测结果: %s %s", status, reason)

        self._health_cache = (ok, reason, now + ttl)
        return ok, reason

    async def aclose(self):
        await self._client.aclose()
