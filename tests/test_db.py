import sqlite3

from app import config, db


def test_old_database_is_migrated_in_place():
    """A database created by the first release (no source/url/note columns) keeps its rows and gains the columns."""
    db.close()
    path = config.DATA_DIR / "app.db"
    for p in config.DATA_DIR.glob("app.db*"):
        p.unlink()
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE downloads (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
            chat_title TEXT, file_name TEXT, caption TEXT, size INTEGER DEFAULT 0, is_video INTEGER DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'queued', done_bytes INTEGER DEFAULT 0, language TEXT, language_source TEXT,
            language_override TEXT, title TEXT, year INTEGER, dest_path TEXT, error TEXT, auto INTEGER DEFAULT 0,
            created_at REAL, updated_at REAL);
        INSERT INTO downloads(chat_id, msg_id, file_name, status) VALUES (5, 6, 'old.mkv', 'done');
    """)
    c.commit()
    c.close()

    row = db.list_downloads()[0]
    assert row["file_name"] == "old.mkv" and row["source"] == "telegram" and row["url"] is None
    assert db.find_for_message(5, 6)["id"] == row["id"]
    db.conn()  # opening again must be a no-op, not "duplicate column"


def test_url_rows_do_not_collide_with_telegram_rows():
    t = db.add_download(chat_id=0, msg_id=0, source="telegram")
    u = db.add_download(chat_id=0, msg_id=0, source="url", url="http://x/y.mkv")
    assert db.find_for_message(0, 0)["id"] == t
    assert db.find_for_url("http://x/y.mkv")["id"] == u
    assert db.statuses_for_chat(0)[0]["id"] == t


def test_settings_defaults_and_persistence():
    assert db.get_settings()["concurrency"] == config.DEFAULTS["concurrency"]
    db.set_settings({"concurrency": 4, "not_a_setting": 1})
    s = db.get_settings()
    assert s["concurrency"] == 4 and "not_a_setting" not in s


def test_nested_lock_use_does_not_deadlock():
    # conn() takes the lock that q()/x() already hold; this deadlocked-by-design with a plain Lock
    db.close()
    assert db.q("SELECT 1 AS one") == [{"one": 1}]
