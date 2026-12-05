import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


class Settings:
    """从环境变量读取配置，不依赖额外配置框架。"""

    def __init__(self) -> None:
        self.app_name = "金融风控报表智能体"
        self.version = "0.1.0"
        self.api_key = os.getenv("API_KEY", "").strip()
        self.config_db_url = os.getenv(
            "CONFIG_DB_URL", "sqlite:///./data/report_agent.db"
        )
        self.scheduler_enabled = os.getenv("SCHEDULER_ENABLED", "1").lower() not in {
            "0",
            "false",
            "no",
        }
        self.timezone = os.getenv("TZ", "Asia/Shanghai")
        self.sql_timeout = int(os.getenv("SQL_TIMEOUT_SECONDS", "15"))
        self.max_rows = int(os.getenv("SQL_MAX_ROWS", "500"))
        self.secret_key_file = os.getenv("SECRET_KEY_FILE", "./data/.secret.key")
        self.llm_base_url = os.getenv("LLM_BASE_URL", "").rstrip("/")
        self.llm_api_key = os.getenv("LLM_API_KEY", "")
        self.llm_model = os.getenv("LLM_MODEL", "deepseek-chat")
        self.llm_timeout = int(os.getenv("LLM_TIMEOUT_SECONDS", "40"))
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        Path("data").mkdir(parents=True, exist_ok=True)
        if self.config_db_url.startswith("sqlite"):
            raw = self.config_db_url.removeprefix("sqlite:///")
            parent = Path(raw).expanduser().parent
            parent.mkdir(parents=True, exist_ok=True)
        Path(self.secret_key_file).expanduser().parent.mkdir(
            parents=True, exist_ok=True
        )


settings = Settings()
