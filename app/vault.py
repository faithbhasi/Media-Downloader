"""Small encrypted store for things set up in the dashboard (NAS password, Telegram API hash, TMDB key).

Values live in the settings table of ./data/app.db. Secrets are encrypted with a key derived from
SECRET_KEY (or the random key the app keeps in ./data/.secret_key), and are never sent to the browser."""
from __future__ import annotations

import base64
import hashlib
import json

from . import config, db


def _fernet():
    from cryptography.fernet import Fernet

    key = hashlib.sha256(("storage:" + config.secret_key()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def decrypt(token: str) -> str | None:
    """None when the value can't be read, e.g. SECRET_KEY changed since it was saved."""
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def get(key: str) -> dict | None:
    rows = db.q("SELECT value FROM settings WHERE key=?", (key,))
    if not rows:
        return None
    try:
        v = json.loads(rows[0]["value"])
    except json.JSONDecodeError:
        return None
    return v if isinstance(v, dict) else None


def put(key: str, value: dict) -> None:
    db.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
         (key, json.dumps(value)))


def delete(key: str) -> None:
    db.x("DELETE FROM settings WHERE key=?", (key,))


# ---------- TMDB ----------
def tmdb_key() -> str:
    """The TMDB key saved in the dashboard, else TMDB_API_KEY from .env, else ''."""
    saved = get("tmdb")
    if saved and saved.get("key_enc"):
        return decrypt(saved["key_enc"]) or ""
    return config.TMDB_API_KEY or ""


def tmdb_source() -> str:
    saved = get("tmdb")
    if saved and saved.get("key_enc"):
        return "dashboard"
    return "env" if config.TMDB_API_KEY else ""
