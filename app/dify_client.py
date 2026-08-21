import httpx
import json
import logging
from typing import Optional, Dict, Any, List, Tuple
from app.config import get_settings

logger = logging.getLogger(__name__)


class DifyClient:
    """Dify API 客户端，封装知识库与工作流相关接口"""

    def __init__(self):
        self.settings = get_settings()
        self.base_url = self.settings.dify_base_url.rstrip("/")
        self.dataset_key = self.settings.dify_dataset_api_key
        self.app_key = self.settings.dify_app_api_key
        self._client = httpx.AsyncClient(timeout=120.0)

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
        metadata_filter: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        直接检索知识库（不走工作流）
        支持向量检索、关键词检索、混合检索，可选 Rerank
        """
        url = f"{self.base_url}/datasets/{dataset_id}/retrieve"

        retrieval_model = {
            "search_method": search_method,
            "reranking_enable": reranking_enable,
            "reranking_mode": "reranking_model" if reranking_enable else "weighted_score",
            "weights": None,
            "reranking_model": reranking_model or {"reranking_provider_name": "", "reranking_model_name": ""},
            "top_k": top_k,
            "score_threshold": score_threshold,
        }

        payload = {
            "query": query,
            "retrieval_model": retrieval_model,
        }
        if metadata_filter:
            payload["metadata_filter"] = metadata_filter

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
