"""Telegram-facing code: message serialisation (real Telethon types), the auto-download handler,
global search and the API endpoints that need a connected account. No network: the client is a fake."""
import datetime
import types as pytypes

import pytest
from fastapi.testclient import TestClient
from telethon.tl import types as T

from app import db
from app.downloader import downloader
from app.main import app
from app.tg import tg

H = {"X-Requested-With": "tgnas"}
NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)


def doc_message(msg_id=11, name="Premam.2015.Malayalam.mkv", size=700 * 1024 * 1024, mime="video/x-matroska",
                video=True, text="Premam (2015)", chat=-1001234, buttons=None):
    attrs = [T.DocumentAttributeFilename(file_name=name)]
    if video:
        attrs.append(T.DocumentAttributeVideo(duration=7260, w=1920, h=800))
    doc = T.Document(id=1, access_hash=2, file_reference=b"r", date=NOW, mime_type=mime, size=size, dc_id=2,
                     attributes=attrs, thumbs=[T.PhotoSize(type="m", w=90, h=90, size=100)])
    m = T.Message(id=msg_id, peer_id=T.PeerChannel(abs(chat) - 10**12), date=NOW, message=text, out=False,
                  media=T.MessageMediaDocument(document=doc))
    return m


# ---------------------------------------------------------------- serialize
def test_serialize_video_document():
    s = tg.serialize(doc_message())
    assert s["media"] == {"name": "Premam.2015.Malayalam.mkv", "size": 700 * 1024 * 1024, "mime": "video/x-matroska",
                          "video": True, "photo": False, "duration": 7260, "downloadable": True, "has_thumb": True}
    assert s["id"] == 11 and s["text"] == "Premam (2015)" and s["out"] is False


def test_serialize_nameless_video_gets_a_usable_name():
    m = doc_message(name="", video=True)
    m.media.document.attributes = [a for a in m.media.document.attributes if not isinstance(a, T.DocumentAttributeFilename)]
    assert tg.serialize(m)["media"]["name"] == "video_11.mkv"


def test_serialize_non_video_file_and_plain_text():
    s = tg.serialize(doc_message(name="subs.zip", mime="application/zip", video=False))
    assert s["media"]["video"] is False and s["media"]["downloadable"] is True
    plain = T.Message(id=5, peer_id=T.PeerUser(1), date=NOW, message="hello")
    assert tg.serialize(plain)["media"] is None


def test_serialize_ignores_link_previews():
    m = T.Message(id=6, peer_id=T.PeerUser(1), date=NOW, message="see https://x.y",
                  media=T.MessageMediaWebPage(webpage=T.WebPageEmpty(id=1)))
    assert tg.serialize(m)["media"] is None


def test_serialize_inline_buttons():
    btn = lambda text, url=None: pytypes.SimpleNamespace(text=text, url=url)
    m = FakeMsg(11, text="Pick one")
    m.buttons = [[btn("1080p"), btn("Site", "https://x.y")], [btn("720p")]]
    b = tg.serialize(m)["buttons"]
    assert [[x["text"] for x in row] for row in b] == [["1080p", "Site"], ["720p"]]
    assert b[0][1]["url"] == "https://x.y" and b[0][0]["url"] is None
    assert (b[1][0]["row"], b[1][0]["col"]) == (1, 0)  # what /api/click needs to press it


def test_nameless_matroska_video_is_named_mkv_not_mpv():
    m = FakeMsg(11, name=None, mime="video/x-matroska", ext=".mpv")  # what mimetypes returns on some systems
    assert tg.serialize(m)["media"]["name"] == "video_11.mkv"


# ---------------------------------------------------------------- auto-download handler
class Event:
    def __init__(self, msg, chat_id):
        self.message, self.chat_id = msg, chat_id

    async def get_chat(self):
        return pytypes.SimpleNamespace(id=self.chat_id, title="Movie Bot", first_name=None, last_name=None)


@pytest.fixture
def captured(monkeypatch):
    got = []

    async def hook(msg, title):
        got.append((msg, title))
    monkeypatch.setattr(tg, "on_auto_file", hook)
    return got


async def test_auto_download_only_for_enabled_chats(captured):
    db.set_settings({"auto_chats": [-1001234], "min_auto_mb": 100})
    msg = doc_message(chat=-1001234)
    await tg._on_new_message(Event(msg, -1001234))
    assert len(captured) == 1 and captured[0][0]["media"]["name"] == "Premam.2015.Malayalam.mkv"
    await tg._on_new_message(Event(msg, -999))  # a chat that isn't switched on
    assert len(captured) == 1


async def test_auto_download_skips_small_files_and_non_video(captured):
    db.set_settings({"auto_chats": [-1001234], "min_auto_mb": 100})
    await tg._on_new_message(Event(doc_message(size=5 * 1024 * 1024, name="Trailer.mkv"), -1001234))
    await tg._on_new_message(Event(doc_message(name="subs.zip", mime="application/zip", video=False), -1001234))
    await tg._on_new_message(Event(T.Message(id=9, peer_id=T.PeerUser(1), date=NOW, message="hi"), -1001234))
    assert captured == []
    db.set_settings({"min_auto_mb": 0})  # no minimum: the small one is accepted
    await tg._on_new_message(Event(doc_message(size=5 * 1024 * 1024, name="Trailer.mkv"), -1001234))
    assert len(captured) == 1


async def test_auto_download_handler_never_raises(monkeypatch):
    db.set_settings({"auto_chats": [-1001234]})

    class Boom(Event):
        async def get_chat(self):
            raise RuntimeError("telegram hiccup")
    await tg._on_new_message(Boom(doc_message(), -1001234))  # must be swallowed (and logged), not crash the client loop


# ---------------------------------------------------------------- API with a connected (fake) account
def FakeChat():
    """A real Telethon Chat, because the app runs utils.get_display_name / get_peer_id on it."""
    return T.Chat(id=1234, title="Movie Bot", photo=T.ChatPhotoEmpty(), participants_count=2, date=NOW, version=1)


class FakeMsg:
    """The attributes of a Telethon message that app.tg / app.main read."""

    def __init__(self, msg_id, name="Premam.2015.Malayalam.mkv", size=700 * 1024 * 1024, mime="video/x-matroska",
                 text="Premam (2015)", ext=".mkv", with_file=True):
        self.id, self.chat_id, self.message, self.date, self.edit_date, self.out = msg_id, -1001234, text, NOW, None, False
        self.sender, self.buttons, self.photo = None, None, None
        if with_file:
            self.file = pytypes.SimpleNamespace(name=name, size=size, ext=ext, mime_type=mime, duration=7260)
            self.media, self.document, self.video = object(), object(), mime.startswith("video/")
        else:
            self.file = self.media = self.document = None
            self.video = False
        self.chat = FakeChat()

    async def get_chat(self):
        return self.chat


class FakeTG:
    def __init__(self, msgs):
        self.msgs = {m.id: m for m in msgs}
        self.sent = []

    async def get_messages(self, chat, limit=None, offset_id=0, ids=None):
        if ids is not None:
            return self.msgs.get(ids)
        return list(self.msgs.values())[:limit]

    async def get_entity(self, peer):
        if peer == "nochat":
            raise ValueError("no such chat")
        return FakeChat()

    async def send_message(self, ent, text):
        self.sent.append(text)

    def iter_messages(self, entity, search=None, filter=None, limit=None):
        async def gen():
            for m in self.msgs.values():
                if search.lower() in (m.message or "").lower() and m.file:
                    yield m
        return gen()


@pytest.fixture
def connected(monkeypatch):
    from app import config

    async def nothing(*a, **k):
        return None
    fake = FakeTG([FakeMsg(11), FakeMsg(12, name="Other.2020.mkv", text="Other Film")])
    monkeypatch.setattr(config, "TG_API_ID", 1)       # makes tg.configured true ...
    monkeypatch.setattr(config, "TG_API_HASH", "x")
    monkeypatch.setattr(tg, "start", nothing)           # ... without ever trying to reach Telegram
    monkeypatch.setattr(tg, "stop", nothing)
    monkeypatch.setattr(tg, "client", fake)
    monkeypatch.setattr(tg, "authorized", True)
    return fake


@pytest.fixture
def client(connected):
    with TestClient(app, raise_server_exceptions=False) as c:
        assert c.post("/api/login", json={"username": "admin", "password": "test-password-123"}).status_code == 200
        yield c


def test_messages_endpoint_includes_download_state(client):
    db.add_download(chat_id=-1001234, msg_id=11, status="done", language="Malayalam", dest_path="/x", source="telegram")
    msgs = client.get("/api/chats/-1001234/messages?limit=10", headers=H).json()
    by_id = {m["id"]: m for m in msgs}
    assert by_id[11]["download"]["status"] == "done" and "download" not in by_id[12]
    assert by_id[11]["media"]["name"] == "Premam.2015.Malayalam.mkv"


def test_search_endpoint(client):
    r = client.get("/api/search?q=premam", headers=H).json()
    assert [m["id"] for m in r] == [11] and r[0]["chat_title"] == "Movie Bot"
    assert client.get("/api/search?q=p", headers=H).json() == []  # too short to be worth a global search


def test_search_marks_files_already_queued(client):
    db.add_download(chat_id=-1001234, msg_id=11, status="queued", source="telegram")
    assert client.get("/api/search?q=premam", headers=H).json()[0]["download"]["status"] == "queued"


def test_send_endpoint(client, connected):
    assert client.post("/api/send", json={"chat": "@MovieBot", "text": "kumbalangi nights"}, headers=H).status_code == 200
    assert connected.sent == ["kumbalangi nights"]
    assert client.post("/api/send", json={"chat": "@MovieBot", "text": "   "}, headers=H).status_code == 400
    r = client.post("/api/send", json={"chat": "nochat", "text": "hi"}, headers=H)
    assert r.status_code == 400 and "Could not send" in r.json()["error"]


@pytest.fixture
def idle_queue(monkeypatch):
    """These tests are about the API; keep the worker from actually starting the downloads."""
    async def nothing(self):
        return None
    monkeypatch.setattr(type(downloader), "_dispatch", nothing)


def test_create_download_from_message_then_dedupe(client, idle_queue):
    r = client.post("/api/downloads", json={"chat_id": -1001234, "msg_id": 11, "language": "Tamil"}, headers=H)
    assert r.status_code == 200
    row = r.json()
    assert (row["source"], row["file_name"], row["language_override"], row["chat_title"]) == \
        ("telegram", "Premam.2015.Malayalam.mkv", "Tamil", "Movie Bot")
    again = client.post("/api/downloads", json={"chat_id": -1001234, "msg_id": 11}, headers=H).json()
    assert again["id"] == row["id"] and len(db.list_downloads()) == 1


def test_create_download_for_message_without_file(client, connected):
    connected.msgs[13] = FakeMsg(13, with_file=False)
    r = client.post("/api/downloads", json={"chat_id": -1001234, "msg_id": 13}, headers=H)
    assert r.status_code == 404 and "no file" in r.json()["error"]
    assert client.post("/api/downloads", json={"chat_id": -1001234, "msg_id": 999}, headers=H).status_code == 404


def test_tme_link_creates_a_telegram_download(client, idle_queue):
    r = client.post("/api/downloads/url", json={"url": "https://t.me/somechannel/11"}, headers=H)
    assert r.status_code == 200 and r.json()["source"] == "telegram" and r.json()["msg_id"] == 11


def test_tme_link_to_unknown_chat_or_message(client):
    r = client.post("/api/downloads/url", json={"url": "https://t.me/nochat/11"}, headers=H)
    assert r.status_code == 404 and "Can't find that chat" in r.json()["error"]
    r = client.post("/api/downloads/url", json={"url": "https://t.me/somechannel/999"}, headers=H)
    assert r.status_code == 404 and "doesn't exist" in r.json()["error"]


def test_tme_link_to_message_without_file(client, connected):
    connected.msgs[14] = FakeMsg(14, with_file=False)
    r = client.post("/api/downloads/url", json={"url": "https://t.me/somechannel/14"}, headers=H)
    assert r.status_code == 400 and "no downloadable file" in r.json()["error"]


def test_telegram_configured_but_not_signed_in_gives_409(client, monkeypatch):
    monkeypatch.setattr(tg, "authorized", False)
    r = client.get("/api/search?q=premam", headers=H)
    assert r.status_code == 409 and r.json()["error"] == "Telegram not connected"


# ---------------------------------------------------------------- login flow, dialogs, buttons (tg.py methods)
class LoginClient:
    def __init__(self, needs_password=False, bad_code=False):
        self.needs_password, self.bad_code, self.calls, self._authorized = needs_password, bad_code, [], False

    def is_connected(self):
        return True

    async def send_code_request(self, phone):
        self.calls.append(("send_code", phone))
        return pytypes.SimpleNamespace(phone_code_hash="HASH1")

    async def sign_in(self, phone=None, code=None, password=None, phone_code_hash=None):
        from telethon import errors
        self.calls.append(("sign_in", phone, code, password, phone_code_hash))
        if self.bad_code and code:
            raise errors.PhoneCodeInvalidError(None)
        if self.needs_password and password is None:
            raise errors.SessionPasswordNeededError(None)
        self._authorized = True

    async def is_user_authorized(self):
        return self._authorized

    async def get_me(self):
        return pytypes.SimpleNamespace(id=1, first_name="Faith", last_name=None, username="faith", phone="447000000000",
                                       title=None)

    async def get_dialogs(self, limit=None):
        return []


@pytest.fixture
def fresh_tg(monkeypatch):
    monkeypatch.setattr(tg, "_phone", None)
    monkeypatch.setattr(tg, "_code_hash", None)
    monkeypatch.setattr(tg, "authorized", False)
    monkeypatch.setattr(tg, "me", None)


async def test_login_with_code(fresh_tg, monkeypatch):
    c = LoginClient()
    monkeypatch.setattr(tg, "client", c)
    await tg.send_code("+447000000000")
    assert tg.status()["awaiting_code"] is True
    assert await tg.sign_in("12345") == {"ok": True}
    assert c.calls[1] == ("sign_in", "+447000000000", "12345", None, "HASH1")
    assert tg.authorized and tg.me["username"] == "faith" and tg.status()["awaiting_code"] is False


async def test_login_with_two_step_password(fresh_tg, monkeypatch):
    c = LoginClient(needs_password=True)
    monkeypatch.setattr(tg, "client", c)
    await tg.send_code("+447000000000")
    assert await tg.sign_in("12345") == {"need_password": True}
    assert not tg.authorized and tg.status()["awaiting_code"] is True  # still mid-login
    assert await tg.sign_in(password="hunter2") == {"ok": True}
    assert c.calls[-1][:4] == ("sign_in", None, None, "hunter2") and tg.authorized


async def test_wrong_code_keeps_login_open_for_another_try(fresh_tg, monkeypatch):
    from telethon import errors
    monkeypatch.setattr(tg, "client", LoginClient(bad_code=True))
    await tg.send_code("+447000000000")
    with pytest.raises(errors.PhoneCodeInvalidError):
        await tg.sign_in("00000")
    assert tg.status()["awaiting_code"] is True


def test_login_endpoints_report_errors_as_400(client, monkeypatch, fresh_tg):
    monkeypatch.setattr(tg, "client", LoginClient(bad_code=True))
    assert client.post("/api/tg/send-code", json={"phone": " +447000000000 "}, headers=H).status_code == 200
    r = client.post("/api/tg/sign-in", json={"code": " 000 "}, headers=H)
    assert r.status_code == 400 and r.json()["error"]


class DialogClient:
    def __init__(self, dialogs):
        self.dialogs, self.calls = dialogs, 0

    def iter_dialogs(self, limit=None):
        self.calls += 1

        async def gen():
            for d in self.dialogs:
                yield d
        return gen()


def _dialog(i, name, ent, channel=False, group=False, text="", unread=0):
    last = FakeMsg(1, text=text) if text else None
    if last:
        last.file = None
    return pytypes.SimpleNamespace(id=i, name=name, entity=ent, unread_count=unread, is_channel=channel, is_group=group,
                                   message=last)


async def test_dialogs_classify_chats_and_cache(monkeypatch):
    dc = DialogClient([
        _dialog(1, "Movie Bot", pytypes.SimpleNamespace(bot=True), text="Send me a movie name", unread=2),
        _dialog(2, "Cinema Channel", pytypes.SimpleNamespace(bot=False), channel=True),
        _dialog(3, "Friends", pytypes.SimpleNamespace(bot=False), group=True),
        _dialog(4, "Alice", pytypes.SimpleNamespace(bot=False)),
    ])
    monkeypatch.setattr(tg, "client", dc)
    monkeypatch.setattr(tg, "_dialogs_cache", (0, []))
    out = await tg.dialogs()
    assert [(d["name"], d["kind"]) for d in out] == [("Movie Bot", "bot"), ("Cinema Channel", "channel"),
                                                     ("Friends", "group"), ("Alice", "user")]
    assert out[0]["unread"] == 2 and out[0]["last"] == "Send me a movie name"
    await tg.dialogs()
    assert dc.calls == 1                      # cached for a few seconds
    await tg.dialogs(force=True)
    assert dc.calls == 2


async def test_click_returns_the_bots_answer(monkeypatch):
    pressed = []

    class Msg:
        async def click(self, row, col):
            pressed.append((row, col))
            return pytypes.SimpleNamespace(message="Searching...")

    class C:
        async def get_messages(self, chat, ids=None):
            return Msg() if ids == 5 else None
    monkeypatch.setattr(tg, "client", C())
    assert await tg.click(-100, 5, 1, 2) == "Searching..." and pressed == [(1, 2)]
    with pytest.raises(ValueError):
        await tg.click(-100, 6, 0, 0)
