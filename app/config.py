import os
from functools import lru_cache


class Settings:
    def __init__(self):
        self.dify_base_url = os.getenv("DIFY_BASE_URL", "http://localhost:5001/v1").rstrip("/")
        self.dify_dataset_api_key = os.getenv("DIFY_DATASET_API_KEY", "")
        self.dify_app_api_key = os.getenv("DIFY_APP_API_KEY", "")
        self.default_dataset_id = os.getenv("DEFAULT_DATASET_ID", "")
        self.default_workflow_app_id = os.getenv("DEFAULT_WORKFLOW_APP_ID", "")
        self.host = os.getenv("HOST", "0.0.0.0")
        self.port = int(os.getenv("PORT", "8000"))
        self.log_level = os.getenv("LOG_LEVEL", "info")

        # ===== 文档权限 =====
        self.permission_enabled = os.getenv("PERMISSION_ENABLED", "false").lower() in ("1", "true", "yes")
        self.permission_field_level = os.getenv("PERMISSION_FIELD_LEVEL", "perm_level")
        self.permission_field_scope = os.getenv("PERMISSION_FIELD_SCOPE", "perm_scope")
        self.permission_field_users = os.getenv("PERMISSION_FIELD_USERS", "perm_users")
        # 未打标文档策略: deny / allow / default
        self.permission_untagged_policy = os.getenv("PERMISSION_UNTAGGED_POLICY", "deny").lower()
        self.permission_default_level = int(os.getenv("PERMISSION_DEFAULT_LEVEL", "1"))
        # 兜底过滤超取系数：向 Dify 请求 top_k * factor 条，过滤后截断回 top_k
        self.permission_overfetch_factor = int(os.getenv("PERMISSION_OVERFETCH_FACTOR", "4"))


@lru_cache()
def get_settings() -> Settings:
    return Settings()
