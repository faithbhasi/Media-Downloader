"""Environment configuration. Everything here comes from env vars / .env."""
import logging
import os
import secrets
from pathlib import Path

log = logging.getLogger("config")


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except (TypeError, ValueError):
        return default


DATA_DIR = Path(_env("DATA_DIR", "/data"))
MEDIA_ROOT = Path(_env("MEDIA_ROOT", "/media/movies"))
# Where files are staged while downloading. Point this at a folder *on the NAS share*
# (e.g. /media/movies/.incoming) to avoid copying a finished movie across disks.
INCOMING_DIR = Path(_env("INCOMING_DIR", str(DATA_DIR / "incoming")))

# Dashboard login
ADMIN_USER = _env("ADMIN_USER", "admin")
PLACEHOLDER_PASSWORD = "change-me-to-something-long"  # the value shipped in .env.example
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")  # required
SECRET_KEY = _env("SECRET_KEY")
COOKIE_SECURE = _env("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")

# Telegram (from https://my.telegram.org -> API development tools)
TG_API_ID = _int("TG_API_ID", 0)
TG_API_HASH = _env("TG_API_HASH", "")
TG_SESSION = str(DATA_DIR / "telegram")

# Optional: TMDB for better title/year + original language
TMDB_API_KEY = _env("TMDB_API_KEY", "")

# Downloads
MAX_ATTEMPTS = max(1, _int("MAX_ATTEMPTS", 4))      # tries per download before it is marked failed
RETRY_BASE_SECONDS = max(0, _int("RETRY_BASE_SECONDS", 5))  # first retry delay; doubles each attempt (max 2 min)
TG_WAIT_SECONDS = _int("TG_WAIT_SECONDS", 600)       # how long a running Telegram download waits for the account to reconnect
YTDLP_FORMAT = _env("YTDLP_FORMAT", "bv*+ba/b")       # yt-dlp format selector for site downloads
YTDLP_MAX_HEIGHT = _int("YTDLP_MAX_HEIGHT", 0)        # 0 = best available, e.g. 1080 to cap quality

# Defaults for settings that can be changed in the UI
DEFAULTS = {
    "search_bot": _env("SEARCH_BOT", ""),
    "auto_chats": [],
    "min_auto_mb": _int("MIN_AUTO_MB", 100),
    "concurrency": _int("CONCURRENCY", 2),
    "language_order": [s.strip() for s in _env("LANGUAGE_ORDER", "filename,audio,tmdb").split(",") if s.strip()],
    "path_template": _env("PATH_TEMPLATE", "{language}/{title} ({year})/{title} ({year}){ext}"),
    "fallback_language": _env("FALLBACK_LANGUAGE", "Unsorted"),
    "other_folder": _env("OTHER_FOLDER", "_Other files"),
}


def password_problem() -> str | None:
    """Why logging in is currently impossible, or None when the password is usable."""
    if not ADMIN_PASSWORD:
        return "ADMIN_PASSWORD is not set in .env"
    if ADMIN_PASSWORD == PLACEHOLDER_PASSWORD:
        return "ADMIN_PASSWORD is still the example value from .env.example - choose your own"
    return None


def ensure_dirs() -> None:
    for d in (DATA_DIR, INCOMING_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            log.error("Cannot create %s. The container user (PUID/PGID) must be able to write to it - "
                      "for ./data run: mkdir -p data && chown %s:%s data",
                      d, os.environ.get("PUID", "1000"), os.environ.get("PGID", "1000"))
            raise


def secret_key() -> str:
    """Use SECRET_KEY if given, otherwise persist a random one in DATA_DIR."""
    if SECRET_KEY:
        return SECRET_KEY
    p = DATA_DIR / ".secret_key"
    if p.exists():
        return p.read_text().strip()
    key = secrets.token_urlsafe(48)
    p.write_text(key)
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return key
