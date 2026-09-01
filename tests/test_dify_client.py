"""上游客户端（app/dify_client.py）请求构造与响应解析契约测试。

路由层测试用 `conftest.FakeDifyClient` 替掉网络；这里反过来验证**真客户端**本身：
请求打到哪个路径、用哪把凭据、payload 字段是否齐全、上游响应如何被解析成内部结构。

这些契约一旦漂移，Dify 侧的表现是"静默丢弃多余字段"或直接 400，
运行期很难定位，所以必须在单测里逐条钉死。

统一的演练姿势：只把 httpx 的传输层换成 `MockTransport`，
其余（超时、连接池、鉴权头、拼接 base_url）全部走真实代码路径。
"""

import asyncio
import json
from typing import Any, Dict, List

import httpx
import pytest

from app.config import get_settings
from app.dify_client import (
    DifyClient,
    DocumentNotFound,
    MetadataFieldsMissing,
    map_upstream_status,
    safe_upstream_message,
)

# 基准配置里 DIFY_DATASET_API_KEY / DIFY_APP_API_KEY 的取值（见 conftest._BASE_ENV）
DATASET_KEY = "dataset-test-key"
APP_KEY = "app-test-key"


def _run(coro):
    """在没有 pytest-asyncio 的情况下同步驱动协程。"""
    return asyncio.run(coro)


def _client(handler, settings=None):
    """返回 (真实 DifyClient, 已发出的请求列表)；上游响应由 handler 决定。"""
    client = DifyClient(settings or get_settings())
    seen: List[httpx.Request] = []

    def _transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(_transport))  # noqa: SLF001
    return client, seen


def _ok(body: Any = None):
    """固定返回 200 + JSON 的处理程序（断言重点是请求，不看响应）。"""
    return lambda request: httpx.Response(200, request=request, json={"result": "success"} if body is None else body)


def _status(code: int, body: Any = None):
    """固定返回指定状态码的处理程序，用于验证 raise_for_status 与领域异常翻译。"""
    return lambda request: httpx.Response(
        code, request=request, json={"message": "upstream said no"} if body is None else body
    )


def _json_body(request: httpx.Request) -> Dict[str, Any]:
    return json.loads(request.content.decode())


def _json_part(request: httpx.Request, part_name: str) -> Dict[str, Any]:
    """取出 multipart 请求体中指定分片的 JSON 内容（Dify 的 data 分片）。"""
    raw = request.content.decode()
    remainder = raw.split(f'name="{part_name}"', 1)[1]
    return json.loads(remainder.split("\r\n\r\n", 1)[1].split("\r\n--", 1)[0])


def _params(request: httpx.Request) -> Dict[str, str]:
    return dict(httpx.URL(request.url).params)


def _metadata_fields(*names):
    """把字段名列表渲染成 Dify 的元数据清单响应体（id 用名字派生，便于断言映射关系）。"""
    return {
        "doc_metadata": [
            {"id": f"m-{name}", "name": name, "type": "number" if name.endswith("level") else "string"}
            for name in names
        ]
    }


# ===== 客户端构造：配置贯通 =====


def test_client_reuses_process_settings():
    """不传 settings 时取进程配置，避免每次请求重读环境。"""
    client = DifyClient()
    assert client.settings is get_settings()
    assert client.base_url == "http://localhost:5001/v1"
    assert client.dataset_key == DATASET_KEY
    assert client.app_key == APP_KEY
    _run(client.aclose())


def test_client_timeout_and_pool_limits_come_from_settings(settings_from_env):
    """超时按阶段拆分：配置里的四个超时必须真正落到 httpx 客户端上。"""
    settings = settings_from_env(
        DIFY_CONNECT_TIMEOUT="1",
        DIFY_READ_TIMEOUT="2",
        DIFY_WRITE_TIMEOUT="3",
        DIFY_POOL_TIMEOUT="4",
        DIFY_MAX_CONNECTIONS="7",
        DIFY_MAX_KEEPALIVE_CONNECTIONS="3",
    )
    client = DifyClient(settings)
    timeout = client._client.timeout  # noqa: SLF001
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (1.0, 2.0, 3.0, 4.0)
    # httpx 没有公开 API 暴露连接池上限，读内部字段只为确认 Limits 真的传给了传输层
    pool = getattr(client._client._transport, "_pool")  # noqa: B009,SLF001
    assert pool._max_connections == 7  # noqa: SLF001
    assert pool._max_keepalive_connections == 3  # noqa: SLF001
    _run(client.aclose())


# ===== 知识库接口：路径与凭据 =====


def test_create_dataset_calls_datasets_post_with_dataset_key():
    """知识库管理类接口用的是**数据集 API Key**，不是应用 Key。"""
    client, seen = _client(_ok({"id": "ds-new"}))
    result = _run(client.create_dataset("产品手册", description="对内"))
    assert result == {"id": "ds-new"}
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == "http://localhost:5001/v1/datasets"
    assert request.headers["authorization"] == f"Bearer {DATASET_KEY}"
    assert _json_body(request) == {"name": "产品手册", "description": "对内"}
    _run(client.aclose())


def test_list_datasets_omits_empty_keyword():
    """空 keyword 不进 query：Dify 对空串的处理与"不过滤"并不等价。"""
    client, seen = _client(_ok())
    _run(client.list_datasets(page=2, limit=50))
    assert _params(seen[0]) == {"page": "2", "limit": "50"}
    _run(client.list_datasets(page=1, limit=20, keyword="手册"))
    assert _params(seen[1])["keyword"] == "手册"
    _run(client.aclose())


def test_get_dataset_path_is_scoped_by_id():
    client, seen = _client(_ok({"name": "kb"}))
    assert _run(client.get_dataset("ds-1")) == {"name": "kb"}
    assert str(seen[0].url) == "http://localhost:5001/v1/datasets/ds-1"
    _run(client.aclose())


def test_upstream_business_error_raises_http_status_error():
    """除 get_document 外，客户端不做翻译：抛 httpx.HTTPStatusError 交给全局异常处理器归位。"""
    client, _ = _client(_status(400))
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        _run(client.create_dataset("dup"))
    assert excinfo.value.response.status_code == 400
    _run(client.aclose())


# ===== 文档接口 =====


def test_create_document_by_file_builds_multipart_contract():
    """Dify 按文件建档要求 data 分片是 JSON、file 分片是二进制，两者缺一都 400。"""
    client, seen = _client(_ok({"document": {"id": "doc-1"}, "batch": "b-1"}))
    result = _run(client.create_document_by_file("ds-1", "a.txt", b"hello dify", indexing_technique="economy"))
    assert result["batch"] == "b-1"
    request = seen[0]
    assert str(request.url) == "http://localhost:5001/v1/datasets/ds-1/document/create-by-file"
    assert request.headers["content-type"].startswith("multipart/form-data")
    data = _json_part(request, "data")
    assert data["name"] == "a.txt"
    assert data["indexing_technique"] == "economy"
    # 默认切分规则：去多余空白/去 URL 邮箱 + 自定义分段，调用方不传也会有
    assert data["process_rule"]["mode"] == "custom"
    assert data["process_rule"]["rules"]["segmentation"] == {"separator": "\n", "max_tokens": 500}
    raw = request.content.decode()
    assert 'name="file"; filename="a.txt"' in raw
    assert "hello dify" in raw
    _run(client.aclose())


def test_create_document_by_text_posts_json():
    client, seen = _client(_ok({"document": {"id": "doc-2"}, "batch": "b-2"}))
    _run(client.create_document_by_text("ds-1", "n.txt", "正文内容", process_rule={"mode": "automatic"}))
    request = seen[0]
    assert str(request.url) == "http://localhost:5001/v1/datasets/ds-1/document/create-by-text"
    assert request.headers["content-type"] == "application/json"
    body = _json_body(request)
    assert body["name"] == "n.txt"
    assert body["text"] == "正文内容"
    assert body["indexing_technique"] == "high_quality"
    assert body["process_rule"] == {"mode": "automatic"}  # 显式传入即完全覆盖默认规则
    _run(client.aclose())


def test_indexing_status_uses_batch_not_document_id():
    """索引进度按 batch 查询（一次上传可能产出多篇文档，各自有 document_id）。"""
    client, seen = _client(_ok({"data": [{"id": "doc-1", "indexing_status": "completed"}]}))
    _run(client.get_document_indexing_status("ds-1", "b-1"))
    assert str(seen[0].url) == "http://localhost:5001/v1/datasets/ds-1/documents/b-1/indexing-status"
    _run(client.aclose())


def test_list_and_delete_documents_shape():
    client, seen = _client(_ok())
    _run(client.list_documents("ds-1", page=3, limit=10, keyword="kw"))
    assert str(seen[0].url).startswith("http://localhost:5001/v1/datasets/ds-1/documents?")
    assert _params(seen[0]) == {"page": "3", "limit": "10", "keyword": "kw"}
    _run(client.delete_document("ds-1", "doc-9"))
    assert seen[1].method == "DELETE"
    assert str(seen[1].url) == "http://localhost:5001/v1/datasets/ds-1/documents/doc-9"
    _run(client.aclose())


def test_get_document_translates_404_to_domain_error():
    """单文档详情是唯一在客户端内翻译的接口：404 语义明确，直接给领域异常。"""
    client, _ = _client(_status(404))
    with pytest.raises(DocumentNotFound) as excinfo:
        _run(client.get_document("ds-1", "doc-missing"))
    assert excinfo.value.status_code == 404
    assert "doc-missing" in excinfo.value.detail
    _run(client.aclose())


def test_get_document_other_errors_are_not_translated():
    """其余状态码不猜测语义，保持 httpx 异常交给上层统一归位。"""
    client, _ = _client(_status(500))
    with pytest.raises(httpx.HTTPStatusError):
        _run(client.get_document("ds-1", "doc-1"))
    _run(client.aclose())


# ===== 元数据字段清单：解析与缓存 =====


def test_list_metadata_fields_parses_and_caches():
    """解析成 {name: field} 并缓存：上传每篇文档都要用，不能每次回源。"""
    client, seen = _client(_ok(_metadata_fields("perm_level", "perm_scope")))
    assert sorted(_run(client.list_metadata_fields("ds-1"))) == ["perm_level", "perm_scope"]
    assert _run(client.list_metadata_fields("ds-1"))["perm_level"]["id"] == "m-perm_level"
    assert len(seen) == 1  # 第二次命中缓存
    _run(client.list_metadata_fields("ds-1", refresh=True))
    assert len(seen) == 2
    _run(client.aclose())


def test_list_metadata_fields_tolerates_missing_and_malformed_items():
    """上游返回体缺字段或混入异常项时跳过，而不是整批打标失败。"""
    body = {
        "doc_metadata": [
            {"id": "m-1", "name": "perm_level"},
            {"id": "m-2"},  # 无 name
            "not-a-dict",  # 结构异常
        ]
    }
    client, _ = _client(_ok(body))
    assert list(_run(client.list_metadata_fields("ds-1"))) == ["perm_level"]
    _run(client.aclose())


def test_list_metadata_fields_cache_is_per_dataset():
    client, seen = _client(_ok(_metadata_fields("perm_level")))
    _run(client.list_metadata_fields("ds-1"))
    _run(client.list_metadata_fields("ds-2"))
    assert len(seen) == 2  # 不同知识库不共用缓存
    _run(client.aclose())


def test_create_metadata_field_updates_cache():
    """新建成功后立刻写缓存：紧接着的打标不必再回源。"""
    client, seen = _client(_ok({"id": "m-new", "name": "perm_users", "type": "string"}))
    _run(client.create_metadata_field("ds-1", "perm_users", "string"))
    request = seen[0]
    assert str(request.url) == "http://localhost:5001/v1/datasets/ds-1/metadata"
    assert _json_body(request) == {"type": "string", "name": "perm_users"}
    assert "perm_users" in client._metadata_field_cache["ds-1"]  # noqa: SLF001
    _run(client.aclose())


def test_ensure_permission_fields_reports_created_flag():
    """幂等初始化：已存在字段 created=false，缺的补建后 created=true。"""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=_metadata_fields("perm_level"))
        name = _json_body(request)["name"]
        return httpx.Response(200, json={"id": f"m-{name}", "name": name, "type": "string"})

    client, _ = _client(_handler)
    result = _run(client.ensure_permission_fields("ds-1"))
    assert [item["name"] for item in result] == ["perm_level", "perm_scope", "perm_users"]
    assert [item["created"] for item in result] == [False, True, True]
    assert result[0]["id"] == "m-perm_level"  # 复用上游已分配的字段 id
    _run(client.aclose())


def test_forget_permission_fields_invalidates_both_caches():
    """作废后必须重新校验字段清单，否则字段被人为删除时会一直写失败。"""
    client, seen = _client(_ok(_metadata_fields("perm_level", "perm_scope", "perm_users")))
    _run(client.ensure_permission_fields("ds-1"))
    client.forget_permission_fields("ds-1")
    assert client._metadata_field_cache == {}  # noqa: SLF001
    assert client._permission_fields_ready == {}  # noqa: SLF001
    baseline = len(seen)
    _run(client.ensure_permission_fields("ds-1"))
    assert len(seen) > baseline
    _run(client.aclose())


# ===== 打标写入 =====


def test_update_document_metadata_maps_names_to_field_ids():
    """调用方按字段名传值，客户端负责翻译成 Dify 要求的 id + name + value。"""
    client, seen = _client(_ok(_metadata_fields("perm_level", "perm_users")))
    _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 3, "perm_users": "alice,bob"}))
    request = seen[-1]
    assert str(request.url) == "http://localhost:5001/v1/datasets/ds-1/documents/metadata"
    assert request.headers["authorization"] == f"Bearer {DATASET_KEY}"
    assert _json_body(request) == {
        "operation_data": [
            {
                "document_id": "doc-1",
                "metadata_list": [
                    {"id": "m-perm_level", "name": "perm_level", "value": 3},
                    {"id": "m-perm_users", "name": "perm_users", "value": "alice,bob"},
                ],
                # partial_update=true 只改列出的字段，不会清掉文档上的其它标签
                "partial_update": True,
            }
        ]
    }
    _run(client.aclose())


def test_update_document_metadata_value_none_clears_field():
    """value=None 是"清除该标签"的合法表达，需要原样透传给上游。"""
    client, seen = _client(_ok(_metadata_fields("perm_level")))
    _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": None}, partial_update=False))
    item = _json_body(seen[-1])["operation_data"][0]
    assert item["metadata_list"] == [{"id": "m-perm_level", "name": "perm_level", "value": None}]
    assert item["partial_update"] is False
    _run(client.aclose())


def test_update_document_metadata_without_values_skips_upstream():
    client, seen = _client(_ok())
    _run(client.update_document_metadata("ds-1", "doc-1", {}))
    assert seen == []
    _run(client.aclose())


def test_update_document_metadata_refreshes_before_giving_up():
    """字段名不在缓存里时先强制刷新一次，避免缓存过期导致误报缺失。"""
    calls: List[int] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        body = _metadata_fields() if len(calls) == 1 else _metadata_fields("perm_level")
        return httpx.Response(200, json=body) if request.method == "GET" else httpx.Response(200, json={})

    client, seen = _client(_handler)
    _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 2}))
    assert len([request for request in seen if request.method == "GET"]) == 2  # 一次缓存、一次 refresh
    _run(client.aclose())


def test_update_document_metadata_missing_field_is_503_with_init_hint():
    """字段真的没建：503 + 明确指向 init 接口，同时作废缓存等待下次重新校验。"""
    client, _ = _client(_ok(_metadata_fields("other_field")))
    client._permission_fields_ready["ds-1"] = []  # noqa: SLF001  模拟"上一轮已判定字段就绪"
    with pytest.raises(MetadataFieldsMissing) as excinfo:
        _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 2}))
    assert excinfo.value.status_code == 503  # 服务端配置缺失，不是调用方参数错误
    assert "permissions/init" in excinfo.value.detail
    assert "perm_level" in excinfo.value.detail
    assert client._permission_fields_ready == {}  # noqa: SLF001
    assert client._metadata_field_cache == {}  # noqa: SLF001
    _run(client.aclose())


# ===== 检索召回 =====


def test_retrieve_payload_matches_dify_retrieval_model():
    """retrieval_model 字段契约（score_threshold_enabled 必填），多余顶层键会被上游静默丢弃。"""
    client, seen = _client(_ok({"records": []}))
    _run(client.retrieve("ds-1", "退货政策", top_k=8, score_threshold=0.42, search_method="semantic_search"))
    request = seen[0]
    assert str(request.url) == "http://localhost:5001/v1/datasets/ds-1/retrieve"
    assert request.headers["authorization"] == f"Bearer {DATASET_KEY}"
    body = _json_body(request)
    assert body["query"] == "退货政策"
    assert body["retrieval_model"] == {
        "search_method": "semantic_search",
        "reranking_enable": True,
        "reranking_mode": "reranking_model",
        "weights": None,
        "reranking_model": {"reranking_provider_name": "", "reranking_model_name": ""},
        "top_k": 8,
        "score_threshold": 0.42,
        "score_threshold_enabled": True,
        # 未传过滤条件时这个键根本不出现，而不是 null
    }


@pytest.mark.parametrize(
    ("score_threshold", "enabled"),
    [(0.0, False), (0.01, True), (1.0, True)],
)
def test_score_threshold_enabled_follows_threshold(score_threshold, enabled):
    """阈值为 0 等于不过滤，此时必须显式关掉开关，否则上游按 0 分截断全部结果。"""
    client, seen = _client(_ok({"records": []}))
    _run(client.retrieve("ds-1", "q", score_threshold=score_threshold))
    model = _json_body(seen[0])["retrieval_model"]
    assert model["score_threshold_enabled"] is enabled
    assert model["score_threshold"] == score_threshold
    _run(client.aclose())


def test_retrieve_without_rerank_drops_reranking_mode():
    client, seen = _client(_ok({"records": []}))
    _run(client.retrieve("ds-1", "q", reranking_enable=False))
    model = _json_body(seen[0])["retrieval_model"]
    assert model["reranking_enable"] is False
    assert model["reranking_mode"] is None
    _run(client.aclose())


def test_retrieve_injects_metadata_filter_conditions():
    """元数据预过滤先于向量召回，是权限裁剪的首选通道（成本远低于超取兜底）。"""
    conditions = {
        "logical_operator": "and",
        "conditions": [{"name": "perm_level", "comparison_operator": "<=", "value": 2}],
    }
    client, seen = _client(_ok({"records": []}))
    _run(client.retrieve("ds-1", "q", metadata_filtering_conditions=conditions))
    assert _json_body(seen[0])["retrieval_model"]["metadata_filtering_conditions"] == conditions
    _run(client.retrieve("ds-1", "q", metadata_filtering_conditions={}))  # 空条件等价于不过滤
    assert "metadata_filtering_conditions" not in _json_body(seen[1])["retrieval_model"]
    _run(client.aclose())


def test_retrieve_upstream_failure_is_logged_and_raised():
    client, _ = _client(_status(500, {"message": "model unavailable"}))
    with pytest.raises(httpx.HTTPStatusError):
        _run(client.retrieve("ds-1", "q"))
    _run(client.aclose())


# ===== 工作流 =====


def test_run_workflow_uses_app_key_not_dataset_key():
    """工作流是"应用"，必须用应用 Key；用错凭据会被上游 401，对外表现为 503。"""
    client, seen = _client(_ok({"data": {"outputs": {}}}))
    _run(client.run_workflow("wf-1", {"query": "q"}, user="alice"))
    request = seen[0]
    assert str(request.url) == "http://localhost:5001/v1/workflows/run"
    assert request.headers["authorization"] == f"Bearer {APP_KEY}"
    assert request.headers["content-type"] == "application/json"
    assert _json_body(request) == {"inputs": {"query": "q"}, "response_mode": "blocking", "user": "alice"}
    _run(client.aclose())


def test_run_workflow_defaults_to_blocking_service_identity():
    """调用方不指定身份时用服务账号，绝不把终端用户身份隐式带上游。"""
    client, seen = _client(_ok())
    _run(client.run_workflow("wf-1", {"query": "q"}))
    body = _json_body(seen[0])
    assert body["response_mode"] == "blocking"
    assert body["user"] == "kb-service"
    _run(client.aclose())


# ===== 状态码翻译表 =====


@pytest.mark.parametrize(
    ("upstream", "gateway", "message"),
    [
        (401, 503, "凭据"),  # 被拒的是服务端密钥，调用方无法自救
        (403, 503, "凭据"),
        (404, 404, "未找到"),
        (429, 429, "频繁"),
        (400, 502, "拒绝"),
        (500, 502, "拒绝"),
        (700, 503, "不可用"),  # 非 HTTP 语义（拿不到状态）按依赖不可用处理
    ],
)
def test_status_translation_table_and_safe_messages(upstream, gateway, message):
    """翻译表 + 文案：对外只给固定中文，绝不带上游响应体。"""
    mapped = map_upstream_status(upstream)
    assert mapped == gateway
    assert message in safe_upstream_message(mapped)
    assert "upstream" not in safe_upstream_message(mapped)
