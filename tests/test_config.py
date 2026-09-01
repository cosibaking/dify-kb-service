"""运行期配置（app/config.py）单元测试。

`Settings` 在**构造期**完成全部校验，因此本文件的每个用例都是一次真实的启动演练：

    settings = Settings()          # 读环境变量 -> 解析 -> validate()
    settings.dify_read_timeout     # 之后按属性取值，不再有惰性解析

两条主线：
1. 解析规则（布尔/整数/浮点/逗号列表、空白与大小写、别名归一化）；
2. fail-fast 边界（非法取值必须 `ConfigError`，宁可拒绝启动也不静默降级）。

安全默认值是这里的重点：鉴权默认开、权限默认开、未打标默认 deny、
文档接口默认不暴露（docs/admin），放宽必须由部署方显式声明。
"""

import json

import pytest

from app.config import ConfigError, get_settings, reload_settings

# 断言"代码里的默认值"前必须显式清空的变量：本机 shell 或 CI 可能导出同名变量污染结果。
# DIFY_DATASET_API_KEY 不在清单内：清空它会让 validate() 直接抛错，其他默认值就无从断言。
_ISOLATED_KEYS = (
    "ADMIN_UI_ENABLED",
    "ALLOWED_DATASET_IDS",
    "ALLOWED_UPLOAD_EXTENSIONS",
    "API_DOCS_ENABLED",
    "AUTH_ENABLED",
    "AUTH_MODE",
    "CORS_ALLOW_ORIGINS",
    "DEFAULT_DATASET_ID",
    "DEFAULT_WORKFLOW_APP_ID",
    "DIFY_BASE_URL",
    "DIFY_CONNECT_TIMEOUT",
    "DIFY_MAX_CONNECTIONS",
    "DIFY_MAX_KEEPALIVE_CONNECTIONS",
    "DIFY_POOL_TIMEOUT",
    "DIFY_READ_TIMEOUT",
    "DIFY_WRITE_TIMEOUT",
    "HEADER_END_USER_ID",
    "HEADER_END_USER_LEVEL",
    "HEADER_END_USER_SCOPES",
    "HEALTH_PROBE_TTL_SECONDS",
    "HOST",
    "JWT_ALGORITHMS",
    "JWT_AUDIENCE",
    "JWT_CLAIM_DATASETS",
    "JWT_CLAIM_LEVEL",
    "JWT_CLAIM_SCOPES",
    "JWT_CLAIM_USER_ID",
    "JWT_ISSUER",
    "JWT_PUBLIC_KEY",
    "JWT_SECRET",
    "LOG_FORMAT",
    "LOG_LEVEL",
    "MAX_TEXT_UPLOAD_BYTES",
    "MAX_UPLOAD_BYTES",
    "METADATA_RETRY_BUDGET_SECONDS",
    "PERMISSION_DEFAULT_LEVEL",
    "PERMISSION_ENABLED",
    "PERMISSION_FIELD_LEVEL",
    "PERMISSION_FIELD_SCOPE",
    "PERMISSION_FIELD_USERS",
    "PERMISSION_OVERFETCH_FACTOR",
    "PERMISSION_OVERFETCH_MAX",
    "PERMISSION_UNTAGGED_POLICY",
    "PORT",
    "RATE_LIMIT_ENABLED",
    "RATE_LIMIT_PER_MINUTE",
    "RATE_LIMIT_WRITE_PER_MINUTE",
    "TAGGING_BREAKER_COOLDOWN_SECONDS",
    "TAGGING_BREAKER_FAILURE_THRESHOLD",
    "TAGGING_MAX_ATTEMPTS",
    "TAGGING_QUEUE_SIZE",
    "TRUST_CLIENT_PERMISSIONS",
)


def _defaults(settings_from_env, **overrides):
    """在干净环境下构造 Settings（未显式覆盖的项即为代码默认值）。

    `settings_from_env(K=None)` 等价于"该变量未配置"：夹具会把 None 写成空串，
    而 `config._raw()` 将空串视为未设置，从而回落到默认值。
    """
    clean = dict.fromkeys(_ISOLATED_KEYS)
    # 鉴权默认开启，缺 GATEWAY_API_KEYS 会直接抛错，因此默认钉住一组合法凭据；
    # 需要验证"凭据缺失"的用例显式传 None 覆盖。
    clean.setdefault("GATEWAY_API_KEYS", "gw-key-alpha,gw-key-beta")
    clean.update(overrides)
    return settings_from_env(**clean)


# ===== 解析规则 =====


def test_defaults_are_the_safest_choices(settings_from_env):
    """默认配置即"生产可用下限"：鉴权开、权限开、未打标 deny、文档面关闭。"""
    settings = _defaults(settings_from_env)
    assert settings.auth_enabled is True
    assert settings.auth_mode == "api_key"
    assert settings.trust_client_permissions is False  # 请求体自报权限默认不采信
    assert settings.permission_enabled is True
    assert settings.permission_untagged_policy == "deny"
    assert settings.rate_limit_enabled is True
    assert settings.admin_ui_enabled is False
    assert settings.api_docs_enabled is False
    assert settings.log_format == "text"  # 人类可读优先；接入日志采集时再显式切 json
    assert settings.cors_allow_origins == []  # 空 = 同源，浏览器不会拿到跨域许可


def test_dify_upstream_defaults(settings_from_env):
    """超时按阶段拆分：连接快速失败，读取给检索/工作流留时间。"""
    settings = _defaults(settings_from_env)
    assert settings.dify_base_url == "http://localhost:5001/v1"
    assert settings.dify_connect_timeout == 5.0
    assert settings.dify_read_timeout == 60.0
    assert settings.dify_write_timeout == 60.0
    assert settings.dify_pool_timeout == 10.0
    assert settings.health_probe_ttl == 5.0
    assert settings.dify_max_connections == 100


def test_base_url_trailing_slash_is_normalized(settings_from_env):
    """客户端用 f"{base_url}/datasets" 拼路径，这里先把尾斜杠去掉，避免双斜杠。"""
    settings = _defaults(settings_from_env, DIFY_BASE_URL="http://dify.example.com/v1///")
    assert settings.dify_base_url == "http://dify.example.com/v1"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("TRUE", True), ("yes", True), ("On", True), ("0", False), ("False", False), ("off", False)],
)
def test_boolean_env_accepts_common_spellings(settings_from_env, raw, expected):
    """布尔项接受 1/true/yes/on 与 0/false/no/off（大小写不敏感），避免运维猜格式。"""
    settings = _defaults(settings_from_env, AUTH_ENABLED=raw)
    assert settings.auth_enabled is expected


def test_unknown_boolean_fails_fast(settings_from_env):
    """拼错的布尔值不得静默按默认值处理——那会让"关闭鉴权"这类开关方向不明。"""
    with pytest.raises(ConfigError, match="AUTH_ENABLED 必须是布尔值"):
        _defaults(settings_from_env, AUTH_ENABLED="maybe")


def test_integer_bounds_and_type_errors(settings_from_env):
    """整数项带上下限：越界与非法字符都要在启动期报错。"""
    settings = _defaults(settings_from_env, PORT="18080")
    assert settings.port == 18080
    with pytest.raises(ConfigError, match="PORT 必须是整数"):
        _defaults(settings_from_env, PORT="8000px")
    with pytest.raises(ConfigError, match="PORT 不得小于 1"):
        _defaults(settings_from_env, PORT="0")
    with pytest.raises(ConfigError, match="PORT 不得大于 65535"):
        _defaults(settings_from_env, PORT="70000")


def test_float_minimum_bound(settings_from_env):
    """TTL=0 合法（等于关掉探测缓存），负数非法。"""
    assert _defaults(settings_from_env, HEALTH_PROBE_TTL_SECONDS="0").health_probe_ttl == 0.0
    with pytest.raises(ConfigError, match="HEALTH_PROBE_TTL_SECONDS 不得小于"):
        _defaults(settings_from_env, HEALTH_PROBE_TTL_SECONDS="-1")
    with pytest.raises(ConfigError, match="DIFY_READ_TIMEOUT 必须是数字"):
        _defaults(settings_from_env, DIFY_READ_TIMEOUT="sixty")


def test_list_env_splits_and_strips(settings_from_env):
    """逗号列表会去空白、丢空项：`a, b,,` 解析为两项。"""
    settings = _defaults(settings_from_env, ALLOWED_DATASET_IDS=" ds-1 , ds-2 ,, ")
    assert settings.allowed_dataset_ids == ["ds-1", "ds-2"]


def test_upload_extensions_lowercased(settings_from_env):
    """扩展名统一小写：文件名比较在请求路径上做，不能因大小写漏判。"""
    settings = _defaults(settings_from_env, ALLOWED_UPLOAD_EXTENSIONS=".TXT,.Pdf")
    assert settings.allowed_upload_extensions == [".txt", ".pdf"]
    assert _defaults(settings_from_env).allowed_upload_extensions[0] == ".txt"


def test_untagged_policy_alias_normalized(settings_from_env):
    """文档里出现过的 default-level 是别名，归一化为 default，避免两套语义。"""
    assert _defaults(settings_from_env, PERMISSION_UNTAGGED_POLICY="DEFAULT-LEVEL").permission_untagged_policy == (
        "default"
    )
    assert _defaults(settings_from_env, PERMISSION_UNTAGGED_POLICY="allow").permission_untagged_policy == "allow"


def test_log_level_and_format_lowercased(settings_from_env):
    """日志取值大小写不敏感，但格式必须落在 text/json 内（非法值见 validate 用例）。"""
    settings = _defaults(settings_from_env, LOG_LEVEL="DEBUG", LOG_FORMAT="JSON")
    assert settings.log_level == "debug"
    assert settings.log_format == "json"


# ===== fail-fast 校验 =====


def test_missing_dataset_key_blocks_startup(settings_from_env):
    """知识库读写必需的凭据：缺失即拒绝启动，而不是等到第一个请求才 500。"""
    with pytest.raises(ConfigError, match="DIFY_DATASET_API_KEY 不能为空"):
        _defaults(settings_from_env, DIFY_DATASET_API_KEY=None)


def test_invalid_log_format_blocks_startup(settings_from_env):
    """未知格式在启动期就报错，而不是等第一条日志才发现"日志根本没输出"。"""
    with pytest.raises(ConfigError, match="LOG_FORMAT 仅支持 text/json"):
        _defaults(settings_from_env, LOG_FORMAT="yaml")


def test_auth_enabled_without_keys_blocks_startup(settings_from_env):
    """鉴权开着却没配任何凭据 = 服务把自己锁死，必须在启动期发现。"""
    with pytest.raises(ConfigError, match="GATEWAY_API_KEYS"):
        _defaults(settings_from_env, AUTH_ENABLED="true", AUTH_MODE="api_key", GATEWAY_API_KEYS=None)


def test_unknown_auth_mode_blocks_startup(settings_from_env):
    """AUTH_MODE 拼错（例如 oauth）必须拒绝启动：静默回落会让网关按自己没打算用的方式鉴权。"""
    with pytest.raises(ConfigError, match="AUTH_MODE 仅支持 api_key/jwt"):
        _defaults(settings_from_env, AUTH_MODE="oauth")


def test_jwt_mode_requires_a_key_and_strong_secret(settings_from_env):
    """jwt 模式：必须有签名材料；HS256 密钥过短等于可被暴力枚举。"""
    short = "0123456789"
    with pytest.raises(ConfigError, match="JWT_SECRET 或 JWT_PUBLIC_KEY"):
        _defaults(settings_from_env, AUTH_MODE="jwt", JWT_SECRET=None)
    with pytest.raises(ConfigError, match="JWT_SECRET 长度不得小于 32 字节"):
        _defaults(settings_from_env, AUTH_MODE="jwt", JWT_SECRET=short, JWT_ALGORITHMS="HS256")
    long_secret = "0123456789" * 4  # 32 字节
    assert _defaults(settings_from_env, AUTH_MODE="jwt", JWT_SECRET=long_secret).auth_mode == "jwt"


def test_jwt_hmac_algorithm_requires_secret_not_public_key(settings_from_env):
    """只有公钥却声明 HS* 算法：公钥无法验 HMAC 签名，属于配置错误而非降级。"""
    with pytest.raises(ConfigError, match="非对称算法"):
        _defaults(
            settings_from_env,
            AUTH_MODE="jwt",
            JWT_SECRET=None,
            JWT_PUBLIC_KEY="-----BEGIN PUBLIC KEY-----",
            JWT_ALGORITHMS="HS256",
        )


def test_alg_none_is_rejected(settings_from_env):
    """alg=none 是最经典的 JWT 绕过，配置层就堵死，不给运行期留口子。"""
    with pytest.raises(ConfigError, match="JWT_ALGORITHMS 禁止包含 none"):
        _defaults(
            settings_from_env,
            AUTH_MODE="jwt",
            JWT_SECRET="0123456789" * 4,
            JWT_ALGORITHMS="HS256, NONE",
        )


def test_end_user_header_cannot_collide_with_reserved_headers(settings_from_env):
    """身份来自可信代理头时，头名不得与 Authorization 等业务头重名（否则可被伪造覆盖）。"""
    with pytest.raises(ConfigError, match="HEADER_END_USER_ID 不得使用保留头名"):
        _defaults(settings_from_env, HEADER_END_USER_ID="Authorization")


def test_permission_field_names_must_be_distinct(settings_from_env):
    """三个权限字段重名会互相覆盖标签，且无法从元数据里区分密级与白名单。

    注：字段名"留空"不是非法配置——空串会被 `_get_str` 视为未设置并回落到默认名，
    因此这里只断言重名分支。
    """
    with pytest.raises(ConfigError, match="必须非空且互不相同"):
        _defaults(settings_from_env, PERMISSION_FIELD_USERS="perm_level")  # 与 LEVEL 同名
    with pytest.raises(ConfigError, match="必须非空且互不相同"):
        _defaults(settings_from_env, PERMISSION_FIELD_LEVEL="perm_scope", PERMISSION_FIELD_SCOPE="perm_scope")


def test_unknown_untagged_policy_blocks_startup(settings_from_env):
    """未打标文档的默认可见性是安全开关，拼错时"回落默认值"等于把密级判断交给运气。"""
    with pytest.raises(ConfigError, match="PERMISSION_UNTAGGED_POLICY 仅支持 deny/allow/default"):
        _defaults(settings_from_env, PERMISSION_UNTAGGED_POLICY="whatever")


def test_overfetch_factor_capped(settings_from_env):
    """超取系数放大的是上游检索成本，10 倍以上视为误配。"""
    assert _defaults(settings_from_env, PERMISSION_OVERFETCH_FACTOR="10").permission_overfetch_factor == 10
    with pytest.raises(ConfigError, match="PERMISSION_OVERFETCH_FACTOR 不得大于 10"):
        _defaults(settings_from_env, PERMISSION_OVERFETCH_FACTOR="11")


def test_upload_size_and_extension_shape(settings_from_env):
    """上传上限有硬顶（500MiB），扩展名必须带点，否则白名单形同虚设。"""
    with pytest.raises(ConfigError, match="MAX_UPLOAD_BYTES 不得大于 500MiB"):
        _defaults(settings_from_env, MAX_UPLOAD_BYTES=str(501 * 1024 * 1024))
    with pytest.raises(ConfigError, match="ALLOWED_UPLOAD_EXTENSIONS 必须以 . 开头"):
        _defaults(settings_from_env, ALLOWED_UPLOAD_EXTENSIONS="txt,.md")


def test_cors_wildcard_cannot_be_mixed(settings_from_env):
    """`*` 与具体来源混配会让"仅信任某站点"的意图失效，禁止这种歧义配置。"""
    assert _defaults(settings_from_env, CORS_ALLOW_ORIGINS="https://a.example.com").cors_allow_origins == [
        "https://a.example.com"
    ]
    with pytest.raises(ConfigError, match="不得再混入具体来源"):
        _defaults(settings_from_env, CORS_ALLOW_ORIGINS="*,https://a.example.com")


# ===== 配置摘要与缓存 =====


def test_describe_is_safe_to_log(settings_from_env):
    """describe() 用于启动日志：只报"有没有配"，绝不输出凭据原文。"""
    settings = _defaults(settings_from_env)
    described = json.dumps(settings.describe(), ensure_ascii=False)
    assert "dataset-test-key" not in described  # 知识库密钥原文
    assert "gw-key-alpha" not in described  # 网关凭据原文
    summary = settings.describe()
    assert summary["dataset_key_present"] is True  # 只暴露布尔/计数
    assert summary["gateway_key_count"] == 2
    assert summary["cors_allow_origins"] == ["(same-origin only)"]  # 空列表渲染成可读占位


def test_describe_marks_auth_off_when_disabled(settings_from_env):
    """鉴权关闭时 auth_mode 显示 off：日志里一眼看出这是开发模式而非生产配置。"""
    settings = _defaults(settings_from_env, AUTH_ENABLED="false")
    assert settings.auth_mode == "api_key"  # 原始值仍在，便于程序内判断
    assert settings.describe()["auth_mode"] == "off"


def test_get_settings_is_cached_until_reloaded(settings_from_env):
    """get_settings() 进程级缓存；reload_settings() 显式失效（测试与热重载入口）。"""
    first = get_settings()
    assert get_settings() is first
    assert reload_settings() is not first
