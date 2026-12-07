"""The dashboard login.

On a fresh install there is no login yet: the sign-in page becomes "Create your login" and the first
person to fill it in sets the username and password. The password is stored as a salted scrypt hash.
ADMIN_USER / ADMIN_PASSWORD in .env still work for older installs, until a login is created in the
dashboard (which then takes over). Forgotten it? `python -m app.reset_login` inside the container."""
from __future__ import annotations

import hashlib
import hmac
import secrets

from . import config, vault

_KEY = "account"
MIN_PASSWORD = 8


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def _account() -> dict | None:
    acc = vault.get(_KEY)
    return acc if acc and acc.get("hash") and acc.get("username") else None


def _env_usable() -> bool:
    return bool(config.ADMIN_PASSWORD) and config.ADMIN_PASSWORD != config.PLACEHOLDER_PASSWORD


def needs_setup() -> bool:
    return _account() is None and not _env_usable()


def username() -> str | None:
    acc = _account()
    if acc:
        return acc["username"]
    return config.ADMIN_USER if _env_usable() else None


def source() -> str:
    """'dashboard', 'env' or '' (nothing set up yet)."""
    return "dashboard" if _account() else ("env" if _env_usable() else "")


def version() -> str | None:
    """Changes whenever the login changes, so older sessions are signed out."""
    acc = _account()
    if acc:
        return acc["version"]
    return "env" if _env_usable() else None


def verify(user: str, password: str) -> bool:
    # compare as bytes: hmac.compare_digest raises TypeError on non-ASCII str
    acc = _account()
    if acc:
        ok_user = hmac.compare_digest(user.encode(), acc["username"].encode())
        ok_pw = hmac.compare_digest(_hash(password, bytes.fromhex(acc["salt"])), bytes.fromhex(acc["hash"]))
        return ok_user and ok_pw
    if _env_usable():
        return hmac.compare_digest(user.encode(), config.ADMIN_USER.encode()) \
            and hmac.compare_digest(password.encode(), config.ADMIN_PASSWORD.encode())
    return False


def problem(user: str, password: str) -> str | None:
    """Why this username/password can't be used, or None."""
    user = user.strip()
    if not user:
        return "Choose a username"
    if len(user) > 64 or any(ord(c) < 32 for c in user):
        return "Usernames are up to 64 characters, without control characters"
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters for the password"
    if password.strip().lower() == user.lower():
        return "The password can't be the same as the username"
    if password == config.PLACEHOLDER_PASSWORD:
        return "Choose your own password, not the example one"
    return None


def save(user: str, password: str) -> str:
    """Create or replace the login. Returns the new session version."""
    salt = secrets.token_bytes(16)
    v = secrets.token_hex(8)
    vault.put(_KEY, {"username": user.strip(), "salt": salt.hex(), "hash": _hash(password, salt).hex(), "version": v})
    return v


def reset() -> bool:
    had = _account() is not None
    vault.delete(_KEY)
    return had
