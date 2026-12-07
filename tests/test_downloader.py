"""End-to-end through the real queue: DB row -> worker -> download -> language sort -> NAS."""
import asyncio
import shutil
import types

import pytest
from telethon import errors

from app import config, db, sorter, web
from app.downloader import Downloader
from app.tg import CHUNK, tg
from tests.conftest import wait_for

MOVIE = bytes(range(256)) * 8192  # 2 MiB


def nas_files():
    return sorted(str(p.relative_to(config.MEDIA_ROOT)) for p in config.MEDIA_ROOT.rglob("*") if p.is_file())


# ============================================================ web links
async def test_direct_link_lands_in_language_folder(dl, web_server):
    web_server.put("Kumbalangi.Nights.2019.Malayalam.1080p.mkv", MOVIE)
    row = dl.enqueue_url(f"{web_server.base}/files/Kumbalangi.Nights.2019.Malayalam.1080p.mkv")
    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    assert nas_files() == ["Malayalam/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv"]
    assert (config.MEDIA_ROOT / nas_files()[0]).read_bytes() == MOVIE
    assert (done["language"], done["language_source"], done["title"], done["year"]) == \
        ("Malayalam", "filename/caption", "Kumbalangi Nights", 2019)
    assert done["source"] == "url" and done["size"] == len(MOVIE)
    assert not list(config.INCOMING_DIR.iterdir())  # staging area is empty again


async def test_link_with_language_override(dl, web_server):
    web_server.put("premam.2020.mkv", MOVIE)
    row = dl.enqueue_url(f"{web_server.base}/files/premam.2020.mkv", "Telugu")
    await wait_for(row["id"], "done")
    assert nas_files() == ["Telugu/Premam (2020)/Premam (2020).mkv"]


async def test_unknown_language_goes_to_unsorted(dl, web_server):
    web_server.put("some.film.2018.mkv", MOVIE)
    row = dl.enqueue_url(f"{web_server.base}/files/some.film.2018.mkv")
    await wait_for(row["id"], "done")
    assert nas_files() == ["Unsorted/Some Film (2018)/Some Film (2018).mkv"]


async def test_audio_track_language_after_download(dl, web_server, sample_video):
    web_server.put("Mystery.Movie.2021.mkv", sample_video.read_bytes())
    row = dl.enqueue_url(f"{web_server.base}/files/Mystery.Movie.2021.mkv")
    done = await wait_for(row["id"], "done")
    assert (done["language"], done["language_source"]) == ("Malayalam", "audio track")
    assert nas_files() == ["Malayalam/Mystery Movie (2021)/Mystery Movie (2021).mkv"]


async def test_non_video_file_goes_to_other_folder(dl, web_server):
    web_server.put("subtitles.zip", b"PK" + b"x" * 5000)
    row = dl.enqueue_url(f"{web_server.base}/files/subtitles.zip")
    done = await wait_for(row["id"], "done")
    assert nas_files() == ["_Other files/subtitles.zip"] and done["is_video"] == 0


async def test_same_movie_twice_keeps_both_files(dl, web_server):
    web_server.put("Vikram.2022.Tamil.mkv", MOVIE)
    a = dl.enqueue_url(f"{web_server.base}/files/Vikram.2022.Tamil.mkv")
    await wait_for(a["id"], "done")
    for p in config.MEDIA_ROOT.rglob("*.mkv"):  # user deletes it from the NAS ...
        p.unlink()
    b = dl.enqueue_url(f"{web_server.base}/files/Vikram.2022.Tamil.mkv")  # ... so asking again re-downloads
    assert b["id"] != a["id"]
    await wait_for(b["id"], "done")
    assert len(nas_files()) == 1


async def test_asking_again_while_file_exists_does_not_download_twice(dl, web_server):
    web_server.put("Vikram.2022.Tamil.mkv", MOVIE)
    url = f"{web_server.base}/files/Vikram.2022.Tamil.mkv"
    a = dl.enqueue_url(url)
    await wait_for(a["id"], "done")
    assert dl.enqueue_url(url)["id"] == a["id"]


async def test_transient_error_is_retried_and_resumes(dl, web_server):
    web_server.put("Flaky.Film.2019.Hindi.mkv", MOVIE)
    row = dl.enqueue_url(f"{web_server.base}/flaky2/Flaky.Film.2019.Hindi.mkv")
    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    assert (config.MEDIA_ROOT / "Hindi/Flaky Film (2019)/Flaky Film (2019).mkv").read_bytes() == MOVIE
    # the second request carried a Range header, i.e. it resumed instead of starting over
    assert any(r.startswith("bytes=") and int(r[6:-1]) > 0 for _, r in web_server.requests)


async def test_permanent_error_fails_fast_with_a_readable_message(dl, web_server):
    row = dl.enqueue_url(f"{web_server.base}/missing")
    done = await wait_for(row["id"], "failed")
    assert "404" in done["error"]
    assert len([1 for p, _ in web_server.requests if p == "/missing"]) <= 2  # not retried 4 times


async def test_server_down_exhausts_retries_then_fails(dl, monkeypatch):
    monkeypatch.setattr(config, "MAX_ATTEMPTS", 3)
    row = dl.enqueue_url("http://127.0.0.1:1/movie.mkv")
    done = await wait_for(row["id"], "failed")
    assert "127.0.0.1" in done["error"] and done["note"] is None


async def test_failed_download_can_be_retried(dl, web_server):
    row = dl.enqueue_url(f"{web_server.base}/files/late.2020.mkv")
    await wait_for(row["id"], "failed")
    web_server.put("late.2020.mkv", MOVIE)  # the file appears later
    dl.retry(row["id"])
    await wait_for(row["id"], "done")
    # asking for the same link again after a failure reuses the row rather than piling up duplicates
    assert len(db.list_downloads()) == 1


async def test_retry_ignored_unless_failed_or_cancelled(dl, web_server):
    web_server.put("a.2020.mkv", MOVIE)
    row = dl.enqueue_url(f"{web_server.base}/files/a.2020.mkv")
    await wait_for(row["id"], "done")
    dl.retry(row["id"])
    assert db.get_download(row["id"])["status"] == "done"


async def test_cancel_running_download_removes_partial_file(dl, web_server):
    web_server.put("Slow.Film.2020.mkv", MOVIE * 4)
    row = dl.enqueue_url(f"{web_server.base}/slow/Slow.Film.2020.mkv")
    await wait_for(row["id"], "downloading")
    await asyncio.sleep(0.3)
    assert any(config.INCOMING_DIR.glob("*.part"))
    dl.cancel(row["id"])
    await wait_for(row["id"], "cancelled")
    for _ in range(100):
        if not dl.tasks:
            break
        await asyncio.sleep(0.05)
    assert not list(config.INCOMING_DIR.iterdir()) and nas_files() == []


async def test_cancel_queued_download(web_server, monkeypatch):
    d = Downloader()  # not started: nothing is dispatched
    row = d.enqueue_url(f"{web_server.base}/files/x.mkv")
    d.cancel(row["id"])
    assert db.get_download(row["id"])["status"] == "cancelled"


async def test_remove_active_download_cleans_up(dl, web_server):
    web_server.put("Slow.Film.2020.mkv", MOVIE * 4)
    row = dl.enqueue_url(f"{web_server.base}/slow/Slow.Film.2020.mkv")
    await wait_for(row["id"], "downloading")
    await asyncio.sleep(0.3)
    dl.remove(row["id"])
    for _ in range(100):
        if not dl.tasks:
            break
        await asyncio.sleep(0.05)
    assert db.get_download(row["id"]) is None
    assert not list(config.INCOMING_DIR.iterdir())


async def test_concurrency_limit_is_respected(dl, web_server):
    db.set_settings({"concurrency": 1})
    web_server.put("Slow.A.2020.mkv", MOVIE * 3)
    web_server.put("Slow.B.2020.mkv", MOVIE * 3)
    a = dl.enqueue_url(f"{web_server.base}/slow/Slow.A.2020.mkv")
    b = dl.enqueue_url(f"{web_server.base}/slow/Slow.B.2020.mkv")
    await wait_for(a["id"], "downloading")
    await asyncio.sleep(0.4)
    assert db.get_download(b["id"])["status"] == "queued"
    await wait_for(b["id"], "done", timeout=60)
    assert db.get_download(a["id"])["status"] == "done"


# ============================================================ survives a restart
async def test_restart_resumes_partial_download(web_server):
    web_server.put("Big.Movie.2020.Tamil.mkv", MOVIE * 4)
    url = f"{web_server.base}/slow/Big.Movie.2020.Tamil.mkv"

    first = Downloader()
    await first.start()
    row = first.enqueue_url(url)
    await wait_for(row["id"], "downloading")
    await asyncio.sleep(0.5)
    await first.stop()  # container restart / docker compose down

    left = db.get_download(row["id"])
    assert left["status"] == "downloading"  # not 'cancelled': it must be picked up again
    partial = (config.INCOMING_DIR / f"{row['id']}.part").stat().st_size
    assert 0 < partial < len(MOVIE) * 4

    second = Downloader()
    await second.start()
    try:
        assert db.get_download(row["id"])["status"] in ("queued", "downloading")
        await wait_for(row["id"], "done", timeout=60)
    finally:
        await second.stop()
    assert (config.MEDIA_ROOT / "Tamil/Big Movie (2020)/Big Movie (2020).mkv").read_bytes() == MOVIE * 4
    assert any(r.startswith("bytes=") and int(r[6:-1]) > 0 for p, r in web_server.requests if p.startswith("/slow"))


async def test_start_requeues_interrupted_rows_and_sweeps_orphans(monkeypatch):
    a = db.add_download(chat_id=1, msg_id=1, status="downloading")
    b = db.add_download(chat_id=1, msg_id=2, status="processing")
    c = db.add_download(chat_id=1, msg_id=3, status="done")
    keep = config.INCOMING_DIR / f"{a}.part"
    orphan = config.INCOMING_DIR / f"{c}.part"
    legacy = config.INCOMING_DIR / "77_Old.Name.mkv.part"
    folder = config.INCOMING_DIR / "78.d"
    stranger = config.INCOMING_DIR / "notes.txt"  # not ours: must never be touched
    for f in (keep, orphan, legacy, stranger):
        f.write_bytes(b"x")
    folder.mkdir()
    (folder / "v.mkv").write_bytes(b"x")

    d = Downloader()
    monkeypatch.setattr(d, "_dispatch", lambda: asyncio.sleep(0))  # look at the state right after start()
    await d.start()
    await d.stop()
    assert db.get_download(a)["status"] == "queued" and db.get_download(b)["status"] == "queued"
    assert db.get_download(c)["status"] == "done"
    assert keep.exists() and stranger.exists()
    assert not orphan.exists() and not legacy.exists() and not folder.exists()


# ============================================================ resort (move between language folders)
def _done_row(language="Tamil"):
    info = {"title": "Vikram", "year": 2022, "language": language}
    dest = sorter.build_dest(info, ".mkv", {})
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"movie")
    return db.add_download(chat_id=1, msg_id=1, status="done", dest_path=str(dest), title="Vikram", year=2022,
                           language=language, is_video=1), dest


def test_resort_moves_and_cleans_up_empty_folders():
    i, old = _done_row("Tamil")
    row = Downloader().resort(i, "Hindi")
    new = config.MEDIA_ROOT / "Hindi/Vikram (2022)/Vikram (2022).mkv"
    assert new.read_bytes() == b"movie" and row["dest_path"] == str(new) and row["language"] == "Hindi"
    assert not (config.MEDIA_ROOT / "Tamil").exists()


def test_resort_to_same_language_is_a_noop_not_a_duplicate(monkeypatch):
    i, old = _done_row("Tamil")
    inode = old.stat().st_ino
    monkeypatch.setattr(sorter, "move_into_place", lambda *a: pytest.fail("nothing should be moved"))
    row = Downloader().resort(i, "Tamil")
    assert row["dest_path"] == str(old) and nas_files() == ["Tamil/Vikram (2022)/Vikram (2022).mkv"]
    assert old.stat().st_ino == inode
    # the original code moved it to "Vikram (2022) (1).mkv" here


def test_resort_errors():
    d = Downloader()
    with pytest.raises(ValueError):
        d.resort(999, "Tamil")
    q = db.add_download(chat_id=1, msg_id=2, status="queued")
    with pytest.raises(ValueError):
        d.resort(q, "Tamil")
    i, old = _done_row()
    old.unlink()
    with pytest.raises(ValueError, match="no longer"):
        d.resort(i, "Hindi")
    j = db.add_download(chat_id=1, msg_id=3, status="done", dest_path="/x/y.pdf", is_video=0)
    with pytest.raises(ValueError, match="movies"):
        d.resort(j, "Hindi")


# ============================================================ safety nets
async def test_not_enough_disk_space_fails_before_downloading(dl, web_server, monkeypatch):
    web_server.put("Huge.2020.mkv", MOVIE)
    free = types.SimpleNamespace(total=10**12, used=10**12 - 1000, free=1000)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: free)
    row = dl.enqueue_url(f"{web_server.base}/files/Huge.2020.mkv")
    done = await wait_for(row["id"], "failed")
    assert "Not enough free space" in done["error"]
    assert not list(config.INCOMING_DIR.glob("*.part"))


def test_retry_delay_rules():
    d = Downloader
    assert d._retry_delay(errors.FloodWaitError(None, capture=30), 1) == 31
    assert d._retry_delay(errors.FloodWaitError(None, capture=99999), 1) == 900
    assert d._retry_delay(web.DownloadError("x", retryable=True), 1) is not None
    assert d._retry_delay(web.DownloadError("x", retryable=False), 1) is None
    assert d._retry_delay(ConnectionError("reset"), 1) is not None
    assert d._retry_delay(OSError(28, "No space left on device"), 1) is None
    assert d._retry_delay(PermissionError(13, "denied"), 1) is None
    assert d._retry_delay(KeyError("bug"), 1) is None  # programming errors are not retried


# ============================================================ yt-dlp (real, against a local page with a <video>)
async def test_site_page_downloaded_with_yt_dlp(dl, web_server, sample_video):
    web_server.put("movie.mp4", sample_video.read_bytes())
    row = dl.enqueue_url(f"{web_server.base}/page")
    done = await wait_for(row["id"], "done", "failed", timeout=90)
    assert done["status"] == "done", done["error"]
    files = nas_files()
    assert len(files) == 1 and files[0].startswith("Tamil/Embedded Movie (2021)/")  # from the page title
    assert (config.MEDIA_ROOT / files[0]).stat().st_size > 1000
    assert not list(config.INCOMING_DIR.iterdir())  # yt-dlp work folder removed


async def test_page_without_a_video_fails_clearly_and_is_not_retried(dl, web_server):
    row = dl.enqueue_url(f"{web_server.base}/novideo")
    done = await wait_for(row["id"], "failed", timeout=60)
    assert "Unsupported URL" in done["error"]
    assert len([1 for p, _ in web_server.requests if p == "/novideo"]) <= 3  # probe + yt-dlp, no retry loop


# ============================================================ Telegram (fake client: no network)
class FakeFile:
    def __init__(self, size, name="Kumbalangi.Nights.2019.Malayalam.mkv"):
        self.size, self.name, self.ext, self.mime_type = size, name, ".mkv", "video/x-matroska"


class FakeMessage:
    def __init__(self, data, name="Kumbalangi.Nights.2019.Malayalam.mkv"):
        self.id, self.chat_id, self.file, self.data = 7, -100123, FakeFile(len(data), name), data


class FakeClient:
    """Mimics the bits of Telethon the downloader uses. `break_after` simulates the connection dropping."""

    def __init__(self, msg, break_after=None):
        self.msg, self.break_after, self.offsets = msg, break_after, []

    async def get_messages(self, chat, ids=None):
        return self.msg

    async def iter_download(self, msg, offset=0, request_size=CHUNK, file_size=None):
        assert offset % request_size == 0, "Telegram rejects offsets that aren't a multiple of the request size"
        self.offsets.append(offset)
        sent = 0
        for i in range(offset, len(msg.data), request_size):
            if self.break_after is not None and sent >= self.break_after:
                self.break_after = None  # only the first attempt breaks
                raise ConnectionError("connection dropped")
            yield msg.data[i:i + request_size]
            sent += request_size


@pytest.fixture
def fake_tg(monkeypatch):
    def install(msg, **kw):
        c = FakeClient(msg, **kw)
        monkeypatch.setattr(tg, "client", c)
        monkeypatch.setattr(tg, "authorized", True)
        return c
    return install


def tg_msg_dict(m: FakeMessage, video=True):
    return {"id": m.id, "chat_id": m.chat_id, "text": "Kumbalangi Nights (2019) Malayalam",
            "media": {"name": m.file.name, "size": m.file.size, "video": video}}


async def test_telegram_download_end_to_end(dl, fake_tg):
    data = bytes(range(256)) * 14000  # ~3.4 MB, not a multiple of the chunk size
    m = FakeMessage(data)
    fake_tg(m)
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    assert nas_files() == ["Malayalam/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv"]
    assert (config.MEDIA_ROOT / nas_files()[0]).read_bytes() == data
    assert done["chat_title"] == "Movie Bot" and done["source"] == "telegram"


async def test_telegram_connection_drop_resumes_from_aligned_offset(dl, fake_tg):
    data = bytes(range(256)) * 14000
    m = FakeMessage(data)
    c = fake_tg(m, break_after=3 * CHUNK)
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    assert c.offsets == [0, 3 * CHUNK]  # second attempt continued, it did not start over
    assert (config.MEDIA_ROOT / nas_files()[0]).read_bytes() == data


async def test_telegram_resume_cuts_partial_file_back_to_chunk_boundary(tmp_path):
    data = bytes(range(256)) * 14000
    m = FakeMessage(data)
    c = FakeClient(m)
    tg.client = c
    try:
        part = tmp_path / "x.part"
        part.write_bytes(data[: 2 * CHUNK + 1234])  # a write that was cut off mid-chunk
        await tg.download_file(m, part, lambda d, t: None)
        assert c.offsets == [2 * CHUNK] and part.read_bytes() == data
        part.write_bytes(b"y" * (len(data) + 5))  # larger than the real file -> can't be ours, start over
        c.offsets.clear()
        await tg.download_file(m, part, lambda d, t: None)
        assert c.offsets == [0] and part.read_bytes() == data
    finally:
        tg.client = None


async def test_telegram_short_download_is_an_error(dl, fake_tg, monkeypatch):
    data = b"z" * (3 * CHUNK)
    m = FakeMessage(data)
    m.file.size = len(data) + 100  # Telegram says the file is bigger than what arrives
    monkeypatch.setattr(config, "MAX_ATTEMPTS", 2)
    fake_tg(m)
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    done = await wait_for(row["id"], "failed")
    assert "closed the connection early" in done["error"] and nas_files() == []


async def test_telegram_message_deleted(dl, fake_tg, monkeypatch):
    m = FakeMessage(b"x" * 10)
    c = fake_tg(m)
    c.msg = None
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    done = await wait_for(row["id"], "failed")
    assert "no longer exists" in done["error"]


async def test_telegram_items_wait_while_telegram_is_disconnected(dl, fake_tg, monkeypatch):
    m = FakeMessage(b"q" * (2 * CHUNK))
    fake_tg(m)
    monkeypatch.setattr(tg, "authorized", False)  # e.g. right after a restart, before Telegram has reconnected
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    web_row = dl.enqueue_url("http://127.0.0.1:1/x.mkv")  # web downloads are not held back
    await wait_for(web_row["id"], "failed")
    await asyncio.sleep(0.4)
    assert db.get_download(row["id"])["status"] == "queued"  # still waiting, no retries burned
    monkeypatch.setattr(tg, "authorized", True)
    await wait_for(row["id"], "done")


async def test_telegram_connection_lost_mid_download_waits_for_reconnect(dl, fake_tg, monkeypatch):
    m = FakeMessage(b"q" * (2 * CHUNK))
    fake_tg(m)
    monkeypatch.setattr(config, "MAX_ATTEMPTS", 2)  # reconnecting must not use up the retry budget
    calls = []
    real = tg.download_file

    async def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            monkeypatch.setattr(tg, "authorized", False)
            asyncio.get_running_loop().call_later(1.5, lambda: monkeypatch.setattr(tg, "authorized", True))
            raise ConnectionError("lost")
        return await real(*a, **k)

    monkeypatch.setattr(tg, "download_file", flaky)
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    done = await wait_for(row["id"], "done", "failed")
    assert done["status"] == "done", done["error"]
    assert len(calls) == 2


async def test_telegram_never_reconnecting_eventually_fails_with_a_clear_message(dl, fake_tg, monkeypatch):
    m = FakeMessage(b"q" * CHUNK)
    fake_tg(m)
    monkeypatch.setattr(config, "TG_WAIT_SECONDS", 1)
    monkeypatch.setattr(tg, "authorized", False)
    row = db.add_download(chat_id=m.chat_id, msg_id=m.id, status="downloading", file_name=m.file.name, size=CHUNK)
    dl.tasks[row] = asyncio.create_task(dl._run(row))  # started before Telegram dropped
    done = await wait_for(row, "failed")
    assert "Telegram is not connected" in done["error"]


async def test_telegram_failed_item_requested_again_reuses_row(dl, fake_tg):
    m = FakeMessage(b"x" * 10)
    c = fake_tg(m)
    c.msg = None
    row = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    await wait_for(row["id"], "failed")
    c.msg = FakeMessage(b"x" * (CHUNK + 5))
    again = dl.enqueue(tg_msg_dict(m), "Movie Bot")
    assert again["id"] == row["id"]
    await wait_for(row["id"], "done")


async def test_telegram_auto_download_hook(dl, fake_tg):
    m = FakeMessage(b"x" * (CHUNK + 1))
    fake_tg(m)
    await dl._auto(tg_msg_dict(m), "Movie Bot")
    rows = db.list_downloads()
    assert len(rows) == 1 and rows[0]["auto"] == 1
    await wait_for(rows[0]["id"], "done")
