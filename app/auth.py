"""网关侧凭据校验与可信身份派生（审计项 P0#2 的修复）。

信任边界：
- 调用方必须向网关出示凭据（服务间 Bearer Key 或终端用户 JWT），否则 401；
- 终端用户身份（user_id / level / scopes / datasets）**只从已验证来源**取得：
  * ``api_key`` 模式：网关 Key 校验通过后，由可信上游通过 ``X-End-User-*`` 头透传；
  * ``jwt`` 模式：验签后的 claims。
- 请求体里的 ``user_permissions`` 不再是可信来源。默认（TRUST_CLIENT_PERMISSIONS=false）
  直接忽略；兼容期内即便开启，也只允许在可信身份基础上**收窄**，永不放大。
"""

import hmac
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException, Request

from app.config import Settings, get_settings
from app.permission import validate_user_id

logger = logging.getLogger(__name__)

_pyjwt: Any
try:  # pragma: no cover - 依赖缺失时在 jwt 模式下 fail-closed
    import jwt as _pyjwt
except Exception:
    _pyjwt = None

_USER_ID_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")


@dataclass(frozen=True)
class Principal:
    """已验证的调用主体。user_id 为 None 表示纯服务间调用（无终端用户上下文）。"""

    auth_mode: str
    user_id: Optional[str] = None
    level: int = 1
    scopes: Tuple[str, ...] = ()
    datasets: Tuple[str, ...] = ()
    credential_label: str = ""
    claims: Dict[str, Any] = field(default_factory=dict, hash=False)

    @property
    def rate_limit_key(self) -> str:
        return f"{self.auth_mode}:{self.credential_label}:{self.user_id or '-'}"


def _constant_time_match(provided: str, expected: str) -> bool:
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def match_gateway_api_key(provided: str, keys: Sequence[str]) -> Optional[str]:
    """返回命中的 Key 标签（用于审计/限流维度），未命中返回 None。

    逐个常量时间比较；标签取 Key 的短摘要，避免把凭据写进日志。
    """
    if not provided or not keys:
        return None
    for index, key in enumerate(keys):
        if _constant_time_match(provided, key):
            return f"key#{index}"
    return None


def _extract_bearer(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="缺少 Authorization: Bearer <凭据>")
    return token.strip()


def _normalize_scope_list(values: Any) -> Tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, (list, tuple, set)):
        return ()
    out: List[str] = []
    for raw in values:
        item = str(raw).strip()
        if item and item not in out:
            out.append(item)
    return tuple(out)


def _normalize_user_id(raw: Any) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    if not _USER_ID_RE.match(text):
        raise HTTPException(status_code=400, detail="终端用户 ID 含非法字符")
    try:
        return validate_user_id(text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _coerce_level(raw: Any, default: int = 1) -> int:
    if raw in (None, ""):
        return default
    try:
        level = int(str(raw).strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"终端用户密级必须是整数，收到 {raw!r}") from e
    if not 1 <= level <= 5:
        raise HTTPException(status_code=400, detail=f"终端用户密级必须在 1-5 之间，收到 {level}")
    return level


def _principal_from_headers(request: Request, settings: Settings, label: str) -> Principal:
    user_id = _normalize_user_id(request.headers.get(settings.header_end_user))
    level = _coerce_level(request.headers.get(settings.header_end_user_level))
    scopes = _normalize_scope_list(request.headers.get(settings.header_end_user_scopes))
    return Principal(
        auth_mode="api_key",
        user_id=user_id,
        level=level,
        scopes=scopes,
        credential_label=label,
    )


def _principal_from_jwt(token: str, settings: Settings) -> Principal:
    if _pyjwt is None:
        # 依赖缺失时绝不降级放行
        logger.error("AUTH_MODE=jwt 但 PyJWT 未安装，拒绝所有请求")
        raise HTTPException(status_code=503, detail="网关鉴权依赖不可用（PyJWT 未安装）")
    options = {"require": ["exp", "sub"]}
    try:
        if settings.jwt_public_key:
            claims: Dict[str, Any] = _pyjwt.decode(
                token,
                settings.jwt_public_key,
                algorithms=settings.jwt_algorithms,
                audience=settings.jwt_audience or None,
                issuer=settings.jwt_issuer or None,
                options=options,
            )
        else:
            claims = _pyjwt.decode(
                token,
                settings.jwt_secret,
                algorithms=settings.jwt_algorithms,
                audience=settings.jwt_audience or None,
                issuer=settings.jwt_issuer or None,
                options=options,
            )
    except Exception as e:
        logger.warning("JWT 校验失败: %s", type(e).__name__)
        raise HTTPException(status_code=401, detail="凭据无效或已过期") from e
    return Principal(
        auth_mode="jwt",
        user_id=_normalize_user_id(claims.get(settings.jwt_claim_user)),
        level=_coerce_level(claims.get(settings.jwt_claim_level)),
        scopes=_normalize_scope_list(claims.get(settings.jwt_claim_scopes)),
        datasets=_normalize_scope_list(claims.get(settings.jwt_claim_datasets)),
        credential_label=str(claims.get("sub") or "jwt")[:64],
        claims=claims,
    )


def authenticate(request: Request) -> Principal:
    """FastAPI 依赖：校验凭据并返回可信主体。

    AUTH_ENABLED=false 时放行（仅用于本地开发），并记 WARNING。
    """
    settings = get_settings()
    if not settings.auth_enabled:
        user_id = _normalize_user_id(request.headers.get(settings.header_end_user))
        return Principal(
            auth_mode="off",
            user_id=user_id,
            level=_coerce_level(request.headers.get(settings.header_end_user_level)),
            scopes=_normalize_scope_list(request.headers.get(settings.header_end_user_scopes)),
            credential_label="anonymous",
        )

    token = _extract_bearer(request)
    if settings.auth_mode == "jwt":
        return _principal_from_jwt(token, settings)

    label = match_gateway_api_key(token, settings.gateway_api_keys)
    if label is None:
        logger.warning("网关凭据校验失败 from=%s", request.client.host if request.client else "-")
        raise HTTPException(status_code=401, detail="网关凭据无效")
    return _principal_from_headers(request, settings, label)


# ===== 权限上下文裁决：可信身份为上界，请求体只可收窄 =====


def _narrow_scopes(trusted: Tuple[str, ...], client: Optional[Sequence[str]]) -> Tuple[str, ...]:
    if client is None:
        return trusted
    requested = set(_normalize_scope_list(list(client)))
    return tuple(scope for scope in trusted if scope in requested)


def resolve_permission_context(
    principal: Principal,
    client_permissions: Any,
    settings: Settings,
) -> Any:
    """合成最终权限上下文（返回 UserPermissions 实例）。

    - 权限总开关关闭时返回 None（调用方不再做可见性判定）；
    - 可信身份缺失终端用户 -> 403（拒绝，而不是放开）；
    - 请求体 user_permissions：默认忽略；TRUST_CLIENT_PERMISSIONS=true 时只用于收窄。
    """
    from app.models import UserPermissions  # 局部导入避免环依赖

    if not settings.permission_enabled:
        return None

    if not principal.user_id:
        raise HTTPException(
            status_code=403,
            detail=(
                "PERMISSION_ENABLED=true 需要可信终端用户身份："
                f"jwt 模式需在 {settings.jwt_claim_user} 中提供，"
                f"api_key 模式需由可信上游透传 {settings.header_end_user}"
            ),
        )

    level = principal.level
    scopes: Tuple[str, ...] = principal.scopes
    if client_permissions is not None and settings.trust_client_permissions:
        client_id = getattr(client_permissions, "user_id", None)
        if client_id and _normalize_user_id(client_id) != principal.user_id:
            raise HTTPException(status_code=403, detail="请求体 user_permissions.user_id 与凭据身份不一致")
        level = min(level, int(getattr(client_permissions, "level", level)))
        scopes = _narrow_scopes(scopes, getattr(client_permissions, "scopes", None))
    elif client_permissions is not None:
        logger.debug("忽略请求体自报 user_permissions（TRUST_CLIENT_PERMISSIONS=false）")

    return UserPermissions(user_id=principal.user_id, level=level, scopes=list(scopes))


def resolve_datasets(principal: Principal, requested: Optional[str], settings: Settings) -> str:
    """校验并返回目标 dataset_id，收口横向访问（审计项 P0#2 附带面）。

    约束优先级：ALLOWED_DATASET_IDS（部署白名单） ∩ JWT datasets claim（若有） ∩ 请求指定。
    """
    allowed: Optional[List[str]] = list(settings.allowed_dataset_ids) if settings.allowed_dataset_ids else None
    if principal.datasets:
        if allowed is None:
            allowed = list(principal.datasets)
        else:
            granted = set(principal.datasets)
            allowed = [d for d in allowed if d in granted]
        if not allowed:
            raise HTTPException(status_code=403, detail="凭据未授权任何知识库")

    target = (requested or "").strip() or settings.default_dataset_id
    if not target:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")
    if allowed is not None and target not in allowed:
        logger.warning("越权知识库访问被拒 user=%s dataset=%s", principal.user_id, target)
        raise HTTPException(status_code=403, detail="该知识库不在授权范围内")
    return target


def filter_datasets_for_principal(
    items: List[Dict[str, Any]],
    principal: Principal,
    settings: Settings,
) -> List[Dict[str, Any]]:
    """把知识库列表响应裁剪到授权范围内。"""
    allowed_ids = list(settings.allowed_dataset_ids) if settings.allowed_dataset_ids else []
    if principal.datasets:
        granted = list(principal.datasets)
        allowed_ids = list(dict.fromkeys(allowed_ids + granted)) if allowed_ids else granted
    if not allowed_ids:
        return items
    allowed = set(allowed_ids)
    return [item for item in items if str(item.get("id", "")) in allowed]


# ===== 进程内固定窗口限流（审计项 P2#18 的最低实现） =====


class FixedWindowLimiter:
    """按主体维度的分钟级固定窗口计数。

    仅单进程有效；多实例部署应在入口网关或 Redis 层做全局限流。
    """

    def __init__(self, window_seconds: int = 60):
        self.window = max(int(window_seconds), 1)
        self._buckets: Dict[Tuple[str, str], Tuple[int, int]] = {}
        self._last_gc = 0.0

    def _gc(self, now: float) -> None:
        if now - self._last_gc < self.window:
            return
        current_window = int(now // self.window)
        self._buckets = {k: v for k, v in self._buckets.items() if v[0] >= current_window - 1}
        self._last_gc = now

    def check(self, key: str, bucket: str, limit: int) -> Tuple[bool, int]:
        now = time.time()
        self._gc(now)
        window_index = int(now // self.window)
        identity = (bucket, key)
        current_window, count = self._buckets.get(identity, (window_index, 0))
        if current_window != window_index:
            current_window, count = window_index, 0
        count += 1
        self._buckets[identity] = (current_window, count)
        retry_after = max(self.window - int(now % self.window), 1)
        return count <= limit, retry_after


_read_limiter = FixedWindowLimiter()
_write_limiter = FixedWindowLimiter()


def enforce_rate_limit(principal: Principal, write: bool = False) -> None:
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    limiter = _write_limiter if write else _read_limiter
    limit = settings.rate_limit_write_per_minute if write else settings.rate_limit_per_minute
    ok, retry_after = limiter.check(principal.rate_limit_key, "w" if write else "r", limit)
    if not ok:
        raise HTTPException(
            status_code=429,
            detail="请求过于频繁，请稍后重试",
            headers={"Retry-After": str(retry_after)},
        )
