import logging
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.dify_client import DifyClient
from app.routes import documents, query
from app.models import HealthResponse

settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Dify KB Service 启动，Dify 地址: {settings.dify_base_url}")
    yield
    logger.info("Dify KB Service 关闭")


app = FastAPI(
    title="Dify 知识库网关服务",
    description="基于 Dify 的知识库 HTTP 服务，支持文件上传（自动 embedding+向量保存）和查询召回，可通过 Dify 工作流配置检索流水线；支持文档级权限标签与按用户权限召回。",
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(documents.router)
app.include_router(query.router)

# 挂载管理界面到 /admin
_static_dir = Path(__file__).parent / "static"
if _static_dir.exists():
    app.mount("/admin", StaticFiles(directory=str(_static_dir), html=True), name="admin")
    logger.info(f"管理界面已挂载到 /admin，静态目录: {_static_dir}")


@app.get("/health", response_model=HealthResponse, summary="健康检查")
async def health():
    client = DifyClient()
    connected, url = await client.health_check()
    await client.aclose()
    return HealthResponse(
        status="ok",
        dify_connected=connected,
        dify_base_url=url,
    )


@app.get("/", summary="根路径")
async def root():
    return {
        "service": "Dify KB Gateway",
        "version": "1.1.0",
        "admin_ui": "/admin",
        "docs": "/docs",
        "endpoints": {
            "upload": "POST /api/v1/documents/upload",
            "upload_text": "POST /api/v1/documents/upload-text",
            "query": "POST /api/v1/query",
            "datasets": "GET/POST /api/v1/datasets",
            "documents": "GET /api/v1/documents",
            "permissions_init": "POST /api/v1/datasets/{dataset_id}/permissions/init",
            "document_permissions": "GET/PUT /api/v1/documents/{document_id}/permissions",
            "health": "GET /health",
        },
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=True)
