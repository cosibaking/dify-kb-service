import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.config import get_settings
from app.deps import (
    COMPENSATOR_STATE_KEY,
    close_shared_client,
    create_shared_client,
    create_tagging_compensator,
    get_dify_client,
    read_principal,
)
from app.dify_client import DifyClient, DifyError, map_upstream_status, safe_upstream_message
from app.models import LivenessResponse, ReadinessResponse
from app.observability import (
    RequestContextMiddleware,
    brief,
    metrics,
    setup_logging,
)
from app.routes import documents, query

settings = get_settings()

# 日志必须在任何模块发出第一条日志之前完成配置（本模块导入即执行）
setup_logging(settings.log_level, settings.log_format)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 进程级共享客户端：连接池与元数据字段缓存随进程存活，关闭时统一释放
    client = create_shared_client(app, settings)
    # 打标补偿队列（审计项 P1#11）：标签写失败时移出请求路径，由后台 worker 退避重放
    create_tagging_compensator(app, client)
    logger.info("Dify KB Service 启动，生效配置（已脱敏）: %s", settings.describe())
    if not settings.auth_enabled:
        logger.warning("AUTH_ENABLED=false：网关未做凭据校验，仅限本地开发，禁止用于生产")
    if not settings.permission_enabled:
        logger.warning("PERMISSION_ENABLED=false：文档级权限过滤已关闭，召回结果不做可见性裁剪")
    try:
        yield
    finally:
        await close_shared_client(app)
        logger.info("Dify KB Service 关闭，共享客户端与补偿队列已释放")


# 文档暴露面由配置决定：默认关闭，避免生产环境泄漏完整 API 结构
app = FastAPI(
    title="Dify 知识库网关服务",
    description=(
        "基于 Dify 的知识库 HTTP 服务，支持文件上传（自动 embedding+向量保存）和查询召回，"
        "可通过 Dify 工作流配置检索流水线；支持文档级权限标签与按用户权限召回。"
    ),
    version=__version__,
    lifespan=lifespan,
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)

# CORS：仅当显式配置来源时才启用；通配来源下必须关闭凭据携带，否则浏览器会放行任意站点带 Cookie
if settings.cors_allow_origins:
    wildcard = "*" in settings.cors_allow_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins,
        allow_credentials=not wildcard,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    logger.info(
        "CORS 已启用，允许来源: %s（通配来源下 allow_credentials=%s）", settings.cors_allow_origins, not wildcard
    )

app.include_router(documents.router)
app.include_router(query.router)

# request-id 与访问日志中间件：放在最后注册（最外层执行），确保任何响应都带上 X-Request-ID
app.add_middleware(RequestContextMiddleware, routes=app.routes)


# ===== 上游错误统一归位（审计项 P1#7 / P1#8）=====
# 约定：路由内不再逐处 try/except 翻译异常，全部集中到这里，
# 保证 1) 状态码语义正确（不再 200 回吐业务失败）2) 响应体不含上游原文。


@app.exception_handler(DifyError)
async def handle_dify_error(request: Request, exc: DifyError) -> JSONResponse:
    """网关自身定义的领域异常：detail 已是可安全回显的摘要。"""
    logger.warning(
        "%s %s -> %s: %s",
        request.method,
        request.url.path,
        exc.status_code,
        exc.detail,
        extra={"evt": "handled_error", "status": exc.status_code},
    )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(httpx.HTTPStatusError)
async def handle_upstream_status(request: Request, exc: httpx.HTTPStatusError) -> JSONResponse:
    """Dify 返回 4xx/5xx：原文只进日志，对外只给归类后的状态码与固定文案。"""
    resp = exc.response
    upstream = resp.status_code if resp is not None else 0
    status = map_upstream_status(upstream)
    logger.error(
        "Dify 上游返回 %s（%s %s）-> %s: %s",
        upstream,
        request.method,
        request.url.path,
        status,
        brief(resp.text, 1000) if resp is not None else "",
        extra={"evt": "upstream_error", "upstream_status": upstream, "status": status},
    )
    return JSONResponse(status_code=status, content={"detail": safe_upstream_message(status)})


@app.exception_handler(httpx.RequestError)
async def handle_upstream_transport(request: Request, exc: httpx.RequestError) -> JSONResponse:
    """连接失败/超时：依赖不可用，503 便于上游负载均衡判定。"""
    logger.error(
        "Dify 上游不可达（%s %s）: %s",
        request.method,
        request.url.path,
        exc.__class__.__name__,
        extra={"evt": "upstream_unreachable", "status": 503},
    )
    return JSONResponse(status_code=503, content={"detail": "Dify 服务不可用或请求超时"})


# 管理界面：含知识库/文档枚举能力，默认不挂载
_static_dir = Path(__file__).parent / "static"
if settings.admin_ui_enabled and _static_dir.exists():
    app.mount("/admin", StaticFiles(directory=str(_static_dir), html=True), name="admin")
    logger.info("管理界面已挂载到 /admin，静态目录: %s", _static_dir)
elif settings.admin_ui_enabled:
    logger.warning("ADMIN_UI_ENABLED=true 但静态目录缺失，管理界面未挂载: %s", _static_dir)


@app.get("/health", response_model=LivenessResponse, summary="存活探针（liveness）")
async def health():
    """存活探针：只回答进程是否存活，**不打 Dify**。

    审计项 P1#9：依赖抖动不应让编排系统误杀健康的网关进程；
    上游连通性判定拆到 /ready。
    """
    return LivenessResponse(status="ok", version=__version__)


@app.get("/ready", response_model=ReadinessResponse, summary="就绪探针（readiness）")
async def ready(client: DifyClient = Depends(get_dify_client)):
    """就绪探针：Dify 不可用时返回 503，供负载均衡/编排系统摘流。

    结果由客户端按 HEALTH_PROBE_TTL_SECONDS 缓存，高频探测不会放大上游压力。
    """
    connected, reason = await client.probe()
    payload = ReadinessResponse(
        status="ready" if connected else "not_ready",
        dify_connected=connected,
        dify_base_url=client.base_url,
        reason=reason,
        version=__version__,
    )
    if not connected:
        return JSONResponse(status_code=503, content=payload.model_dump())
    return payload


@app.get("/metrics", summary="运行指标（Prometheus 文本格式）")
async def prometheus_metrics(
    request: Request,
    principal=Depends(read_principal),
) -> PlainTextResponse:
    """暴露请求量/耗时、错误日志数与打标补偿水位。

    与业务接口同样受网关凭据保护：指标虽不含密钥，但会反映内部路由与流量规模。
    """
    return PlainTextResponse(
        metrics.render_prometheus(_metric_gauges(request.app)),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


def _metric_gauges(app: FastAPI):
    """把进程级状态（补偿队列/熔断器）翻译成 Prometheus gauge。"""
    compensator = getattr(app.state, COMPENSATOR_STATE_KEY, None)
    gauges = [
        ("kb_error_logs_total", "ERROR 及以上级别日志条数", "counter", metrics.error_logs),
        (
            "kb_tagging_queue_enabled",
            "打标补偿队列是否已启动（1=已启动，0=退回人工补标）",
            "gauge",
            1 if compensator is not None else 0,
        ),
    ]
    if compensator is None:
        return gauges
    gauges.extend(
        [
            ("kb_tagging_submitted_total", "进入后台补偿队列的打标任务数", "counter", compensator.submitted),
            ("kb_tagging_succeeded_total", "后台补偿成功的打标任务数", "counter", compensator.succeeded),
            (
                "kb_tagging_abandoned_total",
                "超过最大尝试次数被放弃的打标任务数（需人工补标）",
                "counter",
                compensator.abandoned,
            ),
            ("kb_tagging_dropped_total", "因队列已满被丢弃的打标任务数（需人工补标）", "counter", compensator.dropped),
            ("kb_tagging_pending", "补偿队列当前待处理任务数", "gauge", compensator.pending),
            (
                "kb_tagging_breaker_open",
                "打标熔断是否处于打开状态（1=打开）",
                "gauge",
                1 if compensator.breaker.open else 0,
            ),
            (
                "kb_tagging_consecutive_failures",
                "打标连续失败计数（达到阈值即熔断）",
                "gauge",
                compensator.breaker.consecutive_failures,
            ),
        ]
    )
    return gauges


@app.get("/", summary="根路径")
async def root():
    return {
        "service": "Dify KB Gateway",
        "version": __version__,
        "admin_ui": "/admin" if settings.admin_ui_enabled else None,
        "docs": "/docs" if settings.api_docs_enabled else None,
        "endpoints": {
            "upload": "POST /api/v1/documents/upload",
            "upload_text": "POST /api/v1/documents/upload-text",
            "query": "POST /api/v1/query",
            "datasets": "GET/POST /api/v1/datasets",
            "documents": "GET /api/v1/documents",
            "permissions_init": "POST /api/v1/datasets/{dataset_id}/permissions/init",
            "document_permissions": "GET/PUT /api/v1/documents/{document_id}/permissions",
            "health": "GET /health",
            "ready": "GET /ready",
            "metrics": "GET /metrics",
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=True)
