import asyncio
import httpx
import json
import logging
from typing import Optional, Dict, Any, List, Tuple
from app.config import get_settings

logger = logging.getLogger(__name__)


class DocumentNotFound(Exception):
    """Dify 返回 404：文档或知识库不存在"""


class DifyClient:
    """Dify API 客户端，封装知识库与工作流相关接口"""

    def __init__(self):
        self.settings = get_settings()
        self.base_url = self.settings.dify_base_url.rstrip("/")
        self.dataset_key = self.settings.dify_dataset_api_key
        self.app_key = self.settings.dify_app_api_key
        self._client = httpx.AsyncClient(timeout=120.0)
        # dataset_id -> {field_name: {"id":..., "name":..., "type":...}}
        self._metadata_field_cache: Dict[str, Dict[str, Dict[str, Any]]] = {}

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
        params = {"page": page, "limit": limit}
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

        files = {
            "data": (None, json.dumps(data), "application/json"),
            "file": (file_name, file_content, "application/octet-stream"),
        }

        resp = await self._client.post(url, headers=self._dataset_headers(), files=files)
        if resp.status_code >= 400:
            logger.error(f"Dify create-by-file error: {resp.status_code} {resp.text}")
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
        params = {"page": page, "limit": limit}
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
            logger.error(f"Dify create metadata field error: {resp.status_code} {resp.text}")
        resp.raise_for_status()
        field = resp.json()
        self._metadata_field_cache.setdefault(dataset_id, {})[name] = field
        return field

    async def ensure_permission_fields(self, dataset_id: str) -> List[Dict[str, Any]]:
        """幂等确保 3 个权限元数据字段存在。

        返回 [{"id","name","type","created"}]，created=false 表示已存在。
        """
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
        return result

    async def update_document_metadata(
        self,
        dataset_id: str,
        document_id: str,
        values: Dict[str, Any],
        partial_update: bool = True,
        retries: int = 3,
    ) -> None:
        """按字段名写入文档元数据（Dify 批量绑定接口的单文档封装）。

        - values: {field_name: value}，value=None 表示清除该字段
        - name -> id 解析依赖 list_metadata_fields 缓存
        - Dify 对同一文档的元数据操作有 redis 锁，锁冲突返回 500，指数退避重试
        """
        if not values:
            return
        fields = await self.list_metadata_fields(dataset_id)
        missing = [n for n in values if n not in fields]
        if missing:
            fields = await self.list_metadata_fields(dataset_id, refresh=True)
            missing = [n for n in values if n not in fields]
        if missing:
            raise ValueError(f"元数据字段不存在，请先调用 permissions/init: {missing}")

        metadata_list = [
            {"id": fields[name]["id"], "name": name, "value": value}
            for name, value in values.items()
        ]
        payload = {
            "operation_data": [
                {"document_id": document_id, "metadata_list": metadata_list, "partial_update": partial_update}
            ]
        }
        url = f"{self.base_url}/datasets/{dataset_id}/documents/metadata"
        headers = {**self._dataset_headers(), "Content-Type": "application/json"}

        last_error = ""
        for attempt in range(retries):
            resp = await self._client.post(url, json=payload, headers=headers)
            if resp.status_code < 400:
                return
            last_error = f"{resp.status_code} {resp.text}"
            if resp.status_code >= 500 and "metadata operation is running" in resp.text:
                wait = 0.5 * (2**attempt)
                logger.warning(f"Dify metadata lock busy, retry {attempt + 1}/{retries} in {wait}s")
                await asyncio.sleep(wait)
                continue
            break
        logger.error(f"Dify update document metadata error: {last_error}")
        raise RuntimeError(f"更新文档元数据失败: {last_error}")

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
            logger.error(f"Dify retrieve error: {resp.status_code} {resp.text}")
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
            logger.error(f"Dify workflow run error: {resp.status_code} {resp.text}")
        resp.raise_for_status()
        return resp.json()

    # ========== 健康检查 ==========

    async def health_check(self) -> Tuple[bool, str]:
        """检查 Dify 连通性"""
        try:
            url = f"{self.base_url}/datasets"
            resp = await self._client.get(url, params={"page": 1, "limit": 1}, headers=self._dataset_headers())
            return resp.status_code < 500, self.base_url
        except Exception as e:
            logger.warning(f"Dify health check failed: {e}")
            return False, self.base_url

    async def aclose(self):
        await self._client.aclose()
