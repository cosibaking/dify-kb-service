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


@lru_cache()
def get_settings() -> Settings:
    return Settings()
