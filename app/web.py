"""Downloads from web links.

* direct file links (``https://host/movie.mkv``) are streamed with HTTP Range resume
* anything else (a page that embeds a video, YouTube, Vimeo, ...) goes through yt-dlp,
  which understands a very large number of sites
* ``t.me`` message links are recognised here too, so they can be handed to the Telegram client
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import threading
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

import httpx

from . import config, sorter

log = logging.getLogger("web")

# progress(done_bytes, total_bytes, bytes_per_second_or_None)
Progress = Callable[[int, int, "float | None"], None]

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CHUNK = 1024 * 1024


class DownloadError(Exception):
    """A download problem. `retryable` says whether trying again can help."""

    def __init__(self, msg: str, retryable: bool = False) -> None:
        super().__init__(msg)
        self.retryable = retryable


class Cancelled(Exception):
    """Raised inside a worker thread when the user cancels a yt-dlp download."""


# ---------- link parsing ----------
def clean_url(raw: str) -> str:
    url = (raw or "").strip()
    if not re.match(r"^https?://[^\s/]+", url, re.I):
        raise ValueError("Paste a full link starting with http:// or https://")
    return url


_TME = re.compile(r"^https?://(?:www\.)?(?:t|telegram)\.me/(?P<path>[^?#]+)", re.I)


def parse_tme_link(url: str) -> tuple[int | str, int] | None:
    """``https://t.me/channel/123`` -> ("channel", 123); ``https://t.me/c/1234567/55`` -> (-1001234567, 55)."""
    m = _TME.match(url.strip())
    if not m:
        return None
    parts = [p for p in m.group("path").split("/") if p]
    if parts and parts[0] == "s":  # t.me/s/<channel>/<id> is the web preview of a channel
        parts = parts[1:]
    if len(parts) >= 3 and parts[0] == "c" and parts[1].isdigit() and parts[-1].isdigit():
        return int("-100" + parts[1]), int(parts[-1])   # private channel/supergroup (topic id may sit in between)
    if len(parts) >= 2 and parts[0] != "c" and parts[-1].isdigit() and re.fullmatch(r"\w{4,}", parts[0]):
        return parts[0], int(parts[-1])
    return None


# ---------- names ----------
def filename_from_headers(url: str, headers: httpx.Headers) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r"filename\*\s*=\s*[\w-]+'[^']*'([^;]+)", cd, re.I)
    if m:
        name = unquote(m.group(1).strip().strip('"'))
    else:
        m = re.search(r'filename\s*=\s*("([^"]+)"|[^;]+)', cd, re.I)
        name = (m.group(2) or m.group(1)).strip().strip('"') if m else ""
    if not name:
        name = unquote(Path(urlparse(url).path).name)
    name = sorter.safe(name, max_bytes=180) if name else ""
    if not name or name == "Untitled":
        name = "download"
    if not Path(name).suffix:
        ctype = headers.get("content-type", "").split(";")[0].strip()
        name += {"video/x-matroska": ".mkv"}.get(ctype) or mimetypes.guess_extension(ctype) or ".mp4"
    return name


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": UA, "Accept-Encoding": "identity"},
                             timeout=httpx.Timeout(30.0, read=60.0))


def _looks_like_file(url: str, headers: httpx.Headers) -> bool:
    """True for something to save as-is; False for a web page that needs yt-dlp to find the video in it."""
    ctype = headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype.startswith(("video/", "audio/")) or "attachment" in headers.get("content-disposition", "").lower():
        return True
    if Path(urlparse(url).path).suffix.lower() in sorter.VIDEO_EXTS:
        return True
    # pages: HTML and friends. Anything else (zip, octet-stream, pdf, ...) is a plain file.
    return not (ctype.startswith("text/") or ctype in ("application/xhtml+xml", "application/json", "application/xml")
                or not ctype)


async def probe(url: str) -> dict:
    """Decide how to fetch `url`. Returns {"kind": "file"|"site", "name", "size", "video"}."""
    try:
        async with _client() as c, c.stream("GET", url) as r:   # headers only; the body is never read
            if r.status_code >= 400 and r.status_code not in (401, 403, 405, 429):
                raise DownloadError(f"The server answered HTTP {r.status_code}", retryable=r.status_code >= 500)
            if r.status_code < 400 and _looks_like_file(str(r.url), r.headers):
                name = filename_from_headers(str(r.url), r.headers)
                ctype = r.headers.get("content-type", "")
                return {"kind": "file", "name": name, "url": str(r.url),
                        "size": int(r.headers.get("content-length") or 0),
                        "video": ctype.startswith("video/") or sorter.is_video(name)}
    except httpx.InvalidURL as e:
        raise DownloadError(f"Invalid link: {e}")
    except httpx.HTTPError as e:
        raise DownloadError(f"Could not reach {urlparse(url).hostname}: {e or type(e).__name__}", retryable=True)
    return {"kind": "site", "name": None, "size": 0, "video": True, "url": url}


# ---------- direct files ----------
async def download_file(url: str, part: Path, progress: Progress, expected: int = 0) -> int:
    """Stream `url` into `part`, continuing a previous partial download when the server allows it.
    Returns the final size in bytes."""
    pos = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={pos}-"} if pos else {}
    try:
        async with _client() as c, c.stream("GET", url, headers=headers) as r:
            if r.status_code == 416 and pos:  # asked for a range starting at/after the end
                total = re.search(r"/(\d+)\s*$", r.headers.get("content-range", ""))
                if total and int(total.group(1)) == pos:
                    return pos  # already complete
                part.unlink(missing_ok=True)
                raise DownloadError("Server rejected the resume request, starting over", retryable=True)
            if r.status_code not in (200, 206):
                raise DownloadError(f"The server answered HTTP {r.status_code}",
                                    retryable=r.status_code >= 500 or r.status_code == 429)
            resumed = r.status_code == 206 and pos > 0
            if not resumed:
                pos = 0  # server ignored Range (or this is the first attempt): write from the start
            total = 0
            m = re.search(r"/(\d+)\s*$", r.headers.get("content-range", ""))
            if m:
                total = int(m.group(1))
            elif r.headers.get("content-length"):
                total = pos + int(r.headers["content-length"])
            total = total or expected
            done = pos
            buf = bytearray()
            with open(part, "ab" if resumed else "wb") as f:
                try:
                    async for chunk in r.aiter_raw():
                        buf += chunk
                        done += len(chunk)
                        if len(buf) >= CHUNK:
                            await asyncio.to_thread(f.write, bytes(buf))
                            buf.clear()
                            progress(done, total, None)
                finally:
                    f.write(buf)  # keep what arrived before a dropped connection, so a retry can resume from it
                    progress(done, total, None)
    except DownloadError:
        raise
    except httpx.HTTPError as e:
        raise DownloadError(f"Connection problem: {e or type(e).__name__}", retryable=True)
    size = part.stat().st_size
    if total and size != total:
        raise DownloadError(f"Connection closed early ({size} of {total} bytes)", retryable=True)
    return size


# ---------- sites via yt-dlp ----------
def _ytdlp_format() -> str:
    h = config.YTDLP_MAX_HEIGHT
    if h > 0:
        return f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
    return config.YTDLP_FORMAT


_PERMANENT = ("unsupported url", "private video", "video unavailable", "sign in", "log in", "members-only",
              "drm", "not available in your country", "geo", "http error 404", "http error 403", "no video formats")


def ytdlp_download(url: str, outdir: Path, progress: Progress, cancel: threading.Event) -> dict:
    """Blocking: run in a thread. Returns {"path", "title", "year", "language", "caption"}."""
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled, DownloadError as YDLError

    def hook(d: dict) -> None:
        if cancel.is_set():
            raise DownloadCancelled()
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            progress(int(d.get("downloaded_bytes") or 0), int(total), d.get("speed"))

    outdir.mkdir(parents=True, exist_ok=True)
    opts = {
        "outtmpl": str(outdir / "%(id).60B.%(ext)s"),
        "format": _ytdlp_format(),
        "merge_output_format": "mkv",
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True, "no_warnings": True, "noprogress": True,
        "progress_hooks": [hook],
        "continuedl": True, "retries": 5, "fragment_retries": 5, "socket_timeout": 30,
        "concurrent_fragment_downloads": 4,
        "http_headers": {"User-Agent": UA},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except DownloadCancelled:
        raise Cancelled()
    except YDLError as e:
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "").strip()
        raise DownloadError(msg[:300], retryable=not any(p in msg.lower() for p in _PERMANENT))
    if not info:
        raise DownloadError("The site returned nothing to download")
    if info.get("entries"):  # a playlist/page with several videos: take the first
        info = next((e for e in info["entries"] if e), info)

    files = [p for p in outdir.iterdir() if p.is_file() and p.suffix not in (".part", ".ytdl", ".json")]
    vids = [p for p in files if p.suffix.lower() in sorter.VIDEO_EXTS] or files
    if not vids:
        raise DownloadError("yt-dlp finished but produced no file")
    path = max(vids, key=lambda p: p.stat().st_size)
    year = info.get("release_year")
    lang = (info.get("language") or "").split("-")[0].lower()
    desc = (info.get("description") or "").strip().splitlines()
    return {
        "path": path,
        "title": info.get("title") or path.stem,
        "year": int(year) if isinstance(year, int) else None,
        "language": sorter.CODE_TO_NAME.get(lang),
        "caption": "\n".join([info.get("title") or "", desc[0][:200] if desc else ""]).strip(),
    }
