"""文档权限纯逻辑模块（无 I/O，可独立单测）。

职责：
- 白名单 token 构造与解析（包裹式格式防子串误匹配）：["alice"] <-> ",u:alice,"
- 将用户权限上下文编译为 Dify 元数据过滤条件（单层 OR 组，Dify 不支持嵌套）
- doc_metadata 归一化（兼容 dict 与 list-of-{name,value} 两种形态）
- 网关兜底可见性判定（唯一权威层，Dify 预过滤仅是性能优化）
- 调用方自定义 metadata_filter 的本地求值（权限条件占用 Dify 预过滤时降级执行）
"""

from typing import Any, Dict, List, Optional

# ===== 白名单 token =====

_TOKEN_SEP = ","
_TOKEN_PREFIX = "u:"


def validate_user_id(user_id: str) -> str:
    """user_id 不允许包含逗号/冒号/空白，否则包裹式 token 会产生子串误匹配。"""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id 不能为空")
    if any(ch in uid for ch in (_TOKEN_SEP, ":", " ", "\n", "\t")):
        raise ValueError("user_id 不允许包含逗号、冒号或空白字符")
    return uid


def to_user_token(user_id: str) -> str:
    """单个用户 ID 的匹配 token：alice -> ,u:alice,"""
    return f"{_TOKEN_SEP}{_TOKEN_PREFIX}{validate_user_id(user_id)}{_TOKEN_SEP}"


def build_users_token(user_ids: List[str]) -> str:
    """文档白名单字段值：["alice","bob"] -> ",u:alice,u:bob,"；空列表 -> ""。"""
    if not user_ids:
        return ""
    return "".join(f"{_TOKEN_SEP}{_TOKEN_PREFIX}{validate_user_id(u)}" for u in user_ids) + _TOKEN_SEP


def parse_users_token(value: Any) -> List[str]:
    """解析文档 perm_users 字段值为用户 ID 列表；兼容 list 形态。"""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    ids: List[str] = []
    for part in str(value).split(_TOKEN_SEP):
        part = part.strip()
        if part.startswith(_TOKEN_PREFIX):
            ids.append(part[len(_TOKEN_PREFIX):])
        elif part:
            ids.append(part)
    return ids


# ===== Dify 预过滤条件编译 =====

def build_filtering_conditions(
    user_id: str,
    user_level: int,
    user_scopes: List[str],
    *,
    field_level: str,
    field_scope: str,
    field_users: str,
) -> Dict[str, Any]:
    """编译为 Dify retrieval_model.metadata_filtering_conditions（单层 OR 组）。

    可见性 = 密级达标 OR 部门命中 OR 白名单命中：
    - field_level  "≤"   user_level        （number 字段，NULL 比较恒为假 -> 未打标不可见）
    - field_scope  "is"  scope             （每个 scope 一条，Dify 无 "in 变量列表" 的稳定写法）
    - field_users  "contains" ",u:<uid>,"  （包裹式 token 防子串误匹配）

    仅在 PERMISSION_UNTAGGED_POLICY=deny 时下发；allow/default 策略下 Dify 无法
    表达 NULL->默认值 语义，此时跳过预过滤、完全依赖网关兜底层。
    """
    # 注意：Dify 数值比较操作符是 Unicode 符号（≤/≥/=），ASCII 的 "<=" 会被其 pydantic Literal 校验拒绝
    conditions: List[Dict[str, Any]] = [
        {"name": field_level, "comparison_operator": "≤", "value": int(user_level)},
    ]
    for scope in user_scopes or []:
        s = str(scope).strip()
        if s:
            conditions.append({"name": field_scope, "comparison_operator": "is", "value": s})
    conditions.append({"name": field_users, "comparison_operator": "contains", "value": to_user_token(user_id)})
    return {"logical_operator": "or", "conditions": conditions}


# ===== doc_metadata 归一化与提取 =====

def normalize_doc_metadata(raw: Any) -> Dict[str, Any]:
    """归一化文档元数据。

    Dify 内部存储为 dict {name: value}；文档列表/检索响应可能呈现
    list-of-{id,name,type,value} 形态。两种都转成 {name: value}。
    """
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        out: Dict[str, Any] = {}
        for item in raw:
            if isinstance(item, dict) and "name" in item:
                out[str(item["name"])] = item.get("value")
        return out
    return {}


def extract_doc_metadata(record: Dict[str, Any]) -> Optional[Any]:
    """从检索记录中提取 doc_metadata，兼容直检与工作流输出两种结构。

    - 直检 /retrieve:      record["segment"]["document"]["doc_metadata"]
    - 工作流知识检索节点:  record["metadata"]["doc_metadata"]
      （节点输出变量只有 result，条目为 Source.model_dump：
        metadata 即 SourceMetadata，doc_metadata 平铺在其下，无 document 层；
        保留 ("metadata","document") 路径以兼容旧版结构）
    """
    for path in (
        ("segment", "document"),
        ("metadata", "document"),
        ("metadata",),
        ("document",),
    ):
        cur: Any = record
        ok = True
        for key in path:
            if isinstance(cur, dict) and isinstance(cur.get(key), dict):
                cur = cur[key]
            else:
                ok = False
                break
        if ok and "doc_metadata" in cur:
            return cur["doc_metadata"]
    return None


def coerce_level(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


# ===== 兜底可见性判定（唯一权威层）=====

def is_visible(
    doc_metadata: Any,
    *,
    user_id: str,
    user_level: int,
    user_scopes: List[str],
    field_level: str,
    field_scope: str,
    field_users: str,
    untagged_policy: str = "deny",
    default_level: int = 1,
) -> bool:
    """判断文档对给定用户是否可见（三授权并集，任一命中即可见）。"""
    norm = normalize_doc_metadata(doc_metadata)
    level = coerce_level(norm.get(field_level))
    scope = norm.get(field_scope)
    scope = str(scope).strip() if scope is not None else ""
    users = parse_users_token(norm.get(field_users))

    if level is None and not scope and not users:
        # 未打标文档：按策略处理（fail-closed 默认）
        if untagged_policy == "allow":
            return True
        if untagged_policy == "default":
            return user_level >= default_level
        return False

    if level is not None and user_level >= level:
        return True
    if scope and scope in (user_scopes or []):
        return True
    if user_id and user_id in users:
        return True
    return False


def filter_records(
    records: List[Dict[str, Any]],
    *,
    user_id: str,
    user_level: int,
    user_scopes: List[str],
    field_level: str,
    field_scope: str,
    field_users: str,
    untagged_policy: str = "deny",
    default_level: int = 1,
) -> List[Dict[str, Any]]:
    """对 Dify 返回的原始记录做兜底权限过滤，保持原有顺序。"""
    return [
        r
        for r in records
        if is_visible(
            extract_doc_metadata(r),
            user_id=user_id,
            user_level=user_level,
            user_scopes=user_scopes,
            field_level=field_level,
            field_scope=field_scope,
            field_users=field_users,
            untagged_policy=untagged_policy,
            default_level=default_level,
        )
    ]


# ===== 自定义 metadata_filter 本地求值器 =====

class UnsupportedFilterError(ValueError):
    """metadata_filter 含本地求值器不支持的结构或操作符。"""


_NUM_OPS = {
    "=": lambda a, b: a == b,
    "≠": lambda a, b: a != b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "≥": lambda a, b: a >= b,
    ">=": lambda a, b: a >= b,
    "≤": lambda a, b: a <= b,
    "<=": lambda a, b: a <= b,
}

_STR_OPS = {
    "contains": lambda a, b: b in a,
    "not contains": lambda a, b: b not in a,
    "start with": lambda a, b: a.startswith(b),
    "end with": lambda a, b: a.endswith(b),
}

_TEXT_OPS = {"is", "is not", "empty", "not empty", "in", "not in"} | set(_STR_OPS)
_NUMERIC_OPS = set(_NUM_OPS)


def _as_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _eval_condition(norm: Dict[str, Any], cond: Dict[str, Any]) -> bool:
    name = cond.get("name")
    op = cond.get("comparison_operator")
    target = cond.get("value")
    if not isinstance(name, str) or not isinstance(op, str):
        raise UnsupportedFilterError(f"过滤条件缺少 name/comparison_operator: {cond!r}")

    actual = norm.get(name)

    if op not in _NUMERIC_OPS | _TEXT_OPS:
        raise UnsupportedFilterError(f"不支持的过滤操作符: {op!r}")

    if op == "empty":
        return actual is None or actual == ""
    if op == "not empty":
        return not (actual is None or actual == "")
    if actual is None:
        return False  # fail-closed：字段缺失时除 empty 外一律不命中

    if op in _NUMERIC_OPS:
        a = _as_number(actual)
        b = _as_number(target)
        if a is None or b is None:
            return False
        return _NUM_OPS[op](a, b)

    a = str(actual)
    if op == "is":
        return a == str(target)
    if op == "is not":
        return a != str(target)
    if op in _STR_OPS:
        return _STR_OPS[op](a, str(target))
    if op == "in":
        items = [s.strip() for s in str(target).split(",")] if not isinstance(target, list) else [str(t) for t in target]
        return a in items
    if op == "not in":
        items = [s.strip() for s in str(target).split(",")] if not isinstance(target, list) else [str(t) for t in target]
        return a not in items


def evaluate_metadata_filter(doc_metadata: Any, metadata_filter: Dict[str, Any]) -> bool:
    """本地求值调用方自定义 metadata_filter（单层 and/or，与 Dify 语义一致）。"""
    if not isinstance(metadata_filter, dict):
        raise UnsupportedFilterError("metadata_filter 必须是对象")
    conditions = metadata_filter.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        raise UnsupportedFilterError("metadata_filter 缺少非空 conditions 数组")
    logical = str(metadata_filter.get("logical_operator", "and")).lower()
    if logical not in ("and", "or"):
        raise UnsupportedFilterError(f"logical_operator 仅支持 and/or，收到 {logical!r}")

    norm = normalize_doc_metadata(doc_metadata)
    results = (_eval_condition(norm, c) if isinstance(c, dict) else None for c in conditions)
    for r in results:
        if r is None:
            raise UnsupportedFilterError("conditions 每项必须是对象")
        if logical == "and" and not r:
            return False
        if logical == "or" and r:
            return True
    return logical == "and"
