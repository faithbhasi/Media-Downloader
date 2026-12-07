"""Keeping a copy in Telegram: each file is forwarded to your Downloads chat, then downloaded from that copy."""
import types as pytypes

import pytest
from fastapi.testclient import TestClient
from telethon import errors
from telethon.tl import types

from app import config, db
from app.main import app
from app.tg import tg
from tests.conftest import wait_for
from tests.test_downloader import FakeClient, FakeMessage, nas_files, tg_msg_dict

CHANNEL = types.Channel(id=999, title="DOWNLOADS", photo=types.ChatPhotoEmpty(), date=None, broadcast=True,
                        access_hash=1)
CHANNEL_ID = -1000000000999
DATA = bytes(range(256)) * 4000


class CopyingClient(FakeClient):
    def __init__(self, msg, fail=None):
        super().__init__(msg)
        self.forwards, self.fetched, self.fail = [], [], fail

    async def get_messages(self, chat, ids=None):
        self.fetched.append((chat, ids))
        return self.msg

    async def forward_messages(self, dest, msg_id, from_peer=None):
        if self.fail:
            raise self.fail
        self.forwards.append((dest, msg_id, from_peer))
        return pytypes.SimpleNamespace(chat_id=CHANNEL_ID, id=500 + len(self.forwards))

    async def get_me(self, input_peer=False):
        return types.InputPeerSelf()


@pytest.fixture
def copying(monkeypatch):
    def install(fail=None, copy_to=str(CHANNEL_ID)):
        m = FakeMessage(DATA)
        c = CopyingClient(m, fail)
        monkeypatch.setattr(tg, "client", c)
        monkeypatch.setattr(tg, "authorized", True)
        monkeypatch.setattr(tg, "me", {"id": 42})

        async def resolve(ref):
            if str(ref) != str(CHANNEL_ID):
                raise ValueError("no such chat")
            return CHANNEL
        monkeypatch.setattr(tg, "resolve", resolve)
        db.set_settings({"copy_to": copy_to})
        return m, c
    return install


async def test_download_is_forwarded_first_and_runs_from_the_copy(dl, copying):
    m, c = copying()
    row = await dl.enqueue_telegram(tg_msg_dict(m), "Movie Bot")
    assert c.forwards == [(CHANNEL, m.id, m.chat_id)]
    assert (row["chat_id"], row["msg_id"]) == (CHANNEL_ID, 501)  # downloads from the copy ...
    assert (row["orig_chat_id"], row["orig_msg_id"]) == (m.chat_id, m.id)  # ... and remembers the original
    assert row["copy_status"] == "Copy kept in DOWNLOADS" and row["chat_title"] == "Movie Bot"

    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    assert (CHANNEL_ID, 501) in c.fetched and nas_files() == ["Malayalam/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv"]

    # pressing Download on the original again doesn't forward a second copy
    again = await dl.enqueue_telegram(tg_msg_dict(m), "Movie Bot")
    assert again["id"] == row["id"] and len(c.forwards) == 1
    # the download shows on the bot's message and on the copy in DOWNLOADS
    assert db.statuses_for_chat(m.chat_id)[m.id]["id"] == row["id"]
    assert db.statuses_for_chat(CHANNEL_ID)[501]["id"] == row["id"]


async def test_auto_downloads_are_copied_too(dl, copying):
    m, c = copying()
    await dl._auto(tg_msg_dict(m), "Movie Bot")
    assert len(c.forwards) == 1
    assert db.find_for_message(m.chat_id, m.id)["auto"] == 1


async def test_saved_messages(dl, copying):
    m, c = copying(copy_to="me")
    row = await dl.enqueue_telegram(tg_msg_dict(m), "Movie Bot")
    assert isinstance(c.forwards[0][0], types.InputPeerSelf) and row["copy_status"] == "Copy kept in Saved Messages"


async def test_off_means_no_forwarding(dl, copying):
    m, c = copying(copy_to="")
    row = await dl.enqueue_telegram(tg_msg_dict(m), "Movie Bot")
    assert c.forwards == [] and row["copy_status"] is None and row["chat_id"] == m.chat_id


async def test_a_file_already_in_downloads_is_not_forwarded_to_itself(dl, copying):
    m, c = copying()
    m.chat_id = CHANNEL_ID
    row = await dl.enqueue_telegram(tg_msg_dict(m), "DOWNLOADS")
    assert c.forwards == [] and row["copy_status"] == "Already in DOWNLOADS"


@pytest.mark.parametrize("err,msg", [
    (errors.ChatForwardsRestrictedError(request=None), "doesn't allow forwarding"),
    (errors.ChatWriteForbiddenError(request=None), "can't post in the Downloads chat"),
])
async def test_if_forwarding_fails_the_download_still_happens(dl, copying, err, msg):
    m, c = copying(fail=err)
    row = await dl.enqueue_telegram(tg_msg_dict(m), "Movie Bot")
    assert row["copy_status"].startswith("No copy kept") and msg in row["copy_status"]
    assert row["chat_id"] == m.chat_id  # falls back to the original message
    assert (await wait_for(row["id"], "done", "failed"))["status"] == "done"


async def test_deleted_downloads_chat_is_reported(dl, copying):
    m, c = copying(copy_to="-1000000000123")  # a chat that no longer exists
    row = await dl.enqueue_telegram(tg_msg_dict(m), "Movie Bot")
    assert "can't be found" in row["copy_status"]


def test_setting_is_validated(monkeypatch):
    H = {"X-Requested-With": "tgnas"}
    with TestClient(app, raise_server_exceptions=False) as c:
        c.post("/api/login", json={"username": "admin", "password": "test-password-123"})
        assert c.put("/api/settings", headers=H, json={"copy_to": "@whatever"}).status_code == 400
        assert c.put("/api/settings", headers=H, json={"copy_to": "me"}).json()["copy_to"] == "me"
        assert c.put("/api/settings", headers=H, json={"copy_to": str(CHANNEL_ID)}).json()["copy_to"] == str(CHANNEL_ID)
        assert c.put("/api/settings", headers=H, json={"copy_to": ""}).json()["copy_to"] == ""
        assert config.DEFAULTS["copy_to"] == ""  # off until you pick a chat
