"""Work out a movie's title, year and language, and where it should live on the NAS."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import string
import subprocess
import threading
import uuid
from pathlib import Path

import httpx

from . import config

log = logging.getLogger("sorter")

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts", ".m2ts", ".wmv", ".flv", ".mpg", ".mpeg"}

# canonical name -> (ISO codes, extra filename keywords)
LANGUAGES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Malayalam": (("ml", "mal"), ("malayalam", "mal")),
    "Tamil": (("ta", "tam"), ("tamil", "tam")),
    "Telugu": (("te", "tel"), ("telugu", "tel")),
    "Kannada": (("kn", "kan"), ("kannada", "kan")),
    "Hindi": (("hi", "hin"), ("hindi", "hin")),
    "Bengali": (("bn", "ben"), ("bengali", "bangla")),
    "Marathi": (("mr", "mar"), ("marathi",)),
    "Punjabi": (("pa", "pan"), ("punjabi",)),
    "Gujarati": (("gu", "guj"), ("gujarati", "guj")),
    "Urdu": (("ur", "urd"), ("urdu",)),
    "English": (("en", "eng"), ("english", "eng")),
    "Spanish": (("es", "spa"), ("spanish", "espanol", "castellano", "latino")),
    "French": (("fr", "fre", "fra"), ("french", "francais", "vff", "truefrench")),
    "German": (("de", "ger", "deu"), ("german", "deutsch")),
    "Italian": (("it", "ita"), ("italian", "italiano")),
    "Portuguese": (("pt", "por"), ("portuguese",)),
    "Russian": (("ru", "rus"), ("russian",)),
    "Japanese": (("ja", "jpn"), ("japanese",)),
    "Korean": (("ko", "kor"), ("korean",)),
    "Chinese": (("zh", "chi", "zho", "cmn", "yue"), ("chinese", "mandarin", "cantonese")),
    "Arabic": (("ar", "ara"), ("arabic",)),
    "Turkish": (("tr", "tur"), ("turkish",)),
    "Thai": (("th", "tha"), ("thai",)),
    "Indonesian": (("id", "ind"), ("indonesian",)),
    "Dutch": (("nl", "dut", "nld"), ("dutch",)),
    "Swedish": (("sv", "swe"), ("swedish",)),
    "Polish": (("pl", "pol"), ("polish",)),
}

CODE_TO_NAME = {c: name for name, (codes, _) in LANGUAGES.items() for c in codes}
CODE_TO_NAME["cn"] = "Chinese"  # TMDB uses "cn" for Cantonese
_KEYWORD_RE = re.compile(
    r"(?<![a-z])(" + "|".join(sorted({k for _, kws in LANGUAGES.values() for k in kws}, key=len, reverse=True)) + r")(?![a-z])"
)
_KW_TO_NAME = {k: name for name, (_, kws) in LANGUAGES.items() for k in kws}

GENERIC_NAME = re.compile(r"^(video|file|movie|document|vid|img)[\s_\-]*\d*$", re.I)
# channel tags / site prefixes that uploaders stick on filenames
_JUNK = re.compile(
    r"(\[\s*@[\w.]+\s*\])|(@\w+)|((https?://|www\.)[\w.-]+)",
    re.I,
)


# "English Subs", "ESub", "Subtitles: English, Hindi" describe subtitles, not the spoken language
_SUBS = re.compile(
    r"(?<![a-z])(?:subs?|subtitles?)\s*:\s*[a-z]+(?:\s*[,/&]\s*[a-z]+)*"   # "Subtitles: English, Hindi"
    r"|(?<![a-z])[a-z]+\s*(?:e?subs?|subtitles?)(?![a-z])"                  # "English Subs", "ESub", "EngSub"
    r"|(?<![a-z])(?:subs?|subtitles?)(?![a-z])"                              # a bare "Sub"
)


def clean_name(s: str) -> str:
    s = _JUNK.sub(" ", s)
    s = re.sub(r"^[\s\-_.|:]+", "", s)
    return s.strip()


def language_names() -> list[str]:
    return sorted(LANGUAGES)


def is_video(file_name: str | None, mime: str | None = None) -> bool:
    if mime and mime.startswith("video/"):
        return True
    return bool(file_name) and Path(file_name).suffix.lower() in VIDEO_EXTS


def safe(name: str, max_bytes: int = 200) -> str:
    """Make `name` a legal single path component. Limits are in UTF-8 *bytes* because filesystems
    allow 255 bytes per name and one Malayalam/Tamil/Hindi character takes 3."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name.encode()) > max_bytes:
        name = name.encode()[:max_bytes].decode("utf-8", "ignore").strip(" .")
    return name or "Untitled"


# ---------- title / year ----------
def guess_title_year(file_name: str, caption: str | None) -> tuple[str, int | None]:
    from guessit import guessit  # imported lazily, it is slow to load

    candidates = [Path(file_name).stem if file_name else ""]
    if caption and caption.strip():
        candidates.append(caption.strip().splitlines()[0][:200])
    found: tuple[str, int | None] | None = None
    for c in candidates:
        c = clean_name(c)
        if not c or GENERIC_NAME.match(c):
            continue
        try:
            g = guessit(c, {"type": "movie"})
        except Exception:  # guessit can choke on odd captions
            continue
        title = g.get("title")
        if isinstance(title, list):
            title = title[0]
        if title and not GENERIC_NAME.match(str(title)):
            if isinstance(g.get("part"), int):
                title = f"{title} Part {g['part']}"
            year = g.get("year")
            if isinstance(year, list):
                year = year[0]
            year = int(year) if year else None
            title = str(title)
            if title.isascii() and title == title.lower():  # "some film" -> "Some Film" (filenames are often all lowercase)
                title = string.capwords(title)
            if found is None:
                found = (str(title).strip(), year)
            if year:  # the filename had no year but the caption does (or vice versa)
                return (found[0], year) if found[1] is None else found
    return found or ((Path(file_name).stem if file_name else "Untitled"), None)


# ---------- language detection ----------
def lang_from_text(*texts: str | None) -> str | None:
    """First language keyword mentioned in the filename/caption."""
    for t in texts:
        if not t:
            continue
        norm = re.sub(r"[._\-\[\]()+]", " ", t.lower())
        norm = re.sub(r"[,:/|&]", " ", _SUBS.sub(" ", norm))
        m = _KEYWORD_RE.search(norm)
        if m:
            return _KW_TO_NAME[m.group(1)]
    return None


def probe_audio(path: Path) -> list[dict]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index:stream_tags=language,title:stream_disposition=default",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return json.loads(out.stdout or "{}").get("streams", [])
    except Exception as e:  # ffprobe missing or file unreadable
        log.warning("ffprobe failed for %s: %s", path, e)
        return []


def lang_from_audio(path: Path) -> tuple[str | None, str]:
    streams = probe_audio(path)
    found: list[tuple[str, bool]] = []
    for s in streams:
        tags = s.get("tags", {}) or {}
        code = (tags.get("language") or "").lower()
        name = CODE_TO_NAME.get(code) or lang_from_text(tags.get("title"))
        if name:
            found.append((name, bool((s.get("disposition") or {}).get("default"))))
    if not found:
        return None, ""
    distinct = list(dict.fromkeys(n for n, _ in found))
    if len(distinct) == 1:
        return distinct[0], "audio track"
    default = next((n for n, d in found if d), distinct[0])
    return default, f"default audio track (also has {', '.join(n for n in distinct if n != default)})"


def tmdb_lookup(title: str, year: int | None) -> dict | None:
    from . import vault

    key = vault.tmdb_key()
    if not key:
        return None
    params = {"query": title, "include_adult": "false"}
    headers = {}
    if key.startswith("eyJ"):  # v4 read token
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    if year:
        params["year"] = str(year)
    try:
        r = httpx.get("https://api.themoviedb.org/3/search/movie", params=params, headers=headers, timeout=15)
        r.raise_for_status()
        results = r.json().get("results") or []
        if not results and year:  # year in filename is sometimes off by one
            params.pop("year")
            r = httpx.get("https://api.themoviedb.org/3/search/movie", params=params, headers=headers, timeout=15)
            r.raise_for_status()
            results = r.json().get("results") or []
        return results[0] if results else None
    except Exception as e:
        log.warning("TMDB lookup failed: %s", e)
        return None


# ---------- main entry ----------
def analyse(path: Path, file_name: str, caption: str | None, settings: dict,
            override: str | None = None, hint: str | None = None) -> dict:
    """`hint` is a language the download source reported itself (e.g. yt-dlp metadata): it is only
    used when none of the configured methods found one."""
    title, year = guess_title_year(file_name, caption)
    tmdb = None
    language, source = None, ""

    if override:
        language, source = override, "set manually"
    else:
        order = settings.get("language_order")
        for step in (["filename", "audio", "tmdb"] if order is None else order):
            if step == "filename":
                language = lang_from_text(file_name, caption)
                source = "filename/caption"
            elif step == "audio":
                language, source = lang_from_audio(path)
            elif step == "tmdb":
                tmdb = tmdb or tmdb_lookup(title, year)
                if tmdb and tmdb.get("original_language"):
                    language = CODE_TO_NAME.get(tmdb["original_language"], tmdb["original_language"].upper())
                    source = "TMDB original language"
            if language:
                break

    # Use TMDB's clean title/year when we have a key
    tmdb = tmdb or tmdb_lookup(title, year)
    if tmdb:
        title = tmdb.get("title") or title
        rd = tmdb.get("release_date") or ""
        if rd[:4].isdigit():
            year = int(rd[:4])

    if not language and hint:
        language, source = hint, "site metadata"
    if not language:
        language, source = settings.get("fallback_language") or "Unsorted", "not detected"

    return {"title": title, "year": year, "language": language, "language_source": source}


TEMPLATE_FIELDS = ("language", "title", "year", "ext")
_FIELD = re.compile(r"\{(\w+)\}")


def validate_template(tpl: str) -> str | None:
    """Return a human-readable problem with a path template, or None if it is fine."""
    if "{title}" not in tpl:
        return "Template must contain {title}"
    if any(part in ("..", ".") for part in re.split(r"[\\/]", tpl)):
        return "Template must not contain '.' or '..' folders"
    bad = sorted({m for m in _FIELD.findall(tpl) if m not in TEMPLATE_FIELDS})
    if bad:
        return "Unknown placeholder " + ", ".join("{%s}" % b for b in bad) + \
               " - use " + ", ".join("{%s}" % f for f in TEMPLATE_FIELDS)
    return None


def build_dest(info: dict, ext: str, settings: dict) -> Path:
    tpl = settings.get("path_template") or config.DEFAULTS["path_template"]
    if validate_template(tpl):  # e.g. a bad PATH_TEMPLATE in .env: don't lose the download over it
        log.warning("Ignoring invalid path template %r: %s", tpl, validate_template(tpl))
        tpl = "{language}/{title} ({year})/{title} ({year}){ext}"
    year = info.get("year")
    if not year:  # drop " ({year})" bits cleanly
        tpl = re.sub(r"\s*\(\{year\}\)", "", tpl).replace("{year}", "")
    values = {"language": info.get("language") or "", "title": info.get("title") or "", "year": str(year or ""), "ext": ""}
    parts = [p for p in re.split(r"[\\/]", tpl) if p]
    ext = ext.lower()
    rendered = []
    for i, p in enumerate(parts):
        s = _FIELD.sub(lambda m: values[m.group(1)], p)  # plain substitution, never str.format
        if i == len(parts) - 1:
            rendered.append(safe(s, max_bytes=min(200, 250 - len(ext.encode()))) + ext)
        else:
            rendered.append(safe(s))
    return config.MEDIA_ROOT.joinpath(*rendered)


def unique(path: Path) -> Path:
    if not path.exists():
        return path
    i = 1
    while True:
        p = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not p.exists():
            return p
        i += 1


_move_lock = threading.Lock()


def move_into_place(src: Path, dest: Path) -> Path:
    """Move a finished download onto the NAS.

    The file is first moved/copied to a hidden temp name beside its destination, then renamed into
    place, so Jellyfin/Plex never see a half-copied movie. Picking a free name and the final rename
    happen under a lock so two downloads of the same film can't overwrite each other."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".incoming-{uuid.uuid4().hex[:8]}.partial"
    try:
        shutil.move(str(src), str(tmp))  # plain rename on the same filesystem, copy across disks
    except BaseException:
        if src.exists():  # a copy was interrupted: the original is intact, drop the partial copy
            tmp.unlink(missing_ok=True)
        raise
    try:
        with _move_lock:
            final = unique(dest)
            os.replace(tmp, final)
        return final
    except BaseException:
        if not src.exists():  # never leave the user's only copy under a hidden temp name
            try:
                shutil.move(str(tmp), str(src))
            except OSError:
                log.error("Could not restore %s; the file is at %s", src, tmp)
        raise
