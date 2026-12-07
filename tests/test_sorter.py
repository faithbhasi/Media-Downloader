import pytest

from app import config, sorter


# ---------- safe() ----------
def test_safe_removes_illegal_characters():
    assert sorter.safe('a<b>c:d"e/f\\g|h?i*j') == "a b c d e f g h i j"
    assert sorter.safe("  ..Movie.. ") == "Movie"
    assert sorter.safe("") == "Untitled"


def test_safe_limits_bytes_not_characters():
    # One Malayalam letter is 3 bytes in UTF-8; 180 of them are 540 bytes and cannot be a file name.
    name = sorter.safe("ക" * 180)
    assert len(name.encode()) <= 200
    assert name == "ക" * (200 // 3)  # cut on a character boundary, still valid UTF-8


def test_long_indian_language_names_can_be_created_on_disk(tmp_path):
    title = "കുമ്പളങ്ങി നൈറ്റ്സ് " * 12
    dest = sorter.build_dest({"title": title, "year": 2019, "language": "Malayalam"}, ".mkv", {})
    for part in dest.relative_to(config.MEDIA_ROOT).parts:
        assert len(part.encode()) <= 255, part
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"x")  # the original code died here with "File name too long"
    assert dest.suffix == ".mkv"


# ---------- title / year ----------
@pytest.mark.parametrize("name,title,year", [
    ("Kumbalangi.Nights.2019.Malayalam.1080p.WEB-DL.x264.mkv", "Kumbalangi Nights", 2019),
    ("Vikram (2022) Tamil 720p HDRip.mkv", "Vikram", 2022),
    ("[@SomeChannel] Dune.Part.Two.2024.1080p.mkv", "Dune Part 2", 2024),
])
def test_title_and_year(name, title, year):
    assert sorter.guess_title_year(name, None) == (title, year)


def test_year_taken_from_caption_when_filename_has_none():
    assert sorter.guess_title_year("Drishyam.1080p.mkv", "Drishyam (2013) Malayalam") == ("Drishyam", 2013)


def test_generic_telegram_names_fall_back_to_caption():
    assert sorter.guess_title_year("video_123.mp4", "Premam 2015 Malayalam HD")[0] == "Premam"


# ---------- language from text ----------
@pytest.mark.parametrize("text,lang", [
    ("Movie.2019.Malayalam.1080p.mkv", "Malayalam"),
    ("Movie 2019 Tamil + Telugu Dual Audio", "Tamil"),
    ("Movie.2019.Hindi.mkv", "Hindi"),
    ("Movie.2019.1080p.mkv", None),
    ("Tamarind.Chronicles.2019.mkv", None),  # keywords only match whole words
])
def test_language_from_text(text, lang):
    assert sorter.lang_from_text(text) == lang


@pytest.mark.parametrize("text,lang", [
    # subtitle languages are not the spoken language
    ("Movie.2019.1080p.ESub.English.Subtitles.Malayalam.mkv", "Malayalam"),
    ("Movie.2019.Malayalam.1080p.English.Subs.mkv", "Malayalam"),
    ("Vikram 2022 Tamil [Eng Sub].mkv", "Tamil"),
    ("Languages: Hindi | Subtitles: English, Spanish", "Hindi"),
    ("Movie 2019 EngSub Telugu", "Telugu"),
    ("Movie.2019.English.1080p.mkv", "English"),  # a real English release is still English
])
def test_subtitle_words_do_not_decide_language(text, lang):
    assert sorter.lang_from_text(text) == lang


# ---------- audio track (real ffprobe on a real file) ----------
def test_language_from_audio_track(sample_video):
    assert sorter.lang_from_audio(sample_video) == ("Malayalam", "audio track")


def test_audio_probe_of_garbage_file_does_not_crash(tmp_path):
    f = tmp_path / "junk.mkv"
    f.write_bytes(b"not a video")
    assert sorter.lang_from_audio(f) == (None, "")


# ---------- analyse() ----------
SETTINGS = {"language_order": ["filename", "audio", "tmdb"], "fallback_language": "Unsorted"}


def test_analyse_prefers_filename_then_audio(sample_video):
    r = sorter.analyse(sample_video, "Movie.2019.Tamil.mkv", None, SETTINGS)
    assert (r["language"], r["language_source"]) == ("Tamil", "filename/caption")
    r = sorter.analyse(sample_video, "Movie.2019.mkv", None, SETTINGS)
    assert (r["language"], r["language_source"]) == ("Malayalam", "audio track")


def test_analyse_respects_user_order(sample_video):
    r = sorter.analyse(sample_video, "Movie.2019.Tamil.mkv", None, {**SETTINGS, "language_order": ["audio", "filename"]})
    assert r["language"] == "Malayalam"


def test_empty_order_means_no_detection_not_default_order(sample_video):
    # Unticking every method used to silently fall back to all three; the audio track would have won here.
    r = sorter.analyse(sample_video, "Movie.2019.mkv", None, {**SETTINGS, "language_order": []})
    assert (r["language"], r["language_source"]) == ("Unsorted", "not detected")


def test_manual_override_wins(sample_video):
    r = sorter.analyse(sample_video, "Movie.2019.Tamil.mkv", None, SETTINGS, override="Hindi")
    assert (r["language"], r["language_source"]) == ("Hindi", "set manually")


def test_site_language_hint_is_last_resort(tmp_path):
    f = tmp_path / "x.mkv"
    f.write_bytes(b"x")
    assert sorter.analyse(f, "Movie.2019.mkv", None, SETTINGS, hint="Korean")["language"] == "Korean"
    assert sorter.analyse(f, "Movie.2019.Tamil.mkv", None, SETTINGS, hint="Korean")["language"] == "Tamil"


def test_tmdb_code_for_cantonese_maps_to_chinese():
    assert sorter.CODE_TO_NAME["cn"] == "Chinese"
    assert sorter.CODE_TO_NAME["ml"] == "Malayalam"


# ---------- path template ----------
def test_default_layout_is_jellyfin_friendly():
    d = sorter.build_dest({"title": "Kumbalangi Nights", "year": 2019, "language": "Malayalam"}, ".MKV", {})
    assert d == config.MEDIA_ROOT / "Malayalam" / "Kumbalangi Nights (2019)" / "Kumbalangi Nights (2019).mkv"


def test_unknown_year_is_dropped_cleanly():
    d = sorter.build_dest({"title": "Some Film", "year": None, "language": "Tamil"}, ".mp4", {})
    assert d == config.MEDIA_ROOT / "Tamil" / "Some Film" / "Some Film.mp4"


def test_title_cannot_escape_the_library():
    d = sorter.build_dest({"title": "../../etc/passwd", "year": 2000, "language": "../x"}, ".mkv", {})
    assert config.MEDIA_ROOT in d.parents and ".." not in d.relative_to(config.MEDIA_ROOT).parts


@pytest.mark.parametrize("tpl,ok", [
    ("{language}/{title} ({year})/{title} ({year}){ext}", True),
    ("{title}{ext}", True),
    ("Movies/{title}", True),
    ("{language}/{year}", False),            # no {title}
    ("{title}/../x", False),
    ("{language}/{title} {quality}", False),  # unknown placeholder
    ("{title.__class__}", False),
])
def test_validate_template(tpl, ok):
    assert (sorter.validate_template(tpl) is None) == ok


def test_bad_template_from_env_falls_back_instead_of_failing_a_finished_download():
    # used to raise KeyError *after* the whole movie had been downloaded
    d = sorter.build_dest({"title": "T", "year": 2020, "language": "Tamil"}, ".mkv",
                          {"path_template": "{language}/{title} {quality}/{title}{ext}"})
    assert d == config.MEDIA_ROOT / "Tamil" / "T (2020)" / "T (2020).mkv"


def test_template_is_not_a_format_string():
    d = sorter.build_dest({"title": "{0.__class__}", "year": 2020, "language": "Tamil"}, ".mkv", {})
    assert d.parent.name == "{0.__class__} (2020)"  # a title that looks like a placeholder is just text
    assert "class" not in d.parent.name.replace("__class__", "")


# ---------- moving onto the NAS ----------
def test_move_into_place_creates_folders_and_never_overwrites(tmp_path):
    dest = config.MEDIA_ROOT / "Tamil" / "Vikram (2022)" / "Vikram (2022).mkv"
    a, b = tmp_path / "a.part", tmp_path / "b.part"
    a.write_bytes(b"first")
    b.write_bytes(b"second")
    one = sorter.move_into_place(a, dest)
    two = sorter.move_into_place(b, dest)
    assert one == dest and two.name == "Vikram (2022) (1).mkv"
    assert one.read_bytes() == b"first" and two.read_bytes() == b"second"
    assert not a.exists() and not b.exists()


def test_no_temp_files_left_beside_the_movie(tmp_path):
    src = tmp_path / "s.part"
    src.write_bytes(b"x")
    dest = config.MEDIA_ROOT / "L" / "M" / "M.mkv"
    sorter.move_into_place(src, dest)
    assert [p.name for p in dest.parent.iterdir()] == ["M.mkv"]


def test_failed_move_keeps_the_source(tmp_path, monkeypatch):
    src = tmp_path / "s.part"
    src.write_bytes(b"precious")
    monkeypatch.setattr(sorter.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("nope")))
    with pytest.raises(PermissionError):
        sorter.move_into_place(src, config.MEDIA_ROOT / "L" / "M" / "M.mkv")
    assert src.read_bytes() == b"precious"  # restored, not stranded under a hidden temp name
    assert not list((config.MEDIA_ROOT / "L" / "M").glob(".incoming-*"))


def test_concurrent_moves_of_same_movie_do_not_clobber(tmp_path, monkeypatch):
    import threading
    import time
    real_replace = sorter.os.replace
    # widen the window between "pick a free name" and "rename into place" so a missing lock cannot get lucky
    monkeypatch.setattr(sorter.os, "replace", lambda a, b: (time.sleep(0.03), real_replace(a, b))[1])
    dest = config.MEDIA_ROOT / "L" / "M" / "M.mkv"
    results, errs = [], []
    files = []
    for i in range(8):
        f = tmp_path / f"{i}.part"
        f.write_bytes(str(i).encode() * 100)
        files.append(f)

    def go(f):
        try:
            results.append(sorter.move_into_place(f, dest))
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ts = [threading.Thread(target=go, args=(f,)) for f in files]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert len(set(results)) == 8
    assert sorted(p.read_bytes()[:1] for p in results) == sorted(str(i).encode() for i in range(8))
