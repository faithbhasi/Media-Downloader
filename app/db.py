"""Tiny SQLite layer for downloads + settings."""
import json
import sqlite3
import threading
import time
from typing import Any

from . import config

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

ACTIVE = ("queued", "downloading", "processing")

# Columns added after the first release. Existing databases get them via ALTER TABLE.
_MIGRATIONS = {
    "source": "TEXT NOT NULL DEFAULT 'telegram'",  # 'telegram' or 'url'
    "url": "TEXT",
    "note": "TEXT",                                  # transient status text, e.g. "retrying (2/4)"
    # when a copy is forwarded to your Downloads chat first, the download runs from the copy;
    # these remember the message you actually pressed Download on
    "orig_chat_id": "INTEGER",
    "orig_msg_id": "INTEGER",
    "copy_status": "TEXT",                           # e.g. "Copy kept in Downloads"
}


def conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            c = sqlite3.connect(config.DATA_DIR / "app.db", check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    msg_id INTEGER NOT NULL,
                    chat_title TEXT,
                    file_name TEXT,
                    caption TEXT,
                    size INTEGER DEFAULT 0,
                    is_video INTEGER DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'queued',
                    done_bytes INTEGER DEFAULT 0,
                    language TEXT,
                    language_source TEXT,
                    language_override TEXT,
                    title TEXT,
                    year INTEGER,
                    dest_path TEXT,
                    error TEXT,
                    auto INTEGER DEFAULT 0,
                    created_at REAL,
                    updated_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_dl_msg ON downloads(chat_id, msg_id);
                CREATE INDEX IF NOT EXISTS idx_dl_status ON downloads(status);
                """
            )
            have = {r["name"] for r in c.execute("PRAGMA table_info(downloads)")}
            for col, decl in _MIGRATIONS.items():
                if col not in have:
                    c.execute(f"ALTER TABLE downloads ADD COLUMN {col} {decl}")
            c.commit()
            _conn = c
        return _conn


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def q(sql: str, args: tuple = ()) -> list[dict]:
    with _lock:
        c = conn()
        cur = c.execute(sql, args)
        rows = [dict(r) for r in cur.fetchall()]
        c.commit()
        return rows


def x(sql: str, args: tuple = ()) -> int:
    with _lock:
        c = conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid


# ---------- settings ----------
def get_settings() -> dict[str, Any]:
    s = dict(config.DEFAULTS)
    for r in q("SELECT key, value FROM settings"):
        if r["key"] not in config.DEFAULTS:  # e.g. the NAS login, which has its own (password-free) API
            continue
        try:
            s[r["key"]] = json.loads(r["value"])
        except json.JSONDecodeError:
            pass
    return s


def set_settings(values: dict[str, Any]) -> dict[str, Any]:
    for k, v in values.items():
        if k in config.DEFAULTS:
            x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (k, json.dumps(v)))
    return get_settings()


# ---------- downloads ----------
def add_download(**f) -> int:
    now = time.time()
    f.setdefault("status", "queued")
    f["created_at"] = f["updated_at"] = now
    cols = ",".join(f.keys())
    marks = ",".join("?" for _ in f)
    return x(f"INSERT INTO downloads({cols}) VALUES({marks})", tuple(f.values()))


def update_download(dl_id: int, **f) -> None:
    f["updated_at"] = time.time()
    sets = ",".join(f"{k}=?" for k in f)
    x(f"UPDATE downloads SET {sets} WHERE id=?", (*f.values(), dl_id))


def get_download(dl_id: int) -> dict | None:
    rows = q("SELECT * FROM downloads WHERE id=?", (dl_id,))
    return rows[0] if rows else None


def find_for_message(chat_id: int, msg_id: int) -> dict | None:
    """The latest download of this message, whether it was downloaded directly or from a forwarded copy."""
    rows = q("SELECT * FROM downloads WHERE source='telegram' AND ((chat_id=? AND msg_id=?) "
             "OR (orig_chat_id=? AND orig_msg_id=?)) ORDER BY id DESC LIMIT 1", (chat_id, msg_id, chat_id, msg_id))
    return rows[0] if rows else None


def find_for_url(url: str) -> dict | None:
    rows = q("SELECT * FROM downloads WHERE source='url' AND url=? ORDER BY id DESC LIMIT 1", (url,))
    return rows[0] if rows else None


def list_downloads(limit: int = 200) -> list[dict]:
    return q("SELECT * FROM downloads ORDER BY id DESC LIMIT ?", (limit,))


def statuses_for_chat(chat_id: int) -> dict[int, dict]:
    rows = q("SELECT id, chat_id, msg_id, orig_chat_id, orig_msg_id, status, done_bytes, size, language, dest_path, "
             "copy_status FROM downloads WHERE source='telegram' AND (chat_id=? OR orig_chat_id=?) ORDER BY id",
             (chat_id, chat_id))
    out = {}
    for r in rows:  # latest wins; a row shows on the original message and on its copy
        if r["chat_id"] == chat_id:
            out[r["msg_id"]] = r
        if r["orig_chat_id"] == chat_id:
            out[r["orig_msg_id"]] = r
    return out
