"""app/auth.py 身份裁决与限流单元测试（无网络 I/O）。

本文件是 `app/auth.py` 的调用示例集：每个函数给"合法输入 → 期望结果"和
"非法输入 → 期望拒绝"两类用例，读者可以直接照抄构造请求头/Principal。

覆盖审计项 P0#2 的安全不变量：
- 无凭据 / 错凭据 -> 401；
- 权限模式缺少终端用户 -> 403（拒绝而不是放开）；
- 请求体自报权限只可收窄、不可放大；
- 知识库访问受部署白名单与凭据授权范围双重收口。

以及审计项 P2#18 的进程内固定窗口限流（`FixedWindowLimiter` / `enforce_rate_limit`）。
"""

import time
from typing import Any, Dict

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import auth as auth_module
from app.auth import (
    FixedWindowLimiter,
    Principal,
    authenticate,
    enforce_rate_limit,
    filter_datasets_for_principal,
    match_gateway_api_key,
    resolve_datasets,
    resolve_permission_context,
)
from app.models import UserPermissions


def make_request(headers: dict) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/query",
        "headers": [(k.lower().encode(), str(v).encode()) for k, v in headers.items()],
        "query_string": b"",
        "client": ("127.0.0.1", 50000),
    }
    return Request(scope)


def http_error(callable_, *args, **kwargs) -> int:
    """执行并返回抛出的 HTTPException 状态码；未抛出则 fail。"""
    with pytest.raises(HTTPException) as exc:
        callable_(*args, **kwargs)
    return exc.value.status_code


# ===== 网关 Key 比对 =====


def test_match_gateway_api_key_hits_and_supports_rotation():
    keys = ["key-a", "key-b"]
    assert match_gateway_api_key("key-a", keys) == "key#0"
    assert match_gateway_api_key("key-b", keys) == "key#1"


@pytest.mark.parametrize("provided", ["", "wrong", "key-", "key-a ", "KEY-A"])
def test_match_gateway_api_key_rejects(provided):
    assert match_gateway_api_key(provided, ["key-a"]) is None


# ===== authenticate =====


def test_authenticate_requires_bearer_header(settings_from_env):
    settings_from_env()
    assert http_error(authenticate, make_request({})) == 401
    assert http_error(authenticate, make_request({"Authorization": "Basic abc"})) == 401
    assert http_error(authenticate, make_request({"Authorization": "Bearer"})) == 401


def test_authenticate_rejects_invalid_key(settings_from_env):
    settings_from_env()
    code = http_error(authenticate, make_request({"Authorization": "Bearer nope", "X-End-User-Id": "alice"}))
    assert code == 401


def test_authenticate_derives_identity_from_trusted_headers(settings_from_env):
    settings_from_env()
    principal = authenticate(
        make_request(
            {
                "Authorization": "Bearer gw-key-beta",
                "X-End-User-Id": "alice",
                "X-End-User-Level": "3",
                "X-End-User-Scopes": "dept:rd, dept:hr ",
            }
        )
    )
    assert principal.auth_mode == "api_key"
    assert principal.user_id == "alice"
    assert principal.level == 3
    assert principal.scopes == ("dept:rd", "dept:hr")
    # 日志/限流维度只使用 Key 摘要，绝不携带凭据原文
    assert principal.credential_label == "key#1"
    assert "gw-key-beta" not in principal.rate_limit_key


def test_authenticate_rejects_illegal_end_user_id(settings_from_env):
    settings_from_env()
    request = make_request({"Authorization": "Bearer gw-key-alpha", "X-End-User-Id": "a,b"})
    assert http_error(authenticate, request) == 400


def test_authenticate_rejects_out_of_range_level(settings_from_env):
    settings_from_env()
    assert (
        http_error(
            authenticate,
            make_request({"Authorization": "Bearer gw-key-alpha", "X-End-User-Id": "alice", "X-End-User-Level": "9"}),
        )
        == 400
    )


def test_authenticate_disabled_auth_is_explicit_off_mode(settings_from_env):
    settings_from_env(AUTH_ENABLED="false")
    principal = authenticate(make_request({"X-End-User-Id": "bob"}))
    assert principal.auth_mode == "off"
    assert principal.user_id == "bob"


# ===== JWT 模式 =====

JWT_SECRET = "unit-test-secret-key-0123456789abcdef"  # >= 32 字节


def _jwt(payload: dict, secret: str = JWT_SECRET):
    import jwt

    return jwt.encode(payload, secret, algorithm="HS256")


def test_authenticate_jwt_mode_reads_claims(settings_from_env):
    settings_from_env(AUTH_MODE="jwt", JWT_SECRET=JWT_SECRET)
    token = _jwt(
        {
            "sub": "carol",
            "exp": int(time.time()) + 600,
            "perm_level": 4,
            "perm_scopes": ["dept:rd"],
            "datasets": ["ds-1"],
        }
    )
    principal = authenticate(make_request({"Authorization": f"Bearer {token}"}))
    assert principal.auth_mode == "jwt"
    assert principal.user_id == "carol"
    assert principal.level == 4
    assert principal.scopes == ("dept:rd",)
    assert principal.datasets == ("ds-1",)


def test_authenticate_jwt_expired_is_401(settings_from_env):
    settings_from_env(AUTH_MODE="jwt", JWT_SECRET=JWT_SECRET)
    token = _jwt({"sub": "carol", "exp": int(time.time()) - 60})
    assert http_error(authenticate, make_request({"Authorization": f"Bearer {token}"})) == 401


def test_authenticate_jwt_unsigned_token_is_rejected(settings_from_env):
    """alg=none 的未验签 token 必须被拒（历史上多次出现的绕过手法）。"""
    settings_from_env(AUTH_MODE="jwt", JWT_SECRET=JWT_SECRET)
    import base64
    import json

    def b64(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    forged = f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64({'sub': 'mallory', 'exp': int(time.time()) + 600})}."
    assert http_error(authenticate, make_request({"Authorization": f"Bearer {forged}"})) == 401


def test_authenticate_jwt_wrong_secret_is_401(settings_from_env):
    settings_from_env(AUTH_MODE="jwt", JWT_SECRET=JWT_SECRET)
    token = _jwt({"sub": "carol", "exp": int(time.time()) + 600}, secret="another-secret-key-0123456789abcdef")
    assert http_error(authenticate, make_request({"Authorization": f"Bearer {token}"})) == 401


# ===== 权限上下文裁决：只可收窄 =====


def _principal(**kwargs: Any) -> Principal:
    # Any：Principal 各字段类型不同，展开 dict 需要 mypy 可接受的统一值类型
    base: Dict[str, Any] = {"auth_mode": "api_key", "user_id": "alice", "level": 3, "scopes": ("dept:rd", "proj:x")}
    base.update(kwargs)
    return Principal(**base)


def test_permission_context_denies_without_end_user(settings_from_env):
    settings = settings_from_env()
    assert http_error(resolve_permission_context, _principal(user_id=None), None, settings) == 403


def test_permission_context_disabled_returns_none(settings_from_env):
    settings = settings_from_env(PERMISSION_ENABLED="false")
    assert resolve_permission_context(_principal(user_id=None), None, settings) is None


def test_permission_context_ignores_self_reported_by_default(settings_from_env):
    """TRUST_CLIENT_PERMISSIONS=false（默认）时，请求体自称密级 5 完全不生效。"""
    settings = settings_from_env()
    claim = UserPermissions(user_id="alice", level=5, scopes=["dept:rd", "proj:x", "dept:finance"])
    result = resolve_permission_context(_principal(), claim, settings)
    assert result.level == 3
    assert set(result.scopes) == {"dept:rd", "proj:x"}


def test_permission_context_narrows_when_trust_enabled(settings_from_env):
    settings = settings_from_env(TRUST_CLIENT_PERMISSIONS="true")
    claim = UserPermissions(user_id="alice", level=1, scopes=["dept:rd", "dept:other"])
    result = resolve_permission_context(_principal(), claim, settings)
    # 密级取更低值、范围取交集：只收窄
    assert result.level == 1
    assert list(result.scopes) == ["dept:rd"]


def test_permission_context_cannot_widen_with_trust_enabled(settings_from_env):
    settings = settings_from_env(TRUST_CLIENT_PERMISSIONS="true")
    claim = UserPermissions(user_id="alice", level=5, scopes=["dept:rd", "proj:x"])
    result = resolve_permission_context(_principal(), claim, settings)
    assert result.level == 3
    assert set(result.scopes) == {"dept:rd", "proj:x"}


def test_permission_context_rejects_identity_mismatch(settings_from_env):
    settings = settings_from_env(TRUST_CLIENT_PERMISSIONS="true")
    claim = UserPermissions(user_id="mallory", level=1, scopes=[])
    assert http_error(resolve_permission_context, _principal(), claim, settings) == 403


# ===== 知识库收口 =====


def test_resolve_datasets_requires_dataset_when_no_default(settings_from_env):
    settings = settings_from_env()
    assert http_error(resolve_datasets, _principal(), None, settings) == 400


def test_resolve_datasets_uses_default(settings_from_env):
    settings = settings_from_env(DEFAULT_DATASET_ID="ds-default")
    assert resolve_datasets(_principal(), None, settings) == "ds-default"
    assert resolve_datasets(_principal(), "ds-other", settings) == "ds-other"


def test_resolve_datasets_denies_unlisted_dataset(settings_from_env):
    settings = settings_from_env(ALLOWED_DATASET_IDS="ds-1,ds-2")
    assert resolve_datasets(_principal(), "ds-1", settings) == "ds-1"
    assert http_error(resolve_datasets, _principal(), "ds-999", settings) == 403


def test_resolve_datasets_intersects_credential_datasets(settings_from_env):
    settings = settings_from_env(ALLOWED_DATASET_IDS="ds-1,ds-2")
    principal = _principal(datasets=("ds-2", "ds-3"))
    assert resolve_datasets(principal, "ds-2", settings) == "ds-2"
    assert http_error(resolve_datasets, principal, "ds-1", settings) == 403


def test_resolve_datasets_rejects_empty_authorization(settings_from_env):
    settings = settings_from_env(ALLOWED_DATASET_IDS="ds-1")
    principal = _principal(datasets=("ds-9",))
    assert http_error(resolve_datasets, principal, "ds-1", settings) == 403


# ===== 知识库列表裁剪 =====


def test_filter_datasets_trims_to_allowed_ids(settings_from_env):
    settings = settings_from_env(ALLOWED_DATASET_IDS="ds-1")
    items = [{"id": "ds-1", "name": "a"}, {"id": "ds-2", "name": "b"}]
    kept = filter_datasets_for_principal(items, _principal(), settings)
    assert [d["id"] for d in kept] == ["ds-1"]


def test_filter_datasets_noop_without_constraints(settings_from_env):
    settings = settings_from_env()
    items = [{"id": "ds-1"}, {"id": "ds-2"}]
    assert filter_datasets_for_principal(items, _principal(), settings) == items


def test_filter_datasets_includes_credential_datasets(settings_from_env):
    settings = settings_from_env()
    items = [{"id": "ds-1"}, {"id": "ds-2"}]
    kept = filter_datasets_for_principal(items, _principal(datasets=("ds-2",)), settings)
    assert [d["id"] for d in kept] == ["ds-2"]


# ===== 进程内固定窗口限流 =====
#
# 限流是"单进程兜底"，多实例部署要靠入口网关或 Redis。
# 下面用可控时钟推进窗口，避免依赖 sleep 精度（Windows 计时器粒度会误判）。


class _Clock:
    """替换 app.auth 里的 time 引用，让窗口滚动完全由用例决定。"""

    def __init__(self, now: float = 1_700_000_040.0) -> None:  # 恰好落在 60s 窗口起点
        self.now = now

    def time(self) -> float:
        return self.now


class _RecordingLimiter:
    """记录 check 入参的限流替身：用于断言"用了哪个桶、哪个额度"。"""

    def __init__(self) -> None:
        self.calls: list = []

    def check(self, key: str, bucket: str, limit: int):
        self.calls.append((key, bucket, limit))
        return True, 0


def test_fixed_window_limiter_allows_up_to_limit(monkeypatch):
    """额度内放行、超出的那个请求被拒：判定发生在计数之后，不会少放一个。"""
    monkeypatch.setattr(auth_module, "time", _Clock())
    limiter = FixedWindowLimiter(window_seconds=60)
    assert [limiter.check("alice", "r", 3)[0] for _ in range(4)] == [True, True, True, False]


def test_fixed_window_limiter_reports_retry_after(monkeypatch):
    """拒绝时给出"距离窗口边界还有多少秒"，调用方可据此退避而不是盲重试。"""
    clock = _Clock()
    clock.now += 45  # 当前窗口已过去 45 秒
    monkeypatch.setattr(auth_module, "time", clock)
    limiter = FixedWindowLimiter(window_seconds=60)
    assert limiter.check("alice", "r", 1) == (True, 15)
    assert limiter.check("alice", "r", 1) == (False, 15)


def test_fixed_window_limiter_resets_at_window_boundary(monkeypatch):
    """固定窗口在整点边界整体归零：这是"最坏可放行 2 倍额度"的已知取舍。"""
    clock = _Clock()
    monkeypatch.setattr(auth_module, "time", clock)
    limiter = FixedWindowLimiter(window_seconds=60)
    assert limiter.check("alice", "r", 1)[0] is True
    assert limiter.check("alice", "r", 1)[0] is False
    clock.now += 60
    assert limiter.check("alice", "r", 1)[0] is True


def test_fixed_window_limiter_isolates_bucket_and_subject(monkeypatch):
    """读写额度、不同主体各算各的：读接口打满不会饿死写接口，也不牵连其他用户。"""
    monkeypatch.setattr(auth_module, "time", _Clock())
    limiter = FixedWindowLimiter(window_seconds=60)
    assert limiter.check("alice", "r", 1)[0] is True
    assert limiter.check("alice", "w", 1)[0] is True
    assert limiter.check("bob", "r", 1)[0] is True
    assert limiter.check("alice", "r", 1)[0] is False
    assert limiter.check("alice", "w", 1)[0] is False


def test_fixed_window_limiter_garbage_collects_stale_buckets(monkeypatch):
    """跨窗口很久的桶要回收：否则每个见过的主体都永久占内存。"""
    clock = _Clock()
    monkeypatch.setattr(auth_module, "time", clock)
    limiter = FixedWindowLimiter(window_seconds=60)
    limiter.check("ghost", "r", 5)
    clock.now += 600
    limiter.check("alive", "r", 5)
    assert {identity[1] for identity in limiter._buckets} == {"alive"}  # noqa: SLF001


def test_rate_limit_key_format_and_credential_free():
    """限流维度 = 鉴权模式 + Key 摘要 + 终端用户，绝不含凭据原文。"""
    assert _principal(auth_mode="jwt", credential_label="key#1", user_id=None).rate_limit_key == "jwt:key#1:-"
    assert _principal(credential_label="key#0").rate_limit_key == "api_key:key#0:alice"


def test_enforce_rate_limit_disabled_performs_no_counting(settings_from_env, monkeypatch):
    """RATE_LIMIT_ENABLED=false 时直接短路：计数本身也不该发生。"""
    settings_from_env(RATE_LIMIT_ENABLED="false")
    read, write = _RecordingLimiter(), _RecordingLimiter()
    monkeypatch.setattr(auth_module, "_read_limiter", read)
    monkeypatch.setattr(auth_module, "_write_limiter", write)
    enforce_rate_limit(_principal())
    enforce_rate_limit(_principal(), write=True)
    assert read.calls == []
    assert write.calls == []


def test_enforce_rate_limit_raises_429_with_retry_after(settings_from_env, monkeypatch):
    """超限回 429 + Retry-After 头，文案固定便于调用方按状态码分支。"""
    settings_from_env(RATE_LIMIT_ENABLED="true", RATE_LIMIT_PER_MINUTE="2")
    monkeypatch.setattr(auth_module, "time", _Clock())
    monkeypatch.setattr(auth_module, "_read_limiter", FixedWindowLimiter(window_seconds=60))
    principal = _principal(credential_label="key#0")
    enforce_rate_limit(principal)
    enforce_rate_limit(principal)
    with pytest.raises(HTTPException) as exc:
        enforce_rate_limit(principal)
    assert exc.value.status_code == 429
    assert exc.value.detail == "请求过于频繁，请稍后重试"
    assert exc.value.headers == {"Retry-After": "60"}


def test_enforce_rate_limit_uses_write_budget_for_write_endpoints(settings_from_env, monkeypatch):
    """写接口用 RATE_LIMIT_WRITE_PER_MINUTE（默认更严），且与读接口的桶互不影响。"""
    settings_from_env(
        RATE_LIMIT_ENABLED="true",
        RATE_LIMIT_PER_MINUTE="120",
        RATE_LIMIT_WRITE_PER_MINUTE="30",
    )
    read, write = _RecordingLimiter(), _RecordingLimiter()
    monkeypatch.setattr(auth_module, "_read_limiter", read)
    monkeypatch.setattr(auth_module, "_write_limiter", write)
    principal = _principal(credential_label="key#0")
    enforce_rate_limit(principal)
    enforce_rate_limit(principal, write=True)
    assert read.calls == [(principal.rate_limit_key, "r", 120)]
    assert write.calls == [(principal.rate_limit_key, "w", 30)]
