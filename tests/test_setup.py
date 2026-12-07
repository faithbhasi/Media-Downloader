"""Everything that used to need .env, now set up from the dashboard: the login, Telegram's API keys, TMDB."""
import pytest
from fastapi.testclient import TestClient

from app import config, db, main, vault
from app.main import app
from app.tg import tg

H = {"X-Requested-With": "tgnas"}
HASH = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def fresh(monkeypatch):
    """A brand-new install: nothing in .env."""
    monkeypatch.setattr(config, "ADMIN_PASSWORD", None)
    monkeypatch.setattr(config, "TG_API_ID", 0)
    monkeypatch.setattr(config, "TG_API_HASH", "")
    launches = []
    monkeypatch.setattr(tg, "launch", lambda: launches.append(1))  # never dial Telegram from the tests
    with TestClient(app, raise_server_exceptions=False) as c:
        c.launches = launches
        yield c


def create(c, user="faith", pw="a-good-password"):
    return c.post("/api/setup", json={"username": user, "password": pw})


# ---------- the dashboard login ----------
def test_first_visit_creates_the_login(fresh):
    assert fresh.get("/", follow_redirects=False).headers["location"] == "/login"
    assert fresh.get("/api/auth-state").json() == {"setup": True}
    assert fresh.post("/api/login", json={"username": "x", "password": "y"}).status_code == 409

    for user, pw, msg in [("", "a-good-password", "username"), ("faith", "short", "8 characters"),
                          ("faith", "Faith", "8 characters"), ("faithbhasi", "FaithBhasi", "same as the username"),
                          ("faith", config.PLACEHOLDER_PASSWORD, "example")]:
        r = create(fresh, user, pw)
        assert r.status_code == 400 and msg in r.json()["error"], (user, pw, r.json())

    assert create(fresh).status_code == 200
    assert fresh.get("/api/status").status_code == 200  # signed straight in
    assert fresh.get("/api/auth-state").json() == {"setup": False}
    assert create(fresh, "intruder", "another-password").status_code == 409  # only once

    row = vault.get("account")
    assert row["username"] == "faith" and "a-good-password" not in str(row)  # stored hashed


def test_sign_in_and_wrong_password(fresh):
    create(fresh)
    fresh.post("/api/logout")
    assert fresh.get("/api/status").status_code == 401
    assert fresh.post("/api/login", json={"username": "faith", "password": "nope-nope"}).status_code == 401
    assert fresh.post("/api/login", json={"username": "Faith", "password": "a-good-password"}).status_code == 401
    assert fresh.post("/api/login", json={"username": "faith", "password": "a-good-password"}).status_code == 200


def test_changing_the_password_signs_out_other_browsers(fresh):
    create(fresh)
    with TestClient(app, raise_server_exceptions=False) as other:
        assert other.post("/api/login", json={"username": "faith", "password": "a-good-password"}).status_code == 200
        r = fresh.put("/api/account", headers=H, json={"current_password": "wrong", "username": "faith",
                                                       "new_password": "brand-new-pass"})
        assert r.status_code == 400 and "current password" in r.json()["error"]
        r = fresh.put("/api/account", headers=H, json={"current_password": "a-good-password", "username": "faith",
                                                       "new_password": "brand-new-pass"})
        assert r.status_code == 200 and r.json() == {"username": "faith", "source": "dashboard"}
        assert fresh.get("/api/status").status_code == 200  # this browser stays in
        assert other.get("/api/status").status_code == 401  # the other one is signed out
        assert other.post("/api/login", json={"username": "faith", "password": "brand-new-pass"}).status_code == 200


def test_rename_without_changing_the_password(fresh):
    create(fresh)
    r = fresh.put("/api/account", headers=H, json={"current_password": "a-good-password", "username": "fbhasi"})
    assert r.status_code == 200 and r.json()["username"] == "fbhasi"
    fresh.post("/api/logout")
    assert fresh.post("/api/login", json={"username": "fbhasi", "password": "a-good-password"}).status_code == 200


def test_reset_command_brings_back_setup(fresh, capsys):
    create(fresh)
    from app import reset_login
    reset_login.main()
    assert "Open the dashboard to create a new one" in capsys.readouterr().out
    assert fresh.get("/api/status").status_code == 401  # old sessions end
    assert fresh.get("/api/auth-state").json() == {"setup": True}


def test_env_login_still_works_until_one_is_made_in_the_dashboard(monkeypatch):
    with TestClient(app, raise_server_exceptions=False) as c:  # conftest sets ADMIN_PASSWORD
        assert c.get("/api/auth-state").json() == {"setup": False}
        assert c.post("/api/login", json={"username": "admin", "password": "test-password-123"}).status_code == 200
        assert c.get("/api/account").json() == {"username": "admin", "source": "env"}
        r = c.put("/api/account", headers=H, json={"current_password": "test-password-123", "username": "faith",
                                                   "new_password": "dashboard-pass"})
        assert r.status_code == 200 and r.json()["source"] == "dashboard"
        c.post("/api/logout")
        assert c.post("/api/login", json={"username": "admin", "password": "test-password-123"}).status_code == 401
        assert c.post("/api/login", json={"username": "faith", "password": "dashboard-pass"}).status_code == 200


# ---------- Telegram API keys ----------
def test_telegram_keys_from_the_dashboard(fresh):
    create(fresh)
    assert fresh.get("/api/status").json()["telegram"]["configured"] is False
    for body, msg in [({"api_id": "abc", "api_hash": HASH}, "number"),
                      ({"api_id": "123", "api_hash": "not-a-hash"}, "32 letters"),
                      ({"api_id": "123", "api_hash": ""}, "Enter the API hash")]:
        r = fresh.put("/api/tg/api", headers=H, json=body)
        assert r.status_code == 400 and msg in r.json()["error"]

    r = fresh.put("/api/tg/api", headers=H, json={"api_id": " 1234567 ", "api_hash": HASH.upper()})
    assert r.status_code == 200 and r.json()["api_id"] == 1234567 and r.json()["source"] == "dashboard"
    assert fresh.launches  # Telegram reconnects with the new keys straight away
    assert tg.credentials() == (1234567, HASH, "dashboard")
    assert HASH not in str(fresh.get("/api/tg/api").json()) and HASH not in str(vault.get("telegram_api"))
    st = fresh.get("/api/status").json()["telegram"]
    assert st["configured"] is True and st["api_id"] == 1234567

    # changing only the ID keeps the saved hash
    assert fresh.put("/api/tg/api", headers=H, json={"api_id": "7654321"}).status_code == 200
    assert tg.credentials() == (7654321, HASH, "dashboard")

    assert fresh.delete("/api/tg/api", headers=H).json()["source"] == ""
    assert fresh.get("/api/status").json()["telegram"]["configured"] is False


def test_dashboard_keys_win_over_env(fresh, monkeypatch):
    monkeypatch.setattr(config, "TG_API_ID", 111)
    monkeypatch.setattr(config, "TG_API_HASH", "f" * 32)
    assert tg.credentials() == (111, "f" * 32, "env")
    vault.put("telegram_api", {"api_id": 222, "api_hash_enc": vault.encrypt(HASH)})
    assert tg.credentials() == (222, HASH, "dashboard")


def test_unreadable_saved_hash_falls_back(fresh, monkeypatch):
    vault.put("telegram_api", {"api_id": 222, "api_hash_enc": vault.encrypt(HASH)})
    monkeypatch.setattr(config, "SECRET_KEY", "changed")
    assert tg.credentials() == (0, "", "")


def test_telegram_errors_are_explained():
    from telethon import errors as E
    assert "my.telegram.org" in main._tg_error(E.ApiIdInvalidError(request=None))
    assert "country code" in main._tg_error(E.PhoneNumberInvalidError(request=None))
    assert "isn't right" in main._tg_error(E.PhoneCodeInvalidError(request=None))
    assert "2" in main._tg_error(E.FloodWaitError(request=None, capture=120))


# ---------- TMDB ----------
def test_tmdb_key_from_the_dashboard(fresh, monkeypatch):
    create(fresh)
    monkeypatch.setattr(config, "TMDB_API_KEY", "")

    async def reject(key):
        return "TMDB rejected this key" if key == "bad" else None
    monkeypatch.setattr(main, "_tmdb_check", reject)

    assert fresh.get("/api/status").json()["tmdb"] is False
    assert fresh.put("/api/tmdb", headers=H, json={"key": "bad"}).status_code == 400
    assert fresh.put("/api/tmdb", headers=H, json={"key": "  goodkey123 "}).json() == {"set": True, "source": "dashboard"}
    assert vault.tmdb_key() == "goodkey123" and "goodkey123" not in str(vault.get("tmdb"))
    assert fresh.get("/api/status").json()["tmdb"] is True
    assert fresh.delete("/api/tmdb", headers=H).json() == {"set": False, "source": ""}


def test_nothing_secret_leaks_through_settings(fresh):
    create(fresh)
    vault.put("tmdb", {"key_enc": vault.encrypt("k")})
    vault.put("telegram_api", {"api_id": 1, "api_hash_enc": vault.encrypt(HASH)})
    body = fresh.get("/api/settings").json()
    assert not {"account", "tmdb", "telegram_api", "storage"} & set(body)
    assert db.get_settings().keys() == config.DEFAULTS.keys()
