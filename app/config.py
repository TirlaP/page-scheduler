import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]


def _stop(text: str):
    # SystemExit prints this one line, without a technical error around it.
    raise SystemExit(f"Page Scheduler can't start. {text}")


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        _stop("The .env file is not plain text in UTF-8. Save it again as UTF-8.")
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


_load_env_file(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    value = os.getenv(name, "").strip()
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value or default


def _time_zone() -> ZoneInfo:
    name = env("TIMEZONE", "America/New_York")
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        _stop(f"TIMEZONE in the .env file is '{name}', which is not a time zone. Use a name like Europe/London.")


def _late_seconds() -> int:
    text = env("MAX_LATE_MINUTES", "60")
    if not re.fullmatch(r"[0-9]{1,6}", text) or int(text) < 1:
        _stop(f"MAX_LATE_MINUTES in the .env file is '{text}'. Use a whole number of minutes, like 60.")
    return int(text) * 60


def _address(name: str, default: str = "") -> str:
    url = env(name, default)
    try:
        good = not url or (urlsplit(url).scheme in ("http", "https") and urlsplit(url).hostname)
    except ValueError:
        good = False
    if not good:
        _stop(f"{name} in the .env file is '{url}'. Use a full address that starts with https:// or http://.")
    return url


def _graph_version() -> str:
    version = env("GRAPH_VERSION", "v27.0")
    if not re.fullmatch(r"v[0-9]+\.[0-9]+", version):
        _stop(f"GRAPH_VERSION in the .env file is '{version}'. It should look like v27.0.")
    return version


APP_ID = env("META_APP_ID")
APP_SECRET = env("META_APP_SECRET")
LOGIN_CONFIG_ID = env("META_LOGIN_CONFIG_ID")
REDIRECT_URI = _address("REDIRECT_URI", "http://localhost:8000/auth/callback")
GRAPH_VERSION = _graph_version()
TZ = _time_zone()
MAX_LATE_SECONDS = _late_seconds()
DASHBOARD_PASSWORD = env("DASHBOARD_PASSWORD")
PUBLIC_BASE_URL = _address("PUBLIC_BASE_URL").rstrip("/")

DATA = Path(env("DATA_DIR", str(ROOT / "data")))
MEDIA = DATA / "media"   # files that belong to scheduled posts
INBOX = DATA / "inbox"   # drop files here for CSV import
DB_PATH = DATA / "app.db"
