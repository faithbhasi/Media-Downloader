"""Shared fixtures. Environment is set *before* the app is imported because app.config reads it at import."""
import asyncio
import os
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_ROOT = Path(tempfile.mkdtemp(prefix="mdl-test-"))
os.environ.update(
    DATA_DIR=str(_ROOT / "data"), MEDIA_ROOT=str(_ROOT / "media"), ADMIN_USER="admin",
    ADMIN_PASSWORD="test-password-123", SECRET_KEY="test-secret", RETRY_BASE_SECONDS="0",
    LOG_LEVEL="WARNING",
)
for k in ("TG_API_ID", "TG_API_HASH", "TMDB_API_KEY", "PATH_TEMPLATE", "LANGUAGE_ORDER", "INCOMING_DIR"):
    os.environ.pop(k, None)
for k in ("NO_PROXY", "no_proxy"):  # the local test server must never go through a proxy
    os.environ[k] = ",".join(filter(None, [os.environ.get(k, ""), "127.0.0.1", "localhost"]))

import pytest  # noqa: E402

from app import config, db  # noqa: E402

config.ensure_dirs()
config.MEDIA_ROOT.mkdir(parents=True, exist_ok=True)


@pytest.fixture(autouse=True)
def clean_state():
    """Every test starts with an empty database, NAS and staging area."""
    db.close()
    for p in config.DATA_DIR.glob("app.db*"):
        p.unlink()
    for d in (config.MEDIA_ROOT, config.INCOMING_DIR):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
    db.conn()
    yield
    db.close()


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory) -> Path:
    """A real 2-second mkv whose audio track is tagged Malayalam, for ffprobe-based detection."""
    out = tmp_path_factory.mktemp("media") / "sample.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=160x120:rate=10",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-preset", "ultrafast",
         "-c:a", "aac", "-metadata:s:a:0", "language=mal", "-y", str(out)], check=True)
    return out


# ---------------------------------------------------------------- local web server
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    files: dict[str, bytes] = {}
    hits: dict[str, int] = {}
    log: list[tuple[str, str]] = []  # (path, Range header) for every request

    def log_message(self, *a):  # silence
        pass

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?")[0]
        rng = self.headers.get("Range", "")
        type(self).log.append((path, rng))
        type(self).hits[path] = type(self).hits.get(path, 0) + 1
        mode, _, name = path.lstrip("/").partition("/")

        if path == "/page":  # a page that embeds a video, for yt-dlp's generic extractor
            html = (f"<html><head><title>Embedded Movie 2021 Tamil</title></head><body>"
                    f"<video controls src='http://127.0.0.1:{self.server.server_port}/files/movie.mp4'></video>"
                    f"</body></html>").encode()
            return self._send(200, html, {"Content-Type": "text/html"})
        if path == "/novideo":  # a page yt-dlp can find nothing in
            return self._send(200, b"<html><body><p>Just text, no video here.</p></body></html>", {"Content-Type": "text/html"})
        if path == "/missing":
            return self._send(404, b"nope", {"Content-Type": "text/plain"})
        if path == "/broken":
            return self._send(500, b"boom", {"Content-Type": "text/plain"})
        if mode == "attach":  # direct file with a Content-Disposition name
            data = type(self).files[name]
            return self._send(200, data, {"Content-Type": "application/octet-stream",
                                          "Content-Disposition": "attachment; filename*=UTF-8''Kumbalangi%20Nights%202019%20Malayalam.mkv"})
        if mode not in ("files", "norange", "flaky", "flaky2", "slow") or name not in type(self).files:
            return self._send(404, b"?", {"Content-Type": "text/plain"})

        data = type(self).files[name]
        ctype = "video/x-matroska" if name.endswith(".mkv") else "video/mp4" if name.endswith(".mp4") else "application/zip"
        start, status, hdrs = 0, 200, {"Content-Type": ctype, "Accept-Ranges": "bytes"}
        if rng.startswith("bytes=") and mode != "norange":
            start = int(rng[6:].split("-")[0])
            if start >= len(data):
                return self._send(416, b"", {"Content-Range": f"bytes */{len(data)}"})
            status = 206
            hdrs["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = data[start:]

        self.send_response(status)
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            # flaky: the 1st request breaks; flaky2: the 2nd (the 1st is the downloader's header-only probe)
            if (mode == "flaky" and type(self).hits[path] == 1) or (mode == "flaky2" and type(self).hits[path] == 2):
                self.wfile.write(body[: len(body) // 2])
                self.wfile.flush()
                self.close_connection = True
                return
            if mode == "slow":
                for i in range(0, len(body), 65536):
                    self.wfile.write(body[i:i + 65536])
                    self.wfile.flush()
                    time.sleep(0.03)
                return
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # clients hanging up mid-response is part of the tests
        pass


class WebServer:
    def __init__(self):
        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def put(self, name: str, data: bytes):
        _Handler.files[name] = data

    @property
    def hits(self):
        return _Handler.hits

    @property
    def requests(self):
        return _Handler.log


@pytest.fixture
def web_server():
    s = WebServer()
    _Handler.files, _Handler.hits, _Handler.log = {}, {}, []
    yield s
    s.httpd.shutdown()


# ---------------------------------------------------------------- downloader harness
@pytest.fixture
async def dl():
    """A fresh Downloader (the module singleton binds to one event loop; tests each get their own)."""
    from app.downloader import Downloader
    d = Downloader()
    await d.start()
    yield d
    await d.stop()


async def wait_for(dl_id: int, *statuses: str, timeout: float = 30):
    end = time.time() + timeout
    while time.time() < end:
        row = db.get_download(dl_id)
        if row and row["status"] in statuses:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"download #{dl_id} did not reach {statuses}; row = {db.get_download(dl_id)}")
