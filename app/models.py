from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

# ===== 请求模型 =====


class CreateDatasetRequest(BaseModel):
    name: str = Field(..., description="知识库名称")
    description: Optional[str] = Field("", description="知识库描述")


class DocumentPermissions(BaseModel):
    # 默认值显式用 default=，便于 mypy（无 pydantic 插件）正确识别可选字段
    level: Optional[int] = Field(default=None, ge=1, le=5, description="文档密级 1-5，数字越小越公开")
    scope: Optional[str] = Field(default=None, description="授权范围标签，如 dept:rd（单值）")
    users: Optional[List[str]] = Field(default=None, description="白名单用户 ID 列表")


class UserPermissions(BaseModel):
    """请求体自报的权限上下文。

    安全语义（重要）：本模型**不是可信身份来源**。默认（TRUST_CLIENT_PERMISSIONS=false）
    网关直接忽略它，改由凭据派生身份；仅在兼容期为 true 时参与裁决，且只能把可信身份
    的密级**下调**、范围取**交集**，永不放大。
    """

    user_id: str = Field(..., min_length=1, description="查询者用户 ID（不允许包含逗号与冒号）")
    level: int = Field(1, ge=1, le=5, description="自报密级 1-5，只用于收窄可信身份")
    scopes: List[str] = Field(default_factory=list, description="自报授权范围列表，只用于收窄可信身份")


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
        None,
        description=(
            "已废弃的可选项：请求体自报权限只用于收窄（需 TRUST_CLIENT_PERMISSIONS=true），可信身份来自网关凭据"
        ),
    )


# ===== 响应模型 =====


class UploadResponse(BaseModel):
    """上传成功（HTTP 200）时的响应。

    失败一律用 HTTP 状态码表达，不再回 200 + success=false。
    permissions_tagged=false 表示"文档已建、权限标签未写入"的部分成功；
    此时网关会把该打标动作放进后台补偿队列（permissions_queued=true），
    调用方仍应稍后用 PUT /documents/{id}/permissions 核对结果，不能默认它已生效。
    """

    document_id: Optional[str] = None
    batch: Optional[str] = Field(None, description="索引批次号，可用于查询 /documents/{batch}/status")
    dataset_id: str
    name: Optional[str] = None
    indexing_status: Optional[str] = None
    permissions: Optional[DocumentPermissions] = None
    permissions_tagged: bool = Field(True, description="权限标签是否写入成功")
    permissions_queued: bool = Field(
        False, description="标签写入失败后是否已交给网关后台补偿队列（true 表示稍后可能自动转好）"
    )
    permissions_error: Optional[str] = Field(None, description="标签写入失败的安全摘要（不含上游原文）")


class QueryRecord(BaseModel):
    content: str
    score: float
    title: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    segment_id: Optional[str] = None


class QueryResponse(BaseModel):
    """检索成功（HTTP 200）时的响应；未命中记录时 records 为空数组。

    检索失败不再返回 200 + success=false，改由 5xx/4xx 状态码 + detail 表达。
    """

    query: str
    records: List[QueryRecord] = []
    total: int = 0
    workflow_output: Optional[Dict[str, Any]] = None


class DatasetResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = ""
    document_count: Optional[int] = 0
    word_count: Optional[int] = 0


class LivenessResponse(BaseModel):
    """存活探针：只回答"进程还在不在"，不做任何上游调用（审计项 P1#9）。"""

    status: str
    version: str


class ReadinessResponse(BaseModel):
    """就绪探针：Dify 依赖不可用时以 HTTP 503 + 本结构返回，便于负载均衡摘流。

    `dify_connected` 沿用原字段名，管理页与既有调用方无需改名；
    `reason` 是固定文案，不含上游响应体。
    """

    status: str
    dify_connected: bool
    dify_base_url: str
    reason: str
    version: str
