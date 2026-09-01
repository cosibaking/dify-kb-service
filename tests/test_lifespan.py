"""生产 lifespan 集成用例（`TestClient(app)` 上下文形式，真正跑启停）。

其余测试文件大多用 `dependency_overrides` 绕开 lifespan；本文件专门验证"真正跑起来的那条路"：
- 启动时创建进程级共享客户端与**已启动**的补偿 worker，关闭时成对释放，不留悬挂任务；
- 上传打标失败后，运行中的 worker 自行重放，调用方不需要再发一次请求；
- /ready 复用客户端的探测缓存，高频探测不会放大 Dify 压力；
- 重复执行关闭逻辑（信号处理 + lifespan 双重触发）必须无害。

调用示例要点：只有 `with TestClient(app) as client:` 才会触发 lifespan，
裸 `TestClient(app)` 直接发请求等于在"未启动"的降级态上跑。
"""

import asyncio
import time

import httpx
from fastapi.testclient import TestClient

from app.config import get_settings
from app.deps import CLIENT_STATE_KEY, COMPENSATOR_STATE_KEY, close_shared_client, get_dify_client
from app.dify_client import DifyClient, UpstreamTaggingFailed
from app.main import app
from app.tagging import TaggingCompensator

UPLOAD_DOC = {"document": {"id": "doc-1", "name": "a.txt"}, "batch": "b-1"}


def _run(coro):
    """在没有 pytest-asyncio 的情况下同步驱动协程。"""
    return asyncio.run(coro)


def _state(key):
    return getattr(app.state, key, None)


def _wait_for(predicate, timeout=5.0):
    """轮询等待后台 worker 推进（worker 跑在 TestClient 的事件循环线程里）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("后台补偿未在预期时间内完成")


def _override_client(client):
    """替换路由依赖拿到的 DifyClient（lifespan 建的是真实客户端，不发请求故可保留）。"""
    app.dependency_overrides[get_dify_client] = lambda: client


def _upload(client):
    """最小可用的上传请求；鉴权头由 `TestClient(headers=auth_headers())` 统一带上。"""
    return client.post(
        "/api/v1/documents/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data={"dataset_id": "ds-1", "permissions": '{"level":2}'},
    )


# ===== 启动/关闭成对释放 =====


def test_lifespan_creates_and_releases_shared_resources():
    """一个用例锁死启停契约：进入 with 后资源齐备，退出后进程级状态全部归零。"""
    with TestClient(app) as client:
        shared = _state(CLIENT_STATE_KEY)
        compensator = _state(COMPENSATOR_STATE_KEY)
        assert isinstance(shared, DifyClient)
        assert isinstance(compensator, TaggingCompensator)
        # 队列必须真的起了 worker，否则 submit 只会静默退回人工补标
        assert compensator._task is not None  # noqa: SLF001
        assert client.get("/health").status_code == 200

    # 关闭段必须把进程级状态清干净，并真正释放连接池（否则热重启会累积泄漏）
    assert _state(CLIENT_STATE_KEY) is None
    assert _state(COMPENSATOR_STATE_KEY) is None
    assert shared._client.is_closed is True  # noqa: SLF001
    assert compensator._task is None  # noqa: SLF001
    assert compensator._queue is None  # noqa: SLF001


def test_close_shared_client_is_safe_without_startup():
    """没跑过 lifespan 时重复关闭不得抛异常（生产关闭路径可能被触发两次）。"""
    _run(close_shared_client(app))
    with TestClient(app):
        pass
    _run(close_shared_client(app))
    assert _state(CLIENT_STATE_KEY) is None
    assert _state(COMPENSATOR_STATE_KEY) is None


def test_lifespan_reports_started_queue_through_metrics(auth_headers):
    """指标端点必须能区分"队列已启动"与"没跑 lifespan 的降级态"。"""
    with TestClient(app, headers=auth_headers()) as client:
        body = client.get("/metrics").text
    assert "kb_tagging_queue_enabled 1" in body
    assert "kb_tagging_breaker_open 0" in body


# ===== 生产路径：失败打标由运行中的 worker 自行补偿 =====


def test_running_compensator_drains_failed_upload(auth_headers, fake_client_cls):
    """端到端的补偿语义：响应里回 `permissions_queued=true`，worker 自行重放到成功。

    调用方只需遵守一条规则 —— 看到 `permissions_queued` 就别自己重试，
    网关已在后台按退避策略补标（`retry_budget_seconds=0` 是后台重放的标识）。
    """
    fake = fake_client_cls(
        create_document_by_file=UPLOAD_DOC,
        update_document_metadata=UpstreamTaggingFailed(),
    )
    _override_client(fake)
    try:
        with TestClient(app, headers=auth_headers()) as client:
            compensator = _state(COMPENSATOR_STATE_KEY)
            # lifespan 用真实客户端建了 worker，这里换成替身以便观察重放行为
            compensator._client = fake  # noqa: SLF001
            body = _upload(client).json()
            assert body["permissions_tagged"] is False
            assert body["permissions_queued"] is True
            # 请求结束时任务已交接给后台：调用方拿到的是"已排队"，不是"已完成"
            assert compensator.submitted == 1

            # 模拟上游恢复：worker 自行重放，调用方无需再发请求
            fake.responses["update_document_metadata"] = {"result": "success"}
            _wait_for(lambda: compensator.succeeded == 1)
            assert compensator.pending == 0
            assert compensator.abandoned == 0
            assert compensator.submitted == 1

            background = [
                kwargs
                for kwargs in fake.calls_of("update_document_metadata")
                if kwargs.get("retry_budget_seconds") == 0
            ]
            assert background, "后台重放必须零同步重试预算（失败即退避重投）"
            assert background[0]["document_id"] == "doc-1"
            assert background[0]["values"]["perm_level"] == 2
    finally:
        app.dependency_overrides.clear()


# ===== /ready 与探测缓存的组合 =====


def test_ready_reuses_cached_probe_across_requests(auth_headers, settings_from_env):
    """跨请求共享同一个 DifyClient，`/ready` 因此能命中探测缓存（TTL 30s 内只打一次上游）。"""
    settings_from_env(HEALTH_PROBE_TTL_SECONDS="30")
    calls = {"count": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json={"data": []})

    shared = DifyClient(get_settings())
    shared._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))  # noqa: SLF001
    _override_client(shared)
    try:
        client = TestClient(app, headers=auth_headers())
        for _ in range(3):
            resp = client.get("/ready")
            assert resp.status_code == 200
            assert resp.json()["dify_connected"] is True
    finally:
        app.dependency_overrides.clear()
        _run(shared.aclose())
    assert calls["count"] == 1, "TTL 内的高频就绪探测必须命中缓存，只打一次 Dify"
