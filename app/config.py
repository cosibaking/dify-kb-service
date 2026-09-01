"""运行期配置。

约定：
- 所有取值在启动期做 fail-fast 校验（ConfigError），杜绝"带病上线"与静默降级；
- 权限/鉴权相关开关默认取**最安全**值，放宽必须由部署方显式声明；
- 本模块不读取 .env 文件（容器/进程注入环境变量）；本地开发请用
  `uvicorn app.main:app --env-file ../.env`（或 `python-dotenv` 的 `load_dotenv()`、
  shell 的 `set -a; . ./.env; set +a`）在启动前显式加载。
"""

import os
from functools import lru_cache
from typing import List, Optional

_TRUTHY = ("1", "true", "yes", "on")
_FALSY = ("0", "false", "no", "off")

# PERMISSION_UNTAGGED_POLICY 的规范值；文档中出现的 default-level 作为别名归一化到 default
_UNTAGGED_POLICIES = ("deny", "allow", "default")
_UNTAGGED_ALIASES = {"default-level": "default"}


class ConfigError(RuntimeError):
    """启动期配置错误。"""


def _raw(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _get_str(name: str, default: str) -> str:
    value = _raw(name)
    return value if value else default


def _get_bool(name: str, default: bool) -> bool:
    value = _raw(name)
    if not value:
        return default
    low = value.lower()
    if low in _TRUTHY:
        return True
    if low in _FALSY:
        return False
    raise ConfigError(f"{name} 必须是布尔值（true/false），收到 {value!r}")


def _get_int(name: str, default: int, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    value = _raw(name)
    if not value:
        parsed = default
    else:
        try:
            parsed = int(value)
        except ValueError as e:
            raise ConfigError(f"{name} 必须是整数，收到 {value!r}") from e
    if minimum is not None and parsed < minimum:
        raise ConfigError(f"{name} 不得小于 {minimum}，收到 {parsed}")
    if maximum is not None and parsed > maximum:
        raise ConfigError(f"{name} 不得大于 {maximum}，收到 {parsed}")
    return parsed


def _get_float(name: str, default: float, minimum: Optional[float] = None) -> float:
    value = _raw(name)
    if not value:
        parsed = default
    else:
        try:
            parsed = float(value)
        except ValueError as e:
            raise ConfigError(f"{name} 必须是数字，收到 {value!r}") from e
    if minimum is not None and parsed < minimum:
        raise ConfigError(f"{name} 不得小于 {minimum}，收到 {parsed}")
    return parsed


def _get_list(name: str, default: str = "") -> List[str]:
    """逗号分隔的列表，去除空白项。"""
    value = _raw(name) or default
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings:
    def __init__(self):
        # ===== Dify 上游 =====
        self.dify_base_url = _get_str("DIFY_BASE_URL", "http://localhost:5001/v1").rstrip("/")
        self.dify_dataset_api_key = _raw("DIFY_DATASET_API_KEY")
        self.dify_app_api_key = _raw("DIFY_APP_API_KEY")
        self.default_dataset_id = _raw("DEFAULT_DATASET_ID")
        self.default_workflow_app_id = _raw("DEFAULT_WORKFLOW_APP_ID")

        # 超时拆分：连接 / 读取 / 写 / 连接池等待，避免单一 120s 拖垮 worker
        self.dify_connect_timeout = _get_float("DIFY_CONNECT_TIMEOUT", 5.0, minimum=0.1)
        self.dify_read_timeout = _get_float("DIFY_READ_TIMEOUT", 60.0, minimum=0.5)
        self.dify_write_timeout = _get_float("DIFY_WRITE_TIMEOUT", 60.0, minimum=0.5)
        self.dify_pool_timeout = _get_float("DIFY_POOL_TIMEOUT", 10.0, minimum=0.1)
        # 就绪探针结果缓存时长：K8s/负载均衡可能高频打 /ready，避免探测放大上游压力
        self.health_probe_ttl = _get_float("HEALTH_PROBE_TTL_SECONDS", 5.0, minimum=0.0)
        self.dify_max_connections = _get_int("DIFY_MAX_CONNECTIONS", 100, minimum=1)
        self.dify_max_keepalive_connections = _get_int("DIFY_MAX_KEEPALIVE_CONNECTIONS", 20, minimum=1)

        # ===== 服务监听 =====
        self.host = _get_str("HOST", "0.0.0.0")
        self.port = _get_int("PORT", 8000, minimum=1, maximum=65535)
        self.log_level = _get_str("LOG_LEVEL", "info").lower()
        # text：本地开发可读；json：容器/日志平台采集（单行 JSON，字段可检索）
        self.log_format = _get_str("LOG_FORMAT", "text").lower()

        # ===== 网关鉴权（P0：调用方必须出示可信凭据） =====
        self.auth_enabled = _get_bool("AUTH_ENABLED", True)
        # 服务间凭据，逗号分隔，支持轮换期间新旧并存
        self.gateway_api_keys: List[str] = _get_list("GATEWAY_API_KEYS")
        # api_key（可信代理透传 X-End-User-*） / jwt（验签后从 claims 取身份）
        self.auth_mode = _get_str("AUTH_MODE", "api_key").lower()
        self.jwt_secret = _raw("JWT_SECRET")
        self.jwt_public_key = _raw("JWT_PUBLIC_KEY")
        self.jwt_algorithms = _get_list("JWT_ALGORITHMS", "HS256")
        self.jwt_issuer = _raw("JWT_ISSUER")
        self.jwt_audience = _raw("JWT_AUDIENCE")
        # 兼容期：是否允许调用方在请求体里自报 user_permissions（只可收窄，不可放大）
        self.trust_client_permissions = _get_bool("TRUST_CLIENT_PERMISSIONS", False)
        # 可信代理头名（api_key 模式下由上游业务系统透传终端用户身份）
        self.header_end_user = _get_str("HEADER_END_USER_ID", "X-End-User-Id")
        self.header_end_user_level = _get_str("HEADER_END_USER_LEVEL", "X-End-User-Level")
        self.header_end_user_scopes = _get_str("HEADER_END_USER_SCOPES", "X-End-User-Scopes")
        self.jwt_claim_user = _get_str("JWT_CLAIM_USER_ID", "sub")
        self.jwt_claim_level = _get_str("JWT_CLAIM_LEVEL", "perm_level")
        self.jwt_claim_scopes = _get_str("JWT_CLAIM_SCOPES", "perm_scopes")
        self.jwt_claim_datasets = _get_str("JWT_CLAIM_DATASETS", "datasets")

        # ===== 租户/知识库收敛（防横向越权） =====
        # 非空时：所有 dataset_id 必须是其成员；GET /datasets 结果按其过滤
        self.allowed_dataset_ids: List[str] = _get_list("ALLOWED_DATASET_IDS")

        # ===== 对外暴露面 =====
        self.cors_allow_origins: List[str] = _get_list("CORS_ALLOW_ORIGINS")
        self.admin_ui_enabled = _get_bool("ADMIN_UI_ENABLED", False)
        self.api_docs_enabled = _get_bool("API_DOCS_ENABLED", False)

        # ===== 上传治理 =====
        self.max_upload_bytes = _get_int("MAX_UPLOAD_BYTES", 15 * 1024 * 1024, minimum=1)
        self.max_text_upload_bytes = _get_int("MAX_TEXT_UPLOAD_BYTES", 2 * 1024 * 1024, minimum=1)
        self.allowed_upload_extensions: List[str] = [
            ext.lower()
            for ext in _get_list(
                "ALLOWED_UPLOAD_EXTENSIONS",
                ".txt,.md,.markdown,.pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.csv,.html,.htm",
            )
        ]

        # ===== 限流（按 Principal 维度，进程内计数；跨实例需网关/Redis） =====
        self.rate_limit_enabled = _get_bool("RATE_LIMIT_ENABLED", True)
        self.rate_limit_per_minute = _get_int("RATE_LIMIT_PER_MINUTE", 120, minimum=1)
        self.rate_limit_write_per_minute = _get_int("RATE_LIMIT_WRITE_PER_MINUTE", 30, minimum=1)

        # ===== 文档权限 =====
        self.permission_enabled = _get_bool("PERMISSION_ENABLED", True)
        self.permission_field_level = _get_str("PERMISSION_FIELD_LEVEL", "perm_level")
        self.permission_field_scope = _get_str("PERMISSION_FIELD_SCOPE", "perm_scope")
        self.permission_field_users = _get_str("PERMISSION_FIELD_USERS", "perm_users")
        policy = _get_str("PERMISSION_UNTAGGED_POLICY", "deny").lower()
        self.permission_untagged_policy = _UNTAGGED_ALIASES.get(policy, policy)
        self.permission_default_level = _get_int("PERMISSION_DEFAULT_LEVEL", 1, minimum=1, maximum=5)
        # 兜底过滤超取系数：向 Dify 请求 top_k * factor 条，过滤后截断回 top_k
        self.permission_overfetch_factor = _get_int("PERMISSION_OVERFETCH_FACTOR", 4, minimum=1)
        self.permission_overfetch_max = _get_int("PERMISSION_OVERFETCH_MAX", 100, minimum=1)

        # ===== 权限打标补偿（审计项 P1#11：重试不许无限拖住请求路径）=====
        # 上传路径内标签写入重试的总时长上限（秒）：超出即放弃同步重试并转后台补偿
        self.metadata_retry_budget = _get_float("METADATA_RETRY_BUDGET_SECONDS", 2.0, minimum=0.0)
        # 后台补偿队列容量；队列满时丢弃并记 error（调用方需按响应里的提示手动补标）
        self.tagging_queue_size = _get_int("TAGGING_QUEUE_SIZE", 1000, minimum=1)
        # 单个文档在后台最多补偿次数（含首次），超过即放弃并告警
        self.tagging_max_attempts = _get_int("TAGGING_MAX_ATTEMPTS", 5, minimum=1)
        # 熔断：连续失败达到阈值后打开，冷却期内上传不再同步等待 Dify 打标
        self.tagging_breaker_threshold = _get_int("TAGGING_BREAKER_FAILURE_THRESHOLD", 3, minimum=1)
        self.tagging_breaker_cooldown = _get_float("TAGGING_BREAKER_COOLDOWN_SECONDS", 30.0, minimum=0.0)

        self.validate()

    def validate(self) -> None:
        """启动期一致性校验；不通过直接抛 ConfigError。"""
        if not self.dify_base_url:
            raise ConfigError("DIFY_BASE_URL 不能为空")
        if self.log_format not in ("text", "json"):
            raise ConfigError(f"LOG_FORMAT 仅支持 text/json，收到 {self.log_format!r}")
        if not self.dify_dataset_api_key:
            raise ConfigError("DIFY_DATASET_API_KEY 不能为空（知识库读写必需）")

        # 鉴权：开启却没配任何凭据 = 服务把自己锁死；未开启 = 明确告警，禁止静默
        if self.auth_enabled:
            if self.auth_mode not in ("api_key", "jwt"):
                raise ConfigError(f"AUTH_MODE 仅支持 api_key/jwt，收到 {self.auth_mode!r}")
            if self.auth_mode == "api_key" and not self.gateway_api_keys:
                raise ConfigError("AUTH_ENABLED=true 且 AUTH_MODE=api_key 时必须配置 GATEWAY_API_KEYS")
            if self.auth_mode == "jwt" and not (self.jwt_secret or self.jwt_public_key):
                raise ConfigError("AUTH_MODE=jwt 时必须配置 JWT_SECRET 或 JWT_PUBLIC_KEY")
            if "none" in [a.lower() for a in self.jwt_algorithms]:
                raise ConfigError("JWT_ALGORITHMS 禁止包含 none")
            if self.auth_mode == "jwt":
                if self.jwt_secret and "HS256" in self.jwt_algorithms and len(self.jwt_secret) < 32:
                    raise ConfigError("JWT_SECRET 长度不得小于 32 字节")
                if not self.jwt_secret and self.jwt_public_key and any(a.startswith("HS") for a in self.jwt_algorithms):
                    raise ConfigError("使用 JWT_PUBLIC_KEY 时 JWT_ALGORITHMS 必须为非对称算法（如 RS256）")
        if (
            self.permission_enabled
            and self.auth_mode == "api_key"
            and self.auth_enabled
            and self.header_end_user.lower() in ("authorization", "host", "content-type")
        ):
            # 身份来自可信代理头，需保证头名未与业务头冲突
            raise ConfigError(f"HEADER_END_USER_ID 不得使用保留头名 {self.header_end_user!r}")

        if self.permission_untagged_policy not in _UNTAGGED_POLICIES:
            raise ConfigError(
                f"PERMISSION_UNTAGGED_POLICY 仅支持 deny/allow/default，收到 {self.permission_untagged_policy!r}"
            )
        names = {
            self.permission_field_level,
            self.permission_field_scope,
            self.permission_field_users,
        }
        if len(names) != 3 or "" in names:
            raise ConfigError("PERMISSION_FIELD_LEVEL/SCOPE/USERS 三者必须非空且互不相同")
        if self.permission_overfetch_factor > 10:
            raise ConfigError("PERMISSION_OVERFETCH_FACTOR 不得大于 10（会放大上游检索成本）")

        if self.max_upload_bytes > 500 * 1024 * 1024:
            raise ConfigError("MAX_UPLOAD_BYTES 不得大于 500MiB")
        bad_ext = [ext for ext in self.allowed_upload_extensions if not ext.startswith(".")]
        if bad_ext:
            raise ConfigError(f"ALLOWED_UPLOAD_EXTENSIONS 必须以 . 开头，异常项: {bad_ext}")

        if "*" in self.cors_allow_origins and len(self.cors_allow_origins) > 1:
            raise ConfigError("CORS_ALLOW_ORIGINS 配置了 * 时不得再混入具体来源")

    def describe(self) -> dict:
        """用于启动日志/健康接口的**脱敏**配置摘要（绝不输出密钥原文）。"""
        return {
            "dify_base_url": self.dify_base_url,
            "dataset_key_present": bool(self.dify_dataset_api_key),
            "app_key_present": bool(self.dify_app_api_key),
            "auth_enabled": self.auth_enabled,
            "auth_mode": self.auth_mode if self.auth_enabled else "off",
            "gateway_key_count": len(self.gateway_api_keys),
            "trust_client_permissions": self.trust_client_permissions,
            "permission_enabled": self.permission_enabled,
            "permission_untagged_policy": self.permission_untagged_policy,
            "allowed_dataset_ids": self.allowed_dataset_ids,
            "max_upload_bytes": self.max_upload_bytes,
            "admin_ui_enabled": self.admin_ui_enabled,
            "api_docs_enabled": self.api_docs_enabled,
            "cors_allow_origins": self.cors_allow_origins or ["(same-origin only)"],
            "rate_limit_enabled": self.rate_limit_enabled,
            "log_format": self.log_format,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reload_settings() -> Settings:
    """清空缓存后重新读取环境（供测试与显式重载使用）。"""
    get_settings.cache_clear()
    return get_settings()
