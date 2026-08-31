import json
import logging
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Depends, Query
from typing import Optional
from app.dify_client import DifyClient, DocumentNotFound
from app.models import (
    UploadResponse,
    CreateDatasetRequest,
    DatasetResponse,
    HealthResponse,
    DocumentPermissions,
)
from app.config import get_settings, Settings
from app.permission import build_users_token, parse_users_token, coerce_level, normalize_doc_metadata

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["documents"])


def get_dify_client() -> DifyClient:
    return DifyClient()


# ===== 权限标签写入辅助 =====

def _parse_permissions_form(permissions: Optional[str]) -> Optional[DocumentPermissions]:
    """解析上传接口 Form 里的 permissions JSON 字符串。"""
    if permissions is None or not permissions.strip():
        return None
    try:
        data = json.loads(permissions)
        return DocumentPermissions.model_validate(data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"permissions 字段不是合法的权限 JSON: {e}")


def _permission_values(perms: DocumentPermissions, settings: Settings) -> dict:
    """DocumentPermissions -> Dify doc_metadata 键值（None 表示清除该字段）。"""
    users_token: Optional[str] = None
    if perms.users is not None:
        try:
            users_token = build_users_token(perms.users)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"users 中的用户 ID 非法: {e}")
    return {
        settings.permission_field_level: perms.level,
        settings.permission_field_scope: perms.scope,
        settings.permission_field_users: users_token,
    }


async def _tag_document(
    client: DifyClient,
    dataset_id: str,
    document_id: str,
    perms: Optional[DocumentPermissions],
    settings: Settings,
) -> None:
    """确保权限字段存在并写入标签；失败异常向上抛给调用方处理。"""
    await client.ensure_permission_fields(dataset_id)
    await client.update_document_metadata(dataset_id, document_id, _permission_values(perms, settings))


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


@router.post("/datasets", response_model=DatasetResponse, summary="创建知识库")
async def create_dataset(
    req: CreateDatasetRequest,
    client: DifyClient = Depends(get_dify_client),
):
    """创建一个空知识库，返回 dataset_id 用于后续上传文档"""
    try:
        result = await client.create_dataset(req.name, req.description or "")
        return DatasetResponse(
            id=result.get("id", ""),
            name=result.get("name", req.name),
            description=result.get("description", ""),
        )
    except Exception as e:
        logger.error(f"创建知识库失败: {e}")
        raise HTTPException(status_code=500, detail=f"创建知识库失败: {str(e)}")


@router.get("/datasets", summary="列出知识库")
async def list_datasets(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    keyword: str = "",
    client: DifyClient = Depends(get_dify_client),
):
    try:
        result = await client.list_datasets(page, limit, keyword)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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
    client: DifyClient = Depends(get_dify_client),
):
    """
    上传文件到 Dify 知识库，Dify 自动完成：
    文件解析 → 文本清洗 → 智能分段 → Embedding 向量化 → 写入向量库

    可选携带 permissions 权限标签（写入文档元数据，即时生效于后续检索）。
    上传后可通过 /api/v1/documents/{batch}/status 查询索引进度。
    """
    settings = get_settings()
    perms = _parse_permissions_form(permissions)
    _enforce_upload_policy(perms, settings)
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="文件内容为空")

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

    try:
        result = await client.create_document_by_file(
            dataset_id=target_dataset,
            file_name=file.filename or "unnamed",
            file_content=content,
            indexing_technique=indexing_technique,
            process_rule=process_rule,
        )
        document = result.get("document", {})
        document_id = document.get("id")
        perms = perms or _default_perms_for_upload(settings)

        permissions_error = None
        if perms is not None and document_id:
            try:
                await _tag_document(client, target_dataset, document_id, perms, settings)
            except Exception as pe:
                permissions_error = str(pe)
                logger.error(f"文档 {document_id} 权限标签写入失败: {pe}")

        return UploadResponse(
            success=permissions_error is None,
            document_id=document_id,
            dataset_id=target_dataset,
            name=document.get("name", file.filename),
            indexing_status=document.get("indexing_status", "waiting"),
            error=None,
            permissions=perms,
            permissions_error=permissions_error,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"文件上传失败: {e}")
        return UploadResponse(
            success=False,
            document_id=None,
            dataset_id=target_dataset,
            name=file.filename,
            indexing_status="error",
            error=str(e),
        )


@router.post("/documents/upload-text", summary="上传纯文本并完成embedding+向量保存")
async def upload_text(
    name: str = Form(...),
    text: str = Form(...),
    dataset_id: Optional[str] = Form(None),
    permissions: Optional[str] = Form(
        None, description='权限标签 JSON 字符串，如 {"level":2,"scope":"dept:rd","users":["alice"]}'
    ),
    client: DifyClient = Depends(get_dify_client),
):
    """直接上传文本内容，适合结构化数据或接口推送的文本；可选携带 permissions 权限标签"""
    settings = get_settings()
    perms = _parse_permissions_form(permissions)
    _enforce_upload_policy(perms, settings)
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")
    try:
        result = await client.create_document_by_text(target_dataset, name, text)
        document = result.get("document", {})
        document_id = document.get("id")
        perms = perms or _default_perms_for_upload(settings)

        permissions_error = None
        if perms is not None and document_id:
            try:
                await _tag_document(client, target_dataset, document_id, perms, settings)
            except Exception as pe:
                permissions_error = str(pe)
                logger.error(f"文档 {document_id} 权限标签写入失败: {pe}")

        return {
            "success": permissions_error is None,
            "document_id": document_id,
            "dataset_id": target_dataset,
            "permissions": perms.model_dump() if perms else None,
            "permissions_error": permissions_error,
            "data": result,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ========== 文档权限管理 ==========

@router.post("/datasets/{dataset_id}/permissions/init", summary="初始化知识库权限元数据字段")
async def init_permission_fields(
    dataset_id: str,
    client: DifyClient = Depends(get_dify_client),
):
    """幂等创建 perm_level/perm_scope/perm_users 三个元数据字段，已存在的跳过。

    工作流画布配置（WORKFLOW-CONFIG.md）的前置条件：字段存在后才能引用。
    """
    try:
        fields = await client.ensure_permission_fields(dataset_id)
        return {"success": True, "dataset_id": dataset_id, "fields": fields}
    except Exception as e:
        logger.error(f"权限字段初始化失败: {e}")
        raise HTTPException(status_code=500, detail=f"权限字段初始化失败: {str(e)}")


@router.get("/documents/{document_id}/permissions", summary="读取文档权限标签")
async def get_document_permissions(
    document_id: str,
    dataset_id: Optional[str] = Query(None),
    client: DifyClient = Depends(get_dify_client),
):
    """返回文档当前的权限标签；未打标返回 permissions=null。"""
    settings = get_settings()
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")
    try:
        detail = await client.get_document(target_dataset, document_id)
    except DocumentNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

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
    client: DifyClient = Depends(get_dify_client),
):
    """覆写文档的三个权限字段（未提供的字段置空）。

    仅更新 Dify 文档元数据，不触碰分段与向量，即时生效于后续检索，无需重建索引。
    """
    settings = get_settings()
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")
    try:
        await _tag_document(client, target_dataset, document_id, req, settings)
        return {
            "success": True,
            "document_id": document_id,
            "dataset_id": target_dataset,
            "permissions": req.model_dump(),
        }
    except DocumentNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"更新文档权限失败: {e}")
        raise HTTPException(status_code=500, detail=f"更新文档权限失败: {str(e)}")


@router.get("/documents/{batch}/status", summary="查询文档索引(embedding)进度")
async def get_indexing_status(
    batch: str,
    dataset_id: Optional[str] = Query(None),
    client: DifyClient = Depends(get_dify_client),
):
    settings = get_settings()
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id")
    try:
        result = await client.get_document_indexing_status(target_dataset, batch)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/documents", summary="列出知识库文档")
async def list_documents(
    dataset_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    keyword: str = "",
    client: DifyClient = Depends(get_dify_client),
):
    settings = get_settings()
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id")
    try:
        result = await client.list_documents(target_dataset, page, limit, keyword)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/documents/{document_id}", summary="删除文档")
async def delete_document(
    document_id: str,
    dataset_id: Optional[str] = Query(None),
    client: DifyClient = Depends(get_dify_client),
):
    settings = get_settings()
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id")
    try:
        result = await client.delete_document(target_dataset, document_id)
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
