"""路由层成功路径与请求校验示例（TestClient + 假 DifyClient，无网络 I/O）。

定位：`test_security_routes.py` 讲"网关会拒绝什么"，`test_error_mapping.py` 讲"上游失败怎么归位"，
本文件补齐另外两面——**正常调用长什么样**：

- 每个端点给出完整可用的请求形态（路径参数、query、Form/multipart、JSON 体），
  并断言网关转发给 Dify 的参数与回给调用方的响应结构；
- 请求体/查询参数的校验失败（422/400）同样作为示例保留，说明字段边界在哪。

约定：所有用例都不碰真实网络，Dify 侧行为由 `conftest.FakeDifyClient` 的 `responses` 决定；
`client.fake.calls_of("方法名")` 取回该方法的调用参数，是最直接的"网关到底发了什么"证据。
"""

import pytest

# ===== 知识库 =====


def test_create_dataset_returns_dataset_identity(make_fake_client, fake_client_cls, auth_headers):
    """POST /api/v1/datasets：创建空知识库，拿到后续上传要用的 dataset_id。"""
    upstream = {"id": "ds-new", "name": "研发手册", "description": "内部规范"}
    client = make_fake_client(fake_client_cls(create_dataset=dict(upstream)))
    response = client.post(
        "/api/v1/datasets",
        json={"name": "研发手册", "description": "内部规范"},
        headers=auth_headers(user="alice"),
    )
    assert response.status_code == 200
    body = response.json()
    # 响应只保留知识库标识与描述，不泄漏 Dify 侧的处理规则等内部结构
    assert body["id"] == "ds-new"
    assert body["name"] == "研发手册"
    assert client.fake.calls_of("create_dataset")[0] == {"name": "研发手册", "description": "内部规范"}


def test_create_dataset_requires_name(make_fake_client, fake_client_cls):
    """CreateDatasetRequest.name 是必填项：缺字段直接 422，不打扰上游。"""
    client = make_fake_client(fake_client_cls())
    response = client.post("/api/v1/datasets", json={"description": "只有描述"})
    assert response.status_code == 422
    assert client.fake.calls == []


def test_list_datasets_forwards_pagination_and_keyword(make_fake_client, fake_client_cls, auth_headers):
    """GET /api/v1/datasets：分页与关键字原样转发，上游分页字段原样回给调用方。"""
    upstream = {"data": [{"id": "ds-1", "name": "研发手册"}], "has_more": False, "page": 2, "limit": 5}
    client = make_fake_client(fake_client_cls(list_datasets=dict(upstream)))
    response = client.get("/api/v1/datasets", params={"page": 2, "limit": 5, "keyword": "手册"}, headers=auth_headers())
    assert response.status_code == 200
    assert response.json()["page"] == 2  # 网关不做二次包装，调用方按 Dify 分页结构解析
    assert client.fake.calls_of("list_datasets")[0] == {"page": 2, "limit": 5, "keyword": "手册"}


def test_list_datasets_rejects_out_of_range_pagination(make_fake_client, fake_client_cls):
    """limit 取值范围 1-100（Query 校验），越界 422 而不是静默截断。"""
    client = make_fake_client(fake_client_cls())
    assert client.get("/api/v1/datasets", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/datasets", params={"limit": 101}).status_code == 422
    assert client.fake.calls == []


# ===== 文件上传 =====


def test_upload_forwards_segmentation_rules_and_permission_tags(make_fake_client, fake_client_cls, auth_headers):
    """POST /documents/upload：完整的分片参数 + 权限标签如何变成 Dify 请求。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file={
                "document": {"id": "doc-1", "name": "runbook.txt", "indexing_status": "indexing"},
                "batch": "b-1",
            },
            update_document_metadata={"result": "success"},
        )
    )
    response = client.post(
        "/api/v1/documents/upload",
        headers=auth_headers(user="alice"),
        data={
            "dataset_id": "ds-1",
            "indexing_technique": "economy",
            "max_tokens": "800",
            "separator": "===",
            "permissions": '{"level": 2, "scope": "dept:rd", "users": ["alice", "bob"]}',
        },
        files={"file": ("runbook.txt", b"line one\nline two", "text/plain")},
    )
    assert response.status_code == 200
    created = client.fake.calls_of("create_document_by_file")[0]
    assert created["dataset_id"] == "ds-1"
    assert created["file_name"] == "runbook.txt"
    assert created["file_content"] == b"line one\nline two"
    assert created["indexing_technique"] == "economy"
    rules = created["process_rule"]["rules"]
    # mode=custom：调用方给了 max_tokens/separator 就走自定义分段，不再让 Dify 智能分段
    assert created["process_rule"]["mode"] == "custom"
    assert rules["segmentation"] == {"separator": "===", "max_tokens": 800}
    assert [r["id"] for r in rules["pre_processing_rules"]] == ["remove_extra_spaces", "remove_urls_emails"]
    # 标签按字段名写入：users 列表被编译成包裹式 token，检索侧才能做子串白名单匹配
    values = client.fake.calls_of("update_document_metadata")[0]["values"]
    assert values == {"perm_level": 2, "perm_scope": "dept:rd", "perm_users": ",u:alice,u:bob,"}
    body = response.json()
    assert body["permissions_tagged"] is True
    assert body["permissions_error"] is None
    assert "success" not in body  # 旧版 `success` 包裹字段已彻底移除
    assert body["indexing_status"] == "indexing"
    assert body["batch"] == "b-1"  # 用它在 /documents/{batch}/status 跟进 embedding 进度
    assert body["permissions"] == {"level": 2, "scope": "dept:rd", "users": ["alice", "bob"]}


def test_upload_rejects_empty_file(make_fake_client, fake_client_cls):
    """空文件建不出可检索文档，落 Dify 前就 400。"""
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload",
        data={"dataset_id": "ds-1", "permissions": '{"level": 1}'},
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert response.status_code == 400
    assert "文件内容为空" in response.json()["detail"]
    assert client.fake.calls == []


def test_upload_rejects_malformed_permissions_json(make_fake_client, fake_client_cls):
    """permissions 是 Form 里的 JSON 字符串：解析失败回 400 并带上原因，而不是 500。"""
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload",
        data={"dataset_id": "ds-1", "permissions": '{"level": 2,}'},
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 400
    assert "permissions 字段不是合法的权限 JSON" in response.json()["detail"]
    assert client.fake.calls == []


def test_upload_rejects_illegal_user_id_before_creating_document(make_fake_client, fake_client_cls):
    """白名单用户 ID 含逗号会破坏 token 匹配：必须在建档前拒绝，否则留下"已建未标"的文档。"""
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload",
        data={"dataset_id": "ds-1", "permissions": '{"level": 2, "users": ["alice,bob"]}'},
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert response.status_code == 400
    assert "users 中的用户 ID 非法" in response.json()["detail"]
    assert client.fake.calls == []


def test_upload_applies_default_level_when_policy_is_default(make_fake_client, fake_client_cls, settings_from_env):
    """PERMISSION_UNTAGGED_POLICY=default：不带 permissions 的上传自动补 PERMISSION_DEFAULT_LEVEL。"""
    settings_from_env(PERMISSION_UNTAGGED_POLICY="default")
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file={"document": {"id": "doc-1"}, "batch": "b-1"},
            update_document_metadata={"result": "success"},
        )
    )
    body = client.post(
        "/api/v1/documents/upload",
        data={"dataset_id": "ds-1"},
        files={"file": ("a.txt", b"hello", "text/plain")},
    ).json()
    # 补出来的标签会回显给调用方，避免"我以为没打标"的误解
    assert body["permissions"] == {"level": 1, "scope": None, "users": None}
    assert client.fake.calls_of("update_document_metadata")[0]["values"] == {
        "perm_level": 1,
        "perm_scope": None,
        "perm_users": None,
    }


def test_upload_extension_whitelist_empty_allows_any_type(make_fake_client, fake_client_cls, settings_from_env):
    """ALLOWED_UPLOAD_EXTENSIONS 显式传空白 = 不做类型限制（交由 Dify 解析器判定），此时 .exe 也能提交。

    注意：清空配置项会**回落内置默认白名单**（见 config 的 `_get_list`），
    真正的"不限制"是配置成 `,` 这类不含扩展名的分隔符，解析后得到空列表。
    """
    settings_from_env(ALLOWED_UPLOAD_EXTENSIONS=",")
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file={"document": {"id": "doc-1"}, "batch": "b-1"},
            update_document_metadata={"result": "success"},
        )
    )
    response = client.post(
        "/api/v1/documents/upload",
        data={"dataset_id": "ds-1", "permissions": '{"level": 1}'},
        files={"file": ("installer.exe", b"MZ\x00\x01", "application/octet-stream")},
    )
    assert response.status_code == 200
    assert client.fake.calls_of("create_document_by_file")[0]["file_name"] == "installer.exe"


# ===== 文本上传 =====


def test_upload_text_sanitizes_name_and_returns_document_fields(make_fake_client, fake_client_cls):
    """POST /documents/upload-text：文本推送建文档，name 只取 basename 防路径污染。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_text={"document": {"id": "doc-2", "name": "notes.md"}, "batch": "b-2"},
            update_document_metadata={"result": "success"},
        )
    )
    response = client.post(
        "/api/v1/documents/upload-text",
        data={
            "name": "reports/../notes.md",
            "text": "# 会议纪要\n仅研发可见",
            "dataset_id": "ds-1",
            "permissions": '{"level": 3, "scope": "dept:rd"}',
        },
    )
    assert response.status_code == 200
    assert client.fake.calls_of("create_document_by_text")[0] == {
        "dataset_id": "ds-1",
        "name": "notes.md",  # 目录部分被剥掉
        "text": "# 会议纪要\n仅研发可见",
    }
    body = response.json()
    assert body["document_id"] == "doc-2"
    # 上游没给 indexing_status 时网关回 waiting，保证字段始终有值可判断
    assert body["indexing_status"] == "waiting"
    assert body["name"] == "notes.md"


def test_upload_text_rejects_permissions_above_level_range(make_fake_client, fake_client_cls):
    """permissions 里的 level 受 DocumentPermissions(ge=1, le=5) 约束：越界 400。"""
    client = make_fake_client(fake_client_cls())
    response = client.post(
        "/api/v1/documents/upload-text",
        data={"name": "a.md", "text": "hello", "dataset_id": "ds-1", "permissions": '{"level": 9}'},
    )
    assert response.status_code == 400
    assert "permissions 字段不是合法的权限 JSON" in response.json()["detail"]  # pydantic 校验失败并入同一分支
    assert client.fake.calls == []


# ===== 文档权限读取与更新 =====


def test_get_document_permissions_parses_tagged_metadata(make_fake_client, fake_client_cls):
    """GET /documents/{id}/permissions：doc_metadata 的 list 形态被归一化成 DocumentPermissions。"""
    detail = {
        "name": "runbook.txt",
        "doc_metadata": [
            {"id": "m-1", "name": "perm_level", "type": "number", "value": 3},
            {"id": "m-2", "name": "perm_scope", "type": "string", "value": "dept:rd"},
            {"id": "m-3", "name": "perm_users", "type": "string", "value": ",u:alice,u:bob,"},
        ],
    }
    client = make_fake_client(fake_client_cls(get_document=dict(detail)))
    response = client.get("/api/v1/documents/doc-1/permissions", params={"dataset_id": "ds-1"})
    assert response.status_code == 200
    assert response.json() == {
        "document_id": "doc-1",
        "dataset_id": "ds-1",
        "permissions": {"level": 3, "scope": "dept:rd", "users": ["alice", "bob"]},
    }
    assert client.fake.calls_of("get_document")[0] == {"dataset_id": "ds-1", "document_id": "doc-1"}


def test_get_document_permissions_returns_null_for_untagged_document(make_fake_client, fake_client_cls):
    """未打标文档回 permissions=null（而不是 level=1 的假象），调用方可据此判断需要补标。"""
    client = make_fake_client(fake_client_cls(get_document={"name": "a.txt", "doc_metadata": {}}))
    body = client.get("/api/v1/documents/doc-1/permissions", params={"dataset_id": "ds-1"}).json()
    assert body["permissions"] is None


def test_get_document_permissions_requires_dataset_when_no_default(make_fake_client, fake_client_cls):
    """没配 DEFAULT_DATASET_ID 时 dataset_id 必须显式给，否则 400（避免猜库）。"""
    client = make_fake_client(fake_client_cls())
    response = client.get("/api/v1/documents/doc-1/permissions")
    assert response.status_code == 400
    assert "未指定 dataset_id" in response.json()["detail"]
    assert client.fake.calls == []


def test_put_document_permissions_writes_all_three_fields(make_fake_client, fake_client_cls):
    """PUT /documents/{id}/permissions：三字段整体覆写，省略的字段以 null 清除。"""
    client = make_fake_client(fake_client_cls(update_document_metadata={"result": "success"}))
    response = client.put(
        "/api/v1/documents/doc-1/permissions",
        params={"dataset_id": "ds-1"},
        json={"level": 4, "users": ["alice"]},
    )
    assert response.status_code == 200
    # 显式写请求会先确保元数据字段存在，再写文档标签
    assert client.fake.calls_of("ensure_permission_fields")[0]["dataset_id"] == "ds-1"
    assert client.fake.calls_of("update_document_metadata")[0]["values"] == {
        "perm_level": 4,
        "perm_scope": None,  # 未提供 = 清除旧值
        "perm_users": ",u:alice,",
    }
    assert response.json() == {
        "document_id": "doc-1",
        "dataset_id": "ds-1",
        "permissions": {"level": 4, "scope": None, "users": ["alice"]},
    }


# ===== 文档状态 / 列表 / 删除 =====


def test_get_indexing_status_passes_batch_through(make_fake_client, fake_client_cls):
    """GET /documents/{batch}/status：批次号来自上传响应，上游进度结构原样回吐。"""
    upstream = {"data": [{"id": "doc-1", "indexing_status": "completed", "completed_segments": 7, "total_segments": 7}]}
    client = make_fake_client(fake_client_cls(get_indexing_status=dict(upstream)))
    response = client.get("/api/v1/documents/batch-9/status", params={"dataset_id": "ds-1"})
    assert response.status_code == 200
    assert response.json()["data"][0]["indexing_status"] == "completed"
    assert client.fake.calls_of("get_indexing_status")[0] == {"dataset_id": "ds-1", "batch": "batch-9"}


def test_list_documents_forwards_dataset_and_pagination(make_fake_client, fake_client_cls):
    """GET /documents：按知识库列文档，支持翻页与关键字过滤。"""
    upstream = {"data": [{"id": "doc-1", "name": "runbook.txt"}], "has_more": True}
    client = make_fake_client(fake_client_cls(list_documents=dict(upstream)))
    response = client.get(
        "/api/v1/documents",
        params={"dataset_id": "ds-1", "page": 3, "limit": 50, "keyword": "runbook"},
    )
    assert response.status_code == 200
    assert response.json()["has_more"] is True
    assert client.fake.calls_of("list_documents")[0] == {
        "dataset_id": "ds-1",
        "page": 3,
        "limit": 50,
        "keyword": "runbook",
    }


def test_delete_document_returns_upstream_data(make_fake_client, fake_client_cls):
    """DELETE /documents/{id}：网关补一层信封说明删了哪个库的哪篇文档。"""
    client = make_fake_client(fake_client_cls(delete_document={"result": True}))
    response = client.delete("/api/v1/documents/doc-1", params={"dataset_id": "ds-1"})
    assert response.status_code == 200
    assert response.json() == {"document_id": "doc-1", "dataset_id": "ds-1", "data": {"result": True}}
    assert client.fake.calls_of("delete_document")[0] == {"dataset_id": "ds-1", "document_id": "doc-1"}


# ===== 检索：直检模式 =====


def _segment_record(content, level, document_name="手册.md", extra_meta=None, score=0.8, segment_id=None):
    """构造 Dify /retrieve 响应里的一条记录（结构：record.segment.document.doc_metadata）。"""
    return {
        "score": score,
        "segment": {
            "id": segment_id or f"seg-{content}",
            "content": content,
            "position": 1,
            "document": {"name": document_name, "doc_metadata": dict(extra_meta or {}, perm_level=level)},
        },
    }


def test_query_direct_retrieve_maps_records_to_gateway_schema(make_fake_client, fake_client_cls, settings_from_env):
    """PERMISSION_ENABLED=false 的直检：记录字段如何映射成 QueryRecord，自定义过滤如何直传 Dify。"""
    settings_from_env(PERMISSION_ENABLED="false")
    plain = {"score": None, "segment": {"content": "无分值记录", "document": {"name": "faq.md"}}}
    client = make_fake_client(
        fake_client_cls(retrieve={"records": [_segment_record("正文片段", 1, score=0.87), plain]}),
    )
    metadata_filter = {
        "logical_operator": "and",
        "conditions": [{"name": "year", "comparison_operator": "=", "value": 2026}],
    }
    response = client.post(
        "/api/v1/query",
        json={
            "query": "怎么发布",
            "dataset_id": "ds-1",
            "top_k": 3,
            "score_threshold": 0.3,
            "search_method": "semantic_search",
            "reranking_enable": False,
            "metadata_filter": metadata_filter,
        },
    )
    assert response.status_code == 200
    sent = client.fake.calls_of("retrieve")[0]
    assert sent["dataset_id"] == "ds-1"
    assert sent["top_k"] == 3  # 无兜底过滤 -> 不需要超取
    assert sent["score_threshold"] == 0.3
    assert sent["search_method"] == "semantic_search"
    assert sent["reranking_enable"] is False
    assert sent["metadata_filtering_conditions"] == metadata_filter  # 权限层未占用槽位，原样下发
    records = response.json()["records"]
    assert records[0] == {
        "content": "正文片段",
        "score": 0.87,
        "title": "手册.md",
        "metadata": None,
        "segment_id": "seg-正文片段",
    }
    # score 缺失回 0.0：调用方可以无条件按数值排序
    assert records[1]["content"] == "无分值记录"
    assert records[1]["score"] == 0.0
    assert records[1]["segment_id"] is None


def test_query_truncates_overfetch_back_to_top_k(make_fake_client, fake_client_cls, auth_headers, settings_from_env):
    """超取是为了补偿兜底过滤丢掉的记录，返回前必须截断回调用方要的 top_k。"""
    settings_from_env(DEFAULT_DATASET_ID="ds-1", PERMISSION_OVERFETCH_FACTOR="3")
    records = [
        _segment_record("第一条", 1),
        _segment_record("第二条", 1),
        _segment_record("越权条", 5),
    ]
    client = make_fake_client(fake_client_cls(retrieve={"records": records}))
    body = client.post(
        "/api/v1/query",
        json={"query": "hi", "top_k": 1},
        headers=auth_headers(user="alice", level=1),
    ).json()
    assert client.fake.calls_of("retrieve")[0]["top_k"] == 3  # 1 * 3
    assert [r["content"] for r in body["records"]] == ["第一条"]
    assert body["total"] == len(body["records"]) == 1


def test_query_keeps_custom_metadata_filter_in_fallback_layer(make_fake_client, fake_client_cls, auth_headers):
    """权限预过滤占用了 Dify 唯一 conditions 槽位：metadata_filter 改由网关本地求值。"""
    records = [
        _segment_record("研发文档", 1, extra_meta={"dept": "rd"}),
        _segment_record("市场文档", 1, extra_meta={"dept": "finance"}),
    ]
    client = make_fake_client(fake_client_cls(retrieve={"records": records}))
    body = client.post(
        "/api/v1/query",
        json={
            "query": "hi",
            "dataset_id": "ds-1",
            "metadata_filter": {
                "logical_operator": "and",
                "conditions": [{"name": "dept", "comparison_operator": "is", "value": "rd"}],
            },
        },
        headers=auth_headers(user="alice", level=2),
    ).json()
    conditions = client.fake.calls_of("retrieve")[0]["metadata_filtering_conditions"]
    assert conditions["conditions"][0]["name"] == "perm_level"  # 下发的是权限条件，不是调用方的过滤
    assert [r["content"] for r in body["records"]] == ["研发文档"]


def test_query_rejects_metadata_filter_local_evaluator_cannot_run(make_fake_client, fake_client_cls, auth_headers):
    """本地求值器不支持的操作符要立刻 400：静默忽略过滤条件等于放开越权召回。"""
    client = make_fake_client(fake_client_cls(retrieve={"records": [_segment_record("正文", 1)]}))
    response = client.post(
        "/api/v1/query",
        json={
            "query": "hi",
            "dataset_id": "ds-1",
            "metadata_filter": {"conditions": [{"name": "dept", "comparison_operator": "regex", "value": "r.*"}]},
        },
        headers=auth_headers(user="alice", level=2),
    )
    assert response.status_code == 400
    assert "metadata_filter 无法本地求值" in response.json()["detail"]


@pytest.mark.parametrize(
    ("patch", "expected_field"),
    [
        ({"top_k": 0}, "top_k"),  # ge=1
        ({"top_k": 101}, "top_k"),  # le=100
        ({"score_threshold": 1.5}, "score_threshold"),  # le=1.0
        ({"user_permissions": {"user_id": "", "level": 1}}, "user_id"),  # min_length=1
        ({"user_permissions": {"user_id": "alice", "level": 9}}, "level"),  # le=5
    ],
)
def test_query_request_field_bounds(make_fake_client, fake_client_cls, patch, expected_field):
    """QueryRequest 的字段边界（422）：错误里能定位到具体字段，便于调用方自查。"""
    client = make_fake_client(fake_client_cls())
    response = client.post("/api/v1/query", json={"query": "hi", "dataset_id": "ds-1", **patch})
    assert response.status_code == 422
    assert expected_field in str(response.json()["detail"])
    assert client.fake.calls == []


# ===== 检索：工作流模式 =====


def test_query_workflow_maps_records_and_keeps_derived_output(make_fake_client, fake_client_cls, auth_headers):
    """use_workflow=true：记录字段映射（similarity/id/document_name 回退）+ 派生输出保留。"""
    outputs = {
        "answer": "两篇文档的摘要",
        "stats": {"hit_count": 2},
        "records": [
            {
                # 知识检索节点输出的平铺形态：元数据在 metadata.doc_metadata 下
                "content": "公开片段",
                "similarity": 0.42,
                "id": "seg-1",
                "document_name": "FAQ.md",
                "metadata": {"doc_metadata": {"perm_level": 1}},
            },
            {"content": "机密片段", "score": 0.9, "id": "seg-2", "metadata": {"doc_metadata": {"perm_level": 5}}},
        ],
    }
    client = make_fake_client(fake_client_cls(run_workflow={"data": {"status": "succeeded", "outputs": outputs}}))
    body = client.post(
        "/api/v1/query",
        json={"query": "hi", "use_workflow": True, "workflow_app_id": "wf-app-1"},
        headers=auth_headers(user="alice", level=1),
    ).json()
    call = client.fake.calls_of("run_workflow")[0]
    assert call["app_id"] == "wf-app-1"  # 显式 app_id 优先于 DEFAULT_WORKFLOW_APP_ID
    assert call["user"] == "alice"
    assert body["records"] == [
        {
            "content": "公开片段",
            "score": 0.42,  # 无 score 时回退 similarity
            "title": "FAQ.md",  # 无 title 时回退 document_name
            "metadata": {"doc_metadata": {"perm_level": 1}},
            "segment_id": "seg-1",  # 无 segment_id 时回退 id
        }
    ]
    assert body["workflow_output"] == {"answer": "两篇文档的摘要", "stats": {"hit_count": 2}}


def test_query_workflow_without_app_id_is_rejected(make_fake_client, fake_client_cls, settings_from_env):
    """没有 DEFAULT_WORKFLOW_APP_ID 且请求未指定 workflow_app_id -> 400，不该盲打上游。"""
    settings_from_env(DEFAULT_WORKFLOW_APP_ID="")
    client = make_fake_client(fake_client_cls())
    response = client.post("/api/v1/query", json={"query": "hi", "use_workflow": True, "dataset_id": "ds-1"})
    assert response.status_code == 400
    assert "workflow_app_id" in response.json()["detail"]
    assert client.fake.calls == []


def test_query_workflow_permission_mode_without_app_key_is_unavailable(
    make_fake_client, fake_client_cls, settings_from_env
):
    """权限模式下的工作流检索依赖画布内检索节点：缺 DIFY_APP_API_KEY 直接 503 说明前置条件。"""
    settings_from_env(DIFY_APP_API_KEY="")
    client = make_fake_client(fake_client_cls())
    response = client.post("/api/v1/query", json={"query": "hi", "use_workflow": True, "dataset_id": "ds-1"})
    assert response.status_code == 503
    assert "DIFY_APP_API_KEY" in response.json()["detail"]
    assert client.fake.calls == []


def test_query_workflow_without_permission_returns_raw_records(make_fake_client, fake_client_cls, settings_from_env):
    """PERMISSION_ENABLED=false：拿不到记录数组也不 fail-closed，派生输出原样返回。"""
    settings_from_env(PERMISSION_ENABLED="false")
    outputs = {"answer": "自由格式回答", "records": [{"content": "片段", "metadata": {}}]}
    client = make_fake_client(fake_client_cls(run_workflow={"data": {"outputs": outputs}}))
    body = client.post(
        "/api/v1/query",
        json={"query": "hi", "use_workflow": True, "workflow_inputs": {"topic": "发布流程"}},
    ).json()
    call = client.fake.calls_of("run_workflow")[0]
    assert call["inputs"] == {"topic": "发布流程"}  # 非权限模式不注入身份变量，调用方输入完全自定
    assert call["app_id"] == "wf-test-app"  # 回落到 DEFAULT_WORKFLOW_APP_ID
    assert [r["content"] for r in body["records"]] == ["片段"]
    assert "answer" in body["workflow_output"]


# ===== 服务信息 =====


def test_root_is_self_documenting_without_credentials():
    """GET / 是不做鉴权的服务索引：默认配置下 docs/admin_ui 为 null（文档面按开关收敛）。

    注意：该端点读的是 `app.main` 导入时抓取的配置快照，因此这里只断言默认值。
    """
    from fastapi.testclient import TestClient

    from app.main import app

    body = TestClient(app).get("/").json()
    assert body["service"] == "Dify KB Gateway"
    assert body["docs"] is None
    assert body["admin_ui"] is None
    assert body["endpoints"]["query"] == "POST /api/v1/query"
