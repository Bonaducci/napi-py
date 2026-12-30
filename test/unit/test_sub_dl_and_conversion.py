import os
from os import path
from urllib.error import HTTPError

from napi.api import _build_url
from napi.encoding import decode_subs, encode_subs
from napi.read_7z import un7zip_api_response

TEST_SUBS_7Z = "test/resources/DunkirkSubtitles.7zip"


def _get_project_dir(file_: str) -> str:
    curr_dir = os.path.dirname(os.path.realpath(file_))
    code_directory, proj_dir, _ = curr_dir.rpartition("napi-py")
    return path.join(code_directory, proj_dir)


def test_should_generate_correct_url():
    movie_hash = "6e7d92a7c0f40706067248d50d3b1d5a"
    expected_url = "http://napiprojekt.pl/unit_napisy/dl.php?l=PL&f=6e7d92a7c0f40706067248d50d3b1d5a&t=c6705&v=other&kolejka=false&nick=&pass=&napios={}".format(
        os.name
    )
    actual_url = _build_url(movie_hash)
    assert expected_url == actual_url
    assert "l=EN" in _build_url(movie_hash, lang="eng")


def test_download_for_retries_after_rate_limit_and_paces_requests(monkeypatch):
    import napi.api as api

    clock = [0.0]
    calls = [0]
    sleeps = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self):
            return b"subtitle"

    def rate_limited(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            raise HTTPError("http://napiprojekt.pl", 429, "Too Many Requests", {"Retry-After": "2"}, None)
        return FakeResponse()

    monkeypatch.setattr(api, "_next_request_at", 0.0)
    monkeypatch.setattr(api.time, "monotonic", lambda: clock[0])

    def fake_sleep(delay):
        sleeps.append(delay)
        clock[0] += delay
        return False

    monkeypatch.setattr(api, "wait_for_cancellation", fake_sleep)
    monkeypatch.setattr(api.request, "urlopen", rate_limited)

    assert api.download_for("a" * 32) == b"subtitle"
    assert calls[0] == 2
    assert sum(sleeps) == 10

    api.download_for("b" * 32)

    assert calls[0] == 3
    assert sum(sleeps) == 20


def test_download_for_uses_exponential_backoff_without_retry_after(monkeypatch):
    import napi.api as api

    clock = [0.0]
    calls = [0]
    sleeps = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self):
            return b"subtitle"

    def rate_limited(*args, **kwargs):
        calls[0] += 1
        if calls[0] < 3:
            raise HTTPError("http://napiprojekt.pl", 429, "Too Many Requests", None, None)
        return FakeResponse()

    monkeypatch.setattr(api, "_next_request_at", 0.0)
    monkeypatch.setattr(api.time, "monotonic", lambda: clock[0])

    def fake_sleep(delay):
        sleeps.append(delay)
        clock[0] += delay
        return False

    monkeypatch.setattr(api, "wait_for_cancellation", fake_sleep)
    monkeypatch.setattr(api.request, "urlopen", rate_limited)

    assert api.download_for("a" * 32) == b"subtitle"
    assert calls[0] == 3
    assert sleeps == [60, 120]


def test_should_unpack_downloaded_7zip():
    subs_path = path.join(_get_project_dir(__file__), TEST_SUBS_7Z)
    with open(subs_path, "rb") as input_file:
        compressed_content = input_file.read()
    sub_bin_content = un7zip_api_response(compressed_content)
    expected_phrase = b"GrupaHatak.pl"
    assert expected_phrase in sub_bin_content


def test_should_encode_subtitles_correctly():
    subs_path = path.join(_get_project_dir(__file__), TEST_SUBS_7Z)
    with open(subs_path, "rb") as input_file:
        compressed_content = input_file.read()
    sub_bin_content = un7zip_api_response(compressed_content)
    _, sub_utf8_content = decode_subs(sub_bin_content)
    expected_phrases = ["Tłumaczenie", "Dunkierką", "Francuzów", "Uwięzieni"]
    for expected_phrase in expected_phrases:
        assert expected_phrase in sub_utf8_content


def test_output_subtitles_use_utf8_for_polish_characters():
    text = "Zażółć gęślą jaźń"

    target_encoding, encoded = encode_subs(text)

    assert target_encoding == "UTF-8-SIG"
    assert encoded.startswith(b"\xef\xbb\xbf")
    assert encoded.decode("utf-8-sig") == text


def test_info_and_warning_log_messages_are_colored():
    import logging

    from napi.main import PROGRESS_LEVEL, _ColorFormatter

    formatter = _ColorFormatter(color_enabled=True)
    info = logging.LogRecord("test", logging.INFO, "", 0, "Downloading", (), None)
    progress = logging.LogRecord("test", PROGRESS_LEVEL, "", 0, "Saved subtitle", (), None)
    warning = logging.LogRecord("test", logging.WARNING, "", 0, "Catalog unavailable", (), None)

    assert "\x1b[1;36mINFO\x1b[0m" in formatter.format(info)
    assert "\x1b[1;36mDownloading\x1b[0m" in formatter.format(info)
    assert "\x1b[32mPROGRESS\x1b[0m" in formatter.format(progress)
    assert "\x1b[32mSaved subtitle\x1b[0m" in formatter.format(progress)
    assert "\x1b[33mWARNING\x1b[0m" in formatter.format(warning)
    assert "\x1b[33mCatalog unavailable\x1b[0m" in formatter.format(warning)


def test_move_subs_to_movie_saves_next_to_video_by_default(tmp_path):
    from pathlib import Path

    from napi import NapiPy

    movie_path = tmp_path / "Episode 1.mkv"
    temporary_subtitle = tmp_path / "downloaded.srt"
    temporary_subtitle.write_text("subtitle", encoding="utf-8")

    target_path = NapiPy().move_subs_to_movie(str(temporary_subtitle), str(movie_path))

    assert target_path == str(tmp_path / "Episode 1.srt")
    assert Path(target_path).read_text(encoding="utf-8") == "subtitle"
    assert not temporary_subtitle.exists()


def test_legacy_italic_slash_markers_become_srt_tags():
    from napi.subtitle_format import normalize_legacy_italics

    subtitles = "1\r\n00:00:01,000 --> 00:00:02,000\r\n/Zażółć/\r\n/gęślą\r\nNormal text\r\n"

    normalized = normalize_legacy_italics(subtitles)

    assert normalized == "1\r\n00:00:01,000 --> 00:00:02,000\r\n<i>Zażółć</i>\r\n<i>gęślą</i>\r\nNormal text\r\n"


def test_ocr_markup_removes_font_tags_and_font_wrapped_bold():
    from napi.subtitle_format import normalize_ocr_subtitle_markup

    subtitles = (
        '<font face="Open Sans Semibold" size="35"><b>Now then, in recognition of\n'
        "your outstanding abilities,</b></font> <font>plain</font> <b>keep bold</b>"
    )

    assert normalize_ocr_subtitle_markup(subtitles) == (
        "Now then, in recognition of\nyour outstanding abilities, plain <b>keep bold</b>"
    )


def test_microdvd_subtitles_convert_frames_breaks_and_formatting_to_srt():
    from napi.subtitle_format import convert_microdvd_to_srt, is_microdvd_subtitle

    subtitles = "{2069}{2155}/Zażółć|{y:b}GĘŚLĄ\n"

    assert is_microdvd_subtitle(subtitles)
    assert convert_microdvd_to_srt(subtitles, 24000 / 1001) == (
        "1\n00:01:26,295 --> 00:01:29,881\n<i>Zażółć</i>\n<b>GĘŚLĄ</b>\n"
    )


def test_microdvd_embedded_frame_rate_overrides_video_frame_rate():
    from napi.subtitle_format import convert_microdvd_to_srt

    subtitles = "{1}{1}25.000\n{25}{50}Subtitle\n"

    assert convert_microdvd_to_srt(subtitles, 24000 / 1001) == ("1\n00:00:01,000 --> 00:00:02,000\nSubtitle\n")


def test_microdvd_conversion_skips_reversed_cues_and_keeps_valid_cues():
    from napi.subtitle_format import convert_microdvd_to_srt

    subtitles = "{100}{50}Invalid cue\n{75}{125}Valid cue\n"

    assert convert_microdvd_to_srt(subtitles, 25.0) == ("1\n00:00:03,000 --> 00:00:05,000\nValid cue\n")


def test_microdvd_conversion_rejects_file_with_only_reversed_cues():
    import pytest

    from napi.subtitle_format import convert_microdvd_to_srt

    with pytest.raises(ValueError, match="MicroDVD subtitle contains no valid cues"):
        convert_microdvd_to_srt("{100}{50}Invalid cue\n", 25.0)


def test_microdvd_translator_and_proofreader_credits_are_preserved():
    from napi.subtitle_format import convert_microdvd_to_srt
    from napi.subtitle_sync import parse_subtitles

    source = "{1}{1}25.000\n{2258}{2338}Tłumaczenie - joozeek|Korekta - Igloo666, cuma\n"

    converted = convert_microdvd_to_srt(source, 25.0)
    cue = parse_subtitles(converted)[0]

    assert "00:01:30,320 --> 00:01:33,520" in converted
    assert cue.text == "Tłumaczenie - joozeek\nKorekta - Igloo666, cuma"


def test_common_text_subtitle_formats_convert_to_srt():
    from napi.subtitle_format import convert_subtitle_to_srt
    from napi.subtitle_sync import parse_subtitles

    cases = [
        (
            "MPL2",
            "[10][25]First line|Second line",
            [(1.0, 2.5, "First line\nSecond line")],
        ),
        (
            "SubStation Alpha",
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.20,0:00:02.30,Default,,0,0,0,,{\\i1}Hello\\Nworld{\\i0}\n",
            [(1.2, 2.3, "<i>Hello\nworld</i>")],
        ),
        (
            "SBV",
            "0:00:01.000,0:00:02.500\nFirst line\nSecond line\n",
            [(1.0, 2.5, "First line\nSecond line")],
        ),
        (
            "SubViewer",
            "[INFORMATION]\n[SUBTITLE]\n00:00:01.00,00:00:02.50\nHello\n",
            [(1.0, 2.5, "Hello")],
        ),
        (
            "SubRip/WebVTT",
            "WEBVTT\n\nintro\n00:00:01.000 --> 00:00:02.500 align:start\nHello\n",
            [(1.0, 2.5, "Hello")],
        ),
        (
            "TMPlayer",
            "00:00:01:First line|Second line\n00:00:03:Next\n",
            [
                (1.0, 3.0, "First line\nSecond line"),
                (3.0, 5.0, "Next"),
            ],
        ),
    ]

    for expected_format, source, expected_cues in cases:
        subtitle_format, converted = convert_subtitle_to_srt(source)
        assert subtitle_format == expected_format
        assert [(cue.start, cue.end, cue.text) for cue in parse_subtitles(converted)] == expected_cues
