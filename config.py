import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN не найден в .env файле!")

TG_API_BASE: str = os.getenv("TG_API_BASE", "").strip().rstrip("/")

PROXY_URL: Optional[str] = os.getenv("PROXY_URL", "").strip() or None

_raw_cookies = os.getenv("COOKIES_FILE", "./cookies.txt").strip()
COOKIES_FILE: Optional[Path] = Path(_raw_cookies) if _raw_cookies else None

_raw_archive = os.getenv("ARCHIVE_CHAT_ID", "").strip()
ARCHIVE_CHAT_ID: Optional[int] = int(_raw_archive) if _raw_archive else None

MAX_CONCURRENT_JOBS: int = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))
MAX_UPLOAD_SIZE_BYTES: int = 49 * 1024 * 1024  # Лимит Bot API — 50 МБ (берём запас 1 МБ)
TEMP_DIR: Path = Path("./tmp")
TEMP_DIR.mkdir(parents=True, exist_ok=True)
