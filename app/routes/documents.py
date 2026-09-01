import json
import logging
from pathlib import Path
from typing import Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile

from app.auth import Principal, filter_datasets_for_principal, resolve_datasets
from app.config import Settings, get_settings
from app.deps import get_dify_client, get_tagging_compensator, read_principal, write_principal
from app.dify_client import DifyClient, DifyError, MetadataFieldsMissing
from app.models import (
    CreateDatasetRequest,
    DatasetResponse,
    DocumentPermissions,
    UploadResponse,
)
from app.permission import build_users_token, coerce_level, normalize_doc_metadata, parse_users_token
from app.tagging import TaggingCompensator

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["documents"])

# 分块读取粒度：足够小以尽早中断超限上传，足够大以避免逐字节循环
_UPLOAD_CHUNK = 1024 * 1024


# ===== 上传治理辅助 =====


async def _read_upload(file: UploadFile, limit: int) -> bytes:
    """分块读取并强制大小上限（超限 413），避免整文件读进内存造成 OOM/DoS。"""
    buffer = bytearray()
    while True:
        chunk = await file.read(_UPLOAD_CHUNK)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > limit:
            logger.warning("上传文件超限: name=%s limit=%d", file.filename, limit)
            raise HTTPException(status_code=413, detail=f"文件大小超过上限 {limit} 字节")
    return bytes(buffer)


def _sanitize_filename(raw: Optional[str]) -> str:
    """只取 basename，防止调用方用 `../` 或绝对路径污染下游文件名。"""
    name = (raw or "").strip().replace("\x00", "")
    return Path(name).name or "unnamed"


def _check_extension(filename: str, settings: Settings) -> None:
    """扩展名白名单（不在名单内 415）；白名单为空表示不限制。"""
    if not settings.allowed_upload_extensions:
        return
    suffix = Path(filename).suffix.lower()
    if suffix not in settings.allowed_upload_extensions:
        raise HTTPException(
            status_code=415,
            detail=f"不支持的文件类型 {suffix or '(无扩展名)'}，允许: {settings.allowed_upload_extensions}",
        )


def _check_text_size(text: str, settings: Settings) -> None:
    size = len(text.encode("utf-8"))
    if size > settings.max_text_upload_bytes:
        raise HTTPException(status_code=413, detail=f"文本大小 {size} 字节，超过上限 {settings.max_text_upload_bytes}")


# ===== 权限标签写入辅助 =====


def _parse_permissions_form(permissions: Optional[str]) -> Optional[DocumentPermissions]:
    """解析上传接口 Form 里的 permissions JSON 字符串。"""
    if permissions is None or not permissions.strip():
        return None
    try:
        data = json.loads(permissions)
        return DocumentPermissions.model_validate(data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"permissions 字段不是合法的权限 JSON: {e}") from e


def _permission_values(perms: Optional[DocumentPermissions], settings: Settings) -> dict:
    """DocumentPermissions -> Dify doc_metadata 键值（None 表示清除该字段）。"""
    users_token: Optional[str] = None
    if perms is not None and perms.users is not None:
        try:
            users_token = build_users_token(perms.users)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"users 中的用户 ID 非法: {e}") from e
    return {
        settings.permission_field_level: perms.level if perms else None,
        settings.permission_field_scope: perms.scope if perms else None,
        settings.permission_field_users: users_token,
    }


async def _tag_document(client: DifyClient, dataset_id: str, document_id: str, values: dict) -> None:
    """确保权限字段存在并写入标签；失败异常向上抛给调用方处理。"""
    await client.ensure_permission_fields(dataset_id)
    await client.update_document_metadata(dataset_id, document_id, values)


def _tagging_message(document_id: str, dataset_id: str, *, queued: bool) -> str:
    """标签写失败时回显给调用方的安全摘要（不含上游原文）。"""
    retry_hint = f"PUT /api/v1/documents/{document_id}/permissions?dataset_id={dataset_id}"
    if queued:
        return "文档已创建，权限标签写入失败，已加入网关后台补偿队列；稍后可用 " + retry_hint + " 核对结果"
    return "文档已创建，权限标签写入失败且后台补偿不可用，请立即重试 " + retry_hint


async def _tag_document_best_effort(
    client: DifyClient,
    compensator: TaggingCompensator,
    dataset_id: str,
    document_id: str,
    values: dict,
) -> Tuple[bool, Optional[str], bool]:
    """上传接口的"部分成功"处理：文档已入库，标签写失败时不整体报 5xx。

    返回 (是否写入成功, 可回显的安全摘要, 是否已加入后台补偿队列)。
    上游原文只进日志（审计项 P1#7）；写失败的动作转后台补偿，
    不再让调用方独自承担"文档已建但未打标"的风险（审计项 P1#11）。

    熔断打开时直接跳过同步尝试：上游打标正在坏，请求路径没必要再陪它等重试预算。
    """
    if not compensator.breaker.allow():
        logger.warning("打标熔断中，文档 %s（知识库 %s）直接转后台补偿", document_id, dataset_id)
        queued = compensator.submit(dataset_id, document_id, values)
        return False, _tagging_message(document_id, dataset_id, queued=queued), queued
    try:
        await _tag_document(client, dataset_id, document_id, values)
    except (DifyError, httpx.HTTPError) as exc:
        compensator.breaker.record_failure()
        logger.exception("文档 %s（知识库 %s）权限标签写入失败: %s", document_id, dataset_id, exc)
        queued = compensator.submit(dataset_id, document_id, values)
        return False, _tagging_message(document_id, dataset_id, queued=queued), queued
    compensator.breaker.record_success()
    return True, None, False


def _enforce_upload_policy(perms: Optional[DocumentPermissions], settings: Settings) -> None:
    """权限开关打开且策略为 deny 时，禁止上传无权限标签的文档（403，见 API.md 错误码）。"""
    if perms is None and settings.permission_enabled and settings.permission_untagged_policy == "deny":
        raise HTTPException(
            status_code=403,
            detail="PERMISSION_ENABLED=true 且 PERMISSION_UNTAGGED_POLICY=deny，上传必须携带 permissions",
        )


def _default_perms_for_upload(settings: Settings) -> Optional[DocumentPermissions]:
    """default 策略下，未提供 permissions 的上传按 PERMISSION_DEFAULT_LEVEL 补默认密级。"""
    if settings.permission_enabled and settings.permission_untagged_policy == "default":
        return DocumentPermissions(level=settings.permission_default_level)
    return None


# ===== 知识库 =====


@router.post("/datasets", response_model=DatasetResponse, summary="创建知识库")
async def create_dataset(
    req: CreateDatasetRequest,
    principal: Principal = Depends(write_principal),
    client: DifyClient = Depends(get_dify_client),
):
    """创建一个空知识库，返回 dataset_id 用于后续上传文档。

    上游异常由 app.main 的全局异常处理器归位为 502/503，不在此处翻译。
    """
    result = await client.create_dataset(req.name, req.description or "")
    return DatasetResponse(
        id=result.get("id", ""),
        name=result.get("name", req.name),
        description=result.get("description", ""),
    )


@router.get("/datasets", summary="列出知识库")
async def list_datasets(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    keyword: str = "",
    principal: Principal = Depends(read_principal),
    client: DifyClient = Depends(get_dify_client),
):
    """列出知识库；配置 ALLOWED_DATASET_IDS 或凭据带 datasets 时结果收敛到授权范围。"""
    result = await client.list_datasets(page, limit, keyword)
    # 审计项 P0#2：上游默认返回整个 Dify 租户的知识库，必须按授权范围裁剪
    if isinstance(result, dict) and isinstance(result.get("data"), list):
        result["data"] = filter_datasets_for_principal(result["data"], principal, get_settings())
    return result


# ===== 文档上传 =====


@router.post("/documents/upload", response_model=UploadResponse, summary="上传文件并完成embedding+向量保存")
async def upload_document(
    file: UploadFile = File(..., description="支持 PDF/Word/Excel/PPT/TXT/Markdown/HTML 等"),
    dataset_id: Optional[str] = Form(None, description="知识库ID，不传用默认"),
    indexing_technique: str = Form("high_quality", description="索引方式: high_quality(高质量)/economy(经济)"),
    max_tokens: int = Form(500, description="分段最大token数"),
    separator: str = Form("\n", description="分段分隔符"),
    permissions: Optional[str] = Form(
        None, description='权限标签 JSON 字符串，如 {"level":2,"scope":"dept:rd","users":["alice"]}'
    ),
    principal: Principal = Depends(write_principal),
    client: DifyClient = Depends(get_dify_client),
    compensator: TaggingCompensator = Depends(get_tagging_compensator),
):
    """
    上传文件到 Dify 知识库，Dify 自动完成：
    文件解析 → 文本清洗 → 智能分段 → Embedding 向量化 → 写入向量库

    可选携带 permissions 权限标签（写入文档元数据，即时生效于后续检索）。
    文件大小受 MAX_UPLOAD_BYTES 限制（超限 413），类型受 ALLOWED_UPLOAD_EXTENSIONS 限制（415）。
    上传后可用响应中的 batch 通过 /api/v1/documents/{batch}/status 查询索引进度。
    标签写失败时返回 200 + permissions_tagged=false，并由网关后台补偿重放。
    """
    settings = get_settings()
    perms = _parse_permissions_form(permissions)
    _enforce_upload_policy(perms, settings)
    target_dataset = resolve_datasets(principal, dataset_id, settings)

    filename = _sanitize_filename(file.filename)
    _check_extension(filename, settings)
    content = await _read_upload(file, settings.max_upload_bytes)
    if not content:
        raise HTTPException(status_code=400, detail="文件内容为空")

    perms = perms or _default_perms_for_upload(settings)
    # 先算好标签值：users 等非法输入在建档前就拒绝，避免留下"已建未标"的文档
    values = _permission_values(perms, settings)

    process_rule = {
        "rules": {
            "pre_processing_rules": [
                {"id": "remove_extra_spaces", "enabled": True},
                {"id": "remove_urls_emails", "enabled": True},
            ],
            "segmentation": {
                "separator": separator,
                "max_tokens": max_tokens,
            },
        },
        "mode": "custom",
    }

    result = await client.create_document_by_file(
        dataset_id=target_dataset,
        file_name=filename,
        file_content=content,
        indexing_technique=indexing_technique,
        process_rule=process_rule,
    )
    document = result.get("document", {})
    document_id = document.get("id")

    tagged, permissions_error, permissions_queued = True, None, False
    if values and document_id:
        tagged, permissions_error, permissions_queued = await _tag_document_best_effort(
            client, compensator, target_dataset, document_id, values
        )

    return UploadResponse(
        document_id=document_id,
        batch=result.get("batch"),
        dataset_id=target_dataset,
        name=document.get("name", filename),
        indexing_status=document.get("indexing_status", "waiting"),
        permissions=perms,
        permissions_tagged=tagged,
        permissions_error=permissions_error,
        permissions_queued=permissions_queued,
    )


@router.post("/documents/upload-text", response_model=UploadResponse, summary="上传纯文本并完成embedding+向量保存")
async def upload_text(
    name: str = Form(...),
    text: str = Form(...),
    dataset_id: Optional[str] = Form(None),
    permissions: Optional[str] = Form(
        None, description='权限标签 JSON 字符串，如 {"level":2,"scope":"dept:rd","users":["alice"]}'
    ),
    principal: Principal = Depends(write_principal),
    client: DifyClient = Depends(get_dify_client),
    compensator: TaggingCompensator = Depends(get_tagging_compensator),
):
    """直接上传文本内容，适合结构化数据或接口推送的文本；可选携带 permissions 权限标签。

    文本大小受 MAX_TEXT_UPLOAD_BYTES 限制（超限 413）。
    标签写失败时返回 200 + permissions_tagged=false，并由网关后台补偿重放。
    """
    settings = get_settings()
    perms = _parse_permissions_form(permissions)
    _enforce_upload_policy(perms, settings)
    _check_text_size(text, settings)
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    safe_name = _sanitize_filename(name)
    perms = perms or _default_perms_for_upload(settings)
    values = _permission_values(perms, settings)

    result = await client.create_document_by_text(target_dataset, safe_name, text)
    document = result.get("document", {})
    document_id = document.get("id")

    tagged, permissions_error, permissions_queued = True, None, False
    if values and document_id:
        tagged, permissions_error, permissions_queued = await _tag_document_best_effort(
            client, compensator, target_dataset, document_id, values
        )

    return UploadResponse(
        document_id=document_id,
        batch=result.get("batch") if isinstance(result, dict) else None,
        dataset_id=target_dataset,
        name=document.get("name", safe_name),
        indexing_status=document.get("indexing_status", "waiting"),
        permissions=perms,
        permissions_tagged=tagged,
        permissions_error=permissions_error,
        permissions_queued=permissions_queued,
    )


# ===== 文档权限管理 =====


@router.post("/datasets/{dataset_id}/permissions/init", summary="初始化知识库权限元数据字段")
async def init_permission_fields(
    dataset_id: str,
    principal: Principal = Depends(write_principal),
    client: DifyClient = Depends(get_dify_client),
):
    """幂等创建 perm_level/perm_scope/perm_users 三个元数据字段，已存在的跳过。

    工作流画布配置（WORKFLOW-CONFIG.md）的前置条件：字段存在后才能引用。
    """
    settings = get_settings()
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    # 显式初始化：绕过就绪缓存强制回源校验，确保结果反映 Dify 真实状态
    fields = await client.ensure_permission_fields(target_dataset, force=True)
    logger.info("权限元数据字段就绪 dataset=%s fields=%s", target_dataset, fields)
    return {"dataset_id": target_dataset, "fields": fields}


@router.get("/documents/{document_id}/permissions", summary="读取文档权限标签")
async def get_document_permissions(
    document_id: str,
    dataset_id: Optional[str] = Query(None),
    principal: Principal = Depends(read_principal),
    client: DifyClient = Depends(get_dify_client),
):
    """返回文档当前的权限标签；未打标返回 permissions=null。"""
    settings = get_settings()
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    detail = await client.get_document(target_dataset, document_id)

    document = detail.get("document", detail) if isinstance(detail, dict) else {}
    norm = normalize_doc_metadata(document.get("doc_metadata") if isinstance(document, dict) else None)
    level = coerce_level(norm.get(settings.permission_field_level))
    scope = norm.get(settings.permission_field_scope)
    scope = str(scope) if scope not in (None, "") else None
    users = parse_users_token(norm.get(settings.permission_field_users))

    if level is None and scope is None and not users:
        permissions = None
    else:
        permissions = DocumentPermissions(level=level, scope=scope, users=users or None)
    return {"document_id": document_id, "dataset_id": target_dataset, "permissions": permissions}


@router.put("/documents/{document_id}/permissions", summary="更新文档权限标签")
async def update_document_permissions(
    document_id: str,
    req: DocumentPermissions,
    dataset_id: Optional[str] = Query(None),
    principal: Principal = Depends(write_principal),
    client: DifyClient = Depends(get_dify_client),
):
    """覆写文档的三个权限字段。

    三个字段全部未提供时视为调用方漏传（会把文档权限整体清空、使已打标文档退回未打标），
    因此拒绝（400）；请显式传入需要保留的值，或用 null 逐项清除。
    仅更新 Dify 文档元数据，不触碰分段与向量，即时生效于后续检索，无需重建索引。
    """
    settings = get_settings()
    if req.level is None and req.scope is None and req.users is None:
        raise HTTPException(
            status_code=400,
            detail="level/scope/users 不可同时为空：整体清除权限请改用 DELETE 或显式传 null 逐项确认",
        )
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    try:
        # 显式写请求：失败按 5xx 原样回给调用方，不进补偿队列（调用方本来就在等结果）
        await _tag_document(client, target_dataset, document_id, _permission_values(req, settings))
    except MetadataFieldsMissing as e:
        # 该知识库尚未初始化权限元数据字段：属于可自救的调用前置条件，回 400 + 明确的下一步
        raise HTTPException(
            status_code=400,
            detail=(
                f"知识库 {target_dataset} 权限元数据字段缺失，"
                f"请先调用 POST /api/v1/datasets/{target_dataset}/permissions/init"
            ),
        ) from e
    logger.info(
        "文档权限标签已更新 dataset=%s document=%s credential=%s",
        target_dataset,
        document_id,
        principal.credential_label,
    )
    return {
        "document_id": document_id,
        "dataset_id": target_dataset,
        "permissions": req.model_dump(),
    }


# ===== 文档列表 / 状态 / 删除 =====


@router.get("/documents/{batch}/status", summary="查询文档索引(embedding)进度")
async def get_indexing_status(
    batch: str,
    dataset_id: Optional[str] = Query(None),
    principal: Principal = Depends(read_principal),
    client: DifyClient = Depends(get_dify_client),
):
    settings = get_settings()
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    return await client.get_document_indexing_status(target_dataset, batch)


@router.get("/documents", summary="列出知识库文档")
async def list_documents(
    dataset_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    keyword: str = "",
    principal: Principal = Depends(read_principal),
    client: DifyClient = Depends(get_dify_client),
):
    settings = get_settings()
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    return await client.list_documents(target_dataset, page, limit, keyword)


@router.delete("/documents/{document_id}", summary="删除文档")
async def delete_document(
    document_id: str,
    dataset_id: Optional[str] = Query(None),
    principal: Principal = Depends(write_principal),
    client: DifyClient = Depends(get_dify_client),
):
    settings = get_settings()
    target_dataset = resolve_datasets(principal, dataset_id, settings)
    result = await client.delete_document(target_dataset, document_id)
    logger.info(
        "文档已删除 dataset=%s document=%s credential=%s",
        target_dataset,
        document_id,
        principal.credential_label,
    )
    return {"document_id": document_id, "dataset_id": target_dataset, "data": result}
