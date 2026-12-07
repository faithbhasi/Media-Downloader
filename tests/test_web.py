import httpx
import pytest

from app import web

DATA = bytes(range(256)) * 4096  # 1 MiB of predictable bytes


def noop(*_):
    pass


# ---------- link parsing ----------
@pytest.mark.parametrize("url,expected", [
    ("https://t.me/somechannel/123", ("somechannel", 123)),
    ("http://t.me/somechannel/123?single", ("somechannel", 123)),
    ("https://telegram.me/somechannel/9", ("somechannel", 9)),
    ("https://t.me/s/somechannel/55", ("somechannel", 55)),
    ("https://t.me/c/1234567890/77", (-1001234567890, 77)),
    ("https://t.me/c/1234567890/5/77", (-1001234567890, 77)),   # message inside a forum topic
    ("https://t.me/somechannel", None),
    ("https://t.me/joinchat/AAAA", None),
    ("https://example.com/somechannel/123", None),
])
def test_parse_tme_link(url, expected):
    assert web.parse_tme_link(url) == expected


@pytest.mark.parametrize("raw,ok", [("https://a.com/x.mkv", True), ("  http://a.com  ", True), ("HTTPS://A.COM/x", True),
                                    ("ftp://a.com/x", False), ("a.com/x", False), ("", False), ("https://", False),
                                    ("javascript:alert(1)", False), ("file:///etc/passwd", False)])
def test_clean_url(raw, ok):
    if ok:
        assert web.clean_url(raw) == raw.strip()
    else:
        with pytest.raises(ValueError):
            web.clean_url(raw)


def test_filename_from_headers():
    h = lambda **k: httpx.Headers({kk.replace("_", "-"): v for kk, v in k.items()})
    assert web.filename_from_headers("http://x/a/b.mkv", h()) == "b.mkv"
    assert web.filename_from_headers("http://x/a/My%20Movie.mp4?token=1", h()) == "My Movie.mp4"
    assert web.filename_from_headers("http://x/dl", h(content_disposition='attachment; filename="Film 2020.mkv"')) == "Film 2020.mkv"
    assert web.filename_from_headers("http://x/dl", h(content_disposition="attachment; filename*=UTF-8''%E0%B4%95%E0%B4%A5.mkv")) == "കഥ.mkv"
    assert web.filename_from_headers("http://x/dl", h(content_type="video/mp4")) == "dl.mp4"
    assert web.filename_from_headers("http://x/", h(content_type="video/x-matroska")).endswith(".mkv")
    assert web.filename_from_headers("http://x/a/..%2f..%2fetc%2fpasswd", h()).count("/") == 0


# ---------- probe ----------
async def test_probe_direct_file(web_server):
    web_server.put("movie.mkv", DATA)
    r = await web.probe(f"{web_server.base}/files/movie.mkv")
    assert (r["kind"], r["name"], r["size"], r["video"]) == ("file", "movie.mkv", len(DATA), True)


async def test_probe_uses_content_disposition_name(web_server):
    web_server.put("anything.bin", DATA)
    r = await web.probe(f"{web_server.base}/attach/anything.bin")
    assert r["kind"] == "file" and r["name"] == "Kumbalangi Nights 2019 Malayalam.mkv"


async def test_probe_html_page_is_a_site(web_server):
    assert (await web.probe(f"{web_server.base}/page"))["kind"] == "site"


async def test_probe_http_errors(web_server):
    with pytest.raises(web.DownloadError) as e:
        await web.probe(f"{web_server.base}/missing")
    assert "404" in str(e.value) and not e.value.retryable
    with pytest.raises(web.DownloadError) as e:
        await web.probe(f"{web_server.base}/broken")
    assert e.value.retryable


async def test_probe_unreachable_host_is_retryable():
    with pytest.raises(web.DownloadError) as e:
        await web.probe("http://127.0.0.1:1/x.mkv")
    assert e.value.retryable and "127.0.0.1" in str(e.value)


# ---------- direct download + resume ----------
async def test_download_file_plain(web_server, tmp_path):
    web_server.put("movie.mkv", DATA)
    part, seen = tmp_path / "a.part", []
    n = await web.download_file(f"{web_server.base}/files/movie.mkv", part, lambda d, t, s: seen.append((d, t)))
    assert n == len(DATA) and part.read_bytes() == DATA
    assert seen[-1] == (len(DATA), len(DATA))


async def test_download_file_resumes_with_range(web_server, tmp_path):
    web_server.put("movie.mkv", DATA)
    part = tmp_path / "a.part"
    part.write_bytes(DATA[:300_000])
    await web.download_file(f"{web_server.base}/files/movie.mkv", part, noop)
    assert part.read_bytes() == DATA
    assert ("/files/movie.mkv", "bytes=300000-") in web_server.requests


async def test_download_file_restarts_when_server_ignores_range(web_server, tmp_path):
    web_server.put("movie.mkv", DATA)
    part = tmp_path / "a.part"
    part.write_bytes(b"garbage-prefix")
    await web.download_file(f"{web_server.base}/norange/movie.mkv", part, noop)
    assert part.read_bytes() == DATA  # not "garbage-prefix" + full file


async def test_download_file_already_complete(web_server, tmp_path):
    web_server.put("movie.mkv", DATA)
    part = tmp_path / "a.part"
    part.write_bytes(DATA)
    assert await web.download_file(f"{web_server.base}/files/movie.mkv", part, noop) == len(DATA)
    assert part.read_bytes() == DATA


async def test_truncated_connection_is_detected_not_saved_as_a_movie(web_server, tmp_path):
    web_server.put("movie.mkv", DATA)
    part = tmp_path / "a.part"
    with pytest.raises(web.DownloadError) as e:
        await web.download_file(f"{web_server.base}/flaky/movie.mkv", part, noop)  # first hit: sends half then hangs up
    assert e.value.retryable
    assert 0 < part.stat().st_size < len(DATA)
    await web.download_file(f"{web_server.base}/flaky/movie.mkv", part, noop)       # second hit: resumes the rest
    assert part.read_bytes() == DATA


async def test_download_file_http_error(web_server, tmp_path):
    with pytest.raises(web.DownloadError) as e:
        await web.download_file(f"{web_server.base}/missing", tmp_path / "a.part", noop)
    assert not e.value.retryable
