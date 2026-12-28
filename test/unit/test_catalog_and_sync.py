import pytest

from napi.catalog import (
    CatalogError,
    CatalogVerificationError,
    SubtitleCandidate,
    _catalog_candidates,
    catalog_page_from_search_html,
    catalog_search_data,
    find_best_candidate,
    parse_video_name,
    rank_candidates_by_duration,
    search_candidates,
)
from napi.subtitle_sync import parse_subtitles, read_reference_subtitles, synchronize_subtitle_file


def _catalog_row(movie_hash, duration, downloads):
    return """
    <tr title="Subtitle information">
      <td><p>released</p><p>size</p><p>unused</p><p>{}</p></td>
      <td><span>{} downloads</span><a class="tableA" href="napiprojekt:{}">Download</a></td>
    </tr>
    """.format(duration, downloads, movie_hash)


def test_catalog_candidates_include_duration_and_download_count():
    html = _catalog_row("a" * 32, "00:59:30", "1 250")

    candidates = _catalog_candidates(html)

    assert len(candidates) == 1
    assert candidates[0].movie_hash == "a" * 32
    assert candidates[0].duration_seconds == 3570
    assert candidates[0].downloads == 1250


def test_catalog_candidates_include_rows_without_title_attributes():
    html = _catalog_row("a" * 32, "00:59:30", "1 250").replace('<tr title="Subtitle information">', "<tr>")

    candidates = _catalog_candidates(html)

    assert len(candidates) == 1
    assert candidates[0].movie_hash == "a" * 32
    assert candidates[0].duration_seconds == 3570
    assert candidates[0].downloads == 1250


def test_catalog_candidates_parse_downloads_from_unlabeled_final_cell():
    html = """
    <tr>
      <td><p><a href="napiprojekt:{}">Episode</a></p></td>
      <td><p>549.8 MiB</p></td>
      <td><p>23.976</p></td>
      <td><p>00:52:30.336</p></td>
      <td><p>joozeek</p></td>
      <td><p>2010-09-30</p></td>
      <td><p>69158</p></td>
    </tr>
    """.format("a" * 32)

    candidates = _catalog_candidates(html)

    assert len(candidates) == 1
    assert candidates[0].downloads == 69158


def test_best_candidate_prefers_downloads_among_similar_lengths():
    candidates = [
        SubtitleCandidate("a" * 32, 3700, 5000, 0),
        SubtitleCandidate("b" * 32, 3610, 300, 1),
        SubtitleCandidate("c" * 32, 3590, 700, 2),
    ]

    selected = find_best_candidate(candidates, 3600)

    assert selected is candidates[2]


def test_best_candidate_prefers_closest_runtime_over_download_count():
    candidates = [
        SubtitleCandidate("a" * 32, 3610, 5000, 0),
        SubtitleCandidate("b" * 32, 3601, 10, 1),
    ]

    selected = find_best_candidate(candidates, 3600)

    assert selected is candidates[1]


def test_duration_ranking_falls_back_to_closest_candidates_outside_tolerance():
    candidates = [
        SubtitleCandidate("a" * 32, 7500, 5000, 0),
        SubtitleCandidate("b" * 32, 7600, 9000, 1),
        SubtitleCandidate("c" * 32, 6000, 10000, 2),
    ]

    ranked = rank_candidates_by_duration(candidates, 7203)

    assert ranked == [candidates[0], candidates[1], candidates[2]]


def test_parse_video_name_extracts_series_title_and_episode():
    title, is_episode, season, episode, year = parse_video_name(
        "Boardwalk Empire S01 E01.1080p.BluRay.10Bit.DDP5.1.H265-d3g.mkv"
    )

    assert title == "Boardwalk Empire"
    assert is_episode is True
    assert (season, episode, year) == (1, 1, None)


def test_parse_video_name_recognizes_anime_numbered_episodes():
    title, is_episode, season, episode, year = parse_video_name(
        "Fullmetal Alchemist - 01 - Those Who Challenge The Sun   [DarkDream].mkv"
    )

    assert title == "Fullmetal Alchemist"
    assert is_episode is True
    assert (season, episode, year) == (1, 1, None)

    title, is_episode, season, episode, year = parse_video_name(
        "Fullmetal Alchemist (2003) - 01 - Those Who Challenge The Sun.mkv"
    )
    assert title == "Fullmetal Alchemist"
    assert is_episode is True
    assert (season, episode, year) == (1, 1, 2003)


def test_parse_video_name_keeps_numeric_title_and_parses_following_release_year():
    title, is_episode, season, episode, year = parse_video_name("1917 2019 BluRay 2160p UHD AV1.mkv")

    assert title == "1917"
    assert is_episode is False
    assert (season, episode, year) == (None, None, 2019)


def test_search_candidates_looks_up_episode_catalog_page(monkeypatch, caplog):
    import logging

    import napi.catalog as catalog

    movie_path = "Boardwalk Empire S01 E01.1080p.BluRay.mkv"
    search_html = '<a class="movieTitleCat" href="/napisy-20753-boardwalk-empire">Boardwalk Empire</a>'
    page_html = _catalog_row("d" * 32, "01:00:00", "700")
    calls = []

    def fake_download(url, data=None):
        calls.append((url, data))
        if data is not None:
            assert b"queryString=Boardwalk+Empire" in data
            assert b"queryKind=1" in data
            assert b"queryYear=2003" in data
            return search_html.encode("utf-8")
        return page_html.encode("utf-8")

    monkeypatch.setattr(catalog, "_download", fake_download)
    monkeypatch.setattr(
        catalog,
        "search_filmweb_match",
        lambda *_args, **_kwargs: catalog.FilmwebMatch(("Boardwalk Empire",), None, None),
    )
    caplog.set_level(logging.INFO, logger="napi.catalog")

    candidates = search_candidates(movie_path, year=2003)

    assert calls[0][0] == catalog.CATALOG_SEARCH_URL
    assert calls[1][0].endswith("20753-boardwalk-empire-s01e01")
    assert "Using Napiprojekt catalog page: {}".format(calls[1][0]) in caplog.text
    assert candidates[0].movie_hash == "d" * 32
    assert candidates[0].downloads == 700


def test_filmweb_titles_are_used_to_choose_among_catalog_results():
    search_html = """
    <div class="search-result">
      <a class="movieTitleCat" href="/napisy-100-tekken-blood-vengeance">Tekken Blood Vengeance</a>
      <a href="https://www.filmweb.pl/film/Tekken-2011-29876">Filmweb</a>
    </div>
    <div class="search-result">
      <a class="movieTitleCat" href="/napisy-200-hong-men-yan">Hong Men Yan</a>
      <a href="https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023">Filmweb</a>
    </div>
    """

    page_url = catalog_page_from_search_html(
        "White Vengeance 2011 BluRay.mkv",
        search_html,
        preferred_titles=["Podstępna gra", "White Vengeance"],
        preferred_filmweb_id="640023",
    )

    assert page_url.endswith("200-hong-men-yan")


def test_catalog_search_tries_filmweb_local_title_and_matches_filmweb_link(monkeypatch):
    import napi.catalog as catalog

    queries = []
    search_results = {
        "Podstępna gra": """
            <div class="search-result">
              <a class="movieTitleCat" href="/napisy-100-tekken-blood-vengeance">Tekken Blood Vengeance</a>
              <a href="https://www.filmweb.pl/film/Tekken-2011-29876">Filmweb</a>
            </div>
        """,
        "White Vengeance": """
            <div class="search-result">
              <a class="movieTitleCat" href="/napisy-200-hong-men-yan">Hong Men Yan</a>
              <a href="https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023">Filmweb</a>
            </div>
        """,
    }

    def fake_download(_url, data=None):
        from urllib.parse import parse_qs

        query = parse_qs(data.decode("utf-8"))["queryString"][0]
        queries.append(query)
        return search_results[query].encode("utf-8")

    monkeypatch.setattr(
        catalog,
        "search_filmweb_match",
        lambda *_args, **_kwargs: catalog.FilmwebMatch(
            ("Podstępna gra", "White Vengeance"),
            "640023",
            "https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023",
        ),
    )
    monkeypatch.setattr(catalog, "_download", fake_download)

    page_url = catalog._find_catalog_page("White Vengeance 2011 BluRay.mkv")

    assert queries == ["Podstępna gra", "White Vengeance"]
    assert page_url.endswith("200-hong-men-yan")


def test_filmweb_search_uses_parsed_year_and_movie_type(monkeypatch):
    import json
    from urllib.parse import parse_qs, urlparse

    import napi.catalog as catalog

    requests = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            if "/api/v1/search?" in requests[-1][0].full_url:
                return json.dumps(
                    {
                        "searchHits": [
                            {"id": 724464, "type": "serial", "matchedTitle": "White Vengeance"},
                            {"id": 640023, "type": "film", "matchedTitle": "White Vengeance"},
                        ]
                    }
                ).encode("utf-8")
            return (
                '<html><head><meta name="title" content="Podstępna gra | Film 2011 | Filmweb">'
                '<link rel="canonical" href="https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023">'
                "</head></html>"
            ).encode("utf-8")

        def geturl(self):
            return requests[-1][0].full_url

    def fake_urlopen(req, timeout):
        requests.append((req, timeout))
        return FakeResponse()

    monkeypatch.setattr(catalog.request, "urlopen", fake_urlopen)
    catalog._filmweb_search_hit.cache_clear()
    catalog._filmweb_page_metadata.cache_clear()

    match = catalog.search_filmweb_match("White Vengeance 2011 BluRay.mkv")
    assert match.titles == ("Podstępna gra", "White Vengeance")
    assert match.filmweb_id == "640023"
    assert match.filmweb_url == "https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023"

    query = parse_qs(urlparse(requests[0][0].full_url).query)
    assert query["query"] == ["White Vengeance 2011"]
    assert query["type"] == ["film"]
    assert requests[0][1] == 10
    assert "/film/White+Vengeance-2011-640023" in requests[1][0].full_url


def test_filmweb_search_uses_series_type_for_episodes(monkeypatch):
    import napi.catalog as catalog

    searches = []

    def fake_search(query, entity_type):
        searches.append((query, entity_type))
        return "Boardwalk Empire", "12345"

    monkeypatch.setattr(catalog, "_filmweb_search_hit", fake_search)

    assert catalog.search_filmweb_titles("Boardwalk Empire S01E01.mkv") == ["Boardwalk Empire"]
    assert searches == [("Boardwalk Empire", "serial")]


def test_filmweb_search_uses_parent_directory_year_and_title_alias(monkeypatch, tmp_path):
    import napi.catalog as catalog
    from napi.main import _video_details

    folder = tmp_path / "The Witcher (Wiedźmin) 2002 XviD Full series (Eng Sub) - PRL Waldek"
    movie_path = str(folder / "The Witcher S01E01.mkv")
    searches = []

    def fake_search(query, entity_type):
        searches.append((query, entity_type))
        return "Wiedźmin", "119350"

    monkeypatch.setattr(catalog, "_filmweb_search_hit", fake_search)
    monkeypatch.setattr(
        catalog,
        "_filmweb_page_metadata",
        lambda *_args: (
            "Wiedźmin",
            "https://www.filmweb.pl/serial/Wied%C5%BAmin-2002-119350",
            2002,
        ),
    )

    match = catalog.search_filmweb_match(movie_path)

    assert searches == [("Wiedźmin 2002", "serial")]
    assert catalog.catalog_search_data(movie_path)["queryYear"] == "2002"
    assert match.titles == ("Wiedźmin", "The Witcher")
    assert match.filmweb_id == "119350"
    assert match.filmweb_url == "https://www.filmweb.pl/serial/Wied%C5%BAmin-2002-119350"
    assert "Year: 2002" in _video_details(movie_path)


def test_catalog_search_helpers_preserve_episode_and_page_data():
    movie_path = "Fullmetal Alchemist - 01 - Those Who Challenge The Sun.mkv"
    search_data = catalog_search_data(movie_path, year=2003)
    page_url = catalog_page_from_search_html(
        movie_path,
        '<a class="movieTitleCat" href="/napisy-6802-stalowy-alchemik">Stalowy alchemik</a>',
    )

    assert search_data["queryString"] == "Fullmetal Alchemist"
    assert search_data["queryKind"] == "1"
    assert search_data["queryYear"] == "2003"
    assert page_url.endswith("6802-stalowy-alchemik-s01e01")


def test_catalog_search_prefers_matching_title_and_year_over_first_result():
    search_html = """
    <div class="search-result">
      <a class="movieTitleCat" href="/napisy-100-prey">Prey</a>
      <p>Prey - 2019r. Produkcja: USA</p>
    </div>
    <div class="search-result">
      <a class="movieTitleCat" href="/napisy-200-ptaki-nocy">
        Ptaki nocy: Fantastyczna emancypacja pewnej Harley Quinn
      </a>
      <p>
        Ptaki nocy: Fantastyczna emancypacja pewnej Harley Quinn
        (Birds of Prey and the Fantabulous Emancipation of one Harley Quinn) - 2020r.
      </p>
    </div>
    """

    page_url = catalog_page_from_search_html("Birds of Prey 2020 BluRay.mkv", search_html)

    assert page_url.endswith("200-ptaki-nocy")


def test_sync_uses_matching_reference_cue_timestamps(tmp_path):
    original = """1
00:00:10,000 --> 00:00:11,000
First line

2
00:00:20,000 --> 00:00:21,000
Second line

3
00:00:30,000 --> 00:00:31,000
Third line

4
00:00:40,000 --> 00:00:41,000
Fourth line
"""
    candidate = original.replace("00:00:10,", "00:00:15,")
    candidate = candidate.replace("00:00:11,", "00:00:16,")
    candidate = candidate.replace("00:00:20,", "00:00:25,")
    candidate = candidate.replace("00:00:21,", "00:00:26,")
    candidate = candidate.replace("00:00:30,", "00:00:35,")
    candidate = candidate.replace("00:00:31,", "00:00:36,")
    candidate = candidate.replace("00:00:40,", "00:00:45,")
    candidate = candidate.replace("00:00:41,", "00:00:46,")
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(candidate, encoding="utf-8")

    changed = synchronize_subtitle_file(str(subtitle_path), [("embedded track", original)])

    assert changed is True
    assert subtitle_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "00:00:10,000 --> 00:00:11,000" in subtitle_path.read_text(encoding="utf-8-sig")


def test_sync_refines_each_cue_start_against_embedded_english(tmp_path):
    reference = """1
00:00:10,000 --> 00:00:12,000
The first line begins

2
00:00:20,000 --> 00:00:22,000
The second line begins

3
00:00:30,000 --> 00:00:32,000
The third line begins

4
00:00:40,000 --> 00:00:42,000
The fourth line begins

5
00:00:50,000 --> 00:00:52,000
The fifth line begins

6
00:01:00,000 --> 00:01:02,000
The sixth line begins
"""
    candidate = reference
    for original, downloaded in ((10, 15), (20, 23), (30, 37), (40, 43), (50, 57), (60, 64)):
        candidate = candidate.replace(
            "00:{:02d}:".format(original // 60) + "{:02d},".format(original % 60),
            "00:{:02d}:".format(downloaded // 60) + "{:02d},".format(downloaded % 60),
        )
        candidate = candidate.replace(
            "00:{:02d}:".format((original + 2) // 60) + "{:02d},".format((original + 2) % 60),
            "00:{:02d}:".format((downloaded + 2) // 60) + "{:02d},".format((downloaded + 2) % 60),
        )
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(candidate, encoding="utf-8")

    changed = synchronize_subtitle_file(
        str(subtitle_path),
        [("embedded: English [eng]", reference)],
        language="eng",
    )

    cues = parse_subtitles(subtitle_path.read_text(encoding="utf-8-sig"))
    assert changed is True
    assert [cue.start for cue in cues] == [10, 20, 30, 40, 50, 60]
    assert [cue.end - cue.start for cue in cues] == [2, 2, 2, 2, 2, 2]


def test_sync_reports_unalignable_subtitles(tmp_path):
    subtitle_path = tmp_path / "candidate.srt"
    subtitle = "1\n00:00:01,000 --> 00:00:02,000\nCandidate text\n"
    subtitle_path.write_text(subtitle, encoding="utf-8")

    assert synchronize_subtitle_file(str(subtitle_path), []) is None
    assert subtitle_path.read_text(encoding="utf-8") == subtitle


def test_whisperx_reference_requires_text_match_before_sync(tmp_path):
    candidate = """1
00:00:10,000 --> 00:00:11,000
Good morning everyone

2
00:00:20,000 --> 00:00:21,000
We are starting now

3
00:00:30,000 --> 00:00:31,000
Please take your seats

4
00:00:40,000 --> 00:00:41,000
The show will begin
"""
    transcript = candidate.replace("00:00:10,", "00:00:05,").replace("00:00:20,", "00:00:15,")
    transcript = transcript.replace("00:00:30,", "00:00:25,").replace("00:00:40,", "00:00:35,")
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(candidate, encoding="utf-8")

    assert synchronize_subtitle_file(
        str(subtitle_path),
        [("whisperx: English transcript", transcript)],
        language="eng",
    )
    assert "00:00:05,000 --> 00:00:06,000" in subtitle_path.read_text(encoding="utf-8-sig")

    unrelated = transcript.replace("Good morning everyone", "Another unrelated sentence")
    unrelated = unrelated.replace("We are starting now", "Completely different things")
    unrelated = unrelated.replace("Please take your seats", "Nothing resembles this")
    unrelated = unrelated.replace("The show will begin", "A separate event happened")
    subtitle_path.write_text(candidate, encoding="utf-8")
    assert (
        synchronize_subtitle_file(
            str(subtitle_path),
            [("whisperx: English transcript", unrelated)],
            language="eng",
        )
        is None
    )
    assert subtitle_path.read_text(encoding="utf-8") == candidate


def test_embedded_english_mismatch_identifies_the_reference(tmp_path, caplog):
    import logging

    from napi.subtitle_sync import synchronize_subtitle_file

    candidate = """1
00:00:10,000 --> 00:00:11,000
Good morning everyone

2
00:00:20,000 --> 00:00:21,000
We are starting now

3
00:00:30,000 --> 00:00:31,000
Please take your seats

4
00:00:40,000 --> 00:00:41,000
The show will begin
"""
    unrelated_reference = candidate.replace("Good morning everyone", "An unrelated statement")
    unrelated_reference = unrelated_reference.replace("We are starting now", "Different words entirely")
    unrelated_reference = unrelated_reference.replace("Please take your seats", "Nothing resembles this")
    unrelated_reference = unrelated_reference.replace("The show will begin", "A separate event happened")
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(candidate, encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="napi.subtitle_sync")

    assert (
        synchronize_subtitle_file(
            str(subtitle_path),
            [("embedded: eng", unrelated_reference)],
            language="eng",
        )
        is None
    )
    assert "Subtitle text did not match English reference embedded: eng" in caplog.text
    assert "WhisperX" not in caplog.text


def test_append_signature_uses_last_end_plus_three_seconds_and_is_idempotent(tmp_path):
    from napi.subtitle_sync import append_signature, parse_subtitles

    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nFirst\n\n" "2\n00:00:10,000 --> 00:00:12,000\nLast\n",
        encoding="utf-8",
    )
    signature = "Synchro: <i>Bonaducci</i>"

    assert append_signature(str(subtitle_path), signature) is True
    assert subtitle_path.read_bytes().startswith(b"\xef\xbb\xbf")
    cues = parse_subtitles(subtitle_path.read_text(encoding="utf-8-sig"))
    assert (cues[-1].start, cues[-1].end, cues[-1].text) == (15, 20, signature)
    assert append_signature(str(subtitle_path), signature) is False
    assert len(parse_subtitles(subtitle_path.read_text(encoding="utf-8-sig"))) == 3


def test_english_image_subtitle_sync_skips_polish_translation(tmp_path, monkeypatch):
    import napi.subtitle_sync as sync

    subtitle_path = tmp_path / "candidate.srt"
    candidate = """1
00:00:15,000 --> 00:00:16,000
Opening line

2
00:00:25,000 --> 00:00:26,000
Second line

3
00:00:35,000 --> 00:00:36,000
Third line

4
00:00:45,000 --> 00:00:46,000
Closing line
"""
    image_times = """1
00:00:10,000 --> 00:00:10,000

2
00:00:20,000 --> 00:00:20,000

3
00:00:30,000 --> 00:00:30,000

4
00:00:40,000 --> 00:00:40,000
"""
    ocr_reference = (
        candidate.replace("00:00:15,", "00:00:10,")
        .replace("00:00:16,", "00:00:11,")
        .replace("00:00:25,", "00:00:20,")
        .replace("00:00:26,", "00:00:21,")
        .replace("00:00:35,", "00:00:30,")
        .replace("00:00:36,", "00:00:31,")
        .replace("00:00:45,", "00:00:40,")
        .replace("00:00:46,", "00:00:41,")
    )
    subtitle_path.write_text(candidate, encoding="utf-8")

    def fail_translation(_):
        raise AssertionError("English subtitles should not be translated from Polish")

    monkeypatch.setattr(sync, "_translate_polish_candidate", fail_translation)
    monkeypatch.setattr(sync, "_read_ocr_reference", lambda *_: ("embedded: OCR stream 2", ocr_reference))

    assert sync.synchronize_subtitle_file(
        str(subtitle_path),
        [("embedded: image subtitle start times", image_times)],
        movie_path=str(tmp_path / "video.mkv"),
        language="eng",
    )
    assert "00:00:10,000 --> 00:00:11,000" in subtitle_path.read_text(encoding="utf-8")


def test_sync_matches_split_and_merged_cues_by_words():
    from napi.subtitle_sync import _estimate_transform

    reference = parse_subtitles("""1
00:00:10,000 --> 00:00:11,000
This is an opening line

2
00:00:20,000 --> 00:00:21,000
Name stays untranslated

3
00:00:30,000 --> 00:00:31,000
Second line

4
00:00:40,000 --> 00:00:41,000
This is the end
""")
    candidate = parse_subtitles("""1
00:00:15,000 --> 00:00:17,000
This is an opening line Name stays

2
00:00:25,000 --> 00:00:26,000
untranslated

3
00:00:35,000 --> 00:00:36,000
Second

4
00:00:36,500 --> 00:00:37,000
line

5
00:00:45,000 --> 00:00:46,000
This is the end
""")

    transform = _estimate_transform(reference, candidate)

    assert transform is not None
    assert transform[0] == pytest.approx(1.0)
    assert transform[1] == pytest.approx(-5.0)
    assert transform[2] >= 3


def test_sync_fits_start_times_with_unmatched_cues_and_no_text():
    from napi.subtitle_sync import Cue, _estimate_transform, _render_subtitles, parse_subtitles

    expected_scale = 1.012
    expected_offset = 3.25
    source_starts = [10, 20, 33, 48, 65, 83, 104, 128, 151, 179, 210, 244, 280, 320, 365, 410, 470, 530, 600, 680]
    candidate_starts = [time for index, time in enumerate(source_starts) if index not in {3, 9, 14}]
    candidate_starts.extend([43, 300, 500])
    reference_starts = [
        expected_scale * time + expected_offset for index, time in enumerate(source_starts) if index not in {5, 12}
    ]
    reference_starts.extend([111, 390])
    reference = [Cue(time, time, "") for time in sorted(reference_starts)]
    candidate = [Cue(time, time + 2.5, "") for time in sorted(candidate_starts)]

    transform = _estimate_transform(reference, candidate)

    assert transform is not None
    assert transform[0] == pytest.approx(expected_scale, abs=0.001)
    assert transform[1] == pytest.approx(expected_offset, abs=0.5)
    assert transform[2] >= 10
    rendered = parse_subtitles(_render_subtitles(candidate, transform[0], transform[1]))
    assert rendered[0].start == pytest.approx(transform[0] * candidate[0].start + transform[1], abs=0.001)
    assert rendered[0].end - rendered[0].start == pytest.approx(2.5 * expected_scale, abs=0.001)


def test_read_sidecar_decodes_windows_1250(tmp_path):
    from napi.subtitle_sync import _read_sidecar

    video_path = tmp_path / "episode.mkv"
    sidecar = tmp_path / "episode.srt"
    content = "1\n00:00:01,000 --> 00:00:02,000\nZażółć gęślą jaźń\n"
    sidecar.write_bytes(content.encode("cp1250"))

    references = _read_sidecar(str(video_path))

    assert references == [(str(sidecar), content)]


def test_read_reference_subtitles_excludes_the_current_sidecar(tmp_path, monkeypatch):
    import napi.subtitle_sync as sync
    from napi.main import _exclude_current_subtitle_reference

    video_path = tmp_path / "video.mkv"
    sidecar_path = tmp_path / "video.srt"
    sidecar_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nCandidate text\n", encoding="utf-8")
    monkeypatch.setattr(sync, "_read_embedded", lambda *_args, **_kwargs: [])

    references = sync.read_reference_subtitles(str(video_path))
    filtered_references = _exclude_current_subtitle_reference(references, str(sidecar_path))

    assert len(references) == 1
    assert references[0][0] == str(sidecar_path)
    assert filtered_references == []


def test_sync_references_generate_whisperx_only_without_embedded_english(tmp_path, monkeypatch, caplog):
    import logging

    import napi.main as cli

    calls = []
    caplog.set_level(logging.INFO)
    english_references = [("embedded: English [eng]", "english subtitles")]
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: english_references)
    monkeypatch.setattr(
        cli,
        "transcribe_english_reference",
        lambda _: pytest.fail("WhisperX should not run when an English track exists"),
    )

    assert cli._read_sync_references(str(tmp_path / "movie.mkv")) == english_references
    assert "Using embedded English subtitle reference: embedded: English [eng]" in caplog.text

    non_english_references = [("embedded: pol", "polish subtitles")]
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: non_english_references)
    monkeypatch.setattr(
        cli,
        "transcribe_english_reference",
        lambda _: calls.append("transcribed") or "1\n00:00:01,000 --> 00:00:02,000\nEnglish words\n",
    )

    assert cli._read_sync_references(str(tmp_path / "movie.mkv")) == non_english_references + [
        ("whisperx: English transcript", "1\n00:00:01,000 --> 00:00:02,000\nEnglish words\n")
    ]
    assert calls == ["transcribed"]


def test_whisperx_transcription_selects_english_audio_and_translates(tmp_path, monkeypatch):
    import json
    import os

    import napi.whisperx_support as support

    commands = []
    whisperx_environments = []
    whisperx_run_options = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[0].endswith("ffprobe.exe"):
            return type(
                "Result",
                (),
                {
                    "stdout": json.dumps(
                        {
                            "streams": [
                                {"index": 0, "tags": {"language": "jpn"}, "disposition": {"default": 1}},
                                {"index": 1, "tags": {"language": "eng"}, "disposition": {"default": 0}},
                            ]
                        }
                    )
                },
            )()
        if command[0].endswith("ffmpeg.exe"):
            return type("Result", (), {"stdout": ""})()
        whisperx_environments.append(kwargs["env"])
        whisperx_run_options.append(kwargs)
        output_directory = command[command.index("--output_dir") + 1]
        os.makedirs(output_directory, exist_ok=True)
        (Path(output_directory) / "audio.srt").write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nEnglish transcript\n", encoding="utf-8"
        )
        return type("Result", (), {"stdout": ""})()

    from pathlib import Path

    monkeypatch.setattr(support, "find_executable", lambda name: str(tmp_path / (name + ".exe")))
    monkeypatch.setattr(support, "whisperx_command", lambda: ["python.exe", "-m", "whisperx"])
    monkeypatch.setattr(
        support,
        "_inference_options",
        lambda: ["--device", "cuda", "--compute_type", "float16", "--batch_size", "16", "--threads", "32"],
    )
    monkeypatch.setattr(support.subprocess, "run", fake_run)

    reference = support.transcribe_english_reference(str(tmp_path / "movie.mkv"))

    assert reference == "1\n00:00:01,000 --> 00:00:02,000\nEnglish transcript\n"
    assert commands[1][commands[1].index("-map") + 1] == "0:1"
    assert commands[2][commands[2].index("--model") + 1] == "large-v3-turbo"
    assert commands[2][commands[2].index("--task") + 1] == "transcribe"
    assert commands[2][commands[2].index("--language") + 1] == "en"
    assert commands[2][commands[2].index("--device") + 1] == "cuda"
    assert commands[2][commands[2].index("--batch_size") + 1] == "16"
    assert whisperx_environments[0]["PATH"].split(os.pathsep)[0] == str(tmp_path)
    assert whisperx_run_options[0]["encoding"] == "utf-8"
    assert whisperx_run_options[0]["errors"] == "replace"


def test_whisperx_translates_non_english_audio_without_forcing_language(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    import napi.whisperx_support as support

    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        if command[0] == "ffmpeg.exe":
            return type("Result", (), {"stdout": ""})()
        output_directory = command[command.index("--output_dir") + 1]
        os.makedirs(output_directory, exist_ok=True)
        (Path(output_directory) / "audio.srt").write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nEnglish transcript\n", encoding="utf-8"
        )
        return type("Result", (), {"stdout": ""})()

    monkeypatch.setattr(support, "find_executable", lambda name: name + ".exe")
    monkeypatch.setattr(support, "whisperx_command", lambda: ["python.exe", "-m", "whisperx"])
    monkeypatch.setattr(support, "_audio_stream", lambda *_: (0, False))
    monkeypatch.setattr(support, "_inference_options", lambda: ["--device", "cpu"])
    monkeypatch.setattr(support.subprocess, "run", fake_run)

    assert support.transcribe_english_reference(str(tmp_path / "movie.mkv")) is not None
    assert commands[1][commands[1].index("--task") + 1] == "translate"
    assert "--language" not in commands[1]


def test_whisperx_uses_high_performance_cuda_options(monkeypatch):
    import napi.whisperx_support as support

    monkeypatch.setattr(support, "_cuda_available", lambda: True)

    options = support._inference_options()

    assert options[options.index("--device") + 1] == "cuda"
    assert options[options.index("--compute_type") + 1] == "float16"
    assert options[options.index("--batch_size") + 1] == "16"
    assert int(options[options.index("--threads") + 1]) <= 32


def test_extracted_tracks_omit_language_suffix_when_none_is_requested(tmp_path):
    import napi.subtitle_sync as sync

    movie_path = str(tmp_path / "Episode.mkv")
    subtitle_text = "1\n00:00:01,000 --> 00:00:02,000\nText\n"

    sync._save_extracted_subtitle(movie_path, subtitle_text, False, 1, suffix_prefix=None)
    sync._save_extracted_subtitle(movie_path, subtitle_text, False, 2, suffix_prefix=None)

    assert (tmp_path / "Episode.srt").read_text(encoding="utf-8-sig") == subtitle_text
    assert (tmp_path / "Episode.2.srt").read_text(encoding="utf-8-sig") == subtitle_text


@pytest.mark.parametrize(
    ("suffix", "expected_name"),
    [(None, "Episode.ocr.srt"), ("pol", "Episode.pol.ocr.srt")],
)
def test_extract_embedded_subtitles_saves_ocr_output_and_cleans_tracks(tmp_path, monkeypatch, suffix, expected_name):
    import napi.subtitle_sync as sync

    video_path = tmp_path / "Episode.mkv"
    video_path.touch()
    ocr_text = '1\n00:00:01,000 --> 00:00:02,000\n<font face="Open Sans Semibold" size="35">' "<b>OCR text</b></font>\n"
    calls = []

    class FakeTracks:
        def cleanup(self):
            calls.append("cleanup")

    tracks = FakeTracks()

    def fake_read_references(movie_path, save_extracted=False, subdir=False, extracted_suffix="eng"):
        calls.append((movie_path, save_extracted, subdir, extracted_suffix))
        return [("eng (image subtitle start times)", "timestamps")]

    monkeypatch.setattr(sync, "read_reference_subtitles", fake_read_references)
    monkeypatch.setattr(sync, "extract_ocr_tracks", lambda _: tracks)
    monkeypatch.setattr(
        sync,
        "read_ocr_references",
        lambda *_args, **_kwargs: [("embedded: OCR stream 2", ocr_text)],
    )

    saved_subtitle = tmp_path / "subtitles" / expected_name
    saved_subtitle.parent.mkdir()
    saved_subtitle.write_text(ocr_text, encoding="utf-8")
    sync.extract_embedded_subtitles(str(video_path), subdir=True, suffix=suffix)

    assert saved_subtitle.read_text(encoding="utf-8-sig") == "1\n00:00:01,000 --> 00:00:02,000\nOCR text\n"
    assert calls == [(str(video_path), True, True, suffix), "cleanup"]


def test_bitmap_subtitle_stream_uses_frame_timestamps_without_srt_muxing(monkeypatch, caplog):
    import json
    import logging

    import napi.subtitle_sync as sync
    from napi.logging_utils import PROGRESS_LEVEL

    def fake_run(command, **kwargs):
        if "-show_frames" in command:
            return type(
                "Result",
                (),
                {"stdout": json.dumps({"frames": [{"pts_time": "10.0", "num_rects": 1}]})},
            )()
        if "stream=index,codec_name:stream_tags=language,title" in command:
            return type(
                "Result",
                (),
                {
                    "stdout": json.dumps(
                        {
                            "streams": [
                                {
                                    "index": 11,
                                    "codec_name": "hdmv_pgs_subtitle",
                                    "tags": {"language": "eng"},
                                },
                            ]
                        }
                    )
                },
            )()
        raise AssertionError("Bitmap subtitles should not be muxed as SRT")

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    caplog.set_level(PROGRESS_LEVEL, logger="napi.subtitle_sync")

    references = read_reference_subtitles("Boardwalk.Empire.S01E01.1080p.mkv")

    assert references[0][0] == "embedded: eng (image subtitle start times)"
    assert any(
        record.message == "Boardwalk Empire S01E01 | Using embedded image subtitle start times for eng"
        for record in caplog.records
    )
    assert "Could not extract embedded subtitle" not in caplog.text


def test_text_subtitle_streams_are_extracted_in_one_ffmpeg_pass(monkeypatch, tmp_path):
    import json

    import napi.subtitle_sync as sync

    extraction_commands = []

    def fake_run(command, **kwargs):
        if command[0] == "ffprobe":
            assert kwargs["encoding"] == "utf-8"
            assert kwargs["errors"] == "replace"
            return type(
                "Result",
                (),
                {
                    "stdout": json.dumps(
                        {
                            "streams": [
                                {"index": 2, "codec_name": "subrip", "tags": {"language": "eng"}},
                                {"index": 3, "codec_name": "ass", "tags": {"title": "commentary"}},
                                {"index": 4, "codec_name": "subrip", "tags": {"language": "fre"}},
                            ]
                        }
                    )
                },
            )()

        assert command[0] == "ffmpeg"
        extraction_commands.append(command)
        texts = {2: "English cue", 3: "Commentary cue", 4: "French cue"}
        for index, argument in enumerate(command):
            if argument == "-map":
                stream_index = int(command[index + 1].split(":")[1])
                with open(command[index + 4], "w", encoding="utf-8", newline="\n") as subtitle_file:
                    subtitle_file.write("1\n00:00:01,000 --> 00:00:02,000\n{}\n".format(texts[stream_index]))
        return type("Result", (), {"stdout": b""})()

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    movie_path = tmp_path / "video.mkv"
    references = sync.read_reference_subtitles(str(movie_path), save_extracted=True, subdir=True)

    assert references == [
        ("embedded: eng", "1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n"),
        ("embedded: commentary", "1\n00:00:01,000 --> 00:00:02,000\nCommentary cue\n"),
        ("embedded: fre", "1\n00:00:01,000 --> 00:00:02,000\nFrench cue\n"),
    ]
    assert len(extraction_commands) == 1
    assert extraction_commands[0].count("-map") == 3
    saved_subtitle = tmp_path / "subtitles" / "video.eng.srt"
    assert saved_subtitle.read_bytes().startswith(b"\xef\xbb\xbf")
    assert saved_subtitle.read_text(encoding="utf-8-sig") == "1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n"
    saved_unknown_subtitle = tmp_path / "subtitles" / "video.eng.2.srt"
    assert saved_unknown_subtitle.read_text(encoding="utf-8-sig") == (
        "1\n00:00:01,000 --> 00:00:02,000\nCommentary cue\n"
    )
    assert not (tmp_path / "subtitles" / "video.eng.3.srt").exists()


def test_embedded_subtitle_probe_handles_missing_stdout(monkeypatch, caplog):
    import logging

    import napi.subtitle_sync as sync

    def fake_run(_command, **kwargs):
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        return type("Result", (), {"stdout": None})()

    monkeypatch.setattr(sync, "find_executable", lambda _: "ffprobe")
    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    caplog.set_level(logging.WARNING, logger="napi.subtitle_sync")

    assert sync._read_embedded("video.mkv") == []
    assert "ffprobe returned invalid subtitle stream data" in caplog.text


def test_ocr_track_failures_are_summarized(monkeypatch, caplog):
    import json
    import logging
    import subprocess

    import napi.subtitle_sync as sync
    from napi.logging_utils import PROGRESS_LEVEL

    extraction_commands = []

    def fake_run(command, **kwargs):
        if command[0] == "ffprobe":
            return type(
                "Result",
                (),
                {
                    "stdout": json.dumps(
                        {
                            "streams": [
                                {"index": 2, "codec_name": "hdmv_pgs_subtitle"},
                                {"index": 3, "codec_name": "hdmv_pgs_subtitle"},
                            ]
                        }
                    )
                },
            )()
        if command[1:4] == ["-m", "napi.pgsrip_runner", "probe"]:
            return type("Result", (), {"stdout": json.dumps({"2": "", "3": ""})})()
        if command[0] == "ffmpeg":
            extraction_commands.append(command)
            return type("Result", (), {"stdout": b""})()
        if command[1:3] == ["-m", "napi.pgsrip_runner"] and command[-1].endswith("stream-2.en.sup"):
            raise subprocess.CalledProcessError(1, command, stderr=b"unreadable track")
        if command[1:3] == ["-m", "napi.pgsrip_runner"] and command[-1].endswith("stream-3.en.sup"):
            with open(command[-1][:-4] + ".srt", "w", encoding="utf-8") as subtitle_file:
                subtitle_file.write("1\n00:00:01,000 --> 00:00:02,000\nSubtitle text\n")
            return type("Result", (), {"stdout": b""})()
        raise AssertionError("Unexpected subprocess command")

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    caplog.set_level(logging.DEBUG, logger="napi.subtitle_sync")

    references = sync.read_ocr_references("video.mkv")

    assert references == [("embedded: OCR stream 3", "1\n00:00:01,000 --> 00:00:02,000\nSubtitle text\n")]
    assert len(extraction_commands) == 1
    assert extraction_commands[0].count("-map") == 2
    assert any(record.levelno == logging.DEBUG and "stream 2" in record.message for record in caplog.records)
    assert not any(record.levelno == logging.WARNING and "stream 2" in record.message for record in caplog.records)
    assert any(
        record.levelno == PROGRESS_LEVEL
        and record.message == "video | OCR succeeded for 1/2 embedded PGS subtitle tracks"
        for record in caplog.records
    )


def test_ocr_language_hints_recognize_english_and_unknown_tracks():
    import napi.subtitle_sync as sync

    assert sync._is_english_track({"tags": {"language": "eng"}}) is True
    assert sync._is_english_track({"tags": {"language": "und", "title": "English SDH"}}) is True
    assert sync._is_english_track({"tags": {"language": "fre"}}) is False
    assert sync._is_english_track({"tags": {"language": "und"}}) is None


def test_extract_ocr_tracks_prefers_english_and_unknown_metadata(monkeypatch):
    import json

    import napi.subtitle_sync as sync

    extraction_commands = []

    def fake_run(command, **kwargs):
        if command[0] == "ffprobe":
            return type(
                "Result",
                (),
                {
                    "stdout": json.dumps(
                        {
                            "streams": [
                                {"index": 2, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
                                {"index": 3, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "fre"}},
                                {"index": 4, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "und"}},
                                {"index": 5, "codec_name": "subrip", "tags": {"language": "fre"}},
                            ]
                        }
                    )
                },
            )()
        extraction_commands.append(command)
        return type("Result", (), {"stdout": b""})()

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    extracted = sync.extract_ocr_tracks("video.mkv")
    assert extracted is not None
    try:
        assert set(extracted.sup_paths) == {2, 4}
        assert extracted.sample_streams == {4}
        assert [
            int(extraction_commands[0][index + 1].split(":")[1])
            for index, value in enumerate(extraction_commands[0])
            if value == "-map"
        ] == [2, 4]
    finally:
        extracted.cleanup()


def test_ocr_sample_skips_clearly_non_english_tracks(monkeypatch, tmp_path):
    import json
    import os
    import tempfile

    import napi.subtitle_sync as sync

    directory = tempfile.TemporaryDirectory()
    sup_paths = {
        2: str(tmp_path / "stream-2.en.sup"),
        3: str(tmp_path / "stream-3.en.sup"),
    }
    for sup_path in sup_paths.values():
        with open(sup_path, "wb") as subtitle_file:
            subtitle_file.write(b"sup")
    tracks = sync.OcrTrackBatch(directory, sup_paths, {2, 3})
    sample_texts = {
        "2": "bonjour merci oui non avec dans pour cette histoire nous sommes maintenant "
        "toujours pourquoi comment alors parce que depuis chez vous ils elles leur",
        "3": "The king and his men will not go there because they have a plan for you "
        "when the night is over and we can see what happens next.",
    }
    full_ocr_streams = []

    def fake_run(command, **kwargs):
        if command[1:4] == ["-m", "napi.pgsrip_runner", "probe"]:
            return type("Result", (), {"stdout": json.dumps(sample_texts)})()
        assert command[1:4] == ["-m", "napi.pgsrip_runner", "rip"]
        full_ocr_streams.append(command[-1])
        with open(os.path.splitext(command[-1])[0] + ".srt", "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n")
        return type("Result", (), {"stdout": b""})()

    monkeypatch.setattr(sync, "_pgsrip_python", lambda _: "python")
    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    references = sync.read_ocr_references("video.mkv", extracted_tracks=tracks)

    try:
        assert references == [("embedded: OCR stream 3", "1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n")]
        assert full_ocr_streams == [sup_paths[3]]
        assert sync._sample_is_clearly_non_english(sample_texts["2"])
        assert not sync._sample_is_clearly_non_english(sample_texts["3"])
    finally:
        tracks.cleanup()


def test_ocr_sample_failure_retains_track_for_full_ocr(monkeypatch, tmp_path):
    import os
    import subprocess
    import tempfile

    import napi.subtitle_sync as sync

    directory = tempfile.TemporaryDirectory()
    sup_path = str(tmp_path / "stream-2.en.sup")
    with open(sup_path, "wb") as subtitle_file:
        subtitle_file.write(b"sup")
    tracks = sync.OcrTrackBatch(directory, {2: sup_path}, {2})

    def fake_run(command, **kwargs):
        if command[1:4] == ["-m", "napi.pgsrip_runner", "probe"]:
            raise subprocess.CalledProcessError(1, command, stderr=b"probe failed")
        with open(os.path.splitext(command[-1])[0] + ".srt", "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n")
        return type("Result", (), {"stdout": b""})()

    monkeypatch.setattr(sync, "_pgsrip_python", lambda _: "python")
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    try:
        references = sync.read_ocr_references("video.mkv", extracted_tracks=tracks)
        assert references == [("embedded: OCR stream 2", "1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n")]
    finally:
        tracks.cleanup()


def test_ocr_without_pgs_tracks_skips_extraction(monkeypatch):
    import json

    import napi.subtitle_sync as sync

    def fake_run(command, **kwargs):
        assert command[0] == "ffprobe"
        return type("Result", (), {"stdout": json.dumps({"streams": []})})()

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    assert sync.read_ocr_references("video.mkv") == []


def test_pgsrip_uses_configured_gpu_environment(monkeypatch, tmp_path):
    from types import SimpleNamespace

    import napi.subtitle_sync as sync

    gpu_python = tmp_path / "gpu-python.exe"
    gpu_python.touch()
    (tmp_path / "napi-pgsrip-python.txt").write_text(str(gpu_python), encoding="utf-8")
    monkeypatch.setattr(sync, "sys", SimpleNamespace(prefix=str(tmp_path), executable="cpu-python"))

    assert sync._pgsrip_python() == str(gpu_python)


def test_pgsrip_runner_enables_directml(monkeypatch):
    import sys
    from types import ModuleType, SimpleNamespace

    import napi.pgsrip_runner as runner

    def config(self, version, lang, size):
        return SimpleNamespace(
            engine_cfg=SimpleNamespace(use_cuda=False, use_dml=False, dml_ep_cfg=None),
        )

    rapidocr_engine_module = ModuleType("pgsrip.engines.rapidocr")
    rapidocr_engine_module.RapidOcrEngine = type("RapidOcrEngine", (), {"config": config})
    onnxruntime = ModuleType("onnxruntime")
    onnxruntime.get_available_providers = lambda: ["DmlExecutionProvider", "CPUExecutionProvider"]
    monkeypatch.setitem(sys.modules, "pgsrip.engines.rapidocr", rapidocr_engine_module)
    monkeypatch.setitem(sys.modules, "onnxruntime", onnxruntime)

    runner._enable_cuda()
    engine_config = rapidocr_engine_module.RapidOcrEngine().config("PP-OCRv6", "en", "small").engine_cfg

    assert engine_config.use_dml is True
    assert engine_config.use_cuda is False
    assert engine_config.dml_ep_cfg is None


def test_pgsrip_runner_probe_samples_each_track(monkeypatch, tmp_path, capsys):
    import json
    from types import SimpleNamespace

    import napi.pgsrip_runner as runner

    class FakeEngine:
        def __init__(self, workers):
            assert workers == 1

        def prepare(self, languages):
            assert languages == ["en"]

        def supports(self, language):
            return True

        def recognize(self, items, language, _):
            return [SimpleNamespace(text=item) for item in items]

    class FakeLanguage:
        @staticmethod
        def fromietf(language):
            return language

    formats = SimpleNamespace(
        read_display_sets=lambda content, path: path,
        read_items=lambda display_sets, path: ["{}-{}".format(path, index) for index in range(10)],
    )
    modules = {
        "babelfish": SimpleNamespace(Language=FakeLanguage),
        "pgsrip.engines.rapidocr": SimpleNamespace(RapidOcrEngine=FakeEngine),
        "pgsrip.formats.pgs": formats,
    }
    monkeypatch.setattr(runner, "import_module", lambda name: modules[name])
    sup_paths = [tmp_path / "first.sup", tmp_path / "second.sup"]
    for path in sup_paths:
        path.write_bytes(b"sup")

    runner._sample_tracks(["--workers", "1"] + ["{}={}".format(index, path) for index, path in zip((2, 3), sup_paths)])

    results = json.loads(capsys.readouterr().out)
    assert len(results["2"].splitlines()) == runner.SAMPLE_ITEM_LIMIT
    assert len(results["3"].splitlines()) == runner.SAMPLE_ITEM_LIMIT
    assert results["2"].splitlines()[0].startswith(str(sup_paths[0]))
    assert results["3"].splitlines()[0].startswith(str(sup_paths[1]))


def test_embedded_image_subtitles_fall_back_to_packet_timestamps(monkeypatch):
    import json
    import subprocess

    import napi.subtitle_sync as sync

    def fake_run(command, **kwargs):
        if "-show_frames" in command:
            stdout = json.dumps(
                {
                    "frames": [
                        {"pts_time": "10.0", "num_rects": 1},
                        {"pts_time": "11.0", "num_rects": 0},
                        {"pts_time": "15.0", "num_rects": 1},
                    ]
                }
            )
            return type("Result", (), {"stdout": stdout})()
        if any(argument.startswith("stream=index,codec_name:") for argument in command):
            return type(
                "Result",
                (),
                {"stdout": json.dumps({"streams": [{"index": 2, "tags": {"language": "eng"}}]})},
            )()
        raise subprocess.CalledProcessError(1, command, stderr=b"image subtitle")

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)

    references = read_reference_subtitles("video.mkv")

    assert len(references) == 1
    assert references[0][0] == "embedded: eng (image subtitle start times)"
    assert [cue.start for cue in parse_subtitles(references[0][1])] == [10, 15]


def test_ocr_workers_scale_with_available_cpu_budget(monkeypatch):
    import napi.subtitle_sync as sync

    monkeypatch.setattr(sync.os, "process_cpu_count", lambda: 32)

    assert sync._ocr_worker_count(1) == 32
    assert sync._ocr_worker_count(2) == 16
    assert sync._ocr_worker_count(0) == 32


def test_sync_prefers_embedded_timestamps_over_matching_sidecar(tmp_path):
    from napi.subtitle_sync import synchronize_subtitle_file

    sidecar = """1
00:00:15,000 --> 00:00:16,000
First line

2
00:00:25,000 --> 00:00:26,000
Second line

3
00:00:35,000 --> 00:00:36,000
Third line

4
00:00:45,000 --> 00:00:46,000
Fourth line
"""
    embedded = """1
00:00:10,000 --> 00:00:10,000

2
00:00:20,000 --> 00:00:20,000

3
00:00:30,000 --> 00:00:30,000

4
00:00:40,000 --> 00:00:40,000
"""
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(sidecar, encoding="utf-8")

    changed = synchronize_subtitle_file(
        str(subtitle_path),
        [("matching sidecar", sidecar), ("embedded: image track", embedded)],
    )

    assert changed is True
    assert "00:00:10,000 --> 00:00:11,000" in subtitle_path.read_text(encoding="utf-8")


def test_main_downloads_best_catalog_match_after_hash_miss(tmp_path, monkeypatch):
    from napi import main as cli

    movie_path = tmp_path / "Example.S01E01.mkv"
    movie_path.write_bytes(b"video")
    target_path = tmp_path / "Example.S01E01.srt"
    candidate = SubtitleCandidate("c" * 32, 3600, 500, 0)
    download_calls = []

    class FakeNapi:
        def calc_hash(self, path):
            return "original-hash"

        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            download_calls.append(movie_hash)
            if movie_hash == "original-hash":
                return None, None, None
            tmp_subtitle = tmp_path / "downloaded.srt"
            tmp_subtitle.write_text("subtitle", encoding="utf-8")
            return "UTF-8", "UTF-8", str(tmp_subtitle)

        def move_subs(self, source, destination):
            from shutil import copyfile

            copyfile(source, destination)
            return destination

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "get_video_duration", lambda _: 3600)
    monkeypatch.setattr(cli, "search_candidates", lambda *args, **kwargs: [candidate])
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [])

    cli.main(str(movie_path), subtitles_path=str(target_path))

    assert download_calls == ["original-hash", "c" * 32]
    assert target_path.read_text(encoding="utf-8") == "subtitle"


def test_main_falls_back_to_direct_catalog_when_browser_search_fails(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Example.S01E01.mkv"
    movie_path.write_bytes(b"video")
    target_path = tmp_path / "Example.S01E01.srt"
    candidate = SubtitleCandidate("c" * 32, 3600, 500, 0)
    calls = []

    class FakeBrowserCatalog:
        def search_candidates(self, _, year=None, catalog_url=None):
            raise CatalogError("Browser extension unavailable")

    class FakeNapi:
        def calc_hash(self, _):
            return "original-hash"

        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            calls.append(movie_hash)
            if movie_hash == "original-hash":
                return None, None, None
            downloaded_path = tmp_path / "downloaded.srt"
            downloaded_path.write_text("subtitle", encoding="utf-8")
            return "UTF-8", "UTF-8", str(downloaded_path)

        def move_subs(self, source, destination):
            from shutil import copyfile

            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, destination)
            return destination

    from pathlib import Path

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "get_video_duration", lambda _: 3600)
    monkeypatch.setattr(cli, "search_candidates", lambda *args, **kwargs: [candidate])
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [])

    cli.main(str(movie_path), browser_catalog=FakeBrowserCatalog())

    assert calls == ["original-hash", "c" * 32]
    assert target_path.read_text(encoding="utf-8") == "subtitle"


def test_alternate_catalog_sources_continue_until_alignment_succeeds(tmp_path, monkeypatch):
    import os
    import shutil

    import napi.main as cli

    movie_path = tmp_path / "Series.S01E01.mkv"
    movie_path.write_bytes(b"video")
    target_path = tmp_path / "Series.S01E01.srt"
    current_subtitle = "1\n00:00:01,000 --> 00:00:02,000\nCurrent text\n"
    bad_subtitle = "1\n00:00:01,000 --> 00:00:02,000\nUnalignable text\n"
    good_subtitle = "1\n00:00:01,000 --> 00:00:02,000\nAligned text\n"
    target_path.write_text(current_subtitle, encoding="utf-8")
    subtitle_by_hash = {
        "same": current_subtitle,
        "bad": bad_subtitle,
        "good": good_subtitle,
        "unused": "1\n00:00:01,000 --> 00:00:02,000\nUnused text\n",
    }
    candidates = [SubtitleCandidate(movie_hash, 3600, 100, index) for index, movie_hash in enumerate(subtitle_by_hash)]
    download_calls = []
    alignment_attempts = []

    class FakeNapi:
        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            download_calls.append(movie_hash)
            source_path = tmp_path / (movie_hash + ".srt")
            source_path.write_text(subtitle_by_hash[movie_hash], encoding="utf-8")
            return "UTF-8", "UTF-8-SIG", str(source_path)

        def move_subs(self, source, destination):
            shutil.copyfile(source, destination)
            os.remove(source)
            return destination

    def fake_sync(subtitle_path, *_args, **_kwargs):
        with open(subtitle_path, "r", encoding="utf-8-sig") as subtitle_file:
            text = subtitle_file.read()
        alignment_attempts.append(text)
        return False if text == good_subtitle else None

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "get_video_duration", lambda _: 3600)
    monkeypatch.setattr(cli, "search_candidates", lambda *args, **kwargs: candidates)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)

    used_alternative = cli._try_alternative_catalog_subtitles(
        str(movie_path),
        str(target_path),
        [("embedded: reference", "reference text")],
        "pol",
        1,
        None,
        None,
        None,
        None,
        None,
    )

    assert used_alternative is True
    assert download_calls == ["same", "bad", "good"]
    assert alignment_attempts == [bad_subtitle, good_subtitle]
    assert target_path.read_text(encoding="utf-8-sig") == good_subtitle

    preserved_path = tmp_path / "preserved.srt"
    preserved_path.write_text(current_subtitle, encoding="utf-8")
    monkeypatch.setattr(cli, "search_candidates", lambda *args, **kwargs: [candidates[1]])
    assert (
        cli._try_alternative_catalog_subtitles(
            str(movie_path),
            str(preserved_path),
            [("embedded: reference", "reference text")],
            "pol",
            1,
            None,
            None,
            None,
            None,
            None,
        )
        is False
    )
    assert preserved_path.read_text(encoding="utf-8") == current_subtitle


def test_alass_fallback_adjusts_timing_without_claiming_content_verification(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    subtitle_path = tmp_path / "Episode.processing.srt"
    subtitle_path.write_text("1\n00:00:20,000 --> 00:00:21,000\nPolish cue\n", encoding="utf-8")
    reference = "1\n00:00:10,000 --> 00:00:11,000\nEnglish transcript\n"
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        with open(command[-1], "w", encoding="utf-8") as aligned_file:
            aligned_file.write("1\n00:00:10,000 --> 00:00:11,000\nPolish cue\n")

    monkeypatch.setattr(cli, "find_executable", lambda _: "alass-cli.exe")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli._try_alass_alignment(
        str(movie_path),
        str(subtitle_path),
        [("whisperx: English transcript", reference)],
    )

    assert commands[0][1].endswith("reference.srt")
    assert commands[0][2] == str(subtitle_path)
    assert subtitle_path.read_text(encoding="utf-8") == "1\n00:00:10,000 --> 00:00:11,000\nPolish cue\n"
    assert not cli._try_alass_alignment(str(movie_path), str(subtitle_path), [])


def test_batch_retries_alternatives_after_alignment_failure(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    folder = tmp_path / "series"
    folder.mkdir()
    movie_path = folder / "Episode.S01E01.mkv"
    movie_path.write_bytes(b"video")
    references = [("embedded: text stream", "reference text")]
    retries = []

    def fake_download(movie, download_args, _browser_catalog):
        with open(download_args.target, "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("initial subtitle")
        return cli.EXIT_CODE_OK

    def fake_retry(*args):
        retries.append(args)
        return False

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(folder),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            year=2003,
            browser_catalog=False,
            no_sync=False,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_download_batch_movie", fake_download)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: references)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_try_alternative_catalog_subtitles", fake_retry)

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert len(retries) == 1
    assert retries[0][0] == str(movie_path)
    assert retries[0][2] == references
    assert retries[0][7] == 2003
    unverified_path = movie_path.with_name("Episode.S01E01.unverified.srt")
    assert unverified_path.read_text(encoding="utf-8") == "initial subtitle"
    assert not movie_path.with_suffix(".srt").exists()
    assert not movie_path.with_name("Episode.S01E01.processing.srt").exists()


def test_batch_promotes_synced_and_signed_subtitle_to_normal_name(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    folder = tmp_path / "series"
    folder.mkdir()
    movie_path = folder / "Episode.S01E01.mkv"
    movie_path.write_bytes(b"video")
    signature = "Synchro: <i>Bonaducci</i>"

    def fake_download(_movie, download_args, _browser_catalog):
        with open(download_args.target, "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("1\n00:00:01,000 --> 00:00:02,000\nA line\n")
        return cli.EXIT_CODE_OK

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(folder),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            year=None,
            browser_catalog=False,
            no_sync=False,
            signature=signature,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_download_batch_movie", fake_download)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [("embedded", "reference")])
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        cli,
        "_try_alternative_catalog_subtitles",
        lambda *_args, **_kwargs: pytest.fail("A successfully aligned subtitle should not be retried"),
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    output_path = movie_path.with_suffix(".srt")
    content = output_path.read_text(encoding="utf-8-sig")
    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert "A line" in content
    assert signature in content
    assert not movie_path.with_name("Episode.S01E01.processing.srt").exists()
    assert not movie_path.with_name("Episode.S01E01.unverified.srt").exists()


def test_batch_no_sync_keeps_download_marked_unverified(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    folder = tmp_path / "series"
    folder.mkdir()
    movie_path = folder / "Episode.S01E01.mkv"
    movie_path.write_bytes(b"video")

    def fake_download(_movie, download_args, _browser_catalog):
        with open(download_args.target, "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("raw subtitle")
        return cli.EXIT_CODE_OK

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(folder),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            year=None,
            browser_catalog=False,
            no_sync=True,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_download_batch_movie", fake_download)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: pytest.fail("should not sync"))

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    unverified_path = movie_path.with_name("Episode.S01E01.unverified.srt")
    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert unverified_path.read_text(encoding="utf-8") == "raw subtitle"
    assert not movie_path.with_suffix(".srt").exists()
    assert not movie_path.with_name("Episode.S01E01.processing.srt").exists()


def test_main_reads_sync_references_while_downloading(tmp_path, monkeypatch):
    from threading import Event

    import napi.main as cli

    movie_path = tmp_path / "Example.mkv"
    movie_path.write_bytes(b"video")
    target_path = tmp_path / "Example.srt"
    references_started = Event()

    class FakeNapi:
        def calc_hash(self, _):
            return "movie-hash"

        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            assert references_started.wait(3)
            downloaded_path = tmp_path / "downloaded.srt"
            downloaded_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nText\n", encoding="utf-8")
            return "UTF-8", "UTF-8", str(downloaded_path)

        def move_subs(self, source, destination):
            from shutil import copyfile

            copyfile(source, destination)
            return destination

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "_video_details", lambda _: "Title: Example")
    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        lambda _: (references_started.set() or []),
    )

    cli.main(str(movie_path), subtitles_path=str(target_path))

    assert target_path.is_file()


def test_main_can_save_without_timestamp_synchronization(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Example.mkv"
    movie_path.write_bytes(b"video")
    target_path = tmp_path / "Example.srt"
    downloaded_path = tmp_path / "downloaded.srt"
    downloaded_path.write_text("{2069}{2155}/Zażółć|/gęślą\n", encoding="utf-8")

    class FakeNapi:
        def calc_hash(self, path):
            return "original-hash"

        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            return "UTF-8", "UTF-8", str(downloaded_path)

        def move_subs(self, source, destination):
            from shutil import copyfile

            copyfile(source, destination)
            return destination

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "get_video_frame_rate", lambda _: 24000 / 1001)

    def fail_read_references(_):
        raise AssertionError("sync references should not be read")

    monkeypatch.setattr(cli, "read_reference_subtitles", fail_read_references)

    cli.main(str(movie_path), subtitles_path=str(target_path), sync_subtitles=False)

    assert target_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert target_path.read_text(encoding="utf-8-sig") == (
        "1\n00:01:26,295 --> 00:01:29,881\n<i>Zażółć</i>\n<i>gęślą</i>\n"
    )


def test_main_converts_mpl2_subtitles_before_saving(tmp_path, monkeypatch, caplog):
    import napi.main as cli

    import logging

    movie_path = tmp_path / "The.Office.S01E01.mkv"
    movie_path.write_bytes(b"video")
    target_path = tmp_path / "Example.srt"
    downloaded_path = tmp_path / "downloaded.txt"
    downloaded_path.write_text(
        "[10][25]First line|Second line\n"
        "[30][35]Subtitles downloaded\n"
        "[40][45]Download Movie Subtitles\n"
        "[50][55]Visit WWW.NapiProjekt.pl\n",
        encoding="utf-8",
    )
    downloaded_languages = []

    class FakeNapi:
        def calc_hash(self, _):
            return "movie-hash"

        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            downloaded_languages.append(lang)
            return "UTF-8", "UTF-8", str(downloaded_path)

        def move_subs(self, source, destination):
            from shutil import copyfile

            copyfile(source, destination)
            return destination

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [])
    caplog.set_level(logging.DEBUG)

    def unexpected_frame_rate(_):
        raise AssertionError("MPL2 conversion does not need a frame rate")

    monkeypatch.setattr(cli, "get_video_frame_rate", unexpected_frame_rate)

    cli.main(
        str(movie_path),
        subtitles_path=str(target_path),
        sync_subtitles=False,
        signature="Synchro: <i>Bonaducci</i>",
        lang="eng",
    )

    assert target_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert target_path.read_text(encoding="utf-8-sig") == (
        "1\n00:00:01,000 --> 00:00:02,500\nFirst line\nSecond line\n\n"
        "2\n00:00:05,500 --> 00:00:10,500\nSynchro: <i>Bonaducci</i>\n"
    )
    info_messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert downloaded_languages == ["eng"]
    assert info_messages == [
        "Downloading subs for The.Office.S01E01.mkv (hash: movie-hash)\n" "Title: The Office | Episode: S01E01"
    ]


def test_main_uses_language_matched_source_subtitle_without_downloading(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "The.Office.S01E01.mkv"
    movie_path.write_bytes(b"video")
    source_directory = tmp_path / "sources"
    source_directory.mkdir()
    (source_directory / "The.Office.S01E01.pol.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nPolish text\n",
        encoding="utf-8",
    )
    (source_directory / "The.Office.S01E01.eng.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nEnglish text\n",
        encoding="utf-8",
    )
    (source_directory / "The.Office.S01E01.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nUnspecified text\n",
        encoding="utf-8",
    )

    class FakeNapi:
        def calc_hash(self, _):
            raise AssertionError("A local subtitle does not need a video hash")

        def download_subs(self, movie_hash, use_enc=None, lang="pol"):
            raise AssertionError("A local subtitle should not be downloaded")

        def move_subs(self, source, destination):
            from shutil import copyfile

            copyfile(source, destination)
            return destination

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [])

    cli.main(str(movie_path), src=str(source_directory), lang="eng")

    saved_subtitle = tmp_path / "The.Office.S01E01.srt"
    assert saved_subtitle.read_bytes().startswith(b"\xef\xbb\xbf")
    assert saved_subtitle.read_text(encoding="utf-8-sig") == "1\n00:00:01,000 --> 00:00:02,000\nEnglish text\n"


def test_cli_batch_recursively_resynchronizes_existing_and_processes_missing_videos(tmp_path, monkeypatch, caplog):
    import argparse
    from concurrent.futures import ThreadPoolExecutor
    import logging
    from threading import Barrier

    import napi.main as cli

    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)

    folder = tmp_path / "season"
    nested = folder / "disc"
    nested.mkdir(parents=True)
    skipped = folder / "Episode 1.mkv"
    skipped.write_bytes(b"video")
    (folder / "Episode 1.srt").write_text("subtitle", encoding="utf-8")
    first = folder / "Episode 2.mkv"
    first.write_bytes(b"video")
    second = nested / "Episode 3.MP4"
    second.write_bytes(b"video")
    processed = []
    rechecked = []
    browser_instances = []
    download_sync_overlap = Barrier(2)

    class FakeBrowserCatalog:
        def __enter__(self):
            browser_instances.append(self)
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    def fake_main(
        movie_path,
        subtitles_path=None,
        use_hash=None,
        from_enc=None,
        catalog_url=None,
        browser_catalog=None,
        sync_subtitles=True,
        signature=None,
        subdir=False,
        suffix=None,
        src=None,
        lang="pol",
        year=None,
        debug=False,
        ocr_concurrency=1,
        defer_sync=False,
    ):
        processed.append((movie_path, browser_catalog))
        if movie_path == str(first):
            download_sync_overlap.wait(timeout=5)
        with open(subtitles_path, "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("downloaded subtitle")

    def fake_read_references(movie_path):
        rechecked.append(movie_path)
        if movie_path == str(skipped):
            download_sync_overlap.wait(timeout=5)
        return []

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(folder),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            year=None,
            browser_catalog=True,
            no_sync=False,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "NapiprojektBrowserCatalog", FakeBrowserCatalog)
    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(cli, "read_reference_subtitles", fake_read_references)
    caplog.set_level(logging.INFO)

    try:
        cli.cli_main()
    except SystemExit as error:
        assert error.code == cli.EXIT_CODE_OK

    assert sorted(item[0] for item in processed) == sorted([str(first), str(second)])
    assert all(item[1] is browser_instances[0] for item in processed)
    assert rechecked == [str(skipped), str(first), str(second)]
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and record.getMessage().startswith("Processing existing")
    ] == ["Processing existing subtitles for Episode 1.mkv\nTitle: Episode 1"]


def test_cli_batch_ocr_runs_before_download_and_sync_waits_for_both(tmp_path, monkeypatch):
    import argparse
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import napi.main as cli

    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)

    movie_path = tmp_path / "Episode.mkv"
    movie_path.touch()
    download_started = Event()
    allow_download_to_finish = Event()
    download_finished = Event()
    ocr_finished = Event()

    def fake_main(_movie_path, **kwargs):
        assert kwargs["defer_sync"] is True
        download_started.set()
        assert allow_download_to_finish.wait(5)
        with open(kwargs["subtitles_path"], "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("downloaded subtitle")
        download_finished.set()

    def fake_ocr(_movie_path, concurrent_jobs, _extracted_tracks):
        assert concurrent_jobs == cli.MAX_PARALLEL_OCR_JOBS
        assert download_started.wait(5)
        assert not download_finished.is_set()
        ocr_finished.set()
        return [("embedded: OCR stream 2", "ocr cues")]

    class FakeOcrTracks:
        def cleanup(self):
            pass

    def fake_extract(_movie_path):
        return FakeOcrTracks()

    def fake_sync(_subtitle_path, _references, **kwargs):
        assert download_finished.is_set()
        assert ocr_finished.is_set()
        assert kwargs["ocr_references"] == [("embedded: OCR stream 2", "ocr cues")]
        return True

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(tmp_path),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            browser_catalog=False,
            no_sync=False,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_collect_video_files", lambda _: [str(movie_path)])
    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        lambda _: [("embedded: image subtitle start times", "image cues")],
    )
    monkeypatch.setattr(cli, "extract_ocr_tracks", fake_extract)
    monkeypatch.setattr(cli, "read_ocr_references", fake_ocr)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(cli.cli_main)
        assert download_started.wait(5)
        assert ocr_finished.wait(5)
        assert not download_finished.is_set()
        allow_download_to_finish.set()
        with pytest.raises(SystemExit) as exit_info:
            result.result(timeout=5)

    assert exit_info.value.code == cli.EXIT_CODE_OK


def test_cli_batch_runs_two_ocr_jobs_in_parallel(tmp_path, monkeypatch):
    import argparse
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    import napi.main as cli

    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)

    movie_paths = [tmp_path / "Episode1.mkv", tmp_path / "Episode2.mkv"]
    for movie_path in movie_paths:
        movie_path.touch()
        movie_path.with_suffix(".srt").touch()

    both_ocr_started = Event()
    active_lock = Lock()
    active_ocr_jobs = 0
    maximum_active_ocr_jobs = 0

    class FakeOcrTracks:
        def cleanup(self):
            pass

    def fake_ocr(movie_path, concurrent_jobs, _extracted_tracks):
        nonlocal active_ocr_jobs, maximum_active_ocr_jobs
        assert concurrent_jobs == 2
        with active_lock:
            active_ocr_jobs += 1
            maximum_active_ocr_jobs = max(maximum_active_ocr_jobs, active_ocr_jobs)
            if active_ocr_jobs == 2:
                both_ocr_started.set()
        assert both_ocr_started.wait(5), "Both OCR jobs should run at the same time"
        with active_lock:
            active_ocr_jobs -= 1
        return [("embedded: OCR stream 2", movie_path)]

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(tmp_path),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            browser_catalog=False,
            no_sync=False,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_collect_video_files", lambda _: [str(movie_path) for movie_path in movie_paths])
    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        lambda _: [("embedded: image subtitle start times", "image cues")],
    )
    monkeypatch.setattr(cli, "extract_ocr_tracks", lambda _: FakeOcrTracks())
    monkeypatch.setattr(cli, "read_ocr_references", fake_ocr)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: True)

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert maximum_active_ocr_jobs == 2


def test_cli_batch_runs_synchronization_jobs_in_parallel(tmp_path, monkeypatch):
    import argparse
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    import napi.main as cli

    movie_paths = [tmp_path / "Episode1.mkv", tmp_path / "Episode2.mkv"]
    for movie_path in movie_paths:
        movie_path.touch()
        movie_path.with_suffix(".srt").write_text("subtitle", encoding="utf-8")

    both_syncs_started = Event()
    active_lock = Lock()
    active_sync_jobs = 0
    maximum_active_sync_jobs = 0

    def fake_sync(*_args, **_kwargs):
        nonlocal active_sync_jobs, maximum_active_sync_jobs
        with active_lock:
            active_sync_jobs += 1
            maximum_active_sync_jobs = max(maximum_active_sync_jobs, active_sync_jobs)
            if active_sync_jobs == 2:
                both_syncs_started.set()
        assert both_syncs_started.wait(5), "Two synchronization jobs should run at the same time"
        with active_lock:
            active_sync_jobs -= 1
        return True

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(tmp_path),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            browser_catalog=False,
            no_sync=False,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_collect_video_files", lambda _: [str(movie_path) for movie_path in movie_paths])
    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [("embedded: text stream", "reference cues")])
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert maximum_active_sync_jobs == 2


def test_cli_batch_synchronizes_with_process_workers(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    movie_paths = [tmp_path / "Episode1.mkv", tmp_path / "Episode2.mkv"]
    reference = "\n\n".join(
        "{}\n00:00:{:02d},000 --> 00:00:{:02d},500\nCue {}".format(index, index * 10, index * 10 + 1, index)
        for index in range(1, 9)
    )
    candidate = "\n\n".join(
        "{}\n00:00:{:02d},000 --> 00:00:{:02d},500\nCue {}".format(index, index * 10 + 5, index * 10 + 6, index)
        for index in range(1, 9)
    )
    for movie_path in movie_paths:
        movie_path.touch()
        movie_path.with_suffix(".srt").write_text(candidate, encoding="utf-8")

    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(tmp_path),
            target=None,
            hash=None,
            from_enc=None,
            catalog_url=None,
            browser_catalog=False,
            no_sync=False,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_collect_video_files", lambda _: [str(movie_path) for movie_path in movie_paths])
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [("embedded: text stream", reference)])

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    for movie_path in movie_paths:
        assert "00:00:10,000 --> 00:00:11,500" in movie_path.with_suffix(".srt").read_text(encoding="utf-8")


def test_cli_batch_no_sync_saves_extracted_subtitles_without_modifying_existing(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    folder = tmp_path / "videos"
    folder.mkdir()
    movie_path = folder / "Episode.mkv"
    movie_path.touch()
    subtitle_path = folder / "Episode.srt"
    subtitle_path.write_text("existing subtitle", encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "_parse_args",
        lambda: argparse.Namespace(
            movie_path=str(folder),
            target=None,
            hash=None,
            catalog_url=None,
            browser_catalog=False,
            from_enc=None,
            no_sync=True,
            signature=None,
            subdir=False,
            suffix=None,
            src=None,
            lang="pol",
            save_extracted=True,
            debug=False,
        ),
    )
    monkeypatch.setattr(cli, "_collect_video_files", lambda _: [str(movie_path)])
    extracted_calls = []
    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        lambda movie, save_extracted, subdir: extracted_calls.append((movie, save_extracted, subdir)) or [],
    )
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *args, **kwargs: pytest.fail("should not sync"))

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == 0
    assert subtitle_path.read_text(encoding="utf-8") == "existing subtitle"
    assert extracted_calls == [(str(movie_path), True, False)]


def test_browser_catalog_is_enabled_by_default_and_can_be_disabled(monkeypatch):
    import sys

    import napi.main as cli

    monkeypatch.setattr(sys, "argv", ["napi-py", "Example.mkv"])
    assert cli._parse_args().browser_catalog is True

    monkeypatch.setattr(sys, "argv", ["napi-py", "--no-browser-catalog", "Example.mkv"])
    assert cli._parse_args().browser_catalog is False

    monkeypatch.setattr(sys, "argv", ["napi-py", "--year", "2003", "Example.mkv"])
    assert cli._parse_args().year == 2003


def test_directory_accepts_a_shared_catalog_url(tmp_path, monkeypatch):
    import sys

    import napi.main as cli

    folder = tmp_path / "series"
    folder.mkdir()
    (folder / "Episode.S01E01.mkv").write_bytes(b"video")
    catalog_url = "https://www.napiprojekt.pl/napisy1,1,1-dla-6802-series"
    captured = []

    browser_instances = []

    class FakeBrowserCatalog:
        def __init__(self):
            browser_instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    def fake_process_batch(video_jobs, args, browser_catalog, summary=None):
        captured.append((video_jobs, args.catalog_url, browser_catalog, summary))
        return cli.EXIT_CODE_OK

    monkeypatch.setattr(sys, "argv", ["napi-py", "--catalog-url", catalog_url, str(folder)])
    monkeypatch.setattr(cli, "NapiprojektBrowserCatalog", FakeBrowserCatalog)
    monkeypatch.setattr(cli, "_process_batch_pipeline", fake_process_batch)

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert captured[0][0] == [(str(folder / "Episode.S01E01.mkv"), None)]
    assert captured[0][1:3] == (catalog_url, browser_instances[0])


def test_single_file_reuses_existing_sidecar_instead_of_downloading(tmp_path, monkeypatch):
    import sys

    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    movie_path.touch()
    subtitle_path = tmp_path / "Episode.srt"
    subtitle_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nExisting text\n", encoding="utf-8")

    class UnexpectedBrowserCatalog:
        def __init__(self):
            pytest.fail("Catalog browser should not start for an existing subtitle")

    monkeypatch.setattr(
        sys,
        "argv",
        ["napi-py", "--signature", "Synchro: <i>Bonaducci</i>", str(movie_path)],
    )
    monkeypatch.setattr(cli, "NapiprojektBrowserCatalog", UnexpectedBrowserCatalog)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [])

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    output = subtitle_path.read_text(encoding="utf-8-sig")
    assert "Existing text" in output
    assert "Synchro: <i>Bonaducci</i>" in output


def test_output_and_signature_options_are_parsed(monkeypatch):
    import sys

    import napi.main as cli

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "napi-py",
            "--signature",
            "Synchro: <i>Bonaducci</i>",
            "--subdir",
            "--suffix",
            "pol",
            "--src",
            "existing-subs",
            "--lang",
            "eng",
            "--save-extracted",
            "--extract",
            "--update",
            "--debug",
            "Example.mkv",
        ],
    )
    args = cli._parse_args()

    assert args.signature == "Synchro: <i>Bonaducci</i>"
    assert args.subdir is True
    assert args.suffix == "pol"
    assert args.src == "existing-subs"
    assert args.lang == "eng"
    assert args.save_extracted is True
    assert args.extract is True
    assert args.update is True
    assert args.debug is True


def test_extracted_subtitle_cannot_overwrite_download_output(tmp_path):
    import argparse

    import napi.main as cli

    movie_path = str(tmp_path / "Example.mkv")
    args = argparse.Namespace(save_extracted=True, subdir=False, target=None, suffix="eng")

    with pytest.raises(ValueError, match="overwrite the extracted"):
        cli._validate_extracted_subtitle_target(movie_path, args)
    args.target = str(tmp_path / "Example.eng.2.srt")
    args.suffix = None
    with pytest.raises(ValueError, match="overwrite the extracted"):
        cli._validate_extracted_subtitle_target(movie_path, args)


def test_keep_extracted_option_was_renamed_to_extract(monkeypatch):
    import sys

    import napi.main as cli

    monkeypatch.setattr(sys, "argv", ["napi-py", "--keep-extracted", "Example.mkv"])

    with pytest.raises(SystemExit) as exit_info:
        cli._parse_args()

    assert exit_info.value.code == 2


def test_cli_extract_skips_download_pipeline(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    movie_path = tmp_path / "Example.mkv"
    movie_path.touch()
    args = argparse.Namespace(
        movie_path=str(movie_path),
        extract=True,
        target=None,
        hash=None,
        catalog_url=None,
        src=None,
        suffix=None,
        debug=False,
        subdir=False,
    )
    extracted = []
    monkeypatch.setattr(cli, "_parse_args", lambda: args)
    monkeypatch.setattr(
        cli,
        "extract_embedded_subtitles",
        lambda movie, subdir, suffix: extracted.append((movie, subdir, suffix)),
    )
    monkeypatch.setattr(
        cli,
        "_process_batch_pipeline",
        lambda *_args, **_kwargs: pytest.fail("--extract must not run the download pipeline"),
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert extracted == [(str(movie_path), False, None)]


def test_cli_update_skips_normal_outputs_and_schedules_missing_and_intermediate(tmp_path, monkeypatch, caplog):
    import argparse
    import logging

    import napi.main as cli

    folder = tmp_path / "videos"
    folder.mkdir()
    normal = folder / "Normal.mkv"
    processing = folder / "Processing.mkv"
    unverified = folder / "Unverified.mkv"
    missing = folder / "Missing.mkv"
    for movie in (normal, processing, unverified, missing):
        movie.touch()
    normal.with_suffix(".srt").write_text("already verified", encoding="utf-8")
    processing.with_name("Processing.processing.srt").write_text("staged", encoding="utf-8")
    processing.with_name("Processing.unverified.srt").write_text("older unverified", encoding="utf-8")
    unverified.with_name("Unverified.unverified.srt").write_text("needs retry", encoding="utf-8")

    args = argparse.Namespace(
        movie_path=str(folder),
        update=True,
        no_sync=False,
        src=None,
        target=None,
        hash=None,
        catalog_url=None,
        browser_catalog=False,
        subdir=False,
        suffix=None,
        save_extracted=False,
        debug=False,
    )
    captured = []

    def fake_pipeline(video_jobs, _args, _browser_catalog, summary=None):
        captured.extend(video_jobs)
        summary.append(("VERIFIED", str(processing.with_suffix(".srt"))))
        return cli.EXIT_CODE_OK

    monkeypatch.setattr(cli, "_parse_args", lambda: args)
    monkeypatch.setattr(
        cli, "_collect_video_files", lambda _: [str(movie) for movie in (normal, processing, unverified, missing)]
    )
    monkeypatch.setattr(cli, "_process_batch_pipeline", fake_pipeline)
    caplog.set_level(logging.INFO)

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert captured == [
        (str(processing), str(processing.with_name("Processing.processing.srt"))),
        (str(unverified), str(unverified.with_name("Unverified.unverified.srt"))),
        (str(missing), None),
    ]
    assert "Run summary:" in caplog.text
    assert "SKIPPED:" in caplog.text


def test_cli_update_downloads_missing_subtitle_for_single_video(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    movie_path = tmp_path / "Missing.mkv"
    movie_path.touch()
    args = argparse.Namespace(
        movie_path=str(movie_path),
        update=True,
        no_sync=False,
        src=None,
        target=None,
        hash=None,
        catalog_url=None,
        browser_catalog=False,
        subdir=False,
        suffix=None,
        save_extracted=False,
        debug=False,
        from_enc=None,
        lang="pol",
        signature=None,
    )
    captured = []

    monkeypatch.setattr(cli, "_parse_args", lambda: args)
    monkeypatch.setattr(
        cli,
        "_process_batch_pipeline",
        lambda video_jobs, *_args, **_kwargs: captured.extend(video_jobs) or cli.EXIT_CODE_OK,
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert captured == [(str(movie_path), None)]


def test_update_pipeline_retries_intermediate_and_promotes_verified_output(tmp_path, monkeypatch):
    import argparse

    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    movie_path.touch()
    final_path = movie_path.with_suffix(".srt")
    retry_path = movie_path.with_name("Episode.unverified.srt")
    retry_path.write_text("subtitle to retry", encoding="utf-8")
    synchronized_paths = []

    def fake_synchronize(_movie_path, subtitle_path, **_kwargs):
        synchronized_paths.append(subtitle_path)
        return cli._SubtitleProcessResult(cli.EXIT_CODE_OK, alignment_succeeded=True)

    args = argparse.Namespace(
        target=None,
        no_sync=False,
        update=True,
        subdir=False,
        suffix=None,
        save_extracted=False,
        signature=None,
        lang="pol",
        src=None,
        from_enc=None,
        catalog_url=None,
        year=None,
    )
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda *_args: [])
    monkeypatch.setattr(cli, "_process_existing_subtitle", fake_synchronize)

    summary = []
    exit_code = cli._process_batch_pipeline([(str(movie_path), str(retry_path))], args, None, summary)

    assert exit_code == cli.EXIT_CODE_OK
    assert synchronized_paths == [str(retry_path)]
    assert final_path.read_text(encoding="utf-8") == "subtitle to retry"
    assert not retry_path.exists()
    assert summary == [("VERIFIED", str(final_path))]


def test_batch_interrupt_cancels_queued_futures_and_stops_submissions(monkeypatch):
    from concurrent.futures import Future

    import napi.main as cli

    class FakeExecutor:
        def __init__(self):
            self.shutdown_calls = []

        def shutdown(self, wait=True, *, cancel_futures=False):
            self.shutdown_calls.append((wait, cancel_futures))

    def interrupt_wait(*_args, **_kwargs):
        raise KeyboardInterrupt

    future = Future()
    job = cli._BatchPipelineJob("Movie.mkv", "Movie.srt", None, "Movie.srt")
    executor = FakeExecutor()
    monkeypatch.setattr(cli, "wait", interrupt_wait)

    with pytest.raises(KeyboardInterrupt):
        cli._wait_for_batch_completion({future: (job, "download")}, (executor,))

    assert future.cancelled()
    assert executor.shutdown_calls == [(False, True)]


def test_cli_selects_progress_or_debug_logging_level(monkeypatch, tmp_path):
    import argparse
    import logging

    import napi.main as cli

    movie_path = tmp_path / "Example.mkv"
    args = argparse.Namespace(
        movie_path=str(movie_path),
        target=None,
        hash=None,
        catalog_url=None,
        browser_catalog=False,
        from_enc=None,
        no_sync=False,
        signature=None,
        subdir=False,
        suffix=None,
        src=None,
        lang="pol",
        debug=False,
    )
    configured_levels = []
    monkeypatch.setattr(cli, "_parse_args", lambda: args)
    monkeypatch.setattr(cli, "setup_logger", configured_levels.append)

    def fake_main(*args, **kwargs):
        with open(kwargs["subtitles_path"], "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write("downloaded subtitle")

    monkeypatch.setattr(cli, "main", fake_main)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: [])

    for debug, expected_level in ((False, cli.PROGRESS_LEVEL), (True, logging.DEBUG)):
        args.debug = debug
        with pytest.raises(SystemExit) as exit_info:
            cli.cli_main()

        assert exit_info.value.code == cli.EXIT_CODE_OK
        assert configured_levels[-1] == expected_level


def test_sync_prefers_translated_ocr_text_over_image_timestamp_fit(tmp_path, monkeypatch):
    import napi.subtitle_sync as sync

    candidate_text = """1
00:00:15,000 --> 00:00:16,000
Pospieszcie się.

2
00:00:25,000 --> 00:00:26,000
No to ruchy.

3
00:00:35,000 --> 00:00:36,000
Charlie.

4
00:00:45,000 --> 00:00:46,000
Załaduj.
"""
    translated_candidate = parse_subtitles("""1
00:00:15,000 --> 00:00:16,000
Hurry up.

2
00:00:25,000 --> 00:00:26,000
Move then.

3
00:00:35,000 --> 00:00:36,000
Charlie.

4
00:00:45,000 --> 00:00:46,000
Load it up.
""")
    ocr_reference = """1
00:00:10,000 --> 00:00:11,000
Hurry up.

2
00:00:20,000 --> 00:00:21,000
Move then.

3
00:00:30,000 --> 00:00:31,000
Charlie.

4
00:00:40,000 --> 00:00:41,000
Load it up.
"""
    image_timestamps = """1
00:01:40,000 --> 00:01:40,000

2
00:01:50,000 --> 00:01:50,000

3
00:02:00,000 --> 00:02:00,000

4
00:02:10,000 --> 00:02:10,000
"""
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(candidate_text, encoding="utf-8")
    monkeypatch.setattr(sync, "_translate_polish_candidate", lambda _: translated_candidate)
    monkeypatch.setattr(sync, "_read_ocr_reference", lambda *_: pytest.fail("OCR should be precomputed"))

    changed = sync.synchronize_subtitle_file(
        str(subtitle_path),
        [("embedded: stream 2 (image subtitle start times)", image_timestamps)],
        movie_path=str(tmp_path / "video.mkv"),
        ocr_references=[("embedded: OCR stream 2", ocr_reference)],
    )

    assert changed is True
    rendered = parse_subtitles(subtitle_path.read_text(encoding="utf-8"))
    assert [cue.start for cue in rendered] == pytest.approx([10, 20, 30, 40])
    assert [cue.text for cue in rendered] == [cue.text for cue in parse_subtitles(candidate_text)]


def test_argos_language_discovery_info_is_suppressed(caplog):
    import logging

    from napi.subtitle_sync import _get_installed_translation_languages

    argos_logger = logging.getLogger("argostranslate.utils")
    previous_level = argos_logger.level

    class FakeTranslate:
        def get_installed_languages(self):
            assert argos_logger.getEffectiveLevel() >= logging.WARNING
            argos_logger.info("('get_installed_languages',)")
            return ["en"]

    with caplog.at_level(logging.INFO):
        assert _get_installed_translation_languages(FakeTranslate()) == ["en"]

    assert argos_logger.level == previous_level
    assert "('get_installed_languages',)" not in caplog.text


def test_default_subtitle_path_is_next_to_movie_with_srt_extension(tmp_path):
    from napi.store_subs import get_target_path_for_subtitle

    movie_path = tmp_path / "Episode 1.mkv"

    assert get_target_path_for_subtitle(str(movie_path)) == str(tmp_path / "Episode 1.srt")
    assert get_target_path_for_subtitle(str(movie_path), suffix="pol") == str(tmp_path / "Episode 1.pol.srt")
    assert get_target_path_for_subtitle(str(movie_path), subdir=True) == str(tmp_path / "subtitles" / "Episode 1.srt")
    assert get_target_path_for_subtitle(str(movie_path), subdir=True, suffix="pol") == str(
        tmp_path / "subtitles" / "Episode 1.pol.srt"
    )


def test_browser_catalog_continues_when_terminal_is_closed_during_isatty(monkeypatch):
    import napi.browser_catalog as browser_catalog

    class ClosedStdin:
        def isatty(self):
            raise ValueError("I/O operation on closed file")

    waits = []
    monkeypatch.setattr(browser_catalog.sys, "stdin", ClosedStdin())
    monkeypatch.setattr(browser_catalog.time, "sleep", waits.append)

    browser_catalog.NapiprojektBrowserCatalog._wait_for_user()

    assert waits == [browser_catalog.VERIFICATION_TIMEOUT_SECONDS]


def test_browser_catalog_continues_when_terminal_closes_during_prompt(monkeypatch):
    import napi.browser_catalog as browser_catalog

    class InteractiveStdin:
        def isatty(self):
            return True

    def closed_input(_):
        raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(browser_catalog.sys, "stdin", InteractiveStdin())
    monkeypatch.setattr(browser_catalog.NapiprojektBrowserCatalog, "_wait_for_enter", staticmethod(closed_input))
    waits = []
    monkeypatch.setattr(browser_catalog.time, "sleep", waits.append)

    browser_catalog.NapiprojektBrowserCatalog._wait_for_user()

    assert waits == [browser_catalog.VERIFICATION_TIMEOUT_SECONDS]


def test_browser_catalog_reports_verification_if_challenge_remains(monkeypatch):
    import napi.browser_catalog as browser_catalog_module
    from napi.browser_catalog import NapiprojektBrowserCatalog
    from napi.catalog import FilmwebMatch

    page_url = "https://www.napiprojekt.pl/napisy1,7,0-dla-white-vengeance"
    responses = [
        {
            "status": "verification",
            "message": "catalog page still shows a verification challenge",
            "resume_page_url": page_url,
            "catalog_title": "Hong Men Yan",
        },
        {
            "status": "verification",
            "message": "catalog page still shows a verification challenge",
            "resume_page_url": page_url,
        },
    ]
    jobs = []

    class FakeBridge:
        def request(self, job):
            jobs.append(dict(job))
            return responses.pop(0)

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    monkeypatch.setattr(
        browser_catalog_module,
        "search_filmweb_match",
        lambda *_args, **_kwargs: FilmwebMatch((), None, None),
    )
    monkeypatch.setattr(NapiprojektBrowserCatalog, "_wait_for_user", staticmethod(lambda: None))

    with pytest.raises(CatalogVerificationError, match="still required after retry"):
        catalog.search_candidates("White Vengeance 2011.mkv")

    assert jobs[1]["resume_page_url"] == page_url
    assert jobs[1]["resume_catalog_title"] == "Hong Men Yan"


def test_catalog_verification_failure_does_not_retry_direct_catalog(monkeypatch):
    import napi.main as cli

    class FakeBrowserCatalog:
        def search_candidates(self, *_args, **_kwargs):
            raise CatalogVerificationError("challenge remains")

    monkeypatch.setattr(cli, "search_candidates", lambda *_args, **_kwargs: pytest.fail("unexpected fallback"))

    assert cli._search_catalog_candidates("Movie.mkv", None, None, FakeBrowserCatalog()) == []


def test_browser_catalog_auto_continues_after_verification_timeout(monkeypatch):
    import napi.browser_catalog as browser_catalog

    class InteractiveStdin:
        def isatty(self):
            return True

    timeouts = []

    def timed_out(timeout):
        timeouts.append(timeout)
        return False

    monkeypatch.setattr(browser_catalog.sys, "stdin", InteractiveStdin())
    monkeypatch.setattr(browser_catalog.NapiprojektBrowserCatalog, "_wait_for_enter", staticmethod(timed_out))

    browser_catalog.NapiprojektBrowserCatalog._wait_for_user()

    assert timeouts == [7]


def test_browser_catalog_enter_wait_expires_without_input(monkeypatch):
    import sys

    import napi.browser_catalog as browser_catalog

    if browser_catalog.os.name == "nt":
        clock = [0.0]

        class FakeMsvcrt:
            @staticmethod
            def kbhit():
                return False

        monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
        monkeypatch.setattr(browser_catalog.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(browser_catalog.time, "sleep", lambda duration: clock.__setitem__(0, clock[0] + duration))
    else:
        monkeypatch.setattr(browser_catalog.select, "select", lambda *args: ([], [], []))

    assert browser_catalog.NapiprojektBrowserCatalog._wait_for_enter(7) is False


def test_browser_catalog_resumes_visible_catalog_and_prompts_only_once(monkeypatch):
    import napi.browser_catalog as browser_catalog_module
    from napi.catalog import FilmwebMatch
    from napi.browser_catalog import NapiprojektBrowserCatalog

    first_page = "https://www.napiprojekt.pl/napisy1,7,0-dla-boardwalk-empire-s01e01"
    second_page = "https://www.napiprojekt.pl/napisy1,7,0-dla-boardwalk-empire-s01e02"
    responses = [
        {"status": "verification", "resume_page_url": first_page},
        {"status": "ok", "candidates": []},
        {"status": "verification", "resume_page_url": second_page},
        {"status": "ok", "candidates": []},
    ]
    jobs = []
    prompts = []

    class FakeBridge:
        def request(self, job):
            jobs.append(dict(job))
            return responses.pop(0)

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    monkeypatch.setattr(
        browser_catalog_module,
        "search_filmweb_match",
        lambda *_args, **_kwargs: FilmwebMatch((), None, None),
    )
    monkeypatch.setattr(NapiprojektBrowserCatalog, "_wait_for_user", staticmethod(lambda: prompts.append(True)))

    catalog.search_candidates("Boardwalk Empire S01 E01.mkv", year=2003)
    catalog.search_candidates("Boardwalk Empire S01 E02.mkv")

    assert len(prompts) == 1
    assert jobs[0]["form"]["queryYear"] == "2003"
    assert "resume_page_url" not in jobs[0]
    assert jobs[1]["resume_page_url"] == first_page
    assert "resume_page_url" not in jobs[2]
    assert jobs[3]["resume_page_url"] == second_page


def test_browser_catalog_passes_specific_page_to_extension(caplog):
    import logging

    from napi.browser_catalog import NapiprojektBrowserCatalog

    catalog_url = "https://www.napiprojekt.pl/napisy1,1,1-dla-6802-series"
    jobs = []

    class FakeBridge:
        def request(self, job):
            jobs.append(job)
            return {"status": "ok", "catalog_url": catalog_url, "candidates": []}

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    caplog.set_level(logging.INFO, logger="napi.browser_catalog")
    assert catalog.search_candidates("Series S01E01.mkv", catalog_url=catalog_url) == []
    assert jobs[0]["catalog_url"] == catalog_url
    assert "Using Napiprojekt catalog page: {}".format(catalog_url) in caplog.text


def test_browser_catalog_logs_automatically_selected_page(monkeypatch, caplog):
    import logging

    import napi.browser_catalog as browser_catalog_module
    from napi.catalog import FilmwebMatch
    from napi.browser_catalog import NapiprojektBrowserCatalog

    catalog_url = "https://www.napiprojekt.pl/napisy1,7,0-dla-white-vengeance-2011"
    jobs = []

    class FakeBridge:
        def request(self, job):
            jobs.append(job)
            return {
                "status": "ok",
                "catalog_url": catalog_url,
                "catalog_title": "White Vengeance",
                "catalog_title_matcher": "filmweb-link-v2",
                "filmweb_id_match": True,
                "filmweb_link_url": "https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023",
                "filmweb_title_match": True,
                "candidates": [],
            }

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    monkeypatch.setattr(
        browser_catalog_module,
        "search_filmweb_match",
        lambda *_args, **_kwargs: FilmwebMatch(
            ("Podstępna gra", "White Vengeance"),
            "640023",
            "https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023",
        ),
    )
    caplog.set_level(logging.INFO, logger="napi.browser_catalog")

    assert catalog.search_candidates("White Vengeance 2011.mkv") == []
    assert "Using Napiprojekt catalog page: {}".format(catalog_url) in caplog.text
    assert "Napiprojekt selected title: White Vengeance" in caplog.text
    assert "matches the Filmweb movie ID 640023" in caplog.text
    assert jobs[0]["filmweb_titles"] == ["Podstępna gra", "White Vengeance"]
    assert jobs[0]["filmweb_id"] == "640023"
    assert jobs[0]["filmweb_url"] == "https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023"


def test_browser_catalog_warns_when_extension_lacks_filmweb_selection(monkeypatch, caplog):
    import logging

    import napi.browser_catalog as browser_catalog_module
    from napi.catalog import FilmwebMatch
    from napi.browser_catalog import NapiprojektBrowserCatalog

    class FakeBridge:
        def request(self, _job):
            return {
                "status": "ok",
                "catalog_url": "https://www.napiprojekt.pl/napisy1,7,0-dla-tekken",
                "candidates": [],
            }

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    monkeypatch.setattr(
        browser_catalog_module,
        "search_filmweb_match",
        lambda *_args, **_kwargs: FilmwebMatch(("Podstępna gra", "White Vengeance"), "640023", None),
    )
    caplog.set_level(logging.WARNING, logger="napi.browser_catalog")

    catalog.search_candidates("White Vengeance 2011.mkv")

    assert "Browser extension is outdated; reload it" in caplog.text
