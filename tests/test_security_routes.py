"""路由层安全不变量测试（TestClient + 假 DifyClient，无网络 I/O）。

覆盖审计项 P0#2 / P0#3 / P0#5 在 HTTP 边界上的可观测行为：
- 缺凭据 / 错凭据 -> 401；权限模式缺终端用户 -> 403；
- 知识库不在授权范围 -> 403，`GET /datasets` 结果被裁剪；
- 工作流输出无法判定可见性 -> 503 fail-closed，且 `workflow_output` 不回吐原始记录；
- 上传超过大小 / 类型限制 -> 413 / 415。

与另外两个路由测试文件的分工（同一个端点，三份关注点不同的示例）：
本文件 = 网关**拒绝**什么；test_error_mapping.py = 上游**失败**怎么归位；
test_routes.py = 正常调用**长什么样**。断言一律围绕"被拒时既不透传、也不转发"。
"""

from typing import Optional

# ===== 鉴权边界 =====


def test_datasets_requires_credential(make_fake_client, fake_client_cls):
    """`Authorization` 为空串等同未鉴权：401，而不是匿名放行。"""
    client = make_fake_client(fake_client_cls(list_datasets={"data": [], "has_more": False}))
    response = client.get("/api/v1/datasets", headers={"Authorization": ""})
    assert response.status_code == 401


def test_datasets_rejects_wrong_credential(make_fake_client, fake_client_cls):
    """密钥不匹配一律 401，且不得透露"存在哪个正确 key"之类的差异。"""
    client = make_fake_client(fake_client_cls())
    response = client.get("/api/v1/datasets", headers={"Authorization": "Bearer not-a-real-key"})
    assert response.status_code == 401


def test_query_requires_end_user_when_permission_enabled(make_fake_client, fake_client_cls, auth_headers):
    """权限模式已开却没有终端用户身份：无法判定可见性，403 拒在网关。

    注意这里给的是网关凭据（合法）但 `X-End-User-Id` 缺失 —— 与 401 的区别是
    "调用方是谁已确认，但没有可裁决的终端用户"。
    """
    client = make_fake_client(fake_client_cls())
    response = client.post("/api/v1/query", json={"query": "hi"}, headers=auth_headers(user=None))
    assert response.status_code == 403


def test_query_dataset_out_of_allowed_scope_is_denied(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """越权知识库：403 + 零转发（`calls == []` 是本文件所有拒绝用例的核心断言）。"""
    settings_from_env(ALLOWED_DATASET_IDS="ds-allowed")
    client = make_fake_client(fake_client_cls(retrieve={"records": []}))
    response = client.post("/api/v1/query", json={"query": "hi", "dataset_id": "ds-forbidden"}, headers=auth_headers())
    assert response.status_code == 403
    assert client.fake.calls == []  # 越权请求绝不转发到 Dify


def test_upload_dataset_out_of_allowed_scope_is_denied(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """写入路径同样受白名单约束：不能因为"只是往里加内容"就绕过读侧裁剪。"""
    settings_from_env(ALLOWED_DATASET_IDS="ds-allowed")
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload",
        headers=auth_headers(),
        data={"dataset_id": "ds-forbidden", "permissions": '{"level":1}'},
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 403


# ===== 知识库列表裁剪 =====


def test_list_datasets_trimmed_to_allowed_scope(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """列表裁剪发生在网关侧：上游多返回的条目不会先透传再过滤，调用方看不到总数差异。"""
    settings_from_env(ALLOWED_DATASET_IDS="ds-1")
    upstream = {"data": [{"id": "ds-1", "name": "ok"}, {"id": "ds-2", "name": "tenant-private"}], "has_more": False}
    client = make_fake_client(fake_client_cls(list_datasets=dict(upstream)))
    body = client.get("/api/v1/datasets", headers=auth_headers()).json()
    assert [item["id"] for item in body["data"]] == ["ds-1"]


# ===== 工作流权限模式 fail-closed =====


def _workflow_result(outputs):
    """包装成 Dify `POST /workflows/run` blocking 模式的最小响应体。"""
    return {"data": {"status": "succeeded", "outputs": outputs}}


def test_workflow_permission_mode_fails_closed_without_records(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """结束节点只输出 answer（真实 yaml 的默认形态）时，网关不得返回任何内容。"""
    settings_from_env(DEFAULT_WORKFLOW_APP_ID="wf-test-app")
    client = make_fake_client(fake_client_cls(run_workflow=_workflow_result({"answer": "机密文档摘要"})))
    response = client.post("/api/v1/query", json={"query": "hi", "use_workflow": True}, headers=auth_headers())
    assert response.status_code == 503
    assert "机密文档摘要" not in response.text


def test_workflow_strips_raw_records_from_output(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """越权记录既不能进 `records`，也不能借 `workflow_output` 原样回吐。

    与 test_routes.py 的工作流用例区别在此：那边只验字段映射，这边整响应文本扫一遍
    机密原文，防止"过滤了列表但把原始数组挂在别的字段上"。
    """
    settings_from_env(DEFAULT_WORKFLOW_APP_ID="wf-test-app")
    secret = {
        "content": "仅 level=1 可见",
        "metadata": {"doc_metadata": {"perm_level": 1, "perm_scope": "dept:rd"}},
    }
    leaked = {
        "content": "level=5 机密原文",
        "metadata": {"doc_metadata": {"perm_level": 5}},
    }
    outputs = {"answer": "总结", "stats": {"count": 2}, "records": [secret, leaked]}
    client = make_fake_client(fake_client_cls(run_workflow=_workflow_result(outputs)))
    response = client.post(
        "/api/v1/query",
        json={"query": "hi", "use_workflow": True},
        headers=auth_headers(user="alice", level=1, scopes="dept:rd"),
    )
    assert response.status_code == 200
    body = response.json()
    # 越权记录不得出现在 records，也不得借 workflow_output 原样回吐
    assert [r["content"] for r in body["records"]] == ["仅 level=1 可见"]
    assert "records" not in body["workflow_output"]
    assert "level=5 机密原文" not in response.text
    assert body["workflow_output"]["answer"] == "总结"


def test_workflow_fails_closed_when_metadata_channel_missing(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """有 records 但缺 `metadata.doc_metadata`：无法判定可见性，宁可 503 也不放行。

    这是画布改动的常见后果 —— 检索节点输出结构一变，权限字段就没了，
    此时返回内容等于默认全公开。
    """
    settings_from_env(DEFAULT_WORKFLOW_APP_ID="wf-test-app")
    outputs = {"records": [{"content": "无元数据", "metadata": {}}], "answer": "摘要"}
    client = make_fake_client(fake_client_cls(run_workflow=_workflow_result(outputs)))
    response = client.post("/api/v1/query", json={"query": "hi", "use_workflow": True}, headers=auth_headers())
    assert response.status_code == 503


def test_workflow_injects_trusted_identity_over_client_inputs(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """调用方不能通过 workflow_inputs 伪造 user_level/user_token。

    断言分两半：`inputs` 里的身份字段必须是网关从 JWT 推导出来的值；
    返回 503 则证明伪造的 level=5 没有骗过裁决（空 records 不可判定）。
    """
    settings_from_env(DEFAULT_WORKFLOW_APP_ID="wf-test-app")
    client = make_fake_client(fake_client_cls(run_workflow=_workflow_result({"answer": "ok", "records": []})))
    response = client.post(
        "/api/v1/query",
        json={
            "query": "hi",
            "use_workflow": True,
            "workflow_inputs": {"query": "hi", "user_level": 5, "user_token": ",u:root,"},
        },
        headers=auth_headers(user="alice", level=2),
    )
    assert response.status_code == 503  # records 为空数组不可判定 -> fail-closed
    calls = client.fake.calls_of("run_workflow")
    assert calls[0]["inputs"]["user_level"] == 2
    assert calls[0]["inputs"]["user_token"] == ",u:alice,"
    assert calls[0]["user"] == "alice"


# ===== 直检兜底过滤 =====


def _retrieve_record(content: str, level: Optional[int]):
    """构造直检响应里的一条记录；`level=None` 表示文档未打权限标签。"""
    return {
        "score": 0.9,
        "segment": {
            "id": f"seg-{content}",
            "content": content,
            "document": {"name": "doc", "doc_metadata": {"perm_level": level}},
        },
    }


def test_direct_retrieve_drops_invisible_records(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """兜底过滤会丢记录，所以必须向 Dify 超取：top_k=5 × factor=4 → 上游收到 20。

    level=5 与未打标（默认 deny）都被丢掉，`total` 反映的是过滤后的条数而非上游命中数。
    """
    settings_from_env(DEFAULT_DATASET_ID="ds-1", PERMISSION_OVERFETCH_FACTOR="4")
    records = [_retrieve_record("公开内容", 1), _retrieve_record("机密内容", 5), _retrieve_record("未打标", None)]
    client = make_fake_client(fake_client_cls(retrieve={"records": records}))
    body = client.post(
        "/api/v1/query",
        json={"query": "hi", "dataset_id": "ds-1", "top_k": 5},
        headers=auth_headers(user="alice", level=1),
    ).json()
    assert [r["content"] for r in body["records"]] == ["公开内容"]
    assert body["total"] == 1
    # 兜底过滤会丢记录，必须向 Dify 超取
    assert client.fake.calls_of("retrieve")[0]["top_k"] == 20


def test_direct_retrieve_passes_deny_pre_filter(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """deny 策略下，网关会把"排除未打标文档"编译成 Dify 的 metadata 预过滤下发。

    预过滤只是省流量的第一层，权威判定仍在网关（见上一个用例），所以这里只断言
    "条件确实带上了"，具体结构由 DifyClient 层的用例锁定。
    """
    settings_from_env(DEFAULT_DATASET_ID="ds-1", PERMISSION_UNTAGGED_POLICY="deny")
    client = make_fake_client(fake_client_cls(retrieve={"records": []}))
    client.post(
        "/api/v1/query",
        json={"query": "hi", "dataset_id": "ds-1"},
        headers=auth_headers(user="alice", level=2),
    )
    conditions = client.fake.calls_of("retrieve")[0]["metadata_filtering_conditions"]
    assert conditions is not None
    assert "comparison_operator" in str(conditions)


# ===== 上传治理 =====


def test_upload_rejects_oversize_file(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """超过 `MAX_UPLOAD_BYTES` 直接 413，且不得把超大正文转发 Dify。"""
    settings_from_env(MAX_UPLOAD_BYTES="1024")
    client = make_fake_client(fake_client_cls(create_document_by_file={"document": {"id": "doc-1"}, "batch": "b-1"}))
    response = client.post(
        "/api/v1/documents/upload",
        headers=auth_headers(),
        data={"dataset_id": "ds-1", "permissions": '{"level":1}'},
        files={"file": ("big.txt", b"x" * 4096, "text/plain")},
    )
    assert response.status_code == 413
    assert client.fake.calls == []  # 超限文件不得转发到 Dify


def test_upload_rejects_disallowed_extension(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """扩展名白名单在落 Dify 前生效：415 + 零转发（ Content-Type 不参与判定 ）。"""
    settings_from_env(ALLOWED_UPLOAD_EXTENSIONS=".txt,.md")
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload",
        headers=auth_headers(),
        data={"dataset_id": "ds-1", "permissions": '{"level":1}'},
        files={"file": ("payload.exe", b"MZ\x00\x01", "application/octet-stream")},
    )
    assert response.status_code == 415
    assert client.fake.calls == []


def test_upload_strips_directory_from_filename(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """文件名只取 basename：`..\\..\\evil.txt` 这类路径不会传给 Dify 的 name 字段。"""
    settings_from_env(DEFAULT_DATASET_ID="ds-1")
    client = make_fake_client(
        fake_client_cls(create_document_by_file={"document": {"id": "doc-9", "name": "x.txt"}, "batch": "batch-9"})
    )
    body = client.post(
        "/api/v1/documents/upload",
        headers=auth_headers(),
        data={"permissions": '{"level":2}'},
        files={"file": ("..\\..\\windows\\system32\\evil.txt", b"hi", "text/plain")},
    ).json()
    kwargs = client.fake.calls_of("create_document_by_file")[0]
    assert kwargs["file_name"] == "evil.txt"
    assert body["batch"] == "batch-9"
    assert body["document_id"] == "doc-9"


def test_upload_requires_permissions_under_deny_policy(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """未带 `permissions` 时，deny 策略下必须 403。

    未打标文档在 deny 策略下永远检索不到，允许上传等于制造"看不见的垃圾数据"，
    因此这里前置拦截而不是先落库再提醒。
    """
    settings_from_env(DEFAULT_DATASET_ID="ds-1", PERMISSION_UNTAGGED_POLICY="deny")
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload",
        headers=auth_headers(),
        data={},
        files={"file": ("a.txt", b"hi", "text/plain")},
    )
    assert response.status_code == 403


def test_text_upload_rejects_oversize(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """文本上传走 `MAX_TEXT_UPLOAD_BYTES`（与文件上传分开配额），超限同样 413 + 零转发。"""
    settings_from_env(MAX_TEXT_UPLOAD_BYTES="64", DEFAULT_DATASET_ID="ds-1")
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload-text",
        headers=auth_headers(),
        data={"name": "a.txt", "text": "x" * 200, "permissions": '{"level":1}'},
    )
    assert response.status_code == 413
    assert client.fake.calls == []


# ===== 权限标签更新防误清空 =====


def test_update_permissions_rejects_all_empty_payload(
    make_fake_client,
    fake_client_cls,
    auth_headers,
    settings_from_env,
):
    """PUT 传 `{}` 一律 400：一次误发的空 body 不该把整篇文档的权限标签清空。"""
    settings_from_env(DEFAULT_DATASET_ID="ds-1")
    client = make_fake_client(fake_client_cls())
    response = client.put("/api/v1/documents/doc-1/permissions", json={}, headers=auth_headers())
    assert response.status_code == 400
    assert client.fake.calls == []
