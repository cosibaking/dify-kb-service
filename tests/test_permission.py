"""app/permission.py 纯逻辑单元测试（无 I/O，不需要 Dify 服务）。

本文件是权限模型的"定义即示例"：网关的可见性判定只有这一套规则，
路由层（test_routes.py / test_security_routes.py）里的 HTTP 行为都是它的投影。

四组能力按调用顺序排列：
1. 用户身份与白名单 token（`validate_user_id` / `to_user_token` / `build_users_token`）；
2. 下发给 Dify 的预过滤条件（`build_filtering_conditions`）——第一层，只为省流量；
3. 从上游记录里取权限字段（`normalize_doc_metadata` / `extract_doc_metadata`）；
4. 权威判定与自定义过滤（`is_visible` / `filter_records` / `evaluate_metadata_filter`）。

注意第 2 层与第 4 层是**冗余**的：即使 Dify 预过滤漏了或没启用，
`filter_records` 也必须在网关侧把不可见记录剔掉。
"""

from typing import Any, Dict

import pytest

from app.permission import (
    UnsupportedFilterError,
    build_filtering_conditions,
    build_users_token,
    coerce_level,
    evaluate_metadata_filter,
    extract_doc_metadata,
    filter_records,
    is_visible,
    normalize_doc_metadata,
    parse_users_token,
    to_user_token,
    validate_user_id,
)

# Any：以 **FIELDS 展开时，mypy 无法按键推断目标形参类型（含 int 的 default_level）
FIELDS: Dict[str, Any] = {"field_level": "perm_level", "field_scope": "perm_scope", "field_users": "perm_users"}


# ===== user_id 校验与 token =====


def test_validate_user_id_ok():
    """首尾空白会被裁掉：身份来自请求头，多一个空格就会判定成另一个用户。"""
    assert validate_user_id("alice") == "alice"
    assert validate_user_id("  bob  ") == "bob"


@pytest.mark.parametrize("bad", ["", "  ", "a,b", "a:b", "a b", "a\nb"])
def test_validate_user_id_rejects(bad):
    """禁止空白、逗号、冒号——它们都是白名单 token 的分隔符。

    不过滤的话 `alice, u:admin` 这样的 user_id 就能把自己拼进别的文档白名单里。
    这里抛 ValueError，路由层会转成 4xx 而不是 500。
    """
    with pytest.raises(ValueError):
        validate_user_id(bad)


def test_to_user_token_format():
    """单个用户的 token 形态，前后各带逗号：`contains` 匹配时必须有边界才不算误命中。"""
    assert to_user_token("alice") == ",u:alice,"


def test_build_users_token():
    """写侧：文档白名单序列化成 Dify 字符串元数据值。空列表返回空串表示"不靠白名单授权"。"""
    assert build_users_token(["alice", "bob"]) == ",u:alice,u:bob,"
    assert build_users_token([]) == ""
    assert build_users_token(["alice"]) == ",u:alice,"


def test_parse_users_token_roundtrip():
    """读侧与写侧互逆，且兼容三种上游形态（字符串 token / 列表 / None）。"""
    assert parse_users_token(build_users_token(["alice", "bob"])) == ["alice", "bob"]
    assert parse_users_token(None) == []
    assert parse_users_token("") == []
    assert parse_users_token(["alice", "bob"]) == ["alice", "bob"]


def test_token_no_substring_spoofing():
    """`,u:alice,` 含 `alic` 子串，但解析结果里不能有 `alic`——前缀匹配必须被排除。"""
    users = parse_users_token(to_user_token("alice"))
    assert users == ["alice"]
    assert "alic" not in users


# ===== Dify 预过滤条件编译 =====


def test_build_filtering_conditions_structure():
    """下发结构：一个 `or` 包三/四类条件（密级 ≤、每个 scope 一条 is、白名单 contains）。

    调用示例：把返回值直接塞进 Dify 检索请求的 `filtering_conditions` 即可。
    `logical_operator` 恒为 or（任一授权命中即可见），网关不生成嵌套组。
    """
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
    """没有授权域时一条 scope 条件都不生成：条件数随 scopes 长度变化，不预留空位。"""
    cond = build_filtering_conditions("bob", 1, [], **FIELDS)
    assert len(cond["conditions"]) == 2  # level + users


def test_build_filtering_conditions_rejects_bad_user():
    """脏 user_id 不得被拼进下发给上游的条件里，直接 ValueError 拒绝。"""
    with pytest.raises(ValueError):
        build_filtering_conditions("bad,id", 1, [], **FIELDS)


# ===== doc_metadata 归一化与提取 =====


def test_normalize_doc_metadata_forms():
    """统一成 `{name: value}` 字典：Dify 在不同接口里会把元数据返回成 dict 或 list-of-dict。

    认不出来的形态返回 `{}`（视为未打标）而不是抛异常——判定层据此走未打标策略。
    """
    assert normalize_doc_metadata(None) == {}
    assert normalize_doc_metadata({"perm_level": 2}) == {"perm_level": 2}
    assert normalize_doc_metadata(
        [
            {"id": "x", "name": "perm_level", "type": "number", "value": 2},
            {"id": "y", "name": "perm_scope", "type": "string", "value": "hr"},
        ]
    ) == {"perm_level": 2, "perm_scope": "hr"}
    assert normalize_doc_metadata("garbage") == {}


def test_extract_doc_metadata_paths():
    """检索结果里的 doc_metadata 有三种落点，取不到返回 None（"无法判定"，与"未打标"不同）。

    调用示例：把上游返回的**单条记录**整体传进来即可，不需要自己找路径。
    None 走未打标策略；工作流权限模式下整批都取不到时由路由层直接 fail-closed（见 app/routes/query.py）。
    """
    retrieve_rec = {"segment": {"id": "s1", "document": {"id": "d1", "doc_metadata": {"perm_level": 1}}}}
    workflow_rec = {
        "content": "c",
        "metadata": {"document": {"name": "n", "doc_metadata": [{"name": "perm_level", "value": 2}]}},
    }
    # 真实 Dify 工作流知识检索节点条目：SourceMetadata 平铺，doc_metadata 直接在 metadata 下
    dify_source_rec = {
        "content": "c",
        "title": "t",
        "metadata": {"_source": "knowledge", "document_id": "d1", "doc_metadata": {"perm_level": 3}},
    }
    bare_rec = {"document": {"doc_metadata": {"a": 1}}}
    assert extract_doc_metadata(retrieve_rec) == {"perm_level": 1}
    assert extract_doc_metadata(workflow_rec) == [{"name": "perm_level", "value": 2}]
    assert extract_doc_metadata(dify_source_rec) == {"perm_level": 3}
    assert extract_doc_metadata(bare_rec) == {"a": 1}
    assert extract_doc_metadata({"content": "no meta"}) is None


def test_coerce_level():
    """密级归一化成 int 或 None：上游 number 值可能回传 `"2"`、`2.0` 甚至 `True`。

    `True` 必须判为 None——Python 里 bool 是 int 的子类，不特判就会把布尔当成密级 1 放行。
    """
    assert coerce_level(3) == 3
    assert coerce_level(3.0) == 3
    assert coerce_level("2") == 2
    assert coerce_level(" 4 ") == 4
    assert coerce_level(None) is None
    assert coerce_level(True) is None
    assert coerce_level("abc") is None


# ===== 兜底可见性判定 =====


def _vis(meta, user_id="alice", user_level=1, user_scopes=None, **kw):
    """is_visible 的默认参数收束：字段名固定用 FIELDS，只暴露本次要验证的维度。"""
    args = dict(user_id=user_id, user_level=user_level, user_scopes=user_scopes or [], **FIELDS)
    args.update(kw)
    return is_visible(meta, **args)


def test_visibility_level_grant():
    """密级授权：用户密级 ≥ 文档密级即可见（数值越大越敏感）。"""
    assert _vis({"perm_level": 2}, user_level=2) is True
    assert _vis({"perm_level": 3}, user_level=2) is False
    # 密级字段为字符串（Dify number 值回传可能有形态差异）也要能判定
    assert _vis({"perm_level": "2"}, user_level=2) is True


def test_visibility_scope_grant():
    """授权域授权：精确匹配，不做前缀或子串——`hr` 不应命中 `hr-biz`。"""
    assert _vis({"perm_scope": "hr"}, user_scopes=["hr", "fin"]) is True
    assert _vis({"perm_scope": "hr"}, user_scopes=["fin"]) is False


def test_visibility_users_grant():
    """白名单授权：按 token 解析后比对，杜绝子串欺骗。

    `,u:alic,` 里 alice 是 alic 的超串，方向反过来同样不能命中，
    否则给一个人授权就能顺带看到所有以它开头的用户名文档。
    """
    assert _vis({"perm_users": ",u:alice,u:bob,"}) is True
    assert _vis({"perm_users": ",u:bob,"}) is False
    # 子串欺骗：文档白名单只有 alic，alice 不可见
    assert _vis({"perm_users": ",u:alic,"}, user_id="alice") is False


def test_visibility_union():
    """三种授权取并集：任一命中即可见，全部落空才不可见。

    这是与 `build_filtering_conditions` 一致的语义（下发的是 or），两层必须同构，
    否则预过滤放行的记录会在兜底层被吃掉，表现为"结果条数莫名变少"。
    """
    meta = {"perm_level": 5, "perm_scope": "cto", "perm_users": ",u:alice,"}
    assert _vis(meta, user_id="alice", user_level=1, user_scopes=["intern"]) is True  # users 命中
    assert _vis({"perm_level": 5, "perm_scope": "cto"}, user_id="dave", user_level=1, user_scopes=["cto"]) is True


def test_visibility_untagged_policies():
    """完全没打权限标签时，走 PERMISSION_UNTAGGED_POLICY 三种策略。

    - deny：一律不可见（默认，最安全）；
    - allow：一律可见（用于逐步迁移的库）；
    - default：按 `default_level` 补齐密级后再判，等于"未打标视为 N 级"。
    """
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
    """list-of-dict 形态的元数据（工作流回传常见）直接判定，无需调用方先归一化。"""
    meta = [{"name": "perm_level", "value": 1}, {"name": "perm_scope", "value": "hr"}]
    assert _vis(meta, user_level=1) is True
    assert _vis(meta, user_scopes=["hr"]) is True


def test_filter_records_preserves_order():
    """兜底过滤：剔除不可见记录但**保持原有排序**（相关性顺序由上游决定，网关不得重排）。"""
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
    """单条件求值的快捷入口：统一包成 `and` 组，只变操作符/字段名/比较值。"""
    return evaluate_metadata_filter(
        META, {"logical_operator": "and", "conditions": [{"name": name, "comparison_operator": op, "value": value}]}
    )


def test_eval_text_ops():
    """文本类操作符与 Dify 同名同义，调用方在请求里写的过滤条件能本地跑出一致结果。

    `in` / `not in` 的 value 是逗号分隔字符串，比较前会逐项 strip。
    """
    assert _ev("is", "source", "wiki") is True
    assert _ev("is not", "source", "blog") is True
    assert _ev("contains", "source", "ik") is True
    assert _ev("start with", "source", "win") is False
    assert _ev("in", "source", "blog, wiki") is True
    assert _ev("not in", "source", "blog,bob") is True


def test_eval_numeric_ops():
    """数值比较同时接受 ASCII 与 Unicode 符号；`"2000"` 这样的字符串值会先转成数字再比。"""
    assert _ev("<=", "year", 2024) is True
    assert _ev("<", "year", 2024) is False
    assert _ev("≥", "year", "2000") is True
    assert _ev("=", "year", 2024) is True
    assert _ev("≠", "year", 2023) is True


def test_eval_empty_ops():
    """只有 `empty` / `not empty` 能对缺失字段成立，其余操作符一律不命中（fail-closed）。

    若把"字段不存在"当成 `is not x` 为真，一个改名就会让整库文档突然对所有人可见。
    """
    assert _ev("empty", "empty_field", None) is True
    assert _ev("not empty", "source", None) is True
    assert _ev("empty", "missing_field", None) is True
    # fail-closed：字段缺失时除 empty 外一律不命中
    assert _ev("is", "missing_field", "x") is False
    assert _ev("<=", "missing_field", 1) is False


def test_eval_and_or():
    """`and` 全真才真、`or` 一真即真；只支持单层，不支持嵌套条件组。"""
    assert (
        evaluate_metadata_filter(
            META,
            {
                "logical_operator": "and",
                "conditions": [
                    {"name": "source", "comparison_operator": "is", "value": "wiki"},
                    {"name": "year", "comparison_operator": ">", "value": 2020},
                ],
            },
        )
        is True
    )
    assert (
        evaluate_metadata_filter(
            META,
            {
                "logical_operator": "and",
                "conditions": [
                    {"name": "source", "comparison_operator": "is", "value": "blog"},
                    {"name": "year", "comparison_operator": ">", "value": 2020},
                ],
            },
        )
        is False
    )
    assert (
        evaluate_metadata_filter(
            META,
            {
                "logical_operator": "or",
                "conditions": [
                    {"name": "source", "comparison_operator": "is", "value": "blog"},
                    {"name": "year", "comparison_operator": ">", "value": 2020},
                ],
            },
        )
        is True
    )


def test_eval_errors():
    """DSL 写错必须显式抛错，四种形态：空 conditions、未知操作符、非法 logical_operator、缺 comparison_operator。

    调用示例：请求里带 `metadata_filter` 时，网关用同一套求值器做兜底过滤（见 app/routes/query.py），
    这里抛出的 UnsupportedFilterError 会被转成 **400**，而不是静默判为"不命中"。
    静默返回 False 会让调用方误以为"库里没有匹配的文档"，实际是自己的过滤条件写错了。
    """
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"logical_operator": "and", "conditions": []})
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"conditions": [{"name": "a", "comparison_operator": "xor", "value": 1}]})
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(
            META,
            {
                "logical_operator": "not",
                "conditions": [{"name": "source", "comparison_operator": "is", "value": "wiki"}],
            },
        )
    with pytest.raises(UnsupportedFilterError):
        evaluate_metadata_filter(META, {"conditions": [{"name": "source"}]})
