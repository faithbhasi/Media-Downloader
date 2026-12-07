"""Telegram NAS Dashboard - web app entry point."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import config, db, sorter, storage, web
from .downloader import downloader
from .tg import tg

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    config.ensure_dirs()
    db.conn()
    if problem := config.password_problem():
        log.error("%s - nobody will be able to sign in until that is fixed", problem)
    # connect in the background so the dashboard still loads if Telegram is unreachable
    tg_task = asyncio.create_task(tg.start())
    await downloader.start()
    try:
        yield
    finally:
        tg_task.cancel()
        await downloader.stop()
        await tg.stop()


config.ensure_dirs()
app = FastAPI(title="Telegram NAS Dashboard", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.secret_key(), session_cookie="tgnas",
                   max_age=60 * 60 * 24 * 14, same_site="strict", https_only=config.COOKIE_SECURE)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ---------- auth ----------
def require_user(request: Request) -> str:
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "Not logged in")
    # simple CSRF guard: state-changing calls must come from our own JS
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "tgnas":
        raise HTTPException(403, "Bad request origin")
    return user


def require_tg() -> None:
    if not tg.configured:
        raise HTTPException(503, "Telegram API ID/hash not configured")
    if not tg.authorized:
        raise HTTPException(409, "Telegram not connected")


class LoginBody(BaseModel):
    username: str
    password: str


_failed: dict[str, int] = {}


@app.post("/api/login")
async def login(body: LoginBody, request: Request):
    if problem := config.password_problem():
        raise HTTPException(503, problem)
    ip = request.client.host if request.client else "?"
    if _failed.get(ip, 0) >= 5:
        await asyncio.sleep(3)  # slow down guessing
    # compare as bytes: hmac.compare_digest raises TypeError on non-ASCII str (e.g. a user typing "fäith")
    ok = hmac.compare_digest(body.username.encode(), config.ADMIN_USER.encode()) \
        and hmac.compare_digest(body.password.encode(), config.ADMIN_PASSWORD.encode())
    if not ok:
        _failed[ip] = _failed.get(ip, 0) + 1
        await asyncio.sleep(0.8)
        raise HTTPException(401, "Wrong username or password")
    _failed.pop(ip, None)
    request.session.clear()
    request.session["user"] = body.username
    return {"ok": True}


@app.post("/api/logout")
async def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/")
async def index(request: Request):
    if not request.session.get("user"):
        return RedirectResponse("/login")
    return FileResponse(STATIC / "index.html")


@app.get("/login")
async def login_page():
    return FileResponse(STATIC / "login.html")


@app.get("/healthz")
async def health():
    return {"ok": True}


# ---------- status + settings ----------
@app.get("/api/status")
async def status(user: str = Depends(require_user)):
    try:  # an SMB share is checked over the network: never let a slow NAS hang the page
        st = await asyncio.wait_for(asyncio.to_thread(storage.status), timeout=20)
    except asyncio.TimeoutError:
        st = {"ok": False, "writable": False, "free": None, "kind": storage.load_config().get("type", "local"),
              "root": storage.current().root_display(), "error": "The NAS didn't answer in time"}
    return {"user": user, "telegram": tg.status(), "media_root": st["root"], "media_kind": st["kind"],
            "media_writable": bool(st["ok"] and st["writable"] is not False), "media_free": st["free"],
            "media_error": st["error"], "tmdb": bool(config.TMDB_API_KEY), "languages": sorter.language_names()}


# ---------- NAS storage ----------
@app.get("/api/storage")
async def get_storage(_: str = Depends(require_user)):
    return storage.public_config()


def _storage_from_body(body: dict) -> dict:
    kind = body.get("type")
    if kind == "local":
        return {"type": "local"}
    if kind != "smb":
        raise HTTPException(400, "Storage type must be 'smb' or 'local'")
    try:
        return storage.normalise_smb(body, storage.load_config())
    except storage.StorageError as e:
        raise HTTPException(400, str(e))


async def _check(cfg: dict) -> dict:
    st = storage.SMBStorage(cfg) if cfg["type"] == "smb" else storage.LocalStorage()
    try:
        res = await asyncio.wait_for(asyncio.to_thread(st.check, True), timeout=45)
    except asyncio.TimeoutError:
        res = {"ok": False, "writable": False, "free": None, "error": "The NAS didn't answer in time"}
    return {**res, "root": st.root_display()}


@app.post("/api/storage/test")
async def test_storage(body: dict, _: str = Depends(require_user)):
    """Try the details from the form without saving them."""
    return await _check(_storage_from_body(body))


@app.put("/api/storage")
async def put_storage(body: dict, _: str = Depends(require_user)):
    """Save the NAS location. A share is only saved once it has been reached and written to."""
    cfg = _storage_from_body(body)
    res = await _check(cfg)
    if cfg["type"] == "smb" and not res["ok"]:
        raise HTTPException(400, res["error"] or "Couldn't connect to the share")
    storage.save_config(cfg)
    return {"storage": storage.public_config(cfg), "check": res}


@app.get("/api/settings")
async def get_settings(_: str = Depends(require_user)):
    return db.get_settings()


@app.put("/api/settings")
async def put_settings(body: dict, _: str = Depends(require_user)):
    clean = {}

    def number(key: str, label: str) -> int:
        try:
            return int(body[key])
        except (TypeError, ValueError):
            raise HTTPException(400, f"{label} must be a whole number")

    if "search_bot" in body:
        clean["search_bot"] = str(body["search_bot"]).strip()
    if "auto_chats" in body:
        try:
            clean["auto_chats"] = [int(c) for c in body["auto_chats"]]
        except (TypeError, ValueError):
            raise HTTPException(400, "auto_chats must be a list of chat ids")
    if "min_auto_mb" in body:
        clean["min_auto_mb"] = max(0, number("min_auto_mb", "Minimum size"))
    if "concurrency" in body:
        clean["concurrency"] = min(5, max(1, number("concurrency", "Downloads at once")))
    if "language_order" in body:
        if not isinstance(body["language_order"], list):
            raise HTTPException(400, "language_order must be a list")
        # an empty list is valid: it means "don't detect, use the fallback folder"
        clean["language_order"] = [s for s in body["language_order"] if s in ("filename", "audio", "tmdb")]
    if "path_template" in body:
        tpl = str(body["path_template"]).strip().strip("/\\")
        if problem := sorter.validate_template(tpl):
            raise HTTPException(400, problem)
        clean["path_template"] = tpl
    for k in ("fallback_language", "other_folder"):
        if k in body:
            clean[k] = sorter.safe(str(body[k]))
    return db.set_settings(clean)


@app.post("/api/preview-path")
async def preview_path(body: dict, _: str = Depends(require_user)):
    """Show where a given filename would be saved (no TMDB/audio, filename only)."""
    name = str(body.get("file_name") or "Kumbalangi.Nights.2019.Malayalam.1080p.WEB-DL.mkv")
    s = db.get_settings()
    if body.get("path_template"):
        tpl = str(body["path_template"]).strip().strip("/\\")
        if problem := sorter.validate_template(tpl):
            raise HTTPException(400, problem)
        s["path_template"] = tpl
    title, year = sorter.guess_title_year(name, None)
    lang = sorter.lang_from_text(name) or s.get("fallback_language") or "Unsorted"
    dest = sorter.build_dest({"title": title, "year": year, "language": lang}, Path(name).suffix, s)
    shown = storage.current().display(dest.relative_to(config.MEDIA_ROOT).as_posix())
    return {"path": shown, "title": title, "year": year, "language": lang}


# ---------- telegram login ----------
class PhoneBody(BaseModel):
    phone: str


class CodeBody(BaseModel):
    code: str | None = None
    password: str | None = None


@app.post("/api/tg/send-code")
async def tg_send_code(body: PhoneBody, _: str = Depends(require_user)):
    if not tg.configured:
        raise HTTPException(503, "Set TG_API_ID and TG_API_HASH first")
    if not (tg.client and tg.client.is_connected()):
        raise HTTPException(503, tg.error or "Still connecting to Telegram, try again in a moment")
    try:
        await tg.send_code(body.phone.strip())
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/tg/sign-in")
async def tg_sign_in(body: CodeBody, _: str = Depends(require_user)):
    try:
        return await tg.sign_in(body.code.strip() if body.code else None, body.password)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/tg/logout")
async def tg_logout(_: str = Depends(require_user)):
    await tg.logout()
    return {"ok": True}


# ---------- chats & messages ----------
def _with_downloads(chat_id: int, msgs: list[dict]) -> list[dict]:
    st = db.statuses_for_chat(chat_id)
    for m in msgs:
        d = st.get(m["id"])
        if d:
            m["download"] = downloader.view(dict(d))
    return msgs


@app.get("/api/chats")
async def chats(refresh: bool = False, _: str = Depends(require_user), __=Depends(require_tg)):
    auto = set(int(c) for c in db.get_settings().get("auto_chats") or [])
    ds = await tg.dialogs(force=refresh)
    return [{**d, "auto": d["id"] in auto} for d in ds]


@app.get("/api/chats/{chat_id}/messages")
async def messages(chat_id: int, before: int = 0, limit: int = 40,
                   _: str = Depends(require_user), __=Depends(require_tg)):
    msgs = await tg.messages(chat_id, limit=min(limit, 100), before=before)
    return _with_downloads(chat_id, msgs)


class SendBody(BaseModel):
    chat: str
    text: str


@app.post("/api/send")
async def send(body: SendBody, _: str = Depends(require_user), __=Depends(require_tg)):
    if not body.text.strip():
        raise HTTPException(400, "Empty message")
    try:
        chat_id = await tg.send(body.chat, body.text)
    except Exception as e:
        raise HTTPException(400, f"Could not send: {e}")
    return {"chat_id": chat_id}


class ClickBody(BaseModel):
    chat_id: int
    msg_id: int
    row: int
    col: int


@app.post("/api/click")
async def click(body: ClickBody, _: str = Depends(require_user), __=Depends(require_tg)):
    try:
        answer = await tg.click(body.chat_id, body.msg_id, body.row, body.col)
    except Exception as e:
        raise HTTPException(400, f"Button failed: {e}")
    return {"answer": answer}


@app.get("/api/search")
async def search(q: str, _: str = Depends(require_user), __=Depends(require_tg)):
    if len(q.strip()) < 2:
        return []
    results = await tg.search_global(q.strip())
    for r in results:
        d = db.find_for_message(r["chat_id"], r["id"])
        if d:
            r["download"] = downloader.view(d)
    return results


@app.get("/api/thumb/{chat_id}/{msg_id}")
async def thumb(chat_id: int, msg_id: int, _: str = Depends(require_user), __=Depends(require_tg)):
    try:
        data = await tg.thumb(chat_id, msg_id)
    except Exception:
        data = None
    if not data:
        return Response(status_code=404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ---------- downloads ----------
class DownloadBody(BaseModel):
    chat_id: int
    msg_id: int
    language: str | None = None


@app.post("/api/downloads")
async def create_download(body: DownloadBody, _: str = Depends(require_user), __=Depends(require_tg)):
    m = await tg.client.get_messages(body.chat_id, ids=body.msg_id)
    if not m or not m.file:
        raise HTTPException(404, "That message has no file")
    s = tg.serialize(m)
    if not s["media"] or not s["media"]["downloadable"]:
        raise HTTPException(400, "That file type can't be downloaded")
    chat = await m.get_chat()
    from telethon import utils
    return downloader.view(downloader.enqueue(s, utils.get_display_name(chat) if chat else "", body.language))


class UrlBody(BaseModel):
    url: str
    language: str | None = None


@app.post("/api/downloads/url")
async def create_url_download(body: UrlBody, _: str = Depends(require_user)):
    """Add a download from a link: a t.me message link, a direct file URL, or a page yt-dlp understands."""
    url = body.url.strip()
    if link := web.parse_tme_link(url):
        require_tg()
        try:
            m = await tg.message_from_link(*link)
        except ValueError as e:
            raise HTTPException(404, str(e))
        s = tg.serialize(m)
        if not m.file or not s["media"] or not s["media"]["downloadable"]:
            raise HTTPException(400, "That Telegram message has no downloadable file")
        from telethon import utils
        chat = await m.get_chat()
        return downloader.view(downloader.enqueue(s, utils.get_display_name(chat) if chat else "", body.language))
    try:
        row = downloader.enqueue_url(url, body.language)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return downloader.view(row)


@app.get("/api/downloads")
async def list_downloads(_: str = Depends(require_user)):
    return [downloader.view(r) for r in db.list_downloads()]


class LangBody(BaseModel):
    language: str | None = None


@app.post("/api/downloads/{dl_id}/cancel")
async def cancel(dl_id: int, _: str = Depends(require_user)):
    downloader.cancel(dl_id)
    return {"ok": True}


@app.post("/api/downloads/{dl_id}/retry")
async def retry(dl_id: int, body: LangBody | None = None, _: str = Depends(require_user)):
    downloader.retry(dl_id, body.language if body else None)
    return {"ok": True}


@app.post("/api/downloads/{dl_id}/move")
async def move(dl_id: int, body: LangBody, _: str = Depends(require_user)):
    if not body.language:
        raise HTTPException(400, "Pick a language")
    try:  # moving a big file can take a while on a network share: keep the event loop free
        return await asyncio.to_thread(downloader.resort, dl_id, sorter.safe(body.language))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(500, f"Could not move the file: {e.strerror or e}")


@app.delete("/api/downloads/{dl_id}")
async def remove(dl_id: int, _: str = Depends(require_user)):
    """Remove from the list (does not delete the saved movie)."""
    downloader.remove(dl_id)
    return {"ok": True}


@app.post("/api/downloads/clear")
async def clear(_: str = Depends(require_user)):
    downloader.clear_finished()
    return {"ok": True}


# ---------- library ----------
@app.get("/api/library")
async def library(_: str = Depends(require_user)):
    def is_video(name: str) -> bool:
        return Path(name).suffix.lower() in sorter.VIDEO_EXTS

    def scan():
        st = storage.current()
        out = []
        try:
            top = st.listdir("")
        except FileNotFoundError:
            return out
        except storage.StorageError as e:
            raise HTTPException(502, str(e))
        except Exception as e:
            if getattr(e, "errno", None) == 2:  # folder not created yet: nothing saved so far
                return out
            raise HTTPException(502, f"Can't read the NAS: {storage.friendly(e, getattr(st, 'cfg', {}))}")
        other = db.get_settings()["other_folder"]
        for lang in sorted((e for e in top if e.is_dir and not e.name.startswith(".")), key=lambda e: e.name):
            items = []
            try:
                entries = sorted(st.listdir(lang.name), key=lambda e: e.name)
            except Exception:
                continue
            for e in entries:
                if e.name.startswith("."):
                    continue
                if e.is_dir:
                    try:
                        vids = [f for f in st.listdir(f"{lang.name}/{e.name}") if not f.is_dir and is_video(f.name)]
                    except Exception:  # vanished or unreadable mid-scan
                        continue
                    items.append({"name": e.name, "files": len(vids), "size": sum(f.size for f in vids)})
                elif is_video(e.name) or lang.name == other:
                    items.append({"name": e.name, "files": 1, "size": e.size})
            out.append({"language": lang.name, "count": len(items), "items": items})
        return out

    return await asyncio.to_thread(scan)


# the UI reads {"error": "..."} from every failure, including framework-generated ones (404, 405, 422)
@app.exception_handler(StarletteHTTPException)
async def http_error(_: Request, exc: StarletteHTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def invalid_request(_: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(x) for x in first.get("loc", []) if x != "body")
    return JSONResponse({"error": f"Invalid {field or 'request'}: {first.get('msg', 'bad value')}"}, status_code=422)
