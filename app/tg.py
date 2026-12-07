"""Telegram user-account client (Telethon). A user account is used rather than a bot
because the Bot API can only download files up to 20 MB, and movies are much bigger."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from pathlib import Path

from telethon import TelegramClient, events, utils
from telethon.errors import SessionPasswordNeededError
from telethon.tl import types

from . import config, db, sorter, vault

log = logging.getLogger("tg")

# Telegram only accepts download offsets that are a multiple of the request size, so partial
# files are cut back to a multiple of this before resuming.
CHUNK = 512 * 1024


class Telegram:
    def __init__(self) -> None:
        self.client: TelegramClient | None = None
        self.authorized = False
        self.me: dict | None = None
        self._phone: str | None = None
        self._code_hash: str | None = None
        self._dialogs_cache: tuple[float, list] = (0, [])
        self._thumbs: OrderedDict[tuple[int, int], bytes] = OrderedDict()
        self.on_auto_file = None  # set by downloader: async fn(message, chat_title)
        self.error: str | None = None
        self._task: asyncio.Task | None = None

    # ---------- API keys ----------
    @staticmethod
    def credentials() -> tuple[int, str, str]:
        """(api_id, api_hash, where from): keys saved in the dashboard win over TG_API_ID/TG_API_HASH in .env."""
        saved = vault.get("telegram_api")
        if saved and saved.get("api_id") and saved.get("api_hash_enc"):
            api_hash = vault.decrypt(saved["api_hash_enc"])
            if api_hash:
                return int(saved["api_id"]), api_hash, "dashboard"
        if config.TG_API_ID and config.TG_API_HASH:
            return config.TG_API_ID, config.TG_API_HASH, "env"
        return 0, "", ""

    @property
    def configured(self) -> bool:
        return bool(self.credentials()[0])

    # ---------- lifecycle ----------
    def launch(self) -> None:
        """Connect in the background, so the dashboard still loads if Telegram is unreachable."""
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = asyncio.create_task(self.start())

    async def restart(self) -> None:
        """Reconnect with the current API keys (after they were changed in the dashboard)."""
        await self.stop()
        self.client, self.authorized, self.me, self.error = None, False, None, None
        self._code_hash, self._dialogs_cache = None, (0, [])
        self.launch()

    async def start(self) -> None:
        api_id, api_hash, _ = self.credentials()
        if not api_id:
            saved = vault.get("telegram_api")
            if saved and saved.get("api_hash_enc"):
                self.error = "The saved API hash can't be read (SECRET_KEY changed). Enter it again in Settings"
            log.warning("No Telegram API ID/hash yet (set them in Settings); Telegram disabled")
            return
        self.client = TelegramClient(config.TG_SESSION, api_id, api_hash,
                                     device_model="Telegram NAS Dashboard", app_version="1.0")
        self.client.add_event_handler(self._on_new_message, events.NewMessage(incoming=True))
        # some bots edit a "searching..." message into one that carries the file
        self.client.add_event_handler(self._on_new_message, events.MessageEdited(incoming=True))
        delay = 5
        while True:
            try:
                self.error = None
                await asyncio.wait_for(self.client.connect(), timeout=30)
                await self._refresh_auth()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.error = f"Can't reach Telegram: {e or type(e).__name__}"
                log.warning("%s - retrying in %ss", self.error, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self.client:
            await self.client.disconnect()

    async def _refresh_auth(self) -> None:
        self.authorized = await self.client.is_user_authorized()
        if self.authorized:
            me = await self.client.get_me()
            self.me = {"id": me.id, "name": utils.get_display_name(me), "username": me.username,
                       "phone": me.phone}
            # warm the entity cache so chat ids resolve after restarts
            try:
                await self.client.get_dialogs(limit=200)
            except Exception as e:
                log.warning("get_dialogs failed: %s", e)
        else:
            self.me = None

    def status(self) -> dict:
        connected = bool(self.client and self.client.is_connected())
        api_id, _, source = self.credentials()
        return {"configured": bool(api_id), "api_id": api_id or None, "api_source": source,
                "connected": connected, "authorized": self.authorized,
                "me": self.me, "awaiting_code": bool(self._code_hash), "error": self.error}

    # ---------- login ----------
    async def send_code(self, phone: str) -> None:
        sent = await self.client.send_code_request(phone)
        self._phone, self._code_hash = phone, sent.phone_code_hash

    async def sign_in(self, code: str | None = None, password: str | None = None) -> dict:
        try:
            if password and not code:
                await self.client.sign_in(password=password)
            else:
                await self.client.sign_in(self._phone, code, phone_code_hash=self._code_hash)
        except SessionPasswordNeededError:
            return {"need_password": True}
        self._code_hash = None
        await self._refresh_auth()
        return {"ok": True}

    async def logout(self) -> None:
        if not self.client:
            return
        await self.client.log_out()
        self.authorized, self.me = False, None
        # log_out disconnects; reconnect so we can log in again
        await self.client.connect()

    # ---------- chats ----------
    async def dialogs(self, force: bool = False) -> list[dict]:
        ts, cached = self._dialogs_cache
        if not force and time.time() - ts < 15:
            return cached
        out = []
        async for d in self.client.iter_dialogs(limit=300):
            ent = d.entity
            last = d.message
            out.append({
                "id": d.id,
                "name": d.name or "(no name)",
                "unread": d.unread_count,
                "kind": "bot" if getattr(ent, "bot", False) else
                        "channel" if d.is_channel and not d.is_group else
                        "group" if d.is_group else "user",
                "last": ((last.message or (f"[file] {last.file.name or ''}" if last.file else "")) if last else "")[:80],
                "date": last.date.timestamp() if last and last.date else 0,
            })
        self._dialogs_cache = (time.time(), out)
        return out

    async def resolve(self, ref: str | int):
        if isinstance(ref, str) and ref.lstrip("-").isdigit():
            ref = int(ref)
        return await self.client.get_entity(ref)

    # ---------- messages ----------
    def serialize(self, m, chat_title: str | None = None) -> dict:
        f = m.file
        media = None
        if f and not isinstance(m.media, (types.MessageMediaWebPage, types.MessageMediaGeo, types.MessageMediaContact)):
            name = f.name or (f"video_{m.id}{f.ext or '.mp4'}" if m.video else f"file_{m.id}{f.ext or ''}")
            video = bool(m.video) or sorter.is_video(name, f.mime_type)
            media = {
                "name": name, "size": f.size or 0, "mime": f.mime_type, "video": video,
                "photo": bool(m.photo), "duration": getattr(f, "duration", None),
                "downloadable": bool(m.document or m.video),
                "has_thumb": bool(m.document and getattr(m.document, "thumbs", None)),
            }
        buttons = []
        if m.buttons:
            for r, row in enumerate(m.buttons):
                buttons.append([{"text": b.text, "row": r, "col": c, "url": getattr(b, "url", None)}
                                for c, b in enumerate(row)])
        sender = m.sender
        return {
            "id": m.id,
            "chat_id": m.chat_id,
            "chat_title": chat_title,
            "date": m.date.timestamp() if m.date else 0,
            "edit_date": m.edit_date.timestamp() if m.edit_date else 0,
            "out": m.out,
            "sender": utils.get_display_name(sender) if sender else "",
            "text": m.message or "",
            "media": media,
            "buttons": buttons,
        }

    async def messages(self, chat_id: int, limit: int = 40, before: int = 0) -> list[dict]:
        msgs = await self.client.get_messages(chat_id, limit=limit, offset_id=before)
        return [self.serialize(m) for m in reversed(msgs)]

    async def send(self, chat_ref: str | int, text: str) -> int:
        ent = await self.resolve(chat_ref)
        await self.client.send_message(ent, text)
        self._dialogs_cache = (0, [])
        return utils.get_peer_id(ent)

    async def click(self, chat_id: int, msg_id: int, row: int, col: int) -> str | None:
        m = await self.client.get_messages(chat_id, ids=msg_id)
        if not m:
            raise ValueError("Message not found")
        res = await m.click(row, col)
        return getattr(res, "message", None) if res else None

    async def keep_copy(self, chat_id: int, msg_id: int) -> tuple[object | None, str]:
        """Forward a message to the chat chosen in Settings. Returns (the copy, where it went).
        The copy is None when the message is already in that chat."""
        target = str(db.get_settings().get("copy_to") or "")
        if not target:
            return None, ""
        if target == "me":
            dest, label = await self.client.get_me(input_peer=True), "Saved Messages"
            dest_id = (self.me or {}).get("id") or utils.get_peer_id(dest)
        else:
            dest = await self.resolve(target)
            label, dest_id = utils.get_display_name(dest) or target, utils.get_peer_id(dest)
        if dest_id == chat_id:
            return None, label
        copy = await self.client.forward_messages(dest, msg_id, from_peer=chat_id)
        if isinstance(copy, list):
            copy = copy[0] if copy else None
        if not copy:
            raise ValueError("Telegram didn't return the forwarded message")
        return copy, label

    async def search_global(self, query: str, limit: int = 40) -> list[dict]:
        """Search every chat/channel you've joined for video and file messages."""
        seen, out = set(), []
        for flt in (types.InputMessagesFilterVideo(), types.InputMessagesFilterDocument()):
            async for m in self.client.iter_messages(None, search=query, filter=flt, limit=limit):
                key = (m.chat_id, m.id)
                if key in seen or not m.file:
                    continue
                seen.add(key)
                s = self.serialize(m, utils.get_display_name(m.chat) if m.chat else "")
                if s["media"] and s["media"]["downloadable"]:
                    out.append(s)
        out.sort(key=lambda s: s["date"], reverse=True)
        return out

    async def message_from_link(self, peer: int | str, msg_id: int):
        """Fetch the message a t.me link points at."""
        try:
            ent = await self.client.get_entity(peer)
        except (ValueError, TypeError):
            raise ValueError("Can't find that chat. Join the channel/group with your Telegram account first.")
        m = await self.client.get_messages(ent, ids=msg_id)
        if not m:
            raise ValueError("That message doesn't exist or isn't visible to your account")
        return m

    async def download_file(self, msg, part: Path, progress, size: int | None = None) -> int:
        """Download `msg`'s file into `part`, continuing from whatever is already there.
        `progress(done, total)` is called after every chunk. Returns the final size."""
        size = size or (msg.file.size if msg.file else 0) or 0
        have = part.stat().st_size if part.exists() else 0
        if size and have > size:
            have = 0  # not our file / corrupt
        pos = have - have % CHUNK
        with open(part, "r+b" if part.exists() else "wb") as f:
            f.truncate(pos)
            f.seek(pos)
            if not (size and pos >= size):
                async for chunk in self.client.iter_download(msg, offset=pos, request_size=CHUNK,
                                                              file_size=size or None):
                    await asyncio.to_thread(f.write, chunk)
                    pos += len(chunk)
                    progress(pos, size)
        got = part.stat().st_size
        if size and got != size:
            raise ConnectionError(f"Telegram closed the connection early ({got} of {size} bytes)")
        return got

    async def thumb(self, chat_id: int, msg_id: int) -> bytes | None:
        key = (chat_id, msg_id)
        if key in self._thumbs:
            self._thumbs.move_to_end(key)
            return self._thumbs[key]
        m = await self.client.get_messages(chat_id, ids=msg_id)
        if not m:
            return None
        data = await self.client.download_media(m, bytes, thumb=-1)
        if data:
            self._thumbs[key] = data
            while len(self._thumbs) > 300:
                self._thumbs.popitem(last=False)
        return data

    # ---------- auto download ----------
    async def _on_new_message(self, event) -> None:
        try:
            settings = db.get_settings()
            auto = set(int(c) for c in settings.get("auto_chats") or [])
            if event.chat_id not in auto or not event.message.file:
                return
            s = self.serialize(event.message)
            media = s["media"]
            if not media or not media["video"] or not media["downloadable"]:
                return
            if media["size"] < int(settings.get("min_auto_mb") or 0) * 1024 * 1024:
                log.info("Skipping small file %s (%s bytes)", media["name"], media["size"])
                return
            chat = await event.get_chat()
            if self.on_auto_file:
                await self.on_auto_file(s, utils.get_display_name(chat))
        except Exception:
            log.exception("auto-download handler failed")


tg = Telegram()
