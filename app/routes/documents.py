import logging
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Depends, Query
from typing import Optional
from app.dify_client import DifyClient
from app.models import UploadResponse, CreateDatasetRequest, DatasetResponse, HealthResponse
from app.config import get_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["documents"])


def get_dify_client() -> DifyClient:
    return DifyClient()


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
    client: DifyClient = Depends(get_dify_client),
):
    """
    上传文件到 Dify 知识库，Dify 自动完成：
    文件解析 → 文本清洗 → 智能分段 → Embedding 向量化 → 写入向量库

    上传后可通过 /api/v1/documents/{batch}/status 查询索引进度。
    """
    settings = get_settings()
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
        batch = result.get("batch", "")
        return UploadResponse(
            success=True,
            document_id=document.get("id"),
            dataset_id=target_dataset,
            name=document.get("name", file.filename),
            indexing_status=document.get("indexing_status", "waiting"),
            error=None,
        )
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
    client: DifyClient = Depends(get_dify_client),
):
    """直接上传文本内容，适合结构化数据或接口推送的文本"""
    settings = get_settings()
    target_dataset = dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")
    try:
        result = await client.create_document_by_text(target_dataset, name, text)
        return {"success": True, "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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
