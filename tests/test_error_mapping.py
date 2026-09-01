"""上游故障状态码归位与错误信息不外泄（审计项 P1#7 / P1#8）。

约定：路由内不再逐处 try/except 翻译异常，全部由 app.main 的异常处理器归位，
因此这里同时锁死两件事：
1. 状态码语义正确（业务失败绝不返回 200）；
2. 响应体只有固定文案，绝不包含上游响应原文。

作为调用示例：本文件只演示"上游坏了"的形态（把 FakeDifyClient 的响应配成异常实例即可），
正常路径的字段契约见 test_routes.py，网关自身拒绝请求的形态见 test_security_routes.py。
"""

import httpx
import pytest

from app.dify_client import (
    DifyError,
    DocumentNotFound,
    MetadataFieldsMissing,
    map_upstream_status,
    safe_upstream_message,
)

# 上游响应体里的"密文"：出现在任何网关响应中都属于信息泄露
UPSTREAM_SECRET = "upstream-internal-trace-9f3a"


def _status_error(upstream: int, method: str = "GET", path: str = "/datasets") -> httpx.HTTPStatusError:
    """构造与真实 httpx 行为一致的 HTTPStatusError（带上游响应体）。"""
    request = httpx.Request(method, f"http://dify.internal/v1{path}")
    response = httpx.Response(
        upstream,
        request=request,
        json={"code": "invalid_param", "message": UPSTREAM_SECRET, "status": upstream},
    )
    return httpx.HTTPStatusError(f"Client error {upstream}", request=request, response=response)


def _transport_error() -> httpx.RequestError:
    request = httpx.Request("POST", "http://dify.internal/v1/retrieval")
    return httpx.ConnectError("[Errno 111] Connection refused", request=request)


# ===== 纯函数：映射表 =====


@pytest.mark.parametrize(
    ("upstream", "expected"),
    [
        (401, 503),  # 网关凭据被拒，调用方无法自救
        (403, 503),
        (404, 404),
        (429, 429),  # 上游限流透传，便于客户端退避
        (400, 502),
        (500, 502),
        (502, 502),
        (0, 503),  # 拿不到上游状态
    ],
)
def test_map_upstream_status(upstream, expected):
    """映射表本体：纯函数，改判据时先看这里的期望值。"""
    assert map_upstream_status(upstream) == expected


@pytest.mark.parametrize("status", [404, 429, 503, 502, 418])
def test_safe_upstream_message_is_fixed_copy_per_status(status):
    """文案按**已映射**的网关状态码取；未列举的状态（含 418）落到兜底文案，绝不为空。"""
    message = safe_upstream_message(status)
    assert message
    assert UPSTREAM_SECRET not in message


# ===== 知识库/检索：上游异常归位 =====


@pytest.mark.parametrize(
    ("upstream", "expected_status", "expected_detail"),
    [
        (400, 502, "Dify 拒绝了本次请求"),
        (401, 503, "Dify 服务不可用，请检查服务端凭据与上游状态"),
        (404, 404, "Dify 未找到该资源"),
        (429, 429, "Dify 请求过于频繁，请稍后重试"),
    ],
)
def test_upstream_http_status_is_mapped_by_the_global_handler(
    make_fake_client, fake_client_cls, upstream, expected_status, expected_detail
):
    """上游 4xx → 网关状态码 + 固定文案，全部由 app.main 的 handler 完成（路由里没有 try/except）。

    这也是排障时的读法：`detail` 只说明"网关归类成了什么"，上游原文只进服务端日志。
    """
    client = make_fake_client(fake_client_cls(list_datasets=_status_error(upstream)))
    resp = client.get("/api/v1/datasets")
    assert resp.status_code == expected_status
    assert resp.json() == {"detail": expected_detail}
    assert UPSTREAM_SECRET not in resp.text


def test_list_datasets_transport_error_becomes_503(make_fake_client, fake_client_cls):
    """非 HTTP 异常（连不上/超时）走另一个 handler：固定 503，且不回显内部主机名。"""
    client = make_fake_client(fake_client_cls(list_datasets=_transport_error()))
    resp = client.get("/api/v1/datasets")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Dify 服务不可用或请求超时"
    # 传输异常原文含内部主机名，不得回显
    assert "dify.internal" not in resp.text


def test_query_failure_no_longer_returns_200_success_false(make_fake_client, fake_client_cls):
    """回归：检索失败曾经回 200 + success=false + error=str(e)。业务失败必须是 4xx/5xx。"""
    client = make_fake_client(fake_client_cls(retrieve=_status_error(500, "POST", "/retrieve")))
    resp = client.post("/api/v1/query", json={"query": "q", "dataset_id": "ds-1"})
    assert resp.status_code == 502
    body = resp.json()
    assert "success" not in body
    assert "error" not in body
    assert UPSTREAM_SECRET not in resp.text


def test_query_dify_error_uses_its_own_status(make_fake_client, fake_client_cls):
    """DifyError 是网关自己的领域异常：detail 已安全，handler 原样透传状态码。"""
    client = make_fake_client(fake_client_cls(retrieve=DifyError("Dify 拒绝了本次请求", status_code=502)))
    resp = client.post("/api/v1/query", json={"query": "q", "dataset_id": "ds-1"})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Dify 拒绝了本次请求"}


def test_workflow_upstream_failure_becomes_502(make_fake_client, fake_client_cls):
    """工作流分支与直检分支共用同一套归位逻辑：上游 400 一律翻译成 502。"""
    client = make_fake_client(fake_client_cls(run_workflow=_status_error(400, "POST", "/workflows/run")))
    resp = client.post(
        "/api/v1/query",
        json={"query": "q", "use_workflow": True, "workflow_app_id": "wf-1"},
    )
    assert resp.status_code == 502
    assert UPSTREAM_SECRET not in resp.text


# ===== 文档权限：领域异常归位 =====


def test_get_permissions_document_not_found_becomes_404(make_fake_client, fake_client_cls):
    """`DocumentNotFound` 自带 404，handler 原样透传；detail 是网关写的固定文案。"""
    client = make_fake_client(fake_client_cls(get_document=DocumentNotFound()))
    resp = client.get("/api/v1/documents/doc-1/permissions", params={"dataset_id": "ds-1"})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Dify 未找到该文档"


def test_update_permissions_missing_fields_hint(make_fake_client, fake_client_cls):
    """路由唯一显式 catch 的领域异常：字段未初始化属于"调用方可自救"，故降级为 400 并给出下一步。"""
    client = make_fake_client(fake_client_cls(update_document_metadata=MetadataFieldsMissing(["perm_level"])))
    resp = client.put(
        "/api/v1/documents/doc-1/permissions",
        params={"dataset_id": "ds-1"},
        json={"level": 3},
    )
    assert resp.status_code == 400
    assert "permissions/init" in resp.json()["detail"]


# ===== 上传：区分整体失败与"文档已建、标签写失败" =====


def test_upload_document_failure_becomes_5xx_not_200(make_fake_client, fake_client_cls):
    """文档都没建成功，就不能有"部分成功"语义：直接 502。"""
    client = make_fake_client(
        fake_client_cls(create_document_by_file=_status_error(500, "POST", "/document/create-by-file"))
    )
    resp = client.post(
        "/api/v1/documents/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data={"dataset_id": "ds-1", "permissions": '{"level":2}'},
    )
    assert resp.status_code == 502
    assert UPSTREAM_SECRET not in resp.text


def test_upload_tagging_failure_is_partial_success_without_leaking(make_fake_client, fake_client_cls):
    """部分成功契约：HTTP 200 + `permissions_tagged=false` + 可直接照抄的补偿指令。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file={"document": {"id": "doc-1", "name": "a.txt"}, "batch": "b-1"},
            ensure_permission_fields=["perm_level", "perm_scope", "perm_users"],
            update_document_metadata=_status_error(500, "POST", "/documents/metadata"),
        )
    )
    resp = client.post(
        "/api/v1/documents/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data={"dataset_id": "ds-1", "permissions": '{"level":2}'},
    )
    assert resp.status_code == 200
    body = resp.json()
    # 文档确实已入库，不能整体报失败
    assert body["document_id"] == "doc-1"
    assert body["batch"] == "b-1"
    # 但标签写入结果必须显式表达，供调用方补偿
    assert body["permissions_tagged"] is False
    assert "PUT /api/v1/documents/doc-1/permissions" in body["permissions_error"]
    assert UPSTREAM_SECRET not in resp.text


def test_upload_text_tagging_failure_keeps_document_created(make_fake_client, fake_client_cls):
    """文本上传与文件上传共用同一套部分成功契约：`DocumentNotFound` 也不得回滚已建文档。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_text={"document": {"id": "doc-2", "name": "n"}, "batch": "b-2"},
            ensure_permission_fields=["perm_level"],
            update_document_metadata=DocumentNotFound(),
        )
    )
    resp = client.post(
        "/api/v1/documents/upload-text",
        data={"name": "n.txt", "text": "hello", "dataset_id": "ds-1", "permissions": '{"level":2}'},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["document_id"] == "doc-2"
    assert body["permissions_tagged"] is False
