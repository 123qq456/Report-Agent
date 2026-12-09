import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
os.environ["CONFIG_DB_URL"] = "sqlite:///./data/test_config.db"
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["SECRET_KEY_FILE"] = "./data/.test_secret.key"
os.environ["LLM_BASE_URL"] = ""  # 测试不调用真实大模型，路由相关用例自行 monkeypatch

for suffix in ("", "-wal", "-shm"):
    Path(f"data/test_config.db{suffix}").unlink(missing_ok=True)
