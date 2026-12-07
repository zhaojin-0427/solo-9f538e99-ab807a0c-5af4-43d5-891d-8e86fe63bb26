"""运行配置（均可用环境变量覆盖）。"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    db_path: str = os.getenv("SUBTITLE_DB_PATH", "/data/subtitles.db")
    # 观众长轮询最长等待秒数
    long_poll_seconds: int = int(os.getenv("LONG_POLL_SECONDS", "20"))
    # 一次长轮询内部休眠间隔
    poll_interval: float = float(os.getenv("POLL_INTERVAL", "0.3"))


settings = Settings()
