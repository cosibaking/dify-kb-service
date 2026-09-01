"""测试公共夹具。

约定：
- 在导入任何 `app.*` 模块之前把环境变量钉成一组**最小合法且默认最安全**的值，
  因为 `Settings` 在构造期做 fail-fast 校验（缺凭据即 ConfigError）；
- `settings_from_env` 允许单个用例覆盖配置并重建缓存；
- `fake_dify` 用假的 DifyClient 替换依赖注入里的进程级单例，避免真实网络调用。
"""

import asyncio
import os

# 必须在 import app 之前生效
_BASE_ENV = {
    "DIFY_BASE_URL": "http://localhost:5001/v1",
    "DIFY_DATASET_API_KEY": "dataset-test-key",
    "DIFY_APP_API_KEY": "app-test-key",
    "DEFAULT_DATASET_ID": "",
    "DEFAULT_WORKFLOW_APP_ID": "wf-test-app",
    "GATEWAY_API_KEYS": "gw-key-alpha,gw-key-beta",
    "AUTH_ENABLED": "true",
    "AUTH_MODE": "api_key",
    "JWT_SECRET": "",
    "PERMISSION_ENABLED": "true",
    "PERMISSION_UNTAGGED_POLICY": "deny",
    "TRUST_CLIENT_PERMISSIONS": "false",
    "ALLOWED_DATASET_IDS": "",
    "RATE_LIMIT_ENABLED": "false",
    "MAX_UPLOAD_BYTES": "2048",
    "MAX_TEXT_UPLOAD_BYTES": "2048",
    "ALLOWED_UPLOAD_EXTENSIONS": ".txt,.md,.pdf",
    "CORS_ALLOW_ORIGINS": "",
    "ADMIN_UI_ENABLED": "false",
    "API_DOCS_ENABLED": "false",
}
for _key, _value in _BASE_ENV.items():
    os.environ.setdefault(_key, _value)
    os.environ[_key] = _value

import pytest

from app.config import Settings, get_settings, reload_settings


@pytest.fixture(autouse=True)
def _pin_base_env():
    """每个用例前后都恢复到基准配置，防止用例间通过全局缓存互相污染。"""
    original = dict(os.environ)
    reload_settings()
    yield
    os.environ.clear()
    os.environ.update(original)
    reload_settings()


@pytest.fixture
def settings_from_env():
    """覆盖若干环境变量并返回重建后的 Settings（用例结束由 autouse 夹具复原）。"""

    def _apply(**overrides) -> Settings:
        for key, value in overrides.items():
            os.environ[key] = "" if value is None else str(value)
        return reload_settings()

    return _apply


@pytest.fixture
def auth_headers():
    """合法网关凭据 + 终端用户身份（api_key 模式由可信上游透传）。"""

    def _build(user="alice", level=None, scopes=None, key="gw-key-alpha"):
        headers = {"Authorization": f"Bearer {key}"}
        # 传空串而不是省略：TestClient 的默认头会与请求头合并，只有覆盖成空值
        # 才能表达"没有终端用户身份"（_normalize_user_id 把空串归一为 None）
        headers["X-End-User-Id"] = user or ""
        if level is not None:
            headers["X-End-User-Level"] = str(level)
        if scopes is not None:
            headers["X-End-User-Scopes"] = scopes
        return headers

    return _build


class FakeDifyClient:
    """按需返回固定响应的 DifyClient 替身，并记录调用参数。

    把某个方法对应的"响应"配置成异常实例（如 `httpx.HTTPStatusError`），
    该方法就会抛出此异常，用于验证全局异常处理器的状态码归位。
    """

    def __init__(self, **responses):
        self.responses = responses
        self.calls = []
        self.base_url = "http://dify.test/v1"

    async def _record(self, name, /, **kwargs):
        # name 声明为位置只读参数：被代理方法自身可能带同名业务参数（如 create_document_by_text 的 name）
        self.calls.append((name, kwargs))
        response = self.responses.get(name, {})
        if isinstance(response, BaseException):
            raise response
        return response

    async def aclose(self):
        return None

    async def probe(self, *, force: bool = False):
        """就绪探针替身：默认判定 Dify 可用，可用 responses["probe"]=(ok, reason) 覆盖。"""
        result = await self._record("probe", force=force)
        return result if isinstance(result, tuple) else (True, "ok")

    async def create_dataset(self, name, description=""):
        return await self._record("create_dataset", name=name, description=description)

    async def list_datasets(self, page=1, limit=20, keyword=""):
        return await self._record("list_datasets", page=page, limit=limit, keyword=keyword)

    async def retrieve(self, **kwargs):
        return await self._record("retrieve", **kwargs)

    async def run_workflow(self, app_id, inputs, user="kb-service"):
        return await self._record("run_workflow", app_id=app_id, inputs=inputs, user=user)

    async def create_document_by_file(self, **kwargs):
        return await self._record("create_document_by_file", **kwargs)

    async def create_document_by_text(self, dataset_id, name, text, **kwargs):
        return await self._record("create_document_by_text", dataset_id=dataset_id, name=name, text=text)

    async def ensure_permission_fields(self, dataset_id, **kwargs):
        # kwargs 吞掉 force=True 等新增可选参数，避免真客户端签名演进时测试全线变红
        return await self._record("ensure_permission_fields", dataset_id=dataset_id, **kwargs)

    async def update_document_metadata(self, dataset_id, document_id, values, **kwargs):
        return await self._record(
            "update_document_metadata",
            dataset_id=dataset_id,
            document_id=document_id,
            values=values,
            **kwargs,
        )

    async def get_document(self, dataset_id, document_id):
        return await self._record("get_document", dataset_id=dataset_id, document_id=document_id)

    async def get_document_indexing_status(self, dataset_id, batch):
        return await self._record("get_indexing_status", dataset_id=dataset_id, batch=batch)

    async def list_documents(self, dataset_id, page=1, limit=20, keyword=""):
        return await self._record("list_documents", dataset_id=dataset_id, page=page, limit=limit, keyword=keyword)

    async def delete_document(self, dataset_id, document_id):
        return await self._record("delete_document", dataset_id=dataset_id, document_id=document_id)

    def calls_of(self, name):
        """取出对某个客户端方法的全部调用入参，用于断言"网关到底往上游传了什么"。"""
        return [kwargs for (called, kwargs) in self.calls if called == name]


@pytest.fixture
def make_fake_client(auth_headers):
    """构造 TestClient 并用假客户端覆盖 `get_dify_client` 依赖。

    同时挂一个**未启动**的共享补偿队列：TestClient 不走 lifespan，若不显式挂载，
    `get_tagging_compensator` 会为每个请求新建实例，熔断状态无法在用例内累积；
    队列未启动则 `submit` 返回 False，可预测地走"需人工补标"分支。
    需要验证入队行为时用 `queue_only_compensator` 夹具覆盖依赖即可。
    """
    from fastapi.testclient import TestClient

    from app.deps import COMPENSATOR_STATE_KEY, get_dify_client
    from app.main import app
    from app.tagging import TaggingCompensator

    def _build(client: FakeDifyClient):
        app.dependency_overrides[get_dify_client] = lambda: client
        test_client = TestClient(app, headers=auth_headers())
        test_client.fake = client
        test_client.compensator = TaggingCompensator(client, get_settings())
        setattr(app.state, COMPENSATOR_STATE_KEY, test_client.compensator)
        return test_client

    yield _build
    app.dependency_overrides.clear()
    setattr(app.state, COMPENSATOR_STATE_KEY, None)


@pytest.fixture
def queue_only_compensator():
    """只有队列、没有 worker 的补偿队列：用于断言"失败动作是否成功入队"。

    故意不启动后台任务，`submit` 会真实入队但没有消费者，
    因此 `permissions_queued` 恒为 True，且不会留下跨用例的后台协程。
    """
    from app.deps import get_tagging_compensator
    from app.main import app
    from app.tagging import TaggingCompensator

    def _build(client, **settings_overrides):
        cfg = get_settings()
        compensator = TaggingCompensator(client, cfg)
        compensator._queue = asyncio.Queue(maxsize=settings_overrides.get("maxsize", cfg.tagging_queue_size))  # noqa: SLF001
        app.dependency_overrides[get_tagging_compensator] = lambda: compensator
        return compensator

    yield _build
    app.dependency_overrides.pop(get_tagging_compensator, None)


@pytest.fixture
def fake_client_cls():
    """FakeDifyClient 的类本身：用于断言类型，或构造不走依赖注入的裸替身。"""
    return FakeDifyClient
