from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any


# ===== 请求模型 =====

class CreateDatasetRequest(BaseModel):
    name: str = Field(..., description="知识库名称")
    description: Optional[str] = Field("", description="知识库描述")


class DocumentPermissions(BaseModel):
    level: Optional[int] = Field(None, ge=1, le=5, description="文档密级 1-5，数字越小越公开")
    scope: Optional[str] = Field(None, description="授权范围标签，如 dept:rd（单值）")
    users: Optional[List[str]] = Field(None, description="白名单用户 ID 列表")


class UserPermissions(BaseModel):
    user_id: str = Field(..., min_length=1, description="查询者用户 ID（不允许包含逗号与冒号）")
    level: int = Field(1, ge=1, le=5, description="查询者密级 1-5，可看到 perm_level <= level 的文档")
    scopes: List[str] = Field(default_factory=list, description="查询者所属授权范围列表，如 [dept:rd, dept:pm]")


class QueryRequest(BaseModel):
    query: str = Field(..., description="查询内容")
    dataset_id: Optional[str] = Field(None, description="知识库ID，不传用默认")
    use_workflow: bool = Field(False, description="是否通过Dify工作流检索")
    workflow_app_id: Optional[str] = Field(None, description="工作流应用ID，use_workflow=true时生效")
    workflow_inputs: Optional[Dict[str, Any]] = Field(None, description="工作流输入变量，不传默认{query: ...}")
    top_k: int = Field(5, ge=1, le=100, description="召回数量")
    score_threshold: float = Field(0.0, ge=0.0, le=1.0, description="相似度阈值")
    search_method: str = Field("hybrid_search", description="检索方式: keyword_search/semantic_search/hybrid_search")
    reranking_enable: bool = Field(True, description="是否启用Rerank")
    reranking_model: Optional[Dict[str, str]] = Field(None, description="Rerank模型配置")
    metadata_filter: Optional[Dict[str, Any]] = Field(None, description="元数据过滤条件")
    user_permissions: Optional[UserPermissions] = Field(
        None, description="查询者权限上下文，PERMISSION_ENABLED=true 时必传，缺失返回 403"
    )


class DocumentInfoRequest(BaseModel):
    dataset_id: Optional[str] = None
    keyword: Optional[str] = None
    page: int = 1
    limit: int = 20


# ===== 响应模型 =====

class UploadResponse(BaseModel):
    success: bool
    document_id: Optional[str] = None
    dataset_id: str
    name: Optional[str] = None
    indexing_status: Optional[str] = None
    error: Optional[str] = None
    permissions: Optional[DocumentPermissions] = None
    permissions_error: Optional[str] = None


class QueryRecord(BaseModel):
    content: str
    score: float
    title: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    segment_id: Optional[str] = None


class QueryResponse(BaseModel):
    success: bool
    query: str
    records: List[QueryRecord] = []
    total: int = 0
    workflow_output: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class DatasetResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = ""
    document_count: Optional[int] = 0
    word_count: Optional[int] = 0


class HealthResponse(BaseModel):
    status: str
    dify_connected: bool
    dify_base_url: str
