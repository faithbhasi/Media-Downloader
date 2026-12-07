import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

H = {"X-Requested-With": "tgnas"}


@pytest.fixture
def anon():
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def client(anon):
    r = anon.post("/api/login", json={"username": "admin", "password": "test-password-123"})
    assert r.status_code == 200
    return anon


# ---------- auth ----------
def test_pages_redirect_to_login_when_signed_out(anon):
    r = anon.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/login"
    assert anon.get("/login").status_code == 200
    assert anon.get("/healthz").json() == {"ok": True}


def test_api_requires_login(anon):
    assert anon.get("/api/status", headers=H).status_code == 401
    assert anon.get("/api/downloads", headers=H).json() == {"error": "Not logged in"}


def test_login_success_and_wrong_password(anon):
    assert anon.post("/api/login", json={"username": "admin", "password": "nope"}).status_code == 401
    assert anon.post("/api/login", json={"username": "nope", "password": "test-password-123"}).status_code == 401
    assert anon.post("/api/login", json={"username": "admin", "password": "test-password-123"}).status_code == 200
    assert anon.get("/api/status", headers=H).status_code == 200


@pytest.mark.parametrize("user,pw", [("fäith", "pässword"), ("管理者", "密码"), ("a\u0000b", "x")])
def test_non_ascii_credentials_are_rejected_cleanly_not_500(anon, user, pw):
    # hmac.compare_digest raised TypeError on non-ASCII str, so typing "fäith" crashed the login with a 500
    r = anon.post("/api/login", json={"username": user, "password": pw})
    assert r.status_code == 401 and r.json() == {"error": "Wrong username or password"}


def test_non_ascii_password_can_be_the_real_password(anon, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "pässwörd-密码")
    assert anon.post("/api/login", json={"username": "admin", "password": "pässwörd-密码"}).status_code == 200


def test_example_password_is_never_a_login(anon, monkeypatch):
    # the value shipped in .env.example counts as "no login yet": the dashboard asks to create one
    monkeypatch.setattr(config, "ADMIN_PASSWORD", config.PLACEHOLDER_PASSWORD)
    r = anon.post("/api/login", json={"username": "admin", "password": config.PLACEHOLDER_PASSWORD})
    assert r.status_code == 409 and anon.get("/api/auth-state").json() == {"setup": True}


def test_unset_password_means_setup(anon, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PASSWORD", None)
    assert anon.post("/api/login", json={"username": "admin", "password": ""}).status_code == 409


def test_state_changing_calls_need_the_csrf_header(client):
    assert client.put("/api/settings", json={"min_auto_mb": 5}).status_code == 403
    assert client.put("/api/settings", json={"min_auto_mb": 5}, headers=H).status_code == 200


def test_logout(client):
    client.post("/api/logout", headers=H)
    assert client.get("/api/status", headers=H).status_code == 401


# ---------- error shape: the UI reads {"error": ...} ----------
def test_framework_errors_use_the_same_shape(client):
    r = client.get("/api/does-not-exist", headers=H)
    assert r.status_code == 404 and "error" in r.json()
    r = client.post("/api/downloads/url", json={}, headers=H)  # missing field -> 422
    assert r.status_code == 422 and r.json()["error"].startswith("Invalid url")
    r = client.get("/api/status", headers={**H})
    assert r.status_code == 200


# ---------- status ----------
def test_status(client):
    s = client.get("/api/status", headers=H).json()
    assert s["media_writable"] is True and s["media_free"] > 0
    assert s["telegram"]["configured"] is False
    assert "Malayalam" in s["languages"]


# ---------- settings ----------
def test_settings_roundtrip_and_clamping(client):
    r = client.put("/api/settings", json={"concurrency": 99, "min_auto_mb": -5, "search_bot": "  @MyBot "}, headers=H).json()
    assert r["concurrency"] == 5 and r["min_auto_mb"] == 0 and r["search_bot"] == "@MyBot"
    assert client.get("/api/settings", headers=H).json()["concurrency"] == 5


def test_empty_language_order_is_kept(client):
    assert client.put("/api/settings", json={"language_order": []}, headers=H).json()["language_order"] == []
    assert client.put("/api/settings", json={"language_order": ["tmdb", "bogus", "filename"]}, headers=H).json()["language_order"] == ["tmdb", "filename"]


@pytest.mark.parametrize("body", [
    {"min_auto_mb": "abc"}, {"concurrency": None}, {"concurrency": [1]},
    {"auto_chats": ["x"]}, {"auto_chats": 5}, {"language_order": "filename"},
])
def test_bad_setting_values_are_400_not_500(client, body):
    r = client.put("/api/settings", json=body, headers=H)
    assert r.status_code == 400 and "error" in r.json()


@pytest.mark.parametrize("tpl", ["{language}/{year}", "{title}/../x", "{language}/{title} {quality}"])
def test_bad_path_template_rejected_at_save_time(client, tpl):
    r = client.put("/api/settings", json={"path_template": tpl}, headers=H)
    assert r.status_code == 400
    assert db.get_settings()["path_template"] == config.DEFAULTS["path_template"]


def test_preview_path(client):
    r = client.post("/api/preview-path", json={"file_name": "Vikram.2022.Tamil.1080p.mkv"}, headers=H).json()
    assert r["language"] == "Tamil" and r["year"] == 2022
    assert r["path"].endswith("Tamil/Vikram (2022)/Vikram (2022).mkv")
    r = client.post("/api/preview-path", json={"file_name": "x.mkv", "path_template": "{title}{ext}"}, headers=H).json()
    assert r["path"].endswith("/X.mkv")  # all-lowercase titles are tidied
    assert client.post("/api/preview-path", json={"path_template": "{nope}/{title}"}, headers=H).status_code == 400


# ---------- downloads api (no Telegram configured) ----------
def test_url_download_validation(client):
    for bad in ("not a url", "ftp://x/y.mkv", "file:///etc/passwd", "javascript:alert(1)", ""):
        r = client.post("/api/downloads/url", json={"url": bad}, headers=H)
        assert r.status_code == 400, bad
    assert client.get("/api/downloads", headers=H).json() == []


def test_telegram_link_needs_telegram(client):
    r = client.post("/api/downloads/url", json={"url": "https://t.me/somechannel/12"}, headers=H)
    assert r.status_code == 503


def test_telegram_endpoints_report_not_configured(client):
    assert client.get("/api/chats", headers=H).status_code == 503
    assert client.get("/api/search?q=hello", headers=H).status_code == 503


def test_cancel_is_ignored_for_finished_downloads(client):
    i = db.add_download(chat_id=1, msg_id=1, status="done", dest_path="/x")
    client.post(f"/api/downloads/{i}/cancel", headers=H)
    assert db.get_download(i)["status"] == "done"  # used to flip a finished download to 'cancelled'


def test_clear_and_remove(client):
    db.add_download(chat_id=1, msg_id=1, status="done")
    b = db.add_download(chat_id=1, msg_id=2, status="failed")
    db.add_download(chat_id=1, msg_id=3, status="cancelled")
    client.post("/api/downloads/clear", headers=H)
    assert [r["id"] for r in client.get("/api/downloads", headers=H).json()] == [b]
    client.delete(f"/api/downloads/{b}", headers=H)
    assert client.get("/api/downloads", headers=H).json() == []


def test_move_validation(client):
    assert client.post("/api/downloads/999/move", json={"language": "Tamil"}, headers=H).status_code == 400
    assert client.post("/api/downloads/999/move", json={}, headers=H).status_code == 400


# ---------- library ----------
def test_library_lists_language_folders(client):
    m = config.MEDIA_ROOT
    (m / "Tamil" / "Vikram (2022)").mkdir(parents=True)
    (m / "Tamil" / "Vikram (2022)" / "Vikram (2022).mkv").write_bytes(b"x" * 10)
    (m / "Tamil" / "Vikram (2022)" / ".incoming-ab12.partial").write_bytes(b"x" * 99)  # never listed as a movie
    (m / "Hindi").mkdir()
    (m / ".incoming").mkdir()
    (m / "_Other files").mkdir()
    (m / "_Other files" / "notes.pdf").write_bytes(b"x")
    lib = {g["language"]: g for g in client.get("/api/library", headers=H).json()}
    assert set(lib) == {"Tamil", "Hindi", "_Other files"}
    assert lib["Tamil"]["items"] == [{"name": "Vikram (2022)", "files": 1, "size": 10}]
    assert lib["Hindi"]["count"] == 0
    assert lib["_Other files"]["items"][0]["name"] == "notes.pdf"
