"""app/permission.py 纯逻辑单元测试（无 I/O，不需要 Dify 服务）。"""

import pytest

from app.permission import (
    UnsupportedFilterError,
    build_filtering_conditions,
    coerce_level,
    build_users_token,
    evaluate_metadata_filter,
    extract_doc_metadata,
    filter_records,
    is_visible,
    normalize_doc_metadata,
    parse_users_token,
    to_user_token,
    validate_user_id,
)

FIELDS = {"field_level": "perm_level", "field_scope": "perm_scope", "field_users": "perm_users"}


# ===== user_id 校验与 token =====

def test_validate_user_id_ok():
    assert validate_user_id("alice") == "alice"
    assert validate_user_id("  bob  ") == "bob"


@pytest.mark.parametrize("bad", ["", "  ", "a,b", "a:b", "a b", "a\nb"])
def test_validate_user_id_rejects(bad):
    with pytest.raises(ValueError):
        validate_user_id(bad)


def test_to_user_token_format():
    assert to_user_token("alice") == ",u:alice,"


def test_build_users_token():
    assert build_users_token(["alice", "bob"]) == ",u:alice,u:bob,"
    assert build_users_token([]) == ""
    assert build_users_token(["alice"]) == ",u:alice,"


def test_parse_users_token_roundtrip():
    assert parse_users_token(build_users_token(["alice", "bob"])) == ["alice", "bob"]
    assert parse_users_token(None) == []
    assert parse_users_token("") == []
    assert parse_users_token(["alice", "bob"]) == ["alice", "bob"]


def test_token_no_substring_spoofing():
    # ",u:alice," 中包含 "alic" 子串，但解析后必须只有 alice，不含 alic
    users = parse_users_token(to_user_token("alice"))
    assert users == ["alice"]
    assert "alic" not in users


# ===== Dify 预过滤条件编译 =====

def test_build_filtering_conditions_structure():
    cond = build_filtering_conditions("alice", 3, ["hr", "fin"], **FIELDS)
    assert cond["logical_operator"] == "or"
    names = [c["name"] for c in cond["conditions"]]
    assert names == ["perm_level", "perm_scope", "perm_scope", "perm_users"]
    level_c = cond["conditions"][0]
    # Dify SupportedComparisonOperator 要求 Unicode 符号（ASCII "<=" 会被 400 拒绝）
    assert level_c["comparison_operator"] == "≤"
    assert level_c["value"] == 3
    assert isinstance(level_c["value"], int)
    scope_c = cond["conditions"][1]
    assert scope_c["comparison_operator"] == "is"
    assert scope_c["value"] == "hr"
    users_c = cond["conditions"][-1]
    assert users_c["comparison_operator"] == "contains"
    assert users_c["value"] == ",u:alice,"


def test_build_filtering_conditions_empty_scopes():
    cond = build_filtering_conditions("bob", 1, [], **FIELDS)
    assert len(cond["conditions"]) == 2  # level + users


def test_build_filtering_conditions_rejects_bad_user():
    with pytest.raises(ValueError):
        build_filtering_conditions("bad,id", 1, [], **FIELDS)


# ===== doc_metadata 归一化与提取 =====

def test_normalize_doc_metadata_forms():
    assert normalize_doc_metadata(None) == {}
    assert normalize_doc_metadata({"perm_level": 2}) == {"perm_level": 2}
    assert normalize_doc_metadata([
        {"id": "x", "name": "perm_level", "type": "number", "value": 2},
        {"id": "y", "name": "perm_scope", "type": "string", "value": "hr"},
    ]) == {"perm_level": 2, "perm_scope": "hr"}
    assert normalize_doc_metadata("garbage") == {}


def test_extract_doc_metadata_paths():
    retrieve_rec = {"segment": {"id": "s1", "document": {"id": "d1", "doc_metadata": {"perm_level": 1}}}}
    workflow_rec = {"content": "c", "metadata": {"document": {"name": "n", "doc_metadata": [{"name": "perm_level", "value": 2}]}}}
    # 真实 Dify 工作流知识检索节点条目：SourceMetadata 平铺，doc_metadata 直接在 metadata 下
    dify_source_rec = {"content": "c", "title": "t", "metadata": {"_source": "knowledge", "document_id": "d1", "doc_metadata": {"perm_level": 3}}}
    bare_rec = {"document": {"doc_metadata": {"a": 1}}}
    assert extract_doc_metadata(retrieve_rec) == {"perm_level": 1}
    assert extract_doc_metadata(workflow_rec) == [{"name": "perm_level", "value": 2}]
    assert extract_doc_metadata(dify_source_rec) == {"perm_level": 3}
    assert extract_doc_metadata(bare_rec) == {"a": 1}
    assert extract_doc_metadata({"content": "no meta"}) is None


def test_coerce_level():
    assert coerce_level(3) == 3
    assert coerce_level(3.0) == 3
    assert coerce_level("2") == 2
    assert coerce_level(" 4 ") == 4
    assert coerce_level(None) is None
    assert coerce_level(True) is None
    assert coerce_level("abc") is None


# ===== 兜底可见性判定 =====

def _vis(meta, user_id="alice", user_level=1, user_scopes=None, **kw):
    args = dict(user_id=user_id, user_level=user_level, user_scopes=user_scopes or [], **FIELDS)
    args.update(kw)
    return is_visible(meta, **args)


def test_visibility_level_grant():
    assert _vis({"perm_level": 2}, user_level=2) is True
    assert _vis({"perm_level": 3}, user_level=2) is False
    # 密级字段为字符串（Dify number 值回传可能有形态差异）也要能判定
    assert _vis({"perm_level": "2"}, user_level=2) is True


def test_visibility_scope_grant():
    assert _vis({"perm_scope": "hr"}, user_scopes=["hr", "fin"]) is True
    assert _vis({"perm_scope": "hr"}, user_scopes=["fin"]) is False


def test_visibility_users_grant():
    assert _vis({"perm_users": ",u:alice,u:bob,"}) is True
    assert _vis({"perm_users": ",u:bob,"}) is False
    # 子串欺骗：文档白名单只有 alic，alice 不可见
    assert _vis({"perm_users": ",u:alic,"}, user_id="alice") is False


def test_visibility_union():
    # 三授权并集：任一命中即可见
    meta = {"perm_level": 5, "perm_scope": "cto", "perm_users": ",u:alice,"}
    assert _vis(meta, user_id="alice", user_level=1, user_scopes=["intern"]) is True  # users 命中
    assert _vis({"perm_level": 5, "perm_scope": "cto"}, user_id="dave", user_level=1, user_scopes=["cto"]) is True


def test_visibility_untagged_policies():
    assert _vis({}, untagged_policy="deny") is False
    assert _vis(None, untagged_policy="deny") is False
    assert _vis({}, untagged_policy="allow") is True
    assert _vis({}, user_level=1, untagged_policy="default", default_level=1) is True
    assert _vis({}, user_level=0, untagged_policy="default", default_level=1) is False
    # 部分打标（仅 users）不算未打标：不走策略分支，正常并集判定
    assert _vis({"perm_users": ",u:bob,"}, user_id="alice", untagged_policy="allow") is False
    assert _vis({"perm_users": ",u:bob,"}, user_id="alice", untagged_policy="deny") is False
    assert _vis({"perm_users": ",u:bob,"}, user_id="bob", untagged_policy="deny") is True


def test_visibility_list_metadata():
    meta = [{"name": "perm_level", "value": 1}, {"name": "perm_scope", "value": "hr"}]
    assert _vis(meta, user_level=1) is True
    assert _vis(meta, user_scopes=["hr"]) is True


def test_filter_records_preserves_order():
    recs = [
        {"segment": {"document": {"doc_metadata": {"perm_level": 1}}}, "i": 0},
        {"segment": {"document": {"doc_metadata": {"perm_level": 5}}}, "i": 1},
        {"segment": {"document": {"doc_metadata": {"perm_users": ",u:alice,"}}}, "i": 2},
    ]
    out = filter_records(recs, user_id="alice", user_level=1, user_scopes=[], **FIELDS)
    assert [r["i"] for r in out] == [0, 2]


# ===== 自定义 metadata_filter 本地求值 =====

META = {"source": "wiki", "year": 2024, "empty_field": ""}


def _ev(op, name, value):
    return evaluate_metadata_filter(META, {"logical_operator": "and", "conditions": [
        {"name": name, "comparison_operator": op, "value": value}]})


def test_eval_text_ops():
    assert _ev("is", "source", "wiki") is True
    assert _ev("is not", "source", "blog") is True
    assert _ev("contains", "source", "ik") is True
    assert _ev("start with", "source", "win") is False
    assert _ev("in", "source", "blog, wiki") is True
    assert _ev("not in", "source", "blog,bob") is True


def test_eval_numeric_ops():
    assert _ev("<=", "year", 2024) is True
    assert _ev("<", "year", 2024) is False
    assert _ev("≥", "year", "2000") is True
    assert _ev("=", "year", 2024) is True
    assert _ev("≠", "year", 2023) is True


def test_eval_empty_ops():
    assert _ev("empty", "empty_field", None) is True
    assert _ev("not empty", "source", None) is True
    assert _ev("empty", "missing_field", None) is True
    # fail-closed：字段缺失时除 empty 外一律不命中
    assert _ev("is", "missing_field", "x") is False
    assert _ev("<=", "missing_field", 1) is False


def test_eval_and_or():
    assert evaluate_metadata_filter(META, {"logical_operator": "and", "conditions": [
        {"name": "source", "comparison_operator": "is", "value": "wiki"},
        {"name": "year", "comparison_operator": ">", "value": 2020},
    ]}) is True
    assert evaluate_metadata_filter(META, {"logical_operator": "and", "conditions": [
        {"name": "source", "comparison_operator": "is", "value": "blog"},
        {"name": "year", "comparison_operator": ">", "value": 2020},
    ]}) is False
    assert evaluate_metadata_filter(META, {"logical_operator": "or", "conditions": [
        {"name": "source", "comparison_operator": "is", "value": "blog"},
        {"name": "year", "comparison_operator": ">", "value": 2020},
    ]}) is True


def test_eval_errors():
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"logical_operator": "and", "conditions": []})
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"conditions": [{"name": "a", "comparison_operator": "xor", "value": 1}]})
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"logical_operator": "not", "conditions": [
            {"name": "source", "comparison_operator": "is", "value": "wiki"}]})
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"conditions": [{"name": "source"}]})
