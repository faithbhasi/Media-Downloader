"""NAS storage: a mounted folder, or an SMB share set up from the dashboard.

The SMB tests at the bottom need a real share. They run when these are set, and are skipped otherwise:
    SMB_TEST_SERVER, SMB_TEST_SHARE, SMB_TEST_USER, SMB_TEST_PASSWORD
"""
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from app import config, db, storage
from app.main import app
from tests.conftest import wait_for

H = {"X-Requested-With": "tgnas"}
MOVIE = bytes(range(256)) * 4096  # 1 MiB


@pytest.fixture(autouse=True)
def fresh_storage_cache():
    storage._status_cache.clear()
    yield
    storage._status_cache.clear()


@pytest.fixture
def client():
    with TestClient(app, raise_server_exceptions=False) as c:
        assert c.post("/api/login", json={"username": "admin", "password": "test-password-123"}).status_code == 200
        yield c


# ---------- form handling ----------
def test_smb_form_is_validated_and_normalised():
    cfg = storage.normalise_smb({"server": "10.0.3.20", "share": "media", "folder": "/Movies/", "username": "faith",
                                 "password": "pw"}, {})
    assert (cfg["server"], cfg["share"], cfg["folder"], cfg["port"]) == ("10.0.3.20", "media", "Movies", 445)
    assert storage.decrypt(cfg["password_enc"]) == "pw" and "password" not in cfg

    # a whole UNC path pasted into the server box is split up
    cfg = storage.normalise_smb({"server": r"\\nas\media\Films\Indian", "username": "u", "password": "p"}, {})
    assert (cfg["server"], cfg["share"], cfg["folder"]) == ("nas", "media", "Films/Indian")
    cfg = storage.normalise_smb({"server": "smb://nas/media", "username": "u", "password": "p"}, {})
    assert (cfg["server"], cfg["share"]) == ("nas", "media")

    for bad, msg in [({"share": "m", "username": "u", "password": "p"}, "address"),
                     ({"server": "nas", "username": "u", "password": "p"}, "share name"),
                     ({"server": "nas", "share": "m", "password": "p"}, "username"),
                     ({"server": "nas", "share": "m", "username": "u"}, "password"),
                     ({"server": "nas", "share": "m", "folder": "a/../b", "username": "u", "password": "p"}, ".."),
                     ({"server": "nas", "share": "m", "username": "u", "password": "p", "port": "x"}, "Port")]:
        with pytest.raises(storage.StorageError, match=msg):
            storage.normalise_smb(bad, {})


def test_blank_password_keeps_the_saved_one_only_for_the_same_server():
    saved = storage.normalise_smb({"server": "nas", "share": "m", "username": "u", "password": "secret"}, {})
    again = storage.normalise_smb({"server": "nas", "share": "other", "username": "u", "password": ""}, saved)
    assert storage.decrypt(again["password_enc"]) == "secret"
    with pytest.raises(storage.StorageError, match="password"):  # don't send the password to a different server
        storage.normalise_smb({"server": "evil", "share": "m", "username": "u"}, saved)


def test_password_needs_the_same_secret_key(monkeypatch):
    token = storage.encrypt("pw")
    monkeypatch.setattr(config, "SECRET_KEY", "a-different-key")
    assert storage.decrypt(token) is None


def test_smb_paths_round_trip():
    st = storage.SMBStorage({"server": "nas", "share": "media", "folder": "Movies/Indian", "port": 445})
    rel = "Tamil/Vikram (2022)/Vikram (2022).mkv"
    shown = st.display(rel)
    assert shown == r"\\nas\media\Movies\Indian\Tamil\Vikram (2022)\Vikram (2022).mkv"
    assert st.rel_of(shown) == rel and st.rel_of(shown.upper()) is not None
    assert st.rel_of(r"\\other\media\x.mkv") is None and st.rel_of("/media/movies/x.mkv") is None


# ---------- API ----------
def test_storage_api_never_returns_the_password(client):
    storage.save_config(storage.normalise_smb(
        {"server": "nas", "share": "m", "username": "u", "password": "hunter2"}, {}))
    body = client.get("/api/storage").json()
    assert body["type"] == "smb" and body["has_password"] is True
    assert "hunter2" not in str(body) and "password_enc" not in body
    assert "storage" not in client.get("/api/settings").json()  # nor through the general settings


def test_unreachable_share_is_not_saved(client):
    r = client.put("/api/storage", headers=H, json={"type": "smb", "server": "127.0.0.1", "port": 1, "share": "m",
                                                    "username": "u", "password": "p"})
    assert r.status_code == 400 and "Can't reach 127.0.0.1" in r.json()["error"]
    assert client.get("/api/storage").json()["type"] == "local"


def test_test_button_reports_problems_without_saving(client):
    r = client.post("/api/storage/test", headers=H, json={"type": "smb", "server": "127.0.0.1", "port": 1,
                                                          "share": "m", "username": "u", "password": "p"})
    assert r.status_code == 200 and r.json()["ok"] is False and "Can't reach" in r.json()["error"]
    assert client.post("/api/storage/test", headers=H, json={"type": "smb", "server": "nas"}).status_code == 400
    assert client.put("/api/storage", headers=H, json={"type": "ftp"}).status_code == 400
    assert storage.load_config()["type"] == "local"


def test_local_storage_status_and_switching_back(client):
    r = client.put("/api/storage", headers=H, json={"type": "local"})
    assert r.status_code == 200 and r.json()["check"]["ok"] is True
    s = client.get("/api/status").json()
    assert s["media_kind"] == "local" and s["media_writable"] is True and s["media_root"] == str(config.MEDIA_ROOT)


def test_status_shows_why_the_share_is_down(client):
    storage.save_config(storage.normalise_smb(
        {"server": "127.0.0.1", "port": 1, "share": "m", "username": "u", "password": "p"}, {}))
    s = client.get("/api/status").json()
    assert s["media_kind"] == "smb" and s["media_writable"] is False and "Can't reach" in s["media_error"]
    assert s["media_root"] == r"\\127.0.0.1\m"


# ---------- against a real SMB share ----------
SMB = {k: os.environ.get(f"SMB_TEST_{k.upper()}") for k in ("server", "share", "user", "password")}
needs_smb = pytest.mark.skipif(not all(SMB.values()), reason="set SMB_TEST_SERVER/SHARE/USER/PASSWORD to run")


@pytest.fixture
def share():
    """A fresh folder on the test share, saved as the storage location."""
    folder = f"mdl-test-{uuid.uuid4().hex[:6]}"
    cfg = storage.normalise_smb({"server": SMB["server"], "share": SMB["share"], "folder": folder,
                                 "username": SMB["user"], "password": SMB["password"]}, {})
    storage.save_config(cfg)
    st = storage.SMBStorage(cfg)
    yield st
    import smbclient
    try:
        for root, dirs, files in reversed(list(smbclient.walk(st.base))):
            for f in files:
                smbclient.remove(root + "\\" + f)
            smbclient.rmdir(root)
    except Exception:
        pass


def smb_files(st, rel=""):
    out = []
    for e in st.listdir(rel):
        p = f"{rel}/{e.name}" if rel else e.name
        out += smb_files(st, p) if e.is_dir else [p]
    return sorted(out)


@needs_smb
def test_real_share_check_and_errors(share):
    ok = share.check(write=True)
    assert ok["ok"] and ok["writable"] and ok["free"] > 0
    wrong = storage.SMBStorage({**share.cfg, "password_enc": storage.encrypt("wrong-password")})
    assert wrong.check()["error"] == "Wrong username or password for the share"
    missing = storage.SMBStorage({**share.cfg, "share": "no-such-share", "folder": ""})
    assert "no share called 'no-such-share'" in missing.check()["error"]
    assert share.check(write=True)["ok"]  # the bad attempts didn't break the good session


@needs_smb
async def test_download_lands_on_the_share_and_can_be_moved(dl, web_server, share, client):
    web_server.put("Kumbalangi.Nights.2019.Malayalam.1080p.mkv", MOVIE)
    row = dl.enqueue_url(f"{web_server.base}/files/Kumbalangi.Nights.2019.Malayalam.1080p.mkv")
    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    rel = "Malayalam/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv"
    assert smb_files(share) == [rel] and done["dest_path"] == share.display(rel)
    assert not list(config.INCOMING_DIR.iterdir()) and not list(config.MEDIA_ROOT.iterdir())
    import smbclient
    with smbclient.open_file(share.display(rel), mode="rb") as f:
        assert f.read() == MOVIE

    # the same movie again is not downloaded twice while it is still on the share
    assert dl.enqueue_url(f"{web_server.base}/files/Kumbalangi.Nights.2019.Malayalam.1080p.mkv")["id"] == row["id"]

    # a second, different copy with the same name gets " (1)" instead of overwriting
    web_server.put("Kumbalangi.Nights.2019.Malayalam.720p.mkv", MOVIE[:1000])
    two = await wait_for(dl.enqueue_url(f"{web_server.base}/files/Kumbalangi.Nights.2019.Malayalam.720p.mkv")["id"],
                         "done", "failed")
    assert two["status"] == "done", two["error"]
    assert two["dest_path"].endswith("Kumbalangi Nights (2019) (1).mkv")

    lib = client.get("/api/library").json()
    assert lib == [{"language": "Malayalam", "count": 1,
                    "items": [{"name": "Kumbalangi Nights (2019)", "files": 2, "size": len(MOVIE) + 1000}]}]

    moved = dl.resort(row["id"], "Tamil")
    assert moved["dest_path"] == share.display("Tamil/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv")
    assert "Tamil/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv" in smb_files(share)

    status = client.get("/api/status").json()
    assert status["media_kind"] == "smb" and status["media_writable"] and status["media_free"] > 0


@needs_smb
async def test_wrong_password_fails_the_download_with_a_clear_message(dl, web_server, share):
    storage.save_config({**share.cfg, "password_enc": storage.encrypt("wrong-password")})
    web_server.put("Vikram.2022.Tamil.mkv", MOVIE)
    row = await wait_for(dl.enqueue_url(f"{web_server.base}/files/Vikram.2022.Tamil.mkv")["id"], "done", "failed")
    assert row["status"] == "failed" and "Wrong username or password" in row["error"]
    assert list(config.INCOMING_DIR.iterdir())  # the download itself is kept, so Retry doesn't start over


def test_fresh_install_asks_for_a_location(client, monkeypatch):
    monkeypatch.delenv("NAS_MOVIES_PATH", raising=False)
    assert client.get("/api/status").json()["media_setup_needed"] is True
    assert client.get("/api/storage").json()["setup_needed"] is True
    client.put("/api/storage", headers=H, json={"type": "local"})  # choosing the host folder on purpose is fine
    assert client.get("/api/status").json()["media_setup_needed"] is False
    db.x("DELETE FROM settings WHERE key='storage'")  # back to nothing saved ...
    monkeypatch.setenv("NAS_MOVIES_PATH", "/mnt/nas/movies")  # mounted via .env: also fine
    assert client.get("/api/status").json()["media_setup_needed"] is False
