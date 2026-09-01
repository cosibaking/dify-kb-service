import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException

from app.auth import Principal, resolve_datasets, resolve_permission_context
from app.config import Settings, get_settings
from app.deps import get_dify_client, read_principal
from app.dify_client import DifyClient
from app.models import QueryRecord, QueryRequest, QueryResponse, UserPermissions
from app.permission import (
    UnsupportedFilterError,
    build_filtering_conditions,
    evaluate_metadata_filter,
    extract_doc_metadata,
    filter_records,
    to_user_token,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["query"])


# ===== 权限校验与过滤辅助 =====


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
    return min(top_k * max(settings.permission_overfetch_factor, 1), settings.permission_overfetch_max)


def _looks_like_record(item: Any) -> bool:
    return isinstance(item, dict) and any(
        key in item for key in ("segment", "content", "text", "metadata", "_source_metadata", "doc_metadata")
    )


def _find_record_list(outputs: Dict[str, Any]) -> Optional[tuple]:
    """从工作流输出里定位记录数组，返回 (key, list)；找不到返回 None。

    只认"多数元素像检索记录"的数组，避免把 answer/文本数组误判成 records。
    """
    for key in ("records", "retrieval_result", "result"):
        value = outputs.get(key)
        if isinstance(value, list) and value and all(_looks_like_record(item) for item in value):
            return key, value
    return None


def _sanitize_workflow_output(outputs: Dict[str, Any]) -> Dict[str, Any]:
    """剥离输出中的原始检索记录数组。

    审计项 P0#3：结束节点把召回原文整体回吐（workflow_output=outputs）会绕过网关兜底过滤，
    使越权文档内容直接泄漏；网关只保留非记录型的派生输出（如统计信息）。
    """
    return {key: value for key, value in outputs.items() if not _looks_like_record_list(value)}


def _looks_like_record_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(_looks_like_record(item) for item in value)


def _visible_records(
    raw_records: List[Dict[str, Any]],
    up: UserPermissions,
    settings: Settings,
    metadata_filter_local: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """网关兜底过滤（唯一权威层）：权限 + 未下发到 Dify 的自定义 metadata_filter。"""
    out = filter_records(
        raw_records,
        user_id=up.user_id,
        user_level=up.level,
        user_scopes=up.scopes,
        **_permission_kwargs(settings),
    )
    if metadata_filter_local:
        out = [r for r in out if evaluate_metadata_filter(_doc_meta(r), metadata_filter_local)]
    return out


def _doc_meta(record: Dict[str, Any]) -> Any:
    return extract_doc_metadata(record)


def _assert_metadata_channel(raw_records: List[Dict[str, Any]]) -> None:
    """工作流权限模式下校验 doc_metadata 通道是否真的把元数据带到了网关。

    工作流除记录外还会回吐派生内容（如 LLM 总结的 answer），而派生内容只能靠
    PERMISSION_ENABLED 下**唯一权威层**=网关兜底过滤来保证不越权。若全部记录都没有
    doc_metadata（常见于结束节点未输出 metadata、Dify 字段结构变更），说明权威层实际
    无法运行，此时 answer 已经建立在未校验的召回集上 —— 必须 fail-closed，而不是假装
    "过滤后为空"。
    """
    if not raw_records:
        return
    if any(_doc_meta(item) is not None for item in raw_records if isinstance(item, dict)):
        return
    logger.error("权限模式下游未回传 doc_metadata，已 fail-closed: count=%d", len(raw_records))
    raise HTTPException(
        status_code=503,
        detail=(
            "权限校验不可用（工作流检索）：召回结果未携带 doc_metadata，网关无法判定文档可见性，"
            "因此不返回任何派生内容。请检查知识库权限字段是否已初始化"
            "（POST /api/v1/datasets/{dataset_id}/permissions/init）、结束节点是否保留记录元数据，"
            "或改用 use_workflow=false 直检模式。"
        ),
    )


# ===== 记录映射 =====


def _as_dict(value: Any) -> Dict[str, Any]:
    """上游 JSON 字段兜底：不是 dict 就当空 dict（结构以 Dify 响应为准，不做硬校验）。"""
    return value if isinstance(value, dict) else {}


def _record_from_retrieve(item: Dict[str, Any]) -> QueryRecord:
    """直检 /retrieve 响应记录 -> QueryRecord（结构: record.segment.document.doc_metadata）。"""
    segment = _as_dict(item.get("segment"))
    document = _as_dict(segment.get("document"))
    return QueryRecord(
        content=segment.get("content", item.get("content", "")),
        score=item.get("score") or 0.0,
        title=document.get("name") or item.get("title"),
        metadata=item.get("metadata"),
        segment_id=segment.get("id") or item.get("segment_id"),
    )


def _record_from_workflow(item: Dict[str, Any]) -> QueryRecord:
    """工作流检索节点输出记录 -> QueryRecord（结构: item.metadata 平铺字段或顶层字段）。"""
    raw_metadata = item.get("metadata")
    metadata: Optional[Dict[str, Any]] = raw_metadata if isinstance(raw_metadata, dict) else None
    document = _as_dict((metadata or {}).get("document"))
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
    principal: Principal = Depends(read_principal),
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

    身份与权限：
    - 可信身份来自网关凭据（`Authorization`），**不再采信**请求体自报的 `user_permissions`
      （默认忽略；TRUST_CLIENT_PERMISSIONS=true 时只用于收窄）；
    - PERMISSION_ENABLED=true 时缺少终端用户身份 -> 403；
    - 召回结果先经 Dify 元数据预过滤（策略为 deny 时下发），再由网关按 doc_metadata
      兜底校验可见性（三授权并集），最后截断回 top_k；
    - 权限模式下工作流必须回传可判定的记录数组，否则 503 fail-closed（绝不返回未校验内容）；
    - 工作流模式下网关注入 user_level/user_token/user_id（覆盖调用方同名键，防伪造）。
    """
    settings = get_settings()
    up = resolve_permission_context(principal, req.user_permissions, settings)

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
                raise HTTPException(status_code=400, detail=str(e)) from e
        if req.metadata_filter:
            metadata_filter_local = req.metadata_filter
    else:
        dify_conditions = req.metadata_filter

    # ---- 模式一：通过 Dify 工作流检索（流水线可配置） ----
    if req.use_workflow:
        workflow_app_id = req.workflow_app_id or settings.default_workflow_app_id
        if not workflow_app_id:
            raise HTTPException(status_code=400, detail="use_workflow=true 但未配置 workflow_app_id")
        if up is not None and not settings.dify_app_api_key:
            # 权限预过滤依赖工作流画布内的检索节点，缺 App Key 时链路必然不完整
            raise HTTPException(status_code=503, detail="未配置 DIFY_APP_API_KEY，权限模式下的工作流检索不可用")

        inputs: Dict[str, Any] = dict(req.workflow_inputs or {"query": req.query})
        if up is not None:
            # 网关覆盖式注入，防止调用方伪造同名键（变量契约见 WORKFLOW-CONFIG.md §2）
            inputs["user_level"] = int(up.level)  # 必须是 JSON 数字，画布中做 perm_level <= user_level
            inputs["user_token"] = to_user_token(up.user_id)
            inputs["user_id"] = up.user_id

        result = await client.run_workflow(workflow_app_id, inputs, user=(up.user_id if up else "kb-service"))
        # Dify 工作流 blocking 模式返回 data.outputs
        outputs = result.get("data", {}).get("outputs", {}) or {}

        records: List[QueryRecord] = []
        found = _find_record_list(outputs)
        if up is not None and found is None:
            # 权限模式拿不到可判定的记录集合 = 无法执行权威兜底过滤，绝不回退成"原样返回"
            logger.error("工作流输出缺少可判定的记录数组，权限模式已 fail-closed: keys=%s", sorted(outputs))
            raise HTTPException(
                status_code=503,
                detail=(
                    "权限模式要求工作流结束节点输出可校验的检索记录数组"
                    "（变量名 records / retrieval_result / result），当前输出为: "
                    f"{sorted(outputs)}；请修正画布输出映射，或改用 use_workflow=false。"
                ),
            )
        if found is not None:
            _, raw_records = found
            if up is not None:
                _assert_metadata_channel(raw_records)
                try:
                    raw_records = _visible_records(raw_records, up, settings, metadata_filter_local)
                except UnsupportedFilterError as e:
                    raise HTTPException(status_code=400, detail=f"metadata_filter 无法本地求值: {e}") from e
                raw_records = raw_records[: req.top_k]
            records = [_record_from_workflow(item) for item in raw_records if isinstance(item, dict)]

        return QueryResponse(
            query=req.query,
            records=records,
            total=len(records),
            # 剥离记录数组，防止未过滤原文绕过兜底层外泄（审计项 P0#3）
            workflow_output=_sanitize_workflow_output(outputs) if outputs else None,
        )

    # ---- 模式二：直接检索知识库 ----
    target_dataset = resolve_datasets(principal, req.dataset_id, settings)

    fetch_top_k = _overfetch(req.top_k, settings) if up is not None else req.top_k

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
            raise HTTPException(status_code=400, detail=f"metadata_filter 无法本地求值: {e}") from e
        raw_records = raw_records[: req.top_k]

    records = [_record_from_retrieve(item) for item in raw_records if isinstance(item, dict)]

    return QueryResponse(
        query=req.query,
        records=records,
        total=len(records),
    )
