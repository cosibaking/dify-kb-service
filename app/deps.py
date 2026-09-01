"""共享依赖：应用级 DifyClient 单例 + 打标补偿队列 + 鉴权/限流组合入口。

审计项 P0#4：客户端必须进程级复用，否则每个请求都会新建 httpx.AsyncClient
且无人关闭（FastAPI 对非生成器依赖没有清理时机），导致连接/文件描述符泄漏；
同时 `_metadata_field_cache` 只有随单例存活才有意义。

审计项 P1#11：打标补偿队列同样是进程级状态（有界队列 + 单个后台 worker），
随 lifespan 启停。
"""

import logging
from typing import Optional

from fastapi import Depends, FastAPI, Request

from app.auth import Principal, authenticate, enforce_rate_limit
from app.config import Settings, get_settings
from app.dify_client import DifyClient
from app.tagging import TaggingCompensator

logger = logging.getLogger(__name__)

CLIENT_STATE_KEY = "dify_client"
COMPENSATOR_STATE_KEY = "tagging_compensator"


def create_shared_client(app: FastAPI, settings: Optional[Settings] = None) -> DifyClient:
    """由 lifespan 调用：创建进程级唯一客户端并挂到 app.state。"""
    client = DifyClient(settings or get_settings())
    setattr(app.state, CLIENT_STATE_KEY, client)
    return client


def create_tagging_compensator(app: FastAPI, client: DifyClient) -> TaggingCompensator:
    """由 lifespan 调用：创建并启动打标补偿队列（需要运行中的事件循环）。"""
    compensator = TaggingCompensator(client, client.settings)
    compensator.start()
    setattr(app.state, COMPENSATOR_STATE_KEY, compensator)
    return compensator


def get_dify_client(request: Request) -> DifyClient:
    """返回进程内共享的 DifyClient（正常由 lifespan 创建，异常路径下兜底惰性创建）。"""
    client: Optional[DifyClient] = getattr(request.app.state, CLIENT_STATE_KEY, None)
    if client is None:
        client = DifyClient()
        setattr(request.app.state, CLIENT_STATE_KEY, client)
        logger.warning("DifyClient 单例缺失，已在请求路径中惰性创建（请检查 lifespan）")
    return client


def get_tagging_compensator(request: Request) -> TaggingCompensator:
    """返回进程内共享的打标补偿队列（未启动时返回仅熔断、不补偿的实例）。"""
    compensator: Optional[TaggingCompensator] = getattr(request.app.state, COMPENSATOR_STATE_KEY, None)
    if compensator is None:
        logger.warning("打标补偿队列未启动，标签写入失败将退回人工补标（请检查 lifespan）")
        compensator = TaggingCompensator(get_dify_client(request), get_settings())
    return compensator


async def close_shared_client(app: FastAPI) -> None:
    """由 lifespan 调用：停止补偿队列并释放共享客户端的连接池。"""
    compensator: Optional[TaggingCompensator] = getattr(app.state, COMPENSATOR_STATE_KEY, None)
    if compensator is not None:
        await compensator.stop()
        setattr(app.state, COMPENSATOR_STATE_KEY, None)
    client: Optional[DifyClient] = getattr(app.state, CLIENT_STATE_KEY, None)
    if client is not None:
        await client.aclose()
        setattr(app.state, CLIENT_STATE_KEY, None)


def read_principal(
    principal: Principal = Depends(authenticate),
) -> Principal:
    """读操作入口：凭据校验 + 读限流。"""
    enforce_rate_limit(principal, write=False)
    return principal


def write_principal(
    principal: Principal = Depends(authenticate),
) -> Principal:
    """写操作入口：凭据校验 + 写限流（阈值更低）。"""
    enforce_rate_limit(principal, write=True)
    return principal
