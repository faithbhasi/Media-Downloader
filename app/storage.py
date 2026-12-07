"""Where finished movies are saved: a folder mounted into the container, or an SMB (Windows/TrueNAS) share
that the app connects to itself with a username and password entered in Settings.

Everything here works on paths *relative to the storage root*, written with "/" (e.g.
"Malayalam/Kumbalangi Nights (2019)/Kumbalangi Nights (2019).mkv"). All calls block, so the async code
runs them with asyncio.to_thread."""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import logging
import os
import posixpath
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, NamedTuple

from . import config, db

log = logging.getLogger("storage")

CHUNK = 4 * 1024 * 1024
_lock = threading.Lock()  # picking a free name + the final rename happen under this


class Entry(NamedTuple):
    name: str
    is_dir: bool
    size: int


class StorageError(Exception):
    """A problem the user can fix in Settings (bad password, unknown share, ...)."""


# ---------- saved configuration ----------
_KEY = "storage"
SMB_FIELDS = ("server", "share", "folder", "username", "domain", "port")


def _fernet():
    from cryptography.fernet import Fernet

    key = hashlib.sha256(("storage:" + config.secret_key()).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def decrypt(token: str) -> str | None:
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return None  # SECRET_KEY changed since it was saved


def load_config() -> dict:
    rows = db.q("SELECT value FROM settings WHERE key=?", (_KEY,))
    cfg = {"type": "local"}
    if rows:
        try:
            cfg.update(json.loads(rows[0]["value"]))
        except json.JSONDecodeError:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    db.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
         (_KEY, json.dumps(cfg)))
    _status_cache.clear()


def public_config(cfg: dict | None = None) -> dict:
    """What the UI may see: never the password."""
    cfg = cfg or load_config()
    out = {"type": cfg.get("type", "local"), "local_root": str(config.MEDIA_ROOT)}
    for k in SMB_FIELDS:
        out[k] = cfg.get(k, "" if k != "port" else 445)
    out["has_password"] = bool(cfg.get("password_enc"))
    return out


def normalise_smb(body: dict, previous: dict) -> dict:
    """Validate an SMB form from the UI. A blank password keeps the saved one."""
    server = str(body.get("server") or "").strip().strip("\\/")
    if server.lower().startswith("smb:"):
        server = server[4:].strip("\\/")
    share = str(body.get("share") or "").strip().strip("\\/")
    folder = str(body.get("folder") or "").strip().replace("\\", "/").strip("/")
    if not server:
        raise StorageError("Enter the NAS address, e.g. 10.0.3.20")
    if "\\" in server or "/" in server:  # someone pasted \\server\share\folder into the server box
        parts = [p for p in server.replace("\\", "/").split("/") if p]
        server, share = parts[0], share or (parts[1] if len(parts) > 1 else "")
        folder = folder or "/".join(parts[2:])
    if not share:
        raise StorageError("Enter the share name (the part after the server, e.g. 'media')")
    if any(p in ("..", ".") for p in folder.split("/")):
        raise StorageError("The folder must not contain '.' or '..'")
    try:
        port = int(body.get("port") or 445)
    except (TypeError, ValueError):
        raise StorageError("Port must be a number")
    cfg = {"type": "smb", "server": server, "share": share, "folder": folder,
           "username": str(body.get("username") or "").strip(), "domain": str(body.get("domain") or "").strip(),
           "port": port}
    if not cfg["username"]:
        raise StorageError("Enter the username for the share")
    password = body.get("password")
    if password:
        cfg["password_enc"] = encrypt(str(password))
    elif previous.get("type") == "smb" and previous.get("server") == server and previous.get("password_enc"):
        cfg["password_enc"] = previous["password_enc"]
    else:
        raise StorageError("Enter the password for the share")
    return cfg


def current() -> "LocalStorage | SMBStorage":
    cfg = load_config()
    return SMBStorage(cfg) if cfg.get("type") == "smb" else LocalStorage()


def parent(rel: str) -> str:
    return posixpath.dirname(rel)


# ---------- folder mounted into the container ----------
class LocalStorage:
    kind = "local"

    def __init__(self) -> None:
        self.root = config.MEDIA_ROOT

    def root_display(self) -> str:
        return str(self.root)

    def display(self, rel: str) -> str:
        return str(self.root / rel)

    def rel_of(self, display: str) -> str | None:
        try:
            return Path(display).relative_to(self.root).as_posix()
        except ValueError:
            return None

    def exists(self, rel: str) -> bool:
        return (self.root / rel).exists()

    def listdir(self, rel: str = "") -> list[Entry]:
        out = []
        for p in (self.root / rel).iterdir():
            try:
                is_dir = p.is_dir()
                out.append(Entry(p.name, is_dir, 0 if is_dir else p.stat().st_size))
            except OSError:
                continue
        return out

    def free(self) -> int | None:
        try:
            return shutil.disk_usage(self.root).free
        except OSError:
            return None

    def put(self, src: Path, rel: str, progress: Callable[[int, int], None] | None = None) -> str:
        from . import sorter  # looked up at call time so tests can patch move_into_place

        final = sorter.move_into_place(src, self.root / rel)
        return final.relative_to(self.root).as_posix()

    def move(self, src_rel: str, dest_rel: str) -> str:
        return self.put(self.root / src_rel, dest_rel)

    def cleanup_empty(self, rel_dir: str) -> None:
        root = self.root.resolve()
        folder = self.root / rel_dir
        try:
            while folder.resolve() != root and folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
                folder = folder.parent
        except OSError:
            pass

    def check(self, write: bool = False) -> dict:
        ok = self.root.exists() and os.access(self.root, os.W_OK)
        return {"ok": ok, "writable": ok, "free": self.free() if self.root.exists() else None,
                "error": None if ok else f"{self.root} is missing or the container user can't write to it "
                                         "(check NAS_MOVIES_PATH and PUID/PGID in .env)"}


# ---------- SMB share, connected to by the app ----------
_sessions: set[tuple] = set()
_session_lock = threading.Lock()


def friendly(e: BaseException, cfg: dict) -> str:
    """Turn smbprotocol's errors into something a person can act on."""
    from smbprotocol import exceptions as E

    server, share = cfg.get("server"), cfg.get("share")
    text = str(e)
    if isinstance(e, E.LogonFailure) or "logon is invalid" in text:
        return "Wrong username or password for the share"
    if isinstance(e, (E.AccessDenied,)) or getattr(e, "errno", None) in (errno.EACCES, errno.EPERM) \
            or "0xc0000022" in text:
        return f"User '{cfg.get('username')}' isn't allowed to write to this share/folder"
    if isinstance(e, E.BadNetworkName) or "0xc00000cc" in text:
        return f"There's no share called '{share}' on {server}"
    if isinstance(e, ValueError) and "Failed to connect" in text:
        return f"Can't reach {server} on port {cfg.get('port') or 445}. Check the address and that SMB is on"
    if "timed out" in text.lower() or isinstance(e, TimeoutError):
        return f"{server} didn't answer in time"
    return text[:300] or type(e).__name__


class SMBStorage:
    kind = "smb"

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.server = cfg["server"]
        self.port = int(cfg.get("port") or 445)
        self.base = "\\\\" + self.server + "\\" + cfg["share"]
        if cfg.get("folder"):
            self.base += "\\" + cfg["folder"].replace("/", "\\")

    # -- session --
    def _connect(self) -> None:
        import smbclient

        password = decrypt(self.cfg.get("password_enc") or "")
        if password is None:
            raise StorageError("The saved NAS password can't be read (SECRET_KEY changed). Re-enter it in Settings")
        user = self.cfg.get("username") or ""
        if self.cfg.get("domain"):
            user = f"{self.cfg['domain']}\\{user}"
        self._user, self._password = user, password
        key = (self.server, self.port, user, hashlib.sha256(password.encode()).hexdigest())
        with _session_lock:
            if key in _sessions:
                return
            smbclient.ClientConfig(skip_dfs=True)  # home NAS boxes don't use DFS
            # settings changed (or first use): drop old connections so new credentials are used
            if any(k[:2] == key[:2] for k in _sessions):
                smbclient.reset_connection_cache()
                _sessions.clear()
            smbclient.register_session(self.server, username=user, password=password, port=self.port,
                                       auth_protocol="ntlm", connection_timeout=15)
            _sessions.add(key)

    def _ensure_share(self) -> None:
        """Connect to the share ourselves first. If it doesn't exist, smbclient falls back to a DFS lookup
        that Samba (and so TrueNAS) never answers, which would hang the request forever."""
        import smbclient
        from smbprotocol.exceptions import BadNetworkName
        from smbprotocol.tree import TreeConnect

        self._connect()
        share = "\\\\" + self.server + "\\" + self.cfg["share"]
        session = smbclient.register_session(self.server, username=self._user, password=self._password,
                                             port=self.port, auth_protocol="ntlm", connection_timeout=15)
        if any(t.share_name.lower() == share.lower() for t in session.tree_connect_table.values()):
            return
        try:
            TreeConnect(session, share).connect()  # smbclient reuses this connection afterwards
        except BadNetworkName:
            raise StorageError(f"There's no share called '{self.cfg['share']}' on {self.server}") from None

    @staticmethod
    def _reset() -> None:
        import smbclient

        with _session_lock:
            try:
                smbclient.reset_connection_cache()
            except Exception:
                pass
            _sessions.clear()

    def _p(self, rel: str = "") -> str:
        return self.base + ("\\" + rel.replace("/", "\\") if rel else "")

    # -- paths --
    def root_display(self) -> str:
        return self.base

    def display(self, rel: str) -> str:
        return self._p(rel)

    def rel_of(self, display: str) -> str | None:
        prefix = self.base.lower() + "\\"
        if display.lower().startswith(prefix):
            return display[len(prefix):].replace("\\", "/")
        return None

    # -- operations --
    def exists(self, rel: str) -> bool:
        import smbclient

        self._ensure_share()
        try:
            smbclient.stat(self._p(rel))
            return True
        except OSError as e:
            if e.errno == errno.ENOENT:
                return False
            raise

    def listdir(self, rel: str = "") -> list[Entry]:
        import smbclient

        self._ensure_share()
        out = []
        for e in smbclient.scandir(self._p(rel)):
            try:
                is_dir = e.is_dir()
                out.append(Entry(e.name, is_dir, 0 if is_dir else e.stat().st_size))
            except OSError:
                continue
        return out

    def free(self) -> int | None:
        import smbclient

        self._ensure_share()
        return smbclient.stat_volume(self.base).caller_available_size

    def _makedirs(self, rel: str) -> None:
        import smbclient

        smbclient.makedirs(self._p(rel), exist_ok=True)

    def _unique(self, rel: str) -> str:
        if not self.exists(rel):
            return rel
        stem, ext = posixpath.splitext(rel)
        i = 1
        while self.exists(f"{stem} ({i}){ext}"):
            i += 1
        return f"{stem} ({i}){ext}"

    def put(self, src: Path, rel: str, progress: Callable[[int, int], None] | None = None) -> str:
        """Copy a finished download onto the share under a hidden temp name, check its size, then rename
        it into place (so Jellyfin/Plex never see half a movie). The local copy is deleted afterwards."""
        import smbclient

        size = src.stat().st_size
        folder = parent(rel)
        tmp_rel = posixpath.join(folder, f".incoming-{uuid.uuid4().hex[:8]}.partial")
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                self._ensure_share()
                self._makedirs(folder)
                done = 0
                with open(src, "rb") as f, smbclient.open_file(self._p(tmp_rel), mode="wb") as out:
                    while chunk := f.read(CHUNK):
                        out.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, size)
                written = smbclient.stat(self._p(tmp_rel)).st_size
                if written != size:
                    raise OSError(errno.EIO, f"Copy to NAS was incomplete ({written} of {size} bytes)")
                break
            except StorageError:
                raise
            except Exception as e:
                self._try_remove(tmp_rel)
                msg = friendly(e, self.cfg)
                if attempt == attempts or "password" in msg or "allowed" in msg or "no share" in msg:
                    raise StorageError(f"Saving to the NAS failed: {msg}") from e
                log.warning("Copy to %s failed (%s), retrying (%s/%s)", self.server, msg, attempt, attempts - 1)
                self._reset()
                time.sleep(5 * attempt)
        try:
            with _lock:
                final = self._unique(rel)
                smbclient.rename(self._p(tmp_rel), self._p(final))
        except Exception as e:
            self._try_remove(tmp_rel)
            raise StorageError(f"Saving to the NAS failed: {friendly(e, self.cfg)}") from e
        src.unlink(missing_ok=True)
        return final

    def move(self, src_rel: str, dest_rel: str) -> str:
        import smbclient

        self._ensure_share()
        self._makedirs(parent(dest_rel))
        with _lock:
            final = self._unique(dest_rel)
            smbclient.rename(self._p(src_rel), self._p(final))
        return final

    def cleanup_empty(self, rel_dir: str) -> None:
        import smbclient

        try:
            self._ensure_share()
            while rel_dir and not smbclient.listdir(self._p(rel_dir)):
                smbclient.rmdir(self._p(rel_dir))
                rel_dir = parent(rel_dir)
        except Exception:
            pass

    def _try_remove(self, rel: str) -> None:
        import smbclient

        try:
            smbclient.remove(self._p(rel))
        except Exception:
            pass

    def check(self, write: bool = False) -> dict:
        """Connect, make sure the folder exists, read free space and optionally prove we can write."""
        import smbclient

        try:
            self._ensure_share()
            smbclient.makedirs(self.base, exist_ok=True)
            free = self.free()
            writable = None
            if write:
                probe = f".write-test-{uuid.uuid4().hex[:8]}"
                with smbclient.open_file(self._p(probe), mode="wb") as f:
                    f.write(b"ok")
                smbclient.remove(self._p(probe))
                writable = True
            return {"ok": True, "writable": writable, "free": free, "error": None}
        except StorageError as e:
            self._reset()
            return {"ok": False, "writable": False, "free": None, "error": str(e)}
        except Exception as e:
            self._reset()  # a failed login can leave a half-open connection behind
            return {"ok": False, "writable": False, "free": None, "error": friendly(e, self.cfg)}


# ---------- status for the top bar (cached: it is polled) ----------
_status_cache: dict = {}


def status() -> dict:
    st = current()
    now = time.time()
    c = _status_cache
    if c.get("kind") == st.kind and c.get("root") == st.root_display() and now - c.get("at", 0) < 30:
        return c["result"]
    # prove we can write at most every 10 minutes; in between just check the share answers
    write = st.kind == "smb" and now - c.get("write_at", 0) > 600
    res = st.check(write=write)
    if st.kind == "smb":
        if write:
            c["write_at"] = now if res["ok"] else 0
            c["writable"] = res["writable"]
        elif res["ok"]:
            res["writable"] = c.get("writable", True)
    res = {**res, "kind": st.kind, "root": st.root_display()}
    c.update(kind=st.kind, root=st.root_display(), at=now, result=res)
    return res
