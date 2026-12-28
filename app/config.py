import os
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_env_file(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


APP_ID = env("META_APP_ID")
APP_SECRET = env("META_APP_SECRET")
LOGIN_CONFIG_ID = env("META_LOGIN_CONFIG_ID")
REDIRECT_URI = env("REDIRECT_URI", "http://localhost:8000/auth/callback")
GRAPH_VERSION = env("GRAPH_VERSION", "v27.0")
TZ = ZoneInfo(env("TIMEZONE", "America/New_York"))
MAX_LATE_SECONDS = int(env("MAX_LATE_MINUTES", "60")) * 60
DASHBOARD_PASSWORD = env("DASHBOARD_PASSWORD")
PUBLIC_BASE_URL = env("PUBLIC_BASE_URL").rstrip("/")

DATA = Path(env("DATA_DIR", str(ROOT / "data")))
MEDIA = DATA / "media"   # files that belong to scheduled posts
INBOX = DATA / "inbox"   # drop files here for CSV import
DB_PATH = DATA / "app.db"
