"""Download queue: pulls files from Telegram or the web, sorts them by language and moves them onto the NAS."""
from __future__ import annotations

import asyncio
import errno
import logging
import os
import posixpath
import re
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import config, db, sorter, storage, web
from .tg import CHUNK, tg

log = logging.getLogger("downloader")

# OS errors that retrying will not fix
_PERMANENT_ERRNO = {errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EPERM, errno.EROFS, errno.ENAMETOOLONG}
_SPACE_MARGIN = 256 * 1024 * 1024
_ORPHAN = re.compile(r"^(\d+)[._]")


def _fmt(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def _copy_error(e: Exception) -> str:
    from telethon import errors as E

    if isinstance(e, E.ChatForwardsRestrictedError):
        return "this chat doesn't allow forwarding"
    if isinstance(e, (E.ChatWriteForbiddenError, E.ChatAdminRequiredError, E.ChannelPrivateError)):
        return "you can't post in the Downloads chat (check it still exists and you're a member)"
    if isinstance(e, ValueError):
        return "the Downloads chat in Settings can't be found"
    return str(e)[:150] or type(e).__name__


class Downloader:
    def __init__(self) -> None:
        self.tasks: dict[int, asyncio.Task] = {}
        self.progress: dict[int, tuple[int, int, float]] = {}  # id -> (done, total, bytes/sec)
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task | None = None
        self._stopping = False

    async def start(self) -> None:
        self._stopping = False
        # anything that was mid-flight when we stopped goes back in the queue (partial files are kept and resumed)
        db.x("UPDATE downloads SET status='queued', note=NULL WHERE status IN ('downloading','processing')")
        self._sweep_orphans()
        tg.on_auto_file = self._auto
        self._loop_task = asyncio.create_task(self._dispatch())

    async def stop(self) -> None:
        self._stopping = True  # lets running tasks leave their rows (and partial files) alone
        if self._loop_task:
            self._loop_task.cancel()
        tasks = list(self.tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=15)

    # ---------- queue ops ----------
    async def enqueue_telegram(self, msg: dict, chat_title: str | None, override: str | None = None,
                               auto: bool = False) -> dict:
        """Queue a Telegram file. If a Downloads chat is set in Settings, the message is forwarded there
        first and downloaded from that copy, so it survives a bot deleting its message."""
        existing = db.find_for_message(msg["chat_id"], msg["id"])
        if existing and (self._still_valid(existing) or existing["status"] in ("failed", "cancelled")):
            return self.enqueue(msg, chat_title, override, auto)  # nothing new to forward
        extra: dict = {}
        if db.get_settings().get("copy_to"):
            try:
                copy, label = await tg.keep_copy(msg["chat_id"], msg["id"])
                if copy is not None:
                    extra = {"orig_chat_id": msg["chat_id"], "orig_msg_id": msg["id"], "copy_status": f"Copy kept in {label}"}
                    msg = {**msg, "chat_id": copy.chat_id, "id": copy.id}
                else:
                    extra = {"copy_status": f"Already in {label}"}
            except Exception as e:
                reason = _copy_error(e)
                log.warning("Couldn't forward %s/%s: %s", msg["chat_id"], msg["id"], reason)
                extra = {"copy_status": f"No copy kept: {reason}"}
        return self.enqueue(msg, chat_title, override, auto, extra)

    def enqueue(self, msg: dict, chat_title: str | None, override: str | None = None, auto: bool = False,
                extra: dict | None = None) -> dict:
        existing = db.find_for_message(msg["chat_id"], msg["id"])
        if existing and self._still_valid(existing):
            return existing
        if existing and existing["status"] in ("failed", "cancelled"):
            self.retry(existing["id"], override)
            return db.get_download(existing["id"])
        media = msg["media"] or {}
        dl_id = db.add_download(
            source="telegram", chat_id=msg["chat_id"], msg_id=msg["id"], chat_title=chat_title,
            file_name=media.get("name"), caption=msg.get("text") or None, size=media.get("size") or 0,
            is_video=1 if media.get("video") else 0, language_override=override or None, auto=1 if auto else 0,
            **(extra or {}),
        )
        self._wake.set()
        return db.get_download(dl_id)

    def enqueue_url(self, url: str, override: str | None = None) -> dict:
        url = web.clean_url(url)
        existing = db.find_for_url(url)
        if existing and self._still_valid(existing):
            return existing
        if existing and existing["status"] in ("failed", "cancelled"):
            self.retry(existing["id"], override)
            return db.get_download(existing["id"])
        dl_id = db.add_download(source="url", url=url, chat_id=0, msg_id=0,
                                chat_title=urlparse(url).hostname or "web", language_override=override or None)
        self._wake.set()
        return db.get_download(dl_id)

    @staticmethod
    def _still_valid(row: dict) -> bool:
        """An earlier request for the same thing blocks a new one only while it is running, or finished
        and its file is still on the NAS (so a deleted movie can be fetched again)."""
        if row["status"] in db.ACTIVE:
            return True
        if row["status"] != "done" or not row["dest_path"]:
            return False
        st = storage.current()
        rel = st.rel_of(row["dest_path"])
        if rel is None:  # saved to a storage location that is no longer configured
            return Path(row["dest_path"]).exists()
        try:
            return st.exists(rel)
        except Exception:  # NAS unreachable right now: don't start a duplicate download
            return True

    async def _auto(self, msg: dict, chat_title: str) -> None:
        dl = await self.enqueue_telegram(msg, chat_title, auto=True)
        log.info("Auto-queued %s from %s (#%s)", msg["media"]["name"], chat_title, dl["id"])

    def cancel(self, dl_id: int) -> None:
        row = db.get_download(dl_id)
        if not row or row["status"] not in ("queued", "downloading"):
            return  # finished/failed rows are left alone; a file already being moved into place can't be stopped
        db.update_download(dl_id, status="cancelled", note=None)
        t = self.tasks.get(dl_id)
        if t:
            t.cancel()
        else:
            self._remove_partials(dl_id)

    def retry(self, dl_id: int, override: str | None = None) -> None:
        row = db.get_download(dl_id)
        if not row or row["status"] not in ("failed", "cancelled"):
            return
        part = self._part_path(dl_id)
        f = {"status": "queued", "error": None, "note": None, "done_bytes": part.stat().st_size if part.exists() else 0}
        if override is not None:
            f["language_override"] = override or None
        db.update_download(dl_id, **f)
        self._wake.set()

    def remove(self, dl_id: int) -> None:
        """Forget a download. The saved movie on the NAS is not touched."""
        t = self.tasks.get(dl_id)
        db.x("DELETE FROM downloads WHERE id=?", (dl_id,))
        if t:
            t.cancel()
        else:
            self._remove_partials(dl_id)

    def clear_finished(self) -> None:
        for r in db.q("SELECT id FROM downloads WHERE status IN ('done','cancelled')"):
            self._remove_partials(r["id"])
        db.x("DELETE FROM downloads WHERE status IN ('done','cancelled')")

    def resort(self, dl_id: int, language: str) -> dict:
        """Move an already-saved movie into a different language folder."""
        row = db.get_download(dl_id)
        if not row or row["status"] != "done" or not row["dest_path"]:
            raise ValueError("Only finished downloads can be moved")
        if not row["is_video"]:
            raise ValueError("Only movies are sorted by language")
        st = storage.current()
        src = st.rel_of(row["dest_path"])
        if src is None:
            raise ValueError("This movie was saved to a different NAS location than the one in Settings now")
        try:
            there = st.exists(src)
        except storage.StorageError as e:
            raise ValueError(str(e))
        except Exception as e:
            raise ValueError(f"Can't reach the NAS: {storage.friendly(e, getattr(st, 'cfg', {}))}")
        if not there:
            raise ValueError("File is no longer at its saved location")
        info = {"title": row["title"], "year": row["year"], "language": language}
        wanted = sorter.build_dest(info, posixpath.splitext(src)[1], db.get_settings())
        wanted = wanted.relative_to(config.MEDIA_ROOT).as_posix()
        dest = src if wanted == src else st.move(src, wanted)
        if dest != src:
            st.cleanup_empty(storage.parent(src))
        db.update_download(dl_id, language=language, language_source="set manually",
                           language_override=language, dest_path=st.display(dest))
        return db.get_download(dl_id)

    def view(self, row: dict) -> dict:
        p = self.progress.get(row["id"])
        if p and row["status"] == "downloading":
            row = {**row, "done_bytes": p[0], "size": p[1] or row["size"], "speed": p[2]}
        return row

    # ---------- files ----------
    @staticmethod
    def _part_path(dl_id: int) -> Path:
        return config.INCOMING_DIR / f"{dl_id}.part"

    @staticmethod
    def _site_dir(dl_id: int) -> Path:
        return config.INCOMING_DIR / f"{dl_id}.d"

    def _remove_partials(self, dl_id: int) -> None:
        self._part_path(dl_id).unlink(missing_ok=True)
        shutil.rmtree(self._site_dir(dl_id), ignore_errors=True)

    def _sweep_orphans(self) -> None:
        """Delete staging files that belong to downloads that no longer exist or finished."""
        live = {r["id"] for r in db.q("SELECT id FROM downloads WHERE status IN ('queued','failed')")}
        try:
            entries = list(config.INCOMING_DIR.iterdir())
        except OSError:
            return
        for p in entries:
            m = _ORPHAN.match(p.name)  # only touch names we created ("12.part", "12.d", legacy "12_name.mkv.part")
            if m and int(m.group(1)) not in live and (p.name.endswith((".part", ".d"))):
                log.info("Removing leftover staging file %s", p)
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)

    @staticmethod
    def _check_space(needed: int) -> None:
        """Fail early, with a clear message, instead of after hours of downloading.
        Blocking (it may ask the NAS), so call it with asyncio.to_thread."""
        if needed <= 0:
            return
        st = storage.current()
        places = [(config.INCOMING_DIR, None)]
        if st.kind == "local":
            places.append((config.MEDIA_ROOT, None))
        else:
            try:
                places.append((st.root_display(), st.free()))
            except Exception:
                pass  # NAS unreachable now: the copy at the end will say so
        checked = set()
        for d, free in places:
            if free is None:
                try:
                    dev = os.stat(d).st_dev
                    if dev in checked:
                        continue
                    checked.add(dev)
                    free = shutil.disk_usage(d).free
                except OSError:
                    continue
            if free < needed + _SPACE_MARGIN:
                raise web.DownloadError(f"Not enough free space in {d}: need {_fmt(needed)}, have {_fmt(free)}")

    # ---------- workers ----------
    async def _dispatch(self) -> None:
        while True:
            self._wake.clear()  # clear first so a wake-up that arrives while we work is not lost
            try:
                limit = max(1, int(db.get_settings().get("concurrency") or 1))
                free = limit - len(self.tasks)
                if free > 0:
                    # Telegram items wait in the queue (instead of burning retries) until the account is connected
                    skip = "" if tg.authorized else "AND source != 'telegram' "
                    rows = db.q(f"SELECT id FROM downloads WHERE status='queued' {skip}ORDER BY id LIMIT ?", (free,))
                    for r in rows:
                        if r["id"] not in self.tasks:
                            db.update_download(r["id"], status="downloading")
                            self.tasks[r["id"]] = asyncio.create_task(self._run(r["id"]))
            except Exception:
                log.exception("dispatcher error")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass

    def _progress_cb(self, dl_id: int, offset: int):
        started, last = time.time(), [0.0]

        def cb(done: int, total: int, speed: float | None = None) -> None:
            now = time.time()
            if speed is None:
                speed = (done - offset) / max(now - started, 0.001)
            self.progress[dl_id] = (done, total, max(speed, 0.0))
            if now - last[0] > 5:  # persist occasionally so a restart shows something sensible
                last[0] = now
                db.update_download(dl_id, done_bytes=done, size=total or 0)
        return cb

    @staticmethod
    def _copy_cb(dl_id: int):
        """Shows "Copying to NAS... 40%" while a finished download is sent to an SMB share."""
        last = [0.0]

        def cb(done: int, total: int) -> None:
            now = time.time()
            if now - last[0] > 2 or done == total:
                last[0] = now
                pct = int(100 * done / total) if total else 100
                db.update_download(dl_id, note=f"Copying to NAS... {pct}% ({_fmt(done)} of {_fmt(total)})")
        return cb

    @staticmethod
    def _retry_delay(e: BaseException, attempt: int) -> float | None:
        """Seconds to wait before another attempt, or None when retrying is pointless."""
        from telethon import errors

        if isinstance(e, errors.FloodWaitError):
            return min(e.seconds + 1, 900)
        if isinstance(e, web.DownloadError):
            return min(config.RETRY_BASE_SECONDS * 2 ** (attempt - 1), 120) if e.retryable else None
        if isinstance(e, OSError) and e.errno in _PERMANENT_ERRNO:
            return None
        if isinstance(e, (OSError, EOFError, asyncio.TimeoutError, httpx.TransportError,  # ConnectionError is an OSError
                          errors.ServerError, errors.TimedOutError)):
            return min(config.RETRY_BASE_SECONDS * 2 ** (attempt - 1), 120)
        return None

    @staticmethod
    async def _wait_for_telegram(dl_id: int) -> None:
        """If the connection dropped mid-download, wait for Telethon to reconnect rather than burning retries."""
        deadline = time.time() + config.TG_WAIT_SECONDS
        if not tg.authorized:
            db.update_download(dl_id, note="Waiting for Telegram to reconnect...")
        while not tg.authorized:
            if time.time() > deadline:
                raise web.DownloadError("Telegram is not connected")
            await asyncio.sleep(0.5)
        db.update_download(dl_id, note=None)

    async def _fetch_telegram(self, row: dict) -> dict:
        await self._wait_for_telegram(row["id"])
        dl_id = row["id"]
        msg = await tg.client.get_messages(row["chat_id"], ids=row["msg_id"])
        if not msg or not msg.file:
            raise web.DownloadError("Message or file no longer exists in Telegram")
        name = row["file_name"] or f"file_{row['msg_id']}"
        ext = Path(name).suffix or (msg.file.ext or "")
        part = self._part_path(dl_id)
        size = msg.file.size or row["size"] or 0
        have = part.stat().st_size if part.exists() else 0
        await asyncio.to_thread(self._check_space, size - have)
        await tg.download_file(msg, part, self._progress_cb(dl_id, have - have % CHUNK), size)
        return {"path": part, "name": name, "ext": ext, "caption": row["caption"], "hint": None, "year": None,
                "title": None, "is_video": bool(row["is_video"])}

    async def _fetch_url(self, row: dict) -> dict:
        dl_id, url = row["id"], row["url"]
        info = await web.probe(url)
        if info["kind"] == "file":
            name = row["file_name"] or info["name"]
            ext = Path(name).suffix
            part = self._part_path(dl_id)
            have = part.stat().st_size if part.exists() else 0
            await asyncio.to_thread(self._check_space, (info["size"] or 0) - have)
            db.update_download(dl_id, file_name=name, size=info["size"] or 0, is_video=1 if info["video"] else 0)
            await web.download_file(info["url"], part, self._progress_cb(dl_id, have), info["size"])
            return {"path": part, "name": name, "ext": ext, "caption": None, "hint": None, "year": None,
                    "title": None, "is_video": bool(info["video"])}
        # a web page / streaming site: let yt-dlp work it out
        outdir = self._site_dir(dl_id)
        cancel = threading.Event()
        fut = asyncio.get_running_loop().run_in_executor(
            None, web.ytdlp_download, url, outdir, self._progress_cb(dl_id, 0), cancel)
        try:
            res = await asyncio.shield(fut)
        except asyncio.CancelledError:
            cancel.set()  # the worker thread stops at its next progress tick
            await asyncio.gather(fut, return_exceptions=True)
            raise
        path: Path = res["path"]
        name = f"{res['title']}{path.suffix}"
        db.update_download(dl_id, file_name=name)
        return {"path": path, "name": name, "ext": path.suffix, "caption": res["caption"], "hint": res["language"],
                "year": res["year"], "title": res["title"], "is_video": True}

    async def _run(self, dl_id: int) -> None:
        finished = False
        try:
            row = db.get_download(dl_id)
            if not row:
                return  # removed while queued
            res = None
            for attempt in range(1, config.MAX_ATTEMPTS + 1):
                try:
                    res = await (self._fetch_url(row) if row["source"] == "url" else self._fetch_telegram(row))
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    delay = self._retry_delay(e, attempt)
                    if delay is None or attempt >= config.MAX_ATTEMPTS:
                        raise
                    note = f"{str(e)[:150] or type(e).__name__} - retrying in {int(delay)}s ({attempt}/{config.MAX_ATTEMPTS - 1})"
                    log.warning("download #%s: %s", dl_id, note)
                    db.update_download(dl_id, note=note)
                    self.progress.pop(dl_id, None)
                    await asyncio.sleep(delay)
                    db.update_download(dl_id, note=None)
                    row = db.get_download(dl_id)
                    if not row:
                        return
            path: Path = res["path"]
            if not path.exists():
                raise web.DownloadError("Download finished but no file was written")

            size = path.stat().st_size
            db.update_download(dl_id, status="processing", done_bytes=size, size=size, note=None)
            self.progress.pop(dl_id, None)
            settings = db.get_settings()
            name, ext = res["name"], res["ext"]

            if res["is_video"]:
                info = await asyncio.to_thread(sorter.analyse, path, name, res["caption"], settings,
                                               row["language_override"], res["hint"])
                if res["year"] and not info["year"]:
                    info["year"] = res["year"]
                dest = sorter.build_dest(info, ext, settings)
            else:
                info = {"title": Path(name).stem, "year": None, "language": None, "language_source": ""}
                stem = sorter.safe(Path(name).stem, max_bytes=200 - len(ext.encode()))
                dest = config.MEDIA_ROOT / sorter.safe(settings.get("other_folder") or "_Other files") / (stem + ext)

            st = storage.current()
            rel = dest.relative_to(config.MEDIA_ROOT).as_posix()
            final = st.display(await asyncio.to_thread(st.put, path, rel, self._copy_cb(dl_id)))
            finished = True
            db.update_download(dl_id, status="done", dest_path=final, title=info["title"], year=info["year"],
                               language=info["language"], language_source=info["language_source"], error=None,
                               note=None)
            log.info("Saved #%s to %s (%s via %s)", dl_id, final, info["language"], info["language_source"])
        except asyncio.CancelledError:
            if not self._stopping and not finished:  # user cancelled or removed it: drop the partial file
                db.update_download(dl_id, status="cancelled")
                self._remove_partials(dl_id)
            raise
        except Exception as e:
            log.exception("download #%s failed", dl_id)
            db.update_download(dl_id, status="failed", error=str(e)[:500] or type(e).__name__, note=None)
        finally:
            self.tasks.pop(dl_id, None)
            self.progress.pop(dl_id, None)
            if finished:  # staging leftovers (e.g. the yt-dlp work folder) are no longer needed
                self._remove_partials(dl_id)
            self._wake.set()


downloader = Downloader()
