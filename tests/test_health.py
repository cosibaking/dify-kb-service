"""/health、/ready 与 DifyClient.probe 单元测试（审计项 P1#9）。

本文件回答"编排系统该怎么探网关的健康"：
- `GET /health` 只做 liveness，绝不打上游——Dify 抖动时不能让 k8s 误杀健康的网关进程；
- `GET /ready` 做 readiness，上游不可用返回 503，响应体固定含 `dify_connected`；
- `DifyClient.probe()` 是判据来源：状态码按语义映射，结果带 TTL 缓存。

调用方只需照抄前两个用例的 URL 与期望字段；`probe_*` 用例说明"哪些上游响应算健康"，
供自行实现探测逻辑或调整 `HEALTH_PROBE_TTL_SECONDS` 时参考。
"""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.config import get_settings
from app.dify_client import DifyClient
from app.main import app


def _run(coro):
    """在没有 pytest-asyncio 的情况下同步驱动协程。"""
    return asyncio.run(coro)


def _probe_with(handler, settings=None) -> tuple:
    """返回 (DifyClient, 上游被调用次数)，上游传输层被 MockTransport 接管。"""
    client = DifyClient(settings or get_settings())
    calls = {"count": 0}

    def _inner(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return handler(request)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(_inner))
    return client, calls


@pytest.fixture
def probe_client(settings_from_env):
    """构造 httpx 传输层被 mock 接管的真实 DifyClient（探测结果缓存 5 秒）。"""
    settings_from_env(HEALTH_PROBE_TTL_SECONDS="5")

    def _build(handler):
        return _probe_with(handler)

    return _build


# ===== /health：liveness，绝不打上游 =====


def test_health_endpoint_is_liveness_only():
    """liveness 探针：进程起来就应 200，与 Dify 是否可用无关。"""
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    # liveness 不再耦合上游状态，旧字段应已移除
    assert "dify_connected" not in body
    assert "dify_base_url" not in body


# ===== /ready：readiness，按上游可用性给 200/503 =====


def test_ready_returns_200_when_dify_available(make_fake_client, fake_client_cls):
    """就绪：probe 返回 (True, ...) 时 200，body 字段即为对外契约。"""
    client = make_fake_client(fake_client_cls(probe=(True, "ok")))
    resp = client.get("/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert body["dify_connected"] is True
    assert body["version"] == __version__


def test_ready_returns_503_when_dify_unavailable(make_fake_client, fake_client_cls):
    """未就绪：503 + `reason`，且原文来自 probe 的固定文案（不含上游响应体）。"""
    client = make_fake_client(fake_client_cls(probe=(False, "Dify 拒绝了网关的服务端凭据")))
    resp = client.get("/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["dify_connected"] is False
    assert body["reason"] == "Dify 拒绝了网关的服务端凭据"


# ===== 探测判据（语义映射） =====


@pytest.mark.parametrize(
    ("status", "expected_ok"),
    [
        (200, True),
        (204, True),
        (401, False),
        (403, False),
        (404, False),
        (429, True),
        (400, True),
        (500, False),
        (502, False),
        (503, False),
    ],
)
def test_probe_maps_status_by_semantics(probe_client, status, expected_ok):
    """状态码 → 可用性映射。429/400 判为"可用"：上游可达且请求已进入业务层，属容量/参数问题。

    反过来 401/403/404 判为"不可用"：被拒的是网关持有的服务端凭据、或 `DIFY_BASE_URL`
    前缀写错，调用方无法自救，必须让编排系统知道实例不该接流量。
    """
    client, _ = probe_client(lambda request: httpx.Response(status, json={}))
    ok, reason = _run(client.probe(force=True))
    assert ok is expected_ok
    assert isinstance(reason, str)
    assert reason


def test_probe_maps_transport_error_to_unavailable(probe_client):
    """连接失败/超时统一归为不可用，原因使用固定文案。"""

    def _raise(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client, _ = probe_client(_raise)
    ok, reason = _run(client.probe(force=True))
    assert ok is False
    assert reason == "Dify 不可达或请求超时"


def test_probe_reason_does_not_leak_secret_or_key(probe_client):
    """401 时上游原文与 Bearer 凭据都不得进入对外原因（审计项 P1#7）。"""

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": "unauthorized", "message": "internal-trace-9f3a"})

    client, _ = probe_client(_handler)
    ok, reason = _run(client.probe(force=True))
    assert ok is False
    assert "internal-trace" not in reason
    assert "Bearer" not in reason
    assert "dataset-test-key" not in reason


def test_probe_uses_dataset_key_header(probe_client):
    """探测用知识库服务端密钥请求 `GET /datasets`：这是最轻的"凭据 + 通路"双验证。"""
    captured = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("Authorization")
        captured["path"] = request.url.path
        return httpx.Response(200, json={"data": []})

    client, _ = probe_client(_handler)
    _run(client.probe(force=True))
    assert captured["auth"] == "Bearer dataset-test-key"
    assert captured["path"].endswith("/datasets")


# ===== 探测缓存：高频探针不放大上游压力 =====


def test_probe_result_is_cached_within_ttl(probe_client):
    """TTL 内重复探测只打一次上游 —— 探针高频时不会放大 Dify 压力。"""
    client, calls = probe_client(lambda request: httpx.Response(200, json={}))
    _run(client.probe())
    _run(client.probe())
    _run(client.probe())
    assert calls["count"] == 1


def test_probe_force_bypasses_cache(probe_client):
    """`force=True` 忽略缓存：启动期与需要即时结论的调用方用这条。"""
    client, calls = probe_client(lambda request: httpx.Response(200, json={}))
    _run(client.probe())
    _run(client.probe(force=True))
    assert calls["count"] == 2


def test_probe_ttl_zero_disables_cache(settings_from_env):
    """`HEALTH_PROBE_TTL_SECONDS=0` 表示每次都真探测（牺牲上游压力换实时性）。"""
    settings = settings_from_env(HEALTH_PROBE_TTL_SECONDS="0")
    client, calls = _probe_with(lambda request: httpx.Response(200, json={}), settings)
    _run(client.probe())
    _run(client.probe())
    assert calls["count"] == 2
