import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Depends
from app.dify_client import DifyClient
from app.models import QueryRequest, QueryResponse, QueryRecord, UserPermissions
from app.config import get_settings, Settings
from app.permission import (
    UnsupportedFilterError,
    build_filtering_conditions,
    evaluate_metadata_filter,
    extract_doc_metadata,
    filter_records,
    to_user_token,
    validate_user_id,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["query"])


def get_dify_client() -> DifyClient:
    return DifyClient()


# ===== 权限校验与过滤辅助 =====

def _validate_permission_context(req: QueryRequest, settings: Settings) -> None:
    """PERMISSION_ENABLED=true 时 user_permissions 必填（403），且 user_id 必须合法（400）。"""
    if not settings.permission_enabled:
        return
    if req.user_permissions is None:
        raise HTTPException(
            status_code=403,
            detail="PERMISSION_ENABLED=true，查询必须携带 user_permissions（user_id/level/scopes）",
        )
    try:
        validate_user_id(req.user_permissions.user_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _permission_kwargs(settings: Settings) -> Dict[str, Any]:
    return {
        "field_level": settings.permission_field_level,
        "field_scope": settings.permission_field_scope,
        "field_users": settings.permission_field_users,
        "untagged_policy": settings.permission_untagged_policy,
        "default_level": settings.permission_default_level,
    }


def _overfetch(top_k: int, settings: Settings) -> int:
    """兜底过滤会丢弃越权记录，向 Dify 超取候选后再截断回 top_k。"""
    return min(top_k * max(settings.permission_overfetch_factor, 1), 100)


def _visible_records(
    raw_records: List[Dict[str, Any]],
    up: UserPermissions,
    settings: Settings,
    metadata_filter_local: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """网关兜底过滤（唯一权威层）：权限 + 未下发到 Dify 的自定义 metadata_filter。"""
    out = filter_records(raw_records, user_id=up.user_id, user_level=up.level, user_scopes=up.scopes, **_permission_kwargs(settings))
    if metadata_filter_local:
        out = [r for r in out if evaluate_metadata_filter(_doc_meta(r), metadata_filter_local)]
    return out


def _doc_meta(record: Dict[str, Any]) -> Any:
    return extract_doc_metadata(record)


# ===== 记录映射 =====

def _record_from_retrieve(item: Dict[str, Any]) -> QueryRecord:
    """直检 /retrieve 响应记录 -> QueryRecord（结构: record.segment.document.doc_metadata）。"""
    segment = item.get("segment") if isinstance(item.get("segment"), dict) else {}
    document = segment.get("document") if isinstance(segment.get("document"), dict) else {}
    return QueryRecord(
        content=segment.get("content", item.get("content", "")),
        score=item.get("score") or 0.0,
        title=document.get("name") or item.get("title"),
        metadata=item.get("metadata"),
        segment_id=segment.get("id") or item.get("segment_id"),
    )


def _record_from_workflow(item: Dict[str, Any]) -> QueryRecord:
    """工作流检索节点输出记录 -> QueryRecord（结构: item.metadata 平铺字段或顶层字段）。"""
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else None
    document = (metadata or {}).get("document") if isinstance((metadata or {}).get("document"), dict) else {}
    return QueryRecord(
        content=item.get("content", item.get("text", "")),
        score=item.get("score", item.get("similarity", 0.0)) or 0.0,
        title=item.get("title") or document.get("name") or item.get("document_name"),
        metadata=metadata,
        segment_id=item.get("segment_id", item.get("id")),
    )


@router.post("/query", response_model=QueryResponse, summary="提交查询并完成召回")
async def query_knowledge_base(
    req: QueryRequest,
    client: DifyClient = Depends(get_dify_client),
):
    """
    知识库查询接口，支持两种召回模式：

    1. 直接检索（use_workflow=false）：
       直接调用 Dify 知识库检索 API，参数在请求体中指定。

    2. 工作流检索（use_workflow=true）：
       调用 Dify 工作流应用，工作流内部可自由编排检索流水线：
       知识检索节点 → Rerank → LLM 总结/改写 → 代码节点后处理 → 结束节点
       在 Dify 界面修改工作流即可改变流水线，无需改代码。

    权限（PERMISSION_ENABLED=true 时）：
    - 必须携带 user_permissions，否则 403；
    - 召回结果先经 Dify 元数据预过滤（策略为 deny 时下发），再由网关按
      doc_metadata 兜底校验可见性（三授权并集），最后截断回 top_k；
    - 工作流模式下网关注入 user_level/user_token/user_id（覆盖调用方同名键，防伪造）。
    """
    settings = get_settings()
    _validate_permission_context(req, settings)
    up = req.user_permissions

    # 自定义 metadata_filter 的下发/本地求值分工：
    # 权限预过滤占用 Dify 唯一 conditions 槽位时，metadata_filter 移到兜底层执行
    metadata_filter_local: Optional[Dict[str, Any]] = None
    dify_conditions: Optional[Dict[str, Any]] = None

    if up is not None:
        # 仅 deny 策略可下发 Dify 预过滤：NULL 比较恒为假 = 未打标不可见；
        # allow/default 策略 NULL 语义无法表达，跳过预过滤、纯靠兜底层
        if settings.permission_untagged_policy == "deny":
            try:
                dify_conditions = build_filtering_conditions(
                    up.user_id,
                    up.level,
                    up.scopes,
                    **{k: v for k, v in _permission_kwargs(settings).items() if k.startswith("field_")},
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
        if req.metadata_filter:
            metadata_filter_local = req.metadata_filter
    else:
        dify_conditions = req.metadata_filter

    # ---- 模式一：通过 Dify 工作流检索（流水线可配置） ----
    if req.use_workflow:
        workflow_app_id = req.workflow_app_id or settings.default_workflow_app_id
        if not workflow_app_id:
            raise HTTPException(status_code=400, detail="use_workflow=true 但未配置 workflow_app_id")

        inputs: Dict[str, Any] = dict(req.workflow_inputs or {"query": req.query})
        if up is not None:
            # 网关覆盖式注入，防止调用方伪造同名键（变量契约见 WORKFLOW-CONFIG.md §2）
            inputs["user_level"] = int(up.level)  # 必须是 JSON 数字，画布中做 perm_level <= user_level
            inputs["user_token"] = to_user_token(up.user_id)
            inputs["user_id"] = up.user_id

        try:
            result = await client.run_workflow(workflow_app_id, inputs, user=(up.user_id if up else "kb-service"))
            # Dify 工作流 blocking 模式返回 data.outputs
            outputs = result.get("data", {}).get("outputs", {})

            # 尝试从工作流输出中提取检索记录
            records: List[QueryRecord] = []
            raw_records = outputs.get("records") or outputs.get("retrieval_result") or outputs.get("result")
            if isinstance(raw_records, list):
                if up is not None:
                    try:
                        raw_records = _visible_records(raw_records, up, settings, metadata_filter_local)
                    except UnsupportedFilterError as e:
                        raise HTTPException(status_code=400, detail=f"metadata_filter 无法本地求值: {e}")
                    raw_records = raw_records[: req.top_k]
                for item in raw_records:
                    if isinstance(item, dict):
                        records.append(_record_from_workflow(item))

            return QueryResponse(
                success=True,
                query=req.query,
                records=records,
                total=len(records),
                workflow_output=outputs,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"工作流检索失败: {e}")
            return QueryResponse(
                success=False,
                query=req.query,
                error=str(e),
            )

    # ---- 模式二：直接检索知识库 ----
    target_dataset = req.dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")

    fetch_top_k = _overfetch(req.top_k, settings) if up is not None else req.top_k

    try:
        result = await client.retrieve(
            dataset_id=target_dataset,
            query=req.query,
            top_k=fetch_top_k,
            score_threshold=req.score_threshold,
            search_method=req.search_method,
            reranking_enable=req.reranking_enable,
            reranking_model=req.reranking_model,
            metadata_filtering_conditions=dify_conditions,
        )

        raw_records = result.get("records", [])
        if up is not None:
            try:
                raw_records = _visible_records(raw_records, up, settings, metadata_filter_local)
            except UnsupportedFilterError as e:
                raise HTTPException(status_code=400, detail=f"metadata_filter 无法本地求值: {e}")
            raw_records = raw_records[: req.top_k]

        records = [_record_from_retrieve(item) for item in raw_records if isinstance(item, dict)]

        return QueryResponse(
            success=True,
            query=req.query,
            records=records,
            total=len(records),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"检索失败: {e}")
        return QueryResponse(
            success=False,
            query=req.query,
            error=str(e),
        )
