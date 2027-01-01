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

    title, is_episode, season, episode, year = parse_video_name("1917.mkv")
    assert title == "1917"
    assert is_episode is False
    assert (season, episode, year) == (None, None, None)


def test_parse_video_name_extracts_leading_year_before_separated_title():
    title, is_episode, season, episode, year = parse_video_name("1994 - Wes Cravens New Nightmare.mkv")

    assert title == "Wes Cravens New Nightmare"
    assert is_episode is False
    assert (season, episode, year) == (None, None, 1994)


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
    caplog.set_level(logging.DEBUG, logger="napi.catalog")

    candidates = search_candidates(movie_path, year=2003)

    assert calls[0][0] == catalog.CATALOG_SEARCH_URL
    assert calls[1][0].endswith("20753-boardwalk-empire-s01e01")
    assert "Using Napiprojekt catalog page: {}".format(calls[1][0]) in caplog.text
    assert candidates[0].movie_hash == "d" * 32
    assert candidates[0].downloads == 700


def test_direct_catalog_search_logs_selected_filmweb_link(monkeypatch, caplog):
    import logging
    import napi.catalog as catalog

    search_html = """
    <div>
      <a class="movieTitleCat" href="/napisy-8223-nowy-koszmar-wesa-cravena">
        Nowy koszmar Wesa Cravena (Freddy's New Nightmare)
      </a>
      <a href="https://www.filmweb.pl/film/Nowy+koszmar+Wesa+Cravena-1994-8223">Filmweb</a>
    </div>
    """

    def fake_download(_url, data=None):
        return (search_html if data is not None else "").encode("utf-8")

    monkeypatch.setattr(catalog, "_download", fake_download)
    monkeypatch.setattr(
        catalog,
        "search_filmweb_match",
        lambda *_args, **_kwargs: catalog.FilmwebMatch((), None, None),
    )
    caplog.set_level(logging.DEBUG, logger="napi.catalog")

    assert catalog.search_candidates("1994 - Wes Cravens New Nightmare.mkv") == []
    assert "Napiprojekt selected title: Nowy koszmar Wesa Cravena" in caplog.text
    assert (
        "Napiprojekt result Filmweb link: https://www.filmweb.pl/film/Nowy+koszmar+Wesa+Cravena-1994-8223"
        in caplog.text
    )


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


def test_catalog_search_uses_filmweb_link_year_when_filename_title_search_misses():
    search_html = """
    <div class="search-result">
      <a class="movieTitleCat" href="/napisy-100-wes-cravens-new-nightmare">Wes Cravens New Nightmare</a>
      <a href="https://www.filmweb.pl/film/Other+film-2012-111">Filmweb</a>
    </div>
    <div class="search-result">
      <a class="movieTitleCat" href="/napisy-200-nowy-koszmar-wesa-cravena">Nowy koszmar Wesa Cravena (Freddy's New Nightmare)</a>
      <a href="https://www.filmweb.pl/film/Nowy+koszmar+Wesa+Cravena-1994-8223">Filmweb</a>
    </div>
    """

    page_url = catalog_page_from_search_html("1994 - Wes Cravens New Nightmare.mkv", search_html)

    assert page_url.endswith("200-nowy-koszmar-wesa-cravena")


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


def test_filmweb_search_retries_filename_without_possessive_apostrophe(monkeypatch):
    import napi.catalog as catalog

    queries = []

    def fake_search(query, entity_type):
        queries.append((query, entity_type))
        if query == "Freddys Dead The Final Nightmare 1991":
            return "Nudist Colony of the Dead", "244394"
        if query == "Freddy's Dead The Final Nightmare 1991":
            return "Freddy's Dead: The Final Nightmare", "6856"
        return None, None

    monkeypatch.setattr(catalog, "_filmweb_search_hit", fake_search)
    monkeypatch.setattr(
        catalog,
        "_filmweb_page_metadata",
        lambda _title, _year, filmweb_id, _entity_type: (
            (
                "Freddy nie żyje: Koniec koszmaru",
                "https://www.filmweb.pl/film/Freddy+nie+%C5%BCyje%3A+Koniec+koszmaru-1991-6856",
                1991,
            )
            if filmweb_id == "6856"
            else (
                "Nudist Colony of the Dead",
                "https://www.filmweb.pl/film/Nudist+Colony+of+the+Dead-1991-244394",
                1991,
            )
        ),
    )

    match = catalog.search_filmweb_match("1991 - Freddys Dead The Final Nightmare.mkv")

    assert match.filmweb_id == "6856"
    assert match.filmweb_url == ("https://www.filmweb.pl/film/Freddy+nie+%C5%BCyje%3A+Koniec+koszmaru-1991-6856")
    assert queries == [
        ("Freddys Dead The Final Nightmare 1991", "film"),
        ("Freddy's Dead The Final Nightmare 1991", "film"),
    ]


def test_filmweb_search_uses_series_type_for_episodes(monkeypatch):
    import napi.catalog as catalog

    searches = []

    def fake_search(query, entity_type):
        searches.append((query, entity_type))
        return "Boardwalk Empire", "12345"

    monkeypatch.setattr(catalog, "_filmweb_search_hit", fake_search)

    assert catalog.search_filmweb_titles("Boardwalk Empire S01E01.mkv") == ["Boardwalk Empire"]
    assert searches == [("Boardwalk Empire", "serial")]


def test_filmweb_search_logs_when_no_title_matches(monkeypatch, caplog):
    import logging
    import napi.catalog as catalog

    monkeypatch.setattr(catalog, "_filmweb_search_hit", lambda *_args: (None, None))
    caplog.set_level(logging.DEBUG, logger="napi.catalog")

    assert catalog.search_filmweb_match("Wes Cravens New Nightmare (1994).mkv") == catalog.FilmwebMatch((), None, None)
    assert "Filmweb title search returned no match" in caplog.text
    assert "Filmweb matched Napiprojekt search title: \n" not in caplog.text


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


def test_asr_reference_is_treated_as_an_english_text_source():
    import napi.subtitle_sync as sync

    assert sync._is_english_text_reference("asr: stable-ts large-v3")
    assert sync._is_english_text_reference("whisperx: English transcript")


def test_sync_reports_partial_whisperx_text_match_for_fallback(tmp_path):
    candidate = """1
00:00:10,000 --> 00:00:11,000
The meeting starts now

2
00:00:20,000 --> 00:00:21,000
Please sit down
"""
    reference = candidate.replace("00:00:10,", "00:00:05,").replace("00:00:20,", "00:00:15,")
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(candidate, encoding="utf-8")
    partial_matches = []

    alignment = synchronize_subtitle_file(
        str(subtitle_path),
        [("whisperx: English transcript", reference)],
        language="eng",
        on_english_text_mismatch=partial_matches.append,
    )

    assert alignment is None
    assert partial_matches == [2]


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


def test_sync_prefers_embedded_text_over_ocr_and_asr(tmp_path):
    import napi.subtitle_sync as sync

    subtitle_path = tmp_path / "candidate.srt"
    candidate = (
        "1\n00:00:30,000 --> 00:00:31,000\nHello there\n\n"
        "2\n00:00:40,000 --> 00:00:41,000\nHow are you\n\n"
        "3\n00:00:50,000 --> 00:00:51,000\nGood morning\n\n"
        "4\n00:01:00,000 --> 00:01:01,000\nSee you later\n"
    )
    embedded_text = (
        "1\n00:00:10,000 --> 00:00:11,000\nHello there\n\n"
        "2\n00:00:20,000 --> 00:00:21,000\nHow are you\n\n"
        "3\n00:00:30,000 --> 00:00:31,000\nGood morning\n\n"
        "4\n00:00:40,000 --> 00:00:41,000\nSee you later\n"
    )
    ocr_text = (
        "1\n00:00:05,000 --> 00:00:06,000\nHello there\n\n"
        "2\n00:00:15,000 --> 00:00:16,000\nHow are you\n\n"
        "3\n00:00:25,000 --> 00:00:26,000\nGood morning\n\n"
        "4\n00:00:35,000 --> 00:00:36,000\nSee you later\n"
    )
    asr_text = (
        "1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n"
        "2\n00:00:11,000 --> 00:00:12,000\nHow are you\n\n"
        "3\n00:00:21,000 --> 00:00:22,000\nGood morning\n\n"
        "4\n00:00:31,000 --> 00:00:32,000\nSee you later\n"
    )
    subtitle_path.write_text(candidate, encoding="utf-8")
    selected_sources = []

    assert sync.synchronize_subtitle_file(
        str(subtitle_path),
        [
            ("asr: stable-ts large-v3", asr_text),
            ("embedded: OCR English stream 3", ocr_text),
            ("embedded: English [eng]", embedded_text),
        ],
        language="eng",
        on_alignment_source=selected_sources.append,
    )

    assert selected_sources
    assert set(selected_sources) == {"embedded: English [eng]"}
    assert "00:00:10,000 --> 00:00:11,000" in subtitle_path.read_text(encoding="utf-8")


def test_duration_normalization_preserves_starts_caps_text_duration_and_resolves_overlap():
    from napi.subtitle_sync import Cue, normalize_cue_durations

    cues = [
        Cue(10, 30, "A" * 100),
        Cue(12, 12.5, "This is readable text."),
        Cue(14, 40, "<i>x</i>"),
    ]

    shortened, extended, overlap_clipped, unresolved_overlaps = normalize_cue_durations(cues)

    assert [cue.start for cue in cues] == [10, 12, 14]
    assert [cue.end for cue in cues] == pytest.approx([11.95, 13.1, 15.0])
    assert (shortened, extended, overlap_clipped, unresolved_overlaps) == (2, 1, 1, 0)
    assert all(cue.end <= next_cue.start for cue, next_cue in zip(cues, cues[1:]))


def test_duration_normalization_reports_overlaps_that_require_moving_starts():
    from napi.subtitle_sync import Cue, normalize_cue_durations

    cues = [Cue(10, 20, "Same-time cue"), Cue(10, 20, "Another cue")]

    shortened, extended, overlap_clipped, unresolved_overlaps = normalize_cue_durations(cues)

    assert [cue.start for cue in cues] == [10, 10]
    assert unresolved_overlaps == 1
    assert overlap_clipped == 0
    assert shortened + extended == 2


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


def test_sync_fits_text_transform_with_timing_outliers():
    from napi.subtitle_sync import Cue, _estimate_text_transform

    scale = 1.033
    offset = 32.6
    candidate = [
        Cue(start, start + 1, "Distinctive phrase number {}".format(index))
        for index, start in enumerate(range(100, 901, 100))
    ]
    reference = [
        Cue(
            scale * cue.start + offset + (20 if index == 2 else -25 if index == 6 else 0),
            scale * cue.start + offset + (21 if index == 2 else -24 if index == 6 else 1),
            cue.text,
        )
        for index, cue in enumerate(candidate)
    ]

    transform = _estimate_text_transform(reference, candidate)

    assert transform is not None
    assert transform[0] == pytest.approx(scale, abs=0.0005)
    assert transform[1] == pytest.approx(offset, abs=0.1)
    assert transform[2] == len(candidate)


@pytest.mark.parametrize("reference_name", ["embedded: English [eng]", "asr: stable-ts large-v3"])
def test_text_references_refine_local_cue_starts_consistently(tmp_path, reference_name):
    from napi.subtitle_sync import Cue, _render_subtitles

    offsets = [0.4, -0.4, 0.6, -0.6, 0.8, -0.8]
    candidate = [
        Cue(100 + index * 20, 102 + index * 20, "Distinctive phrase number {}".format(index))
        for index in range(len(offsets))
    ]
    reference = [
        Cue(cue.start + offsets[index], cue.end + offsets[index], cue.text) for index, cue in enumerate(candidate)
    ]
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(_render_subtitles(candidate, 1.0, 0.0), encoding="utf-8")

    result = synchronize_subtitle_file(
        str(subtitle_path),
        [(reference_name, _render_subtitles(reference, 1.0, 0.0))],
        language="eng",
    )

    assert result is True
    aligned = parse_subtitles(subtitle_path.read_text(encoding="utf-8"))
    assert [cue.start for cue in aligned] == pytest.approx([cue.start for cue in reference], abs=0.01)


def test_sync_applies_subtle_asr_scale_drift_instead_of_treating_it_as_identity(tmp_path):
    from napi.subtitle_sync import Cue, _render_subtitles

    scale = 1.0008
    candidate = [
        Cue(30 + index * 300, 32 + index * 300, "Distinctive phrase number {}".format(index)) for index in range(12)
    ]
    reference = [Cue(scale * cue.start, scale * cue.end, cue.text) for cue in candidate]
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(_render_subtitles(candidate, 1.0, 0.0), encoding="utf-8")

    result = synchronize_subtitle_file(
        str(subtitle_path),
        [("asr: stable-ts large-v3", _render_subtitles(reference, 1.0, 0.0))],
        language="eng",
    )

    assert result is True
    aligned = parse_subtitles(subtitle_path.read_text(encoding="utf-8"))
    assert aligned[-1].start == pytest.approx(reference[-1].start, abs=0.01)
    assert aligned[-1].start - candidate[-1].start > 2.5


@pytest.mark.parametrize(
    "reference_name",
    ["embedded: English [eng]", "embedded: OCR English stream 3", "asr: stable-ts large-v3"],
)
def test_local_timing_refinement_rejects_an_isolated_bad_reference_cue(tmp_path, reference_name):
    from napi.subtitle_sync import Cue, _render_subtitles

    candidate = [
        Cue(100 + index * 20, 102 + index * 20, "Distinctive phrase number {}".format(index)) for index in range(6)
    ]
    offsets = [0.4, -0.4, 0.6, 5.0, -0.6, 0.8]
    reference = [
        Cue(cue.start + offsets[index], cue.end + offsets[index], cue.text) for index, cue in enumerate(candidate)
    ]
    subtitle_path = tmp_path / "candidate.srt"
    subtitle_path.write_text(_render_subtitles(candidate, 1.0, 0.0), encoding="utf-8")

    result = synchronize_subtitle_file(
        str(subtitle_path),
        [(reference_name, _render_subtitles(reference, 1.0, 0.0))],
        language="eng",
    )

    assert result is True
    aligned = parse_subtitles(subtitle_path.read_text(encoding="utf-8"))
    assert aligned[2].start == pytest.approx(reference[2].start, abs=0.01)
    assert aligned[4].start == pytest.approx(reference[4].start, abs=0.01)
    assert aligned[3].start == pytest.approx(candidate[3].start, abs=1.0)
    assert abs(aligned[3].start - reference[3].start) > 4


def test_sync_rejects_large_asr_correction_with_only_local_matches(tmp_path):
    from napi.subtitle_sync import Cue, _render_subtitles

    candidate = [
        Cue(3000 + index * 300, 3002 + index * 300, "Distinctive phrase number {}".format(index)) for index in range(8)
    ]
    reference = [Cue(cue.start - 2867.83, cue.end - 2867.83, cue.text) for cue in candidate]
    subtitle_path = tmp_path / "candidate.srt"
    original = _render_subtitles(candidate, 1.0, 0.0)
    subtitle_path.write_text(original, encoding="utf-8")

    result = synchronize_subtitle_file(
        str(subtitle_path),
        [("asr: stable-ts large-v3", _render_subtitles(reference, 1.0, 0.0))],
        language="eng",
    )

    assert result is None
    assert subtitle_path.read_text(encoding="utf-8") == original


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


def test_sync_references_only_read_embedded_tracks(tmp_path, monkeypatch, caplog):
    import logging

    import napi.main as cli

    caplog.set_level(logging.DEBUG)
    english_references = [("embedded: English [eng]", "english subtitles")]
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: english_references)
    monkeypatch.setattr(
        cli,
        "transcribe_english_reference",
        lambda *_args, **_kwargs: pytest.fail("ASR must wait until the downloaded subtitle can guide sampling"),
    )

    assert cli._read_sync_references(str(tmp_path / "movie.mkv")) == english_references
    assert "Embedded English subtitle reference detected: embedded: English [eng]" in caplog.text

    non_english_references = [("embedded: pol", "polish subtitles")]
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda _: non_english_references)
    assert cli._read_sync_references(str(tmp_path / "movie.mkv")) == non_english_references


def test_generate_asr_transcript_uses_selected_backend_and_sampling_hints(tmp_path, monkeypatch):
    import napi.main as cli

    calls = []
    transcript = "1\n00:00:01,000 --> 00:00:02,000\nEnglish words\n"
    monkeypatch.setattr(
        cli,
        "transcribe_english_reference",
        lambda movie, **kwargs: calls.append((movie, kwargs)) or transcript,
    )

    assert (
        cli._generate_asr_transcript(
            str(tmp_path / "Movie.mkv"),
            "whisperx",
            "large-v3-turbo",
            "hint",
            [(75.0, 3)],
            save_asr_audio=True,
        )
        == transcript
    )
    assert calls == [
        (
            str(tmp_path / "Movie.mkv"),
            {
                "engine": "whisperx",
                "model": "large-v3-turbo",
                "phase": "hint",
                "subtitle_hints": [(75.0, 3)],
                "save_audio": True,
                "sample_percentage": 100,
                "refine_asr": False,
                "progress_position": None,
            },
        )
    ]

    cli._generate_asr_transcript(
        str(tmp_path / "Movie.mkv"),
        "stable-ts",
        "large-v3",
        "uniform",
        sample_percentage=50,
    )
    assert calls[-1][1]["sample_percentage"] == 50


def test_save_extracted_asr_transcript_preserves_successful_embedded_alignment(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Movie.mkv"
    subtitle_path = tmp_path / "Movie.srt"
    transcript = "1\n00:00:01,000 --> 00:00:02,000\nASR words\n"
    subtitle_path.write_text(transcript, encoding="utf-8")
    embedded_references = [("embedded: English [eng]", "embedded words")]
    saved = []
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cli, "_generate_asr_transcript", lambda *_args, **_kwargs: transcript)
    monkeypatch.setattr(
        cli,
        "save_extracted_subtitle",
        lambda _movie, text, _subdir, _number, suffix_prefix, overwrite: saved.append((text, suffix_prefix, overwrite)),
    )

    references = list(embedded_references)
    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        references,
        str(movie_path),
        "pol",
        save_extracted=True,
        asr_engine="stable-ts",
        asr_model="large-v3",
        suffix="alt",
    )

    assert result is True
    assert references[0] == embedded_references[0]
    assert references[1][0] == "asr: stable-ts large-v3"
    assert saved == [(transcript.rstrip(), "alt.eng-stable-ts-large-v3", True)]


def test_read_sync_references_names_extracted_files_with_user_suffix(tmp_path, monkeypatch):
    import napi.main as cli

    calls = []

    def fake_read_references(movie, save_extracted, subdir, extracted_suffix="eng"):
        calls.append((movie, save_extracted, subdir, extracted_suffix))
        return []

    monkeypatch.setattr(cli, "read_reference_subtitles", fake_read_references)

    cli._read_sync_references(str(tmp_path / "Movie.mkv"), True, True, "alt")

    assert calls == [(str(tmp_path / "Movie.mkv"), True, True, "alt.eng")]


def test_saved_asr_transcripts_from_different_suffix_runs_do_not_overwrite(tmp_path):
    import napi.main as cli

    movie_path = str(tmp_path / "Movie.mkv")
    cli._save_asr_transcript(movie_path, "first run", "stable-ts", "large-v3", False, "first")
    cli._save_asr_transcript(movie_path, "second run", "stable-ts", "large-v3", False, "second")

    first_path = tmp_path / "Movie.first.eng-stable-ts-large-v3.srt"
    second_path = tmp_path / "Movie.second.eng-stable-ts-large-v3.srt"
    assert first_path.read_text(encoding="utf-8-sig") == "first run"
    assert second_path.read_text(encoding="utf-8-sig") == "second run"


def test_save_asr_audio_forces_a_sample_after_successful_embedded_alignment(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Movie.mkv"
    subtitle_path = tmp_path / "Movie.srt"
    subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nHint text\n", encoding="utf-8")
    phases = []
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(cli, "_subtitle_hint_cues", lambda _path: [(20.0, 3)])
    monkeypatch.setattr(
        cli,
        "_generate_asr_transcript",
        lambda _movie, _engine, _model, phase, _hints, save_asr_audio=False, sample_percentage=100, refine_asr=False, progress_position=None: (
            phases.append((phase, save_asr_audio)) or "1\n00:00:20,000 --> 00:00:21,000\nASR words\n"
        ),
    )

    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        [("embedded: English [eng]", "embedded words")],
        str(movie_path),
        "pol",
        save_asr_audio=True,
    )

    assert result is True
    assert phases == [("hint-all", True)]


def test_asr_sync_expands_sampling_until_subtitle_is_verified(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Movie.mkv"
    subtitle_path = tmp_path / "Movie.srt"
    subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nHint text\n", encoding="utf-8")
    references = []
    phases = []

    def fake_transcribe(
        _movie_path,
        engine,
        model,
        phase,
        hints,
        save_asr_audio=False,
        sample_percentage=100,
        refine_asr=False,
        progress_position=None,
    ):
        assert save_asr_audio
        assert (engine, model) == ("stable-ts", "large-v3")
        assert hints
        phases.append(phase)
        index = len(phases)
        return "{}\n00:00:{:02d},000 --> 00:00:{:02d},000\nSample cue {}\n".format(index, index, index + 1, index)

    def fake_synchronize(_subtitle_path, current_references, **_kwargs):
        if current_references and current_references[-1][0] == "asr: stable-ts large-v3":
            return True if current_references[-1][1].count("Sample cue") == 2 else None
        return None

    monkeypatch.setattr(cli, "_subtitle_hint_cues", lambda _path: [(10.0, 2)])
    monkeypatch.setattr(cli, "_generate_asr_transcript", fake_transcribe)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_synchronize)

    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        references,
        str(movie_path),
        "pol",
        asr_engine="stable-ts",
        asr_model="large-v3",
        save_asr_audio=True,
    )

    assert result is True
    assert phases == ["hint-all", "uniform"]
    assert references[0][0] == "asr: stable-ts large-v3"
    assert "Sample cue 1" in references[0][1]
    assert "Sample cue 2" in references[0][1]


def test_explicit_asr_sample_percentage_retries_all_phases_after_verification(tmp_path, monkeypatch):
    import napi.main as cli

    subtitle_path = tmp_path / "Movie.srt"
    subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nHint text\n", encoding="utf-8")
    phases = []
    monkeypatch.setattr(cli, "cached_asr_reference", lambda *_args: None)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: True)

    def generate(
        _movie,
        _engine,
        _model,
        phase,
        _hints,
        save_asr_audio=False,
        sample_percentage=100,
        refine_asr=False,
        progress_position=None,
    ):
        phases.append((phase, sample_percentage))
        return "1\n00:00:20,000 --> 00:00:21,000\nASR words\n"

    monkeypatch.setattr(cli, "_generate_asr_transcript", generate)

    assert (
        cli._synchronize_subtitle_with_asr(
            str(subtitle_path),
            [],
            str(tmp_path / "Movie.mkv"),
            "pol",
            asr_samples=100,
        )
        is True
    )
    expected_phases = list(cli.ASR_SAMPLING_PHASES) * 2
    assert phases == [(phase, 100) for phase in expected_phases]


def test_automatic_asr_sampling_uses_every_downloaded_subtitle_hint(tmp_path, monkeypatch):
    import napi.main as cli

    subtitle_path = tmp_path / "Movie.srt"
    subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nHint text\n", encoding="utf-8")
    hints = [(290.0, 20), (310.0, 2), (800.0, 3)]
    phases = []
    synchronize_calls = []
    monkeypatch.setattr(cli, "cached_asr_reference", lambda *_args: None)
    monkeypatch.setattr(cli, "_subtitle_hint_cues", lambda _path: hints)

    def generate(_movie, _engine, _model, phase, passed_hints, **_kwargs):
        phases.append((phase, passed_hints))
        return "1\n00:00:20,000 --> 00:00:21,000\nASR words\n"

    def synchronize(*_args, **_kwargs):
        synchronize_calls.append(True)
        return None if len(synchronize_calls) == 1 else True

    monkeypatch.setattr(cli, "_generate_asr_transcript", generate)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", synchronize)

    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        [],
        str(tmp_path / "Movie.mkv"),
        "pol",
        refine_asr=True,
    )

    assert result is True
    assert phases == [("hint-all", hints)]


def test_lightweight_sync_reports_when_asr_fallback_is_needed(tmp_path, monkeypatch):
    import napi.main as cli

    subtitle_path = tmp_path / "Movie.srt"
    subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nHint text\n", encoding="utf-8")
    asr_requests = []
    monkeypatch.setattr(cli, "cached_asr_reference", lambda *_args: None)
    monkeypatch.setattr(cli, "_subtitle_hint_cues", lambda _path: [(10.0, 2)])
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        cli,
        "_generate_asr_transcript",
        lambda *_args, **_kwargs: pytest.fail("ASR must run in the resource-limited phase"),
    )

    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        [],
        str(tmp_path / "Movie.mkv"),
        "pol",
        allow_asr_sampling=False,
        on_asr_required=lambda: asr_requests.append(True),
    )

    assert result is None
    assert asr_requests == [True]


def test_asr_sync_reuses_cached_reference_before_synchronization(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Movie.mkv"
    movie_path.touch()
    subtitle_path = tmp_path / "Movie.srt"
    subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nCandidate\n", encoding="utf-8")
    cached = "1\n00:00:10,000 --> 00:00:12,000\nCached ASR words\n"
    monkeypatch.setattr(cli, "cached_asr_reference", lambda *_args: cached)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: True)
    references = []

    assert (
        cli._synchronize_subtitle_with_asr(
            str(subtitle_path),
            references,
            str(movie_path),
            "eng",
        )
        is True
    )
    assert references == [("asr: stable-ts large-v3-turbo", cached)]


@pytest.mark.parametrize("model", ["large-v3-turbo", "large-v3"])
@pytest.mark.parametrize(
    ("streams", "expected_stream"),
    [
        (
            [
                {"index": 0, "tags": {"language": "jpn"}, "disposition": {"default": 1}},
                {"index": 1, "tags": {"language": "eng"}, "disposition": {"default": 0}},
            ],
            1,
        ),
        ([{"index": 0, "tags": {"language": "und"}, "disposition": {"default": 1}}], 0),
    ],
)
def test_whisperx_transcription_uses_confident_tuning(tmp_path, monkeypatch, model, streams, expected_stream):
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
                {"stdout": json.dumps({"streams": streams})},
            )()
        if command[0].endswith("ffmpeg.exe"):
            return type("Result", (), {"stdout": ""})()
        whisperx_environments.append(kwargs["env"])
        whisperx_run_options.append(kwargs)
        output_directory = command[command.index("--output_dir") + 1]
        os.makedirs(output_directory, exist_ok=True)
        (Path(output_directory) / "audio.json").write_text(
            json.dumps(
                {
                    "language": "en",
                    "segments": [
                        {
                            "start": 0.5,
                            "end": 2.5,
                            "text": "English transcript",
                            "avg_logprob": -0.2,
                            "words": [
                                {"word": "English", "start": 1.0, "end": 1.4, "score": 0.9},
                                {"word": "transcript", "start": 1.5, "end": 2.0, "score": 0.8},
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return type("Result", (), {"stdout": ""})()

    from pathlib import Path

    monkeypatch.setattr(support, "find_executable", lambda name: str(tmp_path / (name + ".exe")))
    monkeypatch.setattr(support, "whisperx_command", lambda: ["python.exe", "-m", "whisperx"])
    monkeypatch.setattr(
        support,
        "_inference_options",
        lambda *_args: ["--device", "cuda", "--compute_type", "float16", "--batch_size", "16", "--threads", "32"],
    )
    monkeypatch.setattr(support.subprocess, "run", fake_run)

    reference = support.transcribe_english_reference(str(tmp_path / "movie.mkv"), model=model)

    assert reference == "1\n00:00:01,000 --> 00:00:02,000\nEnglish transcript"
    assert commands[1][commands[1].index("-map") + 1] == "0:{}".format(expected_stream)
    assert commands[2][1].endswith("whisperx_runner.py")
    assert commands[2][commands[2].index("--model") + 1] == model
    assert commands[2][commands[2].index("--language") + 1] == "en"
    assert commands[2][commands[2].index("--vad_onset") + 1] == "0.6"
    assert commands[2][commands[2].index("--vad_offset") + 1] == "0.45"
    assert commands[2][commands[2].index("--chunk_size") + 1] == "5"
    assert commands[2][commands[2].index("--beam_size") + 1] == "5"
    assert commands[2][commands[2].index("--repetition_penalty") + 1] == "1.15"
    assert commands[2][commands[2].index("--no_repeat_ngram_size") + 1] == "3"
    assert commands[2][commands[2].index("--device") + 1] == "cuda"
    assert commands[2][commands[2].index("--batch_size") + 1] == "16"
    assert whisperx_environments[0]["PATH"].split(os.pathsep)[0] == str(tmp_path)
    assert whisperx_run_options[0]["encoding"] == "utf-8"
    assert whisperx_run_options[0]["errors"] == "replace"


def test_whisperx_reference_filters_low_confidence_aligned_words():
    import napi.whisperx_support as support

    transcript, retained, total = support._high_confidence_srt(
        {
            "language": "en",
            "segments": [
                {
                    "start": 0.0,
                    "end": 5.0,
                    "text": "Unreliable phrase",
                    "avg_logprob": -0.8,
                    "words": [
                        {"word": "Unreliable", "start": 1.0, "end": 2.0, "score": 0.95},
                        {"word": "phrase", "start": 2.2, "end": 3.0, "score": 0.95},
                    ],
                },
                {
                    "start": 5.0,
                    "end": 9.0,
                    "text": "Clear reference",
                    "avg_logprob": -0.3,
                    "words": [
                        {"word": "Clear", "start": 6.1, "end": 6.5, "score": 0.9},
                        {"word": "reference", "start": 6.6, "end": 7.2, "score": 0.8},
                    ],
                },
                {
                    "start": 9.0,
                    "end": 12.0,
                    "text": "Poor alignment",
                    "avg_logprob": -0.3,
                    "words": [
                        {"word": "Poor", "start": 9.5, "end": 10.0, "score": 0.55},
                        {"word": "alignment", "start": 10.1, "end": 11.0, "score": 0.4},
                    ],
                },
            ],
        }
    )

    assert (retained, total) == (1, 3)
    assert transcript == "1\n00:00:06,100 --> 00:00:07,200\nClear reference"


def test_whisperx_skips_known_non_english_audio_for_precise_reference(tmp_path, monkeypatch):
    import napi.whisperx_support as support

    monkeypatch.setattr(support, "find_executable", lambda name: name + ".exe")
    monkeypatch.setattr(support, "whisperx_command", lambda: ["python.exe", "-m", "whisperx"])
    monkeypatch.setattr(support, "_audio_stream", lambda *_: (0, "jpn"))
    monkeypatch.setattr(
        support.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("Do not transcribe an unalignable translation reference"),
    )

    assert support.transcribe_english_reference(str(tmp_path / "movie.mkv")) is None


@pytest.mark.parametrize(
    ("memory", "expected_turbo", "expected_large"),
    [
        ((24.0, 24.0), "32", "16"),
        ((16.0, 24.0), "16", "8"),
        ((10.0, 12.0), "8", "4"),
        ((6.0, 8.0), "4", "2"),
        (None, "16", "8"),
    ],
)
def test_whisperx_sizes_cuda_batches_by_available_vram(monkeypatch, memory, expected_turbo, expected_large):
    import napi.whisperx_support as support

    monkeypatch.setattr(support, "_cuda_available", lambda: True)
    monkeypatch.setattr(support, "_cuda_memory_gib", lambda: memory)

    options = support._inference_options()
    fallback_options = support._inference_options(support.WHISPERX_FALLBACK_MODEL)

    assert options[options.index("--device") + 1] == "cuda"
    assert options[options.index("--compute_type") + 1] == "float16"
    assert options[options.index("--batch_size") + 1] == expected_turbo
    assert int(options[options.index("--threads") + 1]) <= 32
    assert fallback_options[fallback_options.index("--batch_size") + 1] == expected_large


def test_whisperx_detects_free_and_total_cuda_vram(monkeypatch):
    import napi.whisperx_support as support

    class FakeCuda:
        def mem_get_info(self):
            return 12 * support.GIBIBYTE, 24 * support.GIBIBYTE

    monkeypatch.setattr(support.importlib, "import_module", lambda _: type("FakeTorch", (), {"cuda": FakeCuda()})())

    assert support._cuda_memory_gib() == (12.0, 24.0)


def test_asr_sampling_uses_subtitle_hints_and_shifted_five_percent_passes():
    from napi.asr_support import _sample_windows

    hints = [(290.0, 20), (310.0, 2), (800.0, 3)]

    assert _sample_windows(1200.0, "hint", hints) == [(285.0, 15.0), (300.0, 15.0), (780.0, 15.0), (795.0, 15.0)]
    assert _sample_windows(901.0, "uniform") == [(0.0, 15.0), (300.0, 15.0), (600.0, 15.0)]
    assert _sample_windows(901.0, "shifted") == [(15.0, 15.0), (315.0, 15.0), (615.0, 15.0)]


@pytest.mark.parametrize(
    ("max_videos", "available_memory_gib", "expected"),
    [
        (4, None, 1),
        (4, 8.0, 1),
        (4, 31.9, 1),
        (4, 32.0, 2),
        (4, 64.0, 4),
        (1, 64.0, 1),
    ],
)
def test_asr_video_concurrency_scales_with_available_memory(max_videos, available_memory_gib, expected):
    from napi.asr_support import memory_limited_asr_video_concurrency

    assert memory_limited_asr_video_concurrency(max_videos, available_memory_gib) == expected


def test_asr_fallback_concurrency_limits_shared_cuda(monkeypatch):
    import napi.asr_support as support

    monkeypatch.setattr(support, "_cuda_details", lambda: (True, 24.0))

    assert support.asr_video_concurrency(4, 64.0) == 1


def test_asr_fallback_concurrency_uses_system_memory_without_cuda(monkeypatch):
    import napi.asr_support as support

    monkeypatch.setattr(support, "_cuda_details", lambda: (False, None))

    assert support.asr_video_concurrency(4, 48.0) == 3
    assert support.asr_video_concurrency(4, None) == 1


def test_asr_transcript_generation_passes_video_concurrency(monkeypatch, tmp_path):
    import napi.main as cli

    captured = {}

    def transcribe(_movie, **kwargs):
        captured.update(kwargs)
        return "1\n00:00:01,000 --> 00:00:02,000\nASR words\n"

    monkeypatch.setattr(cli, "transcribe_english_reference", transcribe)

    transcript = cli._generate_asr_transcript(
        str(tmp_path / "Movie.mkv"),
        cli.ASR_DEFAULT_ENGINE,
        cli.ASR_DEFAULT_MODEL,
        "uniform",
        asr_concurrency=3,
    )

    assert transcript is not None
    assert captured["video_concurrency"] == 3


def test_available_system_memory_uses_available_pages(monkeypatch):
    import napi.asr_support as support

    monkeypatch.setattr(support.sys, "platform", "linux")
    monkeypatch.setattr(
        support.os,
        "sysconf",
        lambda name: {"SC_AVPHYS_PAGES": 1024, "SC_PAGE_SIZE": 4096}[name],
        raising=False,
    )

    assert support.available_system_memory_gib() == pytest.approx(4 * 1024 * 1024 / support.GIBIBYTE)


def test_automatic_asr_hint_sampling_covers_every_cue_timestamp():
    from napi.asr_support import _sample_windows

    hints = [(290.0, 20), (310.0, 2), (800.0, 3)]

    assert _sample_windows(1200.0, "hint-all", hints) == [
        (270.0, 15.0),
        (285.0, 15.0),
        (300.0, 15.0),
        (780.0, 15.0),
        (795.0, 15.0),
    ]


def test_asr_audio_stream_reports_codec_name(monkeypatch):
    import json
    import subprocess

    import napi.asr_support as support

    result = subprocess.CompletedProcess(
        ["ffprobe"],
        0,
        stdout=json.dumps(
            {
                "streams": [
                    {
                        "index": 1,
                        "codec_name": "ac3",
                        "tags": {"language": "eng"},
                        "disposition": {"default": 1},
                    }
                ],
                "format": {"duration": "123.0"},
            }
        ),
        stderr="",
    )
    monkeypatch.setattr(support.subprocess, "run", lambda *_args, **_kwargs: result)

    assert support._audio_stream("movie.mkv", "ffprobe") == (1, "en", 123.0, "ac3")


def test_asr_sampling_phases_cover_each_fifteen_second_grid_offset():
    from napi.asr_support import ASR_SAMPLING_PHASES, _sample_windows

    sampled_offsets = set()
    for phase in ASR_SAMPLING_PHASES[1:]:
        sampled_offsets.update(int(start) % 300 for start, _ in _sample_windows(1200.0, phase))

    assert sampled_offsets == set(range(0, 300, 15))


def test_full_asr_sampling_phases_cover_duration_including_partial_tail():
    from napi.asr_support import ASR_SAMPLING_PHASES, _sample_windows

    windows = {window for phase in ASR_SAMPLING_PHASES[1:] for window in _sample_windows(901.0, phase)}

    assert sum(length for _, length in windows) == 901.0
    assert (900.0, 1.0) in windows


def test_asr_audio_samples_are_saved_under_samples_directory(tmp_path):
    from napi.asr_support import _audio_sample_output_path

    sample_path = _audio_sample_output_path(str(tmp_path / "Movie.mkv"), "uniform", 0, 15)

    assert sample_path.startswith(str(tmp_path / "samples"))


def test_asr_samples_are_cached_and_not_retranscribed(tmp_path, monkeypatch):
    import json
    import subprocess

    import napi.asr_support as support

    movie_path = tmp_path / "movie.mkv"
    movie_path.write_bytes(b"video")
    monkeypatch.setattr(support, "_ASR_SAMPLE_CACHE", {})
    monkeypatch.setattr(support, "_backend_available", lambda _engine: True)
    monkeypatch.setattr(support, "_audio_stream", lambda *_args: (0, "en", 901.0, "ac3"))
    monkeypatch.setattr(support, "_cuda_details", lambda: (False, None))
    monkeypatch.setattr(support, "find_executable", lambda name: name)
    runner_calls = []
    remux_calls = []

    def fake_run(command, **_kwargs):
        if "--jobs" in command:
            runner_calls.append(command)
            with open(command[command.index("--jobs") + 1], encoding="utf-8") as jobs_file:
                jobs = json.load(jobs_file)
            segments = [
                {
                    "start": job["offset"] + 1,
                    "end": job["offset"] + 2,
                    "text": "Sample at {}".format(int(job["offset"])),
                }
                for job in jobs
            ]
            with open(command[command.index("--output") + 1], "w", encoding="utf-8") as result_file:
                json.dump(segments, result_file)
        elif "-f" in command and command[command.index("-f") + 1] == "ac3":
            remux_calls.append(command)
            with open(command[-1], "wb") as audio_file:
                audio_file.write(b"raw ac3")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(support.subprocess, "run", fake_run)

    first = support.transcribe_english_reference(str(movie_path), phase="uniform")
    assert support.transcribe_english_reference(str(movie_path), phase="uniform") is None
    second = support.transcribe_english_reference(str(movie_path), phase="shifted")
    cached = support.cached_asr_reference(str(movie_path), "stable-ts", "large-v3-turbo")

    assert first is not None and second is not None and cached is not None
    assert len(runner_calls) == 2
    assert len(remux_calls) == 1
    assert cached.count("Sample at") == 6
    assert "Sample at 0" in cached and "Sample at 15" in cached
    support._cleanup_ac3_source_cache()


def test_asr_retries_chunks_reported_failed_by_worker(tmp_path, monkeypatch):
    import json
    import subprocess

    import napi.asr_support as support

    movie_path = tmp_path / "movie.mkv"
    movie_path.write_bytes(b"video")
    monkeypatch.setattr(support, "_ASR_SAMPLE_CACHE", {})
    monkeypatch.setattr(support, "_backend_available", lambda _engine: True)
    monkeypatch.setattr(support, "_audio_stream", lambda *_args: (0, "en", 15.0, "aac"))
    monkeypatch.setattr(support, "_cuda_details", lambda: (False, None))
    monkeypatch.setattr(support, "find_executable", lambda name: name)
    runner_calls = 0

    def fake_run(command, **_kwargs):
        nonlocal runner_calls
        if "--jobs" in command:
            runner_calls += 1
            with open(command[command.index("--jobs") + 1], encoding="utf-8") as jobs_file:
                job = json.load(jobs_file)[0]
            result = (
                {
                    "segments": [],
                    "completed": [],
                    "failures": [{"offset": 0.0, "duration": 15.0, "error": "temporary worker error"}],
                }
                if runner_calls == 1
                else {
                    "segments": [{"start": 2.0, "end": 3.0, "text": "Recovered speech"}],
                    "completed": [{"offset": job["offset"], "duration": job["duration"]}],
                    "failures": [],
                }
            )
            with open(command[command.index("--output") + 1], "w", encoding="utf-8") as result_file:
                json.dump(result, result_file)
        elif command[0] == "ffmpeg":
            with open(command[-1], "wb") as audio_file:
                audio_file.write(b"audio")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(support.subprocess, "run", fake_run)

    assert support.transcribe_english_reference(str(movie_path), phase="uniform") is None
    recovered = support.transcribe_english_reference(str(movie_path), phase="uniform")

    assert recovered == "1\n00:00:02,000 --> 00:00:03,000\nRecovered speech"
    assert runner_calls == 2
    support._cleanup_ac3_source_cache()


@pytest.mark.parametrize("percentage", [10, 50, 100])
def test_asr_sample_percentage_limits_cumulative_audio_duration(tmp_path, monkeypatch, percentage):
    import json
    import subprocess

    import napi.asr_support as support

    movie_path = tmp_path / "movie.mkv"
    movie_path.write_bytes(b"video")
    monkeypatch.setattr(support, "_ASR_SAMPLE_CACHE", {})
    monkeypatch.setattr(support, "_backend_available", lambda _engine: True)
    monkeypatch.setattr(support, "_audio_stream", lambda *_args: (0, "en", 1000.0, "aac"))
    monkeypatch.setattr(support, "_cuda_details", lambda: (False, None))
    monkeypatch.setattr(support, "find_executable", lambda name: name)
    sampled_durations = []

    def fake_run(command, **_kwargs):
        if "--jobs" in command:
            with open(command[command.index("--jobs") + 1], encoding="utf-8") as jobs_file:
                sampled_durations.extend(job["duration"] for job in json.load(jobs_file))
            with open(command[command.index("--output") + 1], "w", encoding="utf-8") as result_file:
                json.dump([], result_file)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(support.subprocess, "run", fake_run)

    for phase in support.ASR_SAMPLING_PHASES[1:]:
        support.transcribe_english_reference(
            str(movie_path),
            phase=phase,
            sample_percentage=percentage,
        )

    assert sum(sampled_durations) == pytest.approx(1000.0 * percentage / 100.0)
    support._cleanup_ac3_source_cache()


def test_asr_sample_hints_fall_back_to_uniform_sampling():
    from napi.asr_support import _sample_windows

    assert _sample_windows(901.0, "hint", []) == _sample_windows(901.0, "uniform")


@pytest.mark.parametrize(
    ("model", "free_vram", "workers", "expected"),
    [
        ("large-v3", 24.0, 1, 16),
        ("large-v3-turbo", 24.0, 1, 32),
        ("large-v3", 24.0, 2, 8),
        ("large-v3-turbo", 24.0, 2, 16),
        ("large-v3", 16.0, 1, 8),
        ("large-v3-turbo", 10.0, 1, 8),
        ("large-v3", 6.0, 1, 2),
        ("large-v3-turbo", None, 1, 16),
    ],
)
def test_asr_gpu_batch_size_scales_with_vram_and_parallel_workers(model, free_vram, workers, expected):
    from napi.asr_support import _gpu_batch_size

    assert _gpu_batch_size(model, free_vram, workers) == expected


def test_asr_reports_missing_optional_backend(monkeypatch):
    import napi.asr_support as support

    monkeypatch.setattr(support, "_backend_available", lambda _engine: False)
    monkeypatch.setattr(
        support,
        "find_executable",
        lambda _name: pytest.fail("Do not inspect media when ASR dependencies are missing"),
    )

    assert support.transcribe_english_reference("Movie.mkv", engine="stable-ts") is None


def test_asr_transcripts_merge_without_duplicate_overlapping_cues():
    from napi.asr_support import merge_transcripts

    merged = merge_transcripts(
        "1\n00:00:10,000 --> 00:00:11,000\nSame words\n",
        "1\n00:00:11,000 --> 00:00:12,000\nSame words\n\n" "2\n00:00:20,000 --> 00:00:21,000\nSame words\n",
    )

    assert merged == ("1\n00:00:10,000 --> 00:00:11,000\nSame words\n\n" "2\n00:00:20,000 --> 00:00:21,000\nSame words")


@pytest.mark.parametrize(("available_memory_gib", "expected_workers"), [(24.0, 2), (8.0, 1), (None, 1)])
def test_asr_chunk_extraction_uses_selected_engine_and_absolute_timestamps(
    tmp_path,
    monkeypatch,
    available_memory_gib,
    expected_workers,
):
    import json
    import os
    import sys

    import napi.asr_support as support

    commands = []
    runner_environments = []
    monkeypatch.setattr(support, "find_executable", lambda name: str(tmp_path / (name + ".exe")))
    monkeypatch.setattr(support, "_audio_stream", lambda *_args: (2, "en", 901.0, "ac3"))
    monkeypatch.setattr(support, "_cuda_details", lambda: (False, None))
    monkeypatch.setattr(support, "available_system_memory_gib", lambda: available_memory_gib)
    monkeypatch.setattr(support, "_backend_available", lambda _engine: True)

    def fake_run(command, **_kwargs):
        commands.append(command)
        if command[1].endswith("asr_runner.py"):
            runner_environments.append(_kwargs["env"])
            output = command[command.index("--output") + 1]
            with open(output, "w", encoding="utf-8") as result_file:
                json.dump([{"start": 1.25, "end": 2.5, "text": "Sample speech"}], result_file)
        elif os.path.basename(command[0]) == "ffmpeg.exe":
            with open(command[-1], "wb") as audio_file:
                audio_file.write(b"sample audio")
        return type("Result", (), {"stdout": ""})()

    monkeypatch.setattr(support.subprocess, "run", fake_run)

    transcript = support.transcribe_english_reference(
        str(tmp_path / "Movie.mkv"),
        engine="stable-ts-fw",
        model="large-v3-turbo",
        phase="uniform",
        save_audio=True,
    )
    support.transcribe_english_reference(
        str(tmp_path / "Movie.mkv"),
        engine="stable-ts",
        model="large-v3",
        phase="uniform",
        refine_asr=True,
    )

    assert transcript == "1\n00:00:01,250 --> 00:00:02,500\nSample speech"
    ffmpeg_commands = [command for command in commands if os.path.basename(command[0]) == "ffmpeg.exe"]
    remux_command = next(command for command in ffmpeg_commands if "-c:a" in command)
    assert remux_command[remux_command.index("-map") + 1] == "0:2"
    assert remux_command[remux_command.index("-c:a") + 1] == "copy"
    assert remux_command[remux_command.index("-f") + 1] == "ac3"
    chunk_commands = [command for command in ffmpeg_commands if "-ss" in command][:3]
    assert sorted(command[command.index("-ss") + 1] for command in chunk_commands) == [
        "0.000",
        "300.000",
        "600.000",
    ]
    assert all(command[command.index("-map") + 1] == "0:a:0" for command in chunk_commands)
    assert all(command[command.index("-i") + 1].endswith("source.ac3") for command in chunk_commands)
    runner_command = next(command for command in commands if command[1].endswith("asr_runner.py"))
    assert runner_command[runner_command.index("--backend") + 1] == "stable-ts-fw"
    assert runner_command[runner_command.index("--model") + 1] == "large-v3-turbo"
    assert runner_command[runner_command.index("--device") + 1] == "cpu"
    assert runner_command[runner_command.index("--batch-size") + 1] == "8"
    assert int(runner_command[runner_command.index("--workers") + 1]) == expected_workers
    assert sys.executable == runner_command[0]
    assert runner_environments[0]["PATH"].split(os.pathsep)[0] == str(tmp_path)
    refined_runner_command = next(command for command in commands if "--refine-asr" in command)
    assert refined_runner_command[refined_runner_command.index("--backend") + 1] == "stable-ts"
    saved_audio = sorted((tmp_path / "samples").glob("Movie.mkv.asr-uniform-*.wav"))
    assert len(saved_audio) == 3
    assert all(audio_file.read_bytes() == b"sample audio" for audio_file in saved_audio)


def test_asr_runner_passes_pcm_samples_to_faster_whisper(tmp_path, monkeypatch):
    import struct
    import wave
    from types import SimpleNamespace

    import napi.asr_runner as runner

    audio_path = tmp_path / "chunk.wav"
    with wave.open(str(audio_path), "wb") as audio_file:
        audio_file.setnchannels(1)
        audio_file.setsampwidth(2)
        audio_file.setframerate(16000)
        audio_file.writeframes(struct.pack("<hhh", -32768, 0, 32767))

    captured = {}

    class Model:
        def transcribe(self, audio, **_kwargs):
            captured["audio"] = audio
            return SimpleNamespace(segments=[])

    monkeypatch.setattr(runner, "_load_worker", lambda *_args: (Model(), None, None))
    if hasattr(runner._worker_state, "runtime"):
        del runner._worker_state.runtime
    args = SimpleNamespace(
        backend="stable-ts-fw",
        model="large-v3",
        device="cpu",
        compute_type="int8",
        threads=2,
        batch_size=8,
    )

    assert runner._worker_transcribe({"audio": str(audio_path), "duration": 1.0, "offset": 0.0}, args) == []
    assert captured["audio"].tolist() == [-1.0, 0.0, 32767 / 32768.0]


def test_asr_runner_filters_low_confidence_whisperx_segments():
    from napi.asr_runner import _confident_whisperx_segment

    aligned = {
        "words": [
            {"word": "Clear", "start": 1.1, "end": 1.5, "score": 0.9},
            {"word": "reference", "start": 1.6, "end": 2.2, "score": 0.8},
        ]
    }

    assert _confident_whisperx_segment({"text": "Clear reference", "avg_logprob": -0.3}, aligned) == {
        "start": 1.1,
        "end": 2.2,
        "text": "Clear reference",
    }
    assert _confident_whisperx_segment({"text": "Uncertain phrase", "avg_logprob": -0.8}, aligned) is None
    assert (
        _confident_whisperx_segment(
            {"text": "Poor alignment", "avg_logprob": -0.3},
            {"words": [dict(aligned["words"][0], score=0.1), aligned["words"][1]]},
        )
        is None
    )


def test_asr_runner_transcribes_chunks_concurrently_and_offsets_cues(tmp_path, monkeypatch):
    import json
    import sys
    import threading
    import time
    from types import SimpleNamespace

    import napi.asr_runner as runner

    active = 0
    max_active = 0
    lock = threading.Lock()

    class Model:
        def transcribe(self, _audio, **_kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return SimpleNamespace(
                segments=[
                    SimpleNamespace(start=1.0, end=2.0, text="Speech"),
                    SimpleNamespace(start=0.1, end=1.0, text="Edge start"),
                    SimpleNamespace(start=1.0, end=14.9, text="Edge end"),
                ]
            )

    monkeypatch.setattr(runner, "_load_worker", lambda *_args: (Model(), None, None))
    if hasattr(runner._worker_state, "runtime"):
        del runner._worker_state.runtime
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=lambda _threads: None))
    jobs_path = tmp_path / "jobs.json"
    output_path = tmp_path / "result.json"
    jobs_path.write_text(
        json.dumps(
            [
                {"audio": "first.wav", "offset": 300.0, "duration": 15.0},
                {"audio": "second.wav", "offset": 600.0, "duration": 15.0},
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "asr_runner.py",
            "--backend",
            "stable-ts",
            "--model",
            "large-v3",
            "--device",
            "cpu",
            "--compute-type",
            "float32",
            "--threads",
            "2",
            "--batch-size",
            "8",
            "--workers",
            "2",
            "--jobs",
            str(jobs_path),
            "--output",
            str(output_path),
        ],
    )

    runner.main()

    result = json.loads(output_path.read_text(encoding="utf-8"))
    assert max_active == 2
    assert result["segments"] == [
        {"start": 301.0, "end": 302.0, "text": "Speech"},
        {"start": 601.0, "end": 602.0, "text": "Speech"},
    ]
    assert sorted(result["completed"], key=lambda job: job["offset"]) == [
        {"offset": 300.0, "duration": 15.0},
        {"offset": 600.0, "duration": 15.0},
    ]
    assert result["failures"] == []


def test_asr_runner_records_failed_chunks_without_discarding_successes(tmp_path, monkeypatch):
    import json
    import sys
    from types import SimpleNamespace

    import napi.asr_runner as runner

    jobs_path = tmp_path / "jobs.json"
    output_path = tmp_path / "result.json"
    jobs = [
        {"audio": "ok.wav", "offset": 0.0, "duration": 15.0},
        {"audio": "failed.wav", "offset": 300.0, "duration": 15.0},
    ]
    jobs_path.write_text(json.dumps(jobs), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=lambda _threads: None))

    def transcribe(job, _args):
        if job["audio"] == "failed.wav":
            raise RuntimeError("decoder failed")
        return [{"start": 2.0, "end": 3.0, "text": "Good chunk"}]

    monkeypatch.setattr(runner, "_worker_transcribe", transcribe)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "asr_runner.py",
            "--backend",
            "stable-ts",
            "--model",
            "large-v3",
            "--device",
            "cpu",
            "--compute-type",
            "float32",
            "--threads",
            "1",
            "--batch-size",
            "8",
            "--workers",
            "2",
            "--jobs",
            str(jobs_path),
            "--output",
            str(output_path),
        ],
    )

    runner.main()

    result = json.loads(output_path.read_text(encoding="utf-8"))
    assert result["segments"] == [{"start": 2.0, "end": 3.0, "text": "Good chunk"}]
    assert result["completed"] == [{"offset": 0.0, "duration": 15.0}]
    assert result["failures"] == [{"offset": 300.0, "duration": 15.0, "error": "decoder failed"}]


def test_stable_ts_refine_uses_word_timestamps_and_audio_frequency_filter(monkeypatch, recwarn):
    from types import SimpleNamespace
    import warnings

    import napi.asr_runner as runner

    captured = {}

    class Model:
        def transcribe(self, audio, **kwargs):
            captured["transcribe"] = (audio, kwargs)
            return SimpleNamespace(segments=[SimpleNamespace(start=1.0, end=2.0, text="Recognized words")])

        def refine(self, audio, result, **kwargs):
            captured["refine"] = (audio, result, kwargs)
            warnings.warn("Cannot clamp due to missing/no word-timestamps", UserWarning)
            return result

    monkeypatch.setattr(runner, "_load_worker", lambda *_args: (Model(), None, None))
    if hasattr(runner._worker_state, "runtime"):
        del runner._worker_state.runtime
    args = SimpleNamespace(
        backend="stable-ts",
        model="large-v3",
        device="cpu",
        compute_type="float32",
        threads=2,
        batch_size=8,
        refine_asr=True,
    )

    segments = runner._worker_transcribe({"audio": "chunk.wav", "duration": 15.0, "offset": 300.0}, args)

    assert segments == [{"start": 301.0, "end": 302.0, "text": "Recognized words"}]
    assert captured["transcribe"][1]["vad"] == {"cache": False}
    assert captured["transcribe"][1]["vad_threshold"] == 0.5
    assert captured["transcribe"][1]["only_voice_freq"] is True
    assert captured["refine"][0] == "chunk.wav"
    assert captured["refine"][2] == {"verbose": None, "only_voice_freq": True}
    assert not recwarn


def test_extracted_tracks_omit_language_suffix_when_none_is_requested(tmp_path):
    import napi.subtitle_sync as sync

    movie_path = str(tmp_path / "Episode.mkv")
    subtitle_text = "1\n00:00:01,000 --> 00:00:02,000\nText\n"

    sync.save_extracted_subtitle(movie_path, subtitle_text, False, 1, suffix_prefix=None)
    sync.save_extracted_subtitle(movie_path, subtitle_text, False, 2, suffix_prefix=None)

    assert (tmp_path / "Episode.srt").read_text(encoding="utf-8-sig") == subtitle_text
    assert (tmp_path / "Episode.2.srt").read_text(encoding="utf-8-sig") == subtitle_text


def test_asr_extracted_subtitle_can_update_its_existing_transcript(tmp_path):
    import napi.subtitle_sync as sync

    movie_path = str(tmp_path / "Movie.mkv")
    first = "1\n00:00:01,000 --> 00:00:02,000\nFirst transcript\n"
    updated = "1\n00:00:03,000 --> 00:00:04,000\nUpdated transcript\n"
    target = tmp_path / "Movie.eng-stable-ts-large-v3.srt"

    assert sync.save_extracted_subtitle(movie_path, first, False, 1, "eng-stable-ts-large-v3")
    assert sync.save_extracted_subtitle(movie_path, updated, False, 1, "eng-stable-ts-large-v3")
    assert target.read_text(encoding="utf-8-sig") == first
    assert sync.save_extracted_subtitle(
        movie_path,
        updated,
        False,
        1,
        "eng-stable-ts-large-v3",
        overwrite=True,
    )
    assert target.read_text(encoding="utf-8-sig") == updated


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

    def fake_read_references(movie_path, save_extracted=False, subdir=False, extracted_suffix="eng", **_kwargs):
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
    has_subtitle = sync.extract_embedded_subtitles(str(video_path), subdir=True, suffix=suffix)

    assert saved_subtitle.read_text(encoding="utf-8-sig") == "1\n00:00:01,000 --> 00:00:02,000\nOCR text\n"
    assert has_subtitle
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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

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


def test_extract_embedded_requested_language_uses_matching_text_track(monkeypatch, tmp_path):
    import json

    import napi.subtitle_sync as sync

    movie_path = tmp_path / "video.mkv"
    target_path = tmp_path / "video.srt"
    polish_text = "1\n00:00:01,000 --> 00:00:02,000\nPolskie napisy\n"
    extracted_streams = []

    def fake_run(command, **_kwargs):
        assert command[0] == "ffprobe"
        return type(
            "Result",
            (),
            {
                "stdout": json.dumps(
                    {
                        "streams": [
                            {"index": 2, "codec_name": "subrip", "tags": {"language": "pol"}},
                            {"index": 3, "codec_name": "subrip", "tags": {"language": "eng"}},
                        ]
                    }
                )
            },
        )()

    def fake_extract(_ffmpeg, _movie, streams, _prefix):
        extracted_streams.extend(stream["index"] for stream in streams)
        return {2: polish_text}, {}

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
    monkeypatch.setattr(sync, "_extract_text_subtitles", fake_extract)

    assert sync.extract_embedded_subtitle_for_language(str(movie_path), "pol", str(target_path))
    assert extracted_streams == [2]
    assert target_path.read_text(encoding="utf-8-sig") == polish_text


def test_extract_embedded_requested_language_ocr_uses_language_tagged_pgs_track(monkeypatch, tmp_path):
    import json

    import napi.subtitle_sync as sync

    movie_path = tmp_path / "video.mkv"
    target_path = tmp_path / "video.srt"
    polish_text = "1\n00:00:01,000 --> 00:00:02,000\nPolskie napisy\n"
    ocr_calls = []

    class FakeOcrTracks:
        def cleanup(self):
            pass

    def fake_run(command, **_kwargs):
        assert command[0] == "ffprobe"
        return type(
            "Result",
            (),
            {
                "stdout": json.dumps(
                    {
                        "streams": [
                            {"index": 4, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "pol"}},
                            {"index": 5, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
                        ]
                    }
                )
            },
        )()

    def fake_extract_tracks(_movie_path, language, stream_indices):
        ocr_calls.append((language, stream_indices))
        return FakeOcrTracks()

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
    monkeypatch.setattr(sync, "extract_ocr_tracks", fake_extract_tracks)
    monkeypatch.setattr(
        sync,
        "read_ocr_references",
        lambda *_args, **_kwargs: [("embedded: OCR stream 4", polish_text)],
    )

    assert sync.extract_embedded_subtitle_for_language(str(movie_path), "pol", str(target_path))
    assert ocr_calls == [("pol", {4})]
    assert target_path.read_text(encoding="utf-8-sig") == polish_text


def test_embedded_subtitle_probe_handles_missing_stdout(monkeypatch, caplog):
    import logging

    import napi.subtitle_sync as sync

    def fake_run(_command, **kwargs):
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        return type("Result", (), {"stdout": None})()

    monkeypatch.setattr(sync, "find_executable", lambda _: "ffprobe")
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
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
    assert sync._is_language_track({"tags": {"language": "pol"}}, "pol") is True
    assert sync._is_language_track({"tags": {"language": "und", "title": "Polish SDH"}}, "pol") is True
    assert sync._is_language_track({"tags": {"language": "eng"}}, "pol") is False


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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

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


def test_polish_ocr_uses_polish_language_in_pgsrip(monkeypatch):
    import json
    import os

    import napi.subtitle_sync as sync

    ocr_commands = []

    def fake_run(command, **_kwargs):
        if command[0] == "ffprobe":
            return type(
                "Result",
                (),
                {
                    "stdout": json.dumps(
                        {
                            "streams": [
                                {"index": 2, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "pol"}},
                                {"index": 3, "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}},
                            ]
                        }
                    )
                },
            )()
        if command[0] == "ffmpeg":
            return type("Result", (), {"stdout": b""})()
        if command[1:4] == ["-m", "napi.pgsrip_runner", "rip"]:
            ocr_commands.append(command)
            srt_path = os.path.splitext(command[-1])[0] + ".srt"
            with open(srt_path, "w", encoding="utf-8") as subtitle_file:
                subtitle_file.write("1\n00:00:01,000 --> 00:00:02,000\nPolskie napisy\n")
            return type("Result", (), {"stdout": b""})()
        raise AssertionError("Unexpected subprocess command")

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync, "_pgsrip_python", lambda _movie_path: "python")
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

    extracted = sync.extract_ocr_tracks("video.mkv", language="pol")
    assert extracted is not None
    try:
        references = sync.read_ocr_references("video.mkv", extracted_tracks=extracted)
        assert references == [("embedded: OCR stream 2", "1\n00:00:01,000 --> 00:00:02,000\nPolskie napisy\n")]
        assert len(ocr_commands) == 1
        assert ocr_commands[0][ocr_commands[0].index("--language") + 1] == "pl"
        assert ocr_commands[0][-1].endswith("stream-2.pl.sup")
    finally:
        extracted.cleanup()


def test_extract_ocr_tracks_selects_tagged_polish_vobsub_without_pgs_tools(monkeypatch):
    import json

    import napi.subtitle_sync as sync

    def fake_run(command, **_kwargs):
        assert command[0] == "ffprobe"
        return type(
            "Result",
            (),
            {
                "stdout": json.dumps(
                    {
                        "streams": [
                            {"index": 4, "codec_name": "dvd_subtitle", "tags": {"language": "pol"}},
                            {"index": 5, "codec_name": "dvd_subtitle", "tags": {"language": "eng"}},
                        ]
                    }
                )
            },
        )()

    monkeypatch.setattr(sync, "find_executable", lambda name: "ffprobe" if name == "ffprobe" else None)
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

    extracted = sync.extract_ocr_tracks("video.mkv", language="pol", stream_indices={4})
    assert extracted is not None
    try:
        assert extracted.sup_paths == {}
        assert extracted.vobsub_streams == {4}
        assert extracted.ocr_language == "pl"
    finally:
        extracted.cleanup()


def test_read_ocr_references_runs_vobsub_ocr_for_selected_stream(monkeypatch):
    import json
    import tempfile

    import napi.subtitle_sync as sync

    directory = tempfile.TemporaryDirectory()
    extracted = sync.OcrTrackBatch(directory, {}, english_streams={4}, vobsub_streams={4})
    captured_commands = []

    def fake_run(command, **_kwargs):
        captured_commands.append(command)
        return type(
            "Result",
            (),
            {"stdout": json.dumps({"4": "1\n00:00:01,000 --> 00:00:02,000\nRecognized text\n"})},
        )()

    monkeypatch.setattr(sync, "_pgsrip_python", lambda _movie_path: "python")
    monkeypatch.setattr(sync, "_sample_ocr_tracks", lambda *_args: {})
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

    try:
        assert sync.read_ocr_references("video.mkv", extracted_tracks=extracted) == [
            ("embedded: OCR English stream 4", "1\n00:00:01,000 --> 00:00:02,000\nRecognized text\n")
        ]
        assert captured_commands[0][1:4] == ["-m", "napi.vobsub_ocr_runner", "--language"]
        assert captured_commands[0][4] == "en"
        assert captured_commands[0][captured_commands[0].index("--streams") + 1] == "4"
    finally:
        extracted.cleanup()


def test_extract_embedded_requested_language_ocr_uses_vobsub_track(monkeypatch, tmp_path):
    import json

    import napi.subtitle_sync as sync

    movie_path = tmp_path / "video.mkv"
    target_path = tmp_path / "video.srt"
    polish_text = "1\n00:00:01,000 --> 00:00:02,000\nPolskie napisy\n"
    ocr_calls = []

    class FakeOcrTracks:
        def cleanup(self):
            pass

    def fake_run(command, **_kwargs):
        assert command[0] == "ffprobe"
        return type(
            "Result",
            (),
            {
                "stdout": json.dumps(
                    {"streams": [{"index": 6, "codec_name": "dvd_subtitle", "tags": {"language": "pol"}}]}
                )
            },
        )()

    def fake_extract_tracks(_movie_path, language, stream_indices):
        ocr_calls.append((language, stream_indices))
        return FakeOcrTracks()

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
    monkeypatch.setattr(sync, "extract_ocr_tracks", fake_extract_tracks)
    monkeypatch.setattr(
        sync, "read_ocr_references", lambda *_args, **_kwargs: [("embedded: OCR stream 6", polish_text)]
    )

    assert sync.extract_embedded_subtitle_for_language(str(movie_path), "pol", str(target_path))
    assert ocr_calls == [("pol", {6})]
    assert target_path.read_text(encoding="utf-8-sig") == polish_text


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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)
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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

    try:
        references = sync.read_ocr_references("video.mkv", extracted_tracks=tracks)
        assert references == [("embedded: OCR stream 2", "1\n00:00:01,000 --> 00:00:02,000\nEnglish cue\n")]
    finally:
        tracks.cleanup()


def test_ocr_reference_marks_explicit_english_bitmap_track(tmp_path, monkeypatch):
    import tempfile

    import napi.subtitle_sync as sync

    track = sync.OcrTrackBatch(tempfile.TemporaryDirectory(), {}, english_streams={7})
    monkeypatch.setattr(
        sync,
        "_iter_ocr_references",
        lambda *_args: iter([(7, "1\n00:00:01,000 --> 00:00:02,000\nHello there\n")]),
    )
    try:
        references = sync.read_ocr_references("A Nightmare on Elm Street (1984).mkv", extracted_tracks=track)
    finally:
        track.cleanup()

    assert references[0][0] == "embedded: OCR English stream 7"


def test_english_pgs_ocr_reference_prevents_asr_when_it_synchronizes(tmp_path, monkeypatch):
    import napi.main as cli

    subtitle_path = tmp_path / "Nightmare.srt"
    subtitle_path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nCzesc\n\n" "2\n00:00:11,000 --> 00:00:12,000\nPrzyjacielu\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "cached_asr_reference", lambda *_args: None)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        cli,
        "_generate_asr_transcript",
        lambda *_args, **_kwargs: pytest.fail("English OCR reference should suppress ASR"),
    )

    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        [("embedded: English (image subtitle start times)", "timestamps")],
        "A Nightmare on Elm Street (1984).mkv",
        "pol",
        ocr_references=[("embedded: OCR English stream 7", "1\n00:00:01,000 --> 00:00:02,000\nHello\n")],
    )

    assert result is True


def test_asr_is_not_used_when_embedded_text_or_ocr_is_available(tmp_path, monkeypatch):
    import napi.main as cli

    subtitle_path = tmp_path / "Nightmare.srt"
    subtitle_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    asr_calls = []
    monkeypatch.setattr(cli, "cached_asr_reference", lambda *_args: None)
    monkeypatch.setattr(
        cli,
        "synchronize_subtitle_file",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        cli,
        "_generate_asr_transcript",
        lambda *_args, **_kwargs: (asr_calls.append(True) or "1\n00:00:01,000 --> 00:00:02,000\nHello\n"),
    )

    result = cli._synchronize_subtitle_with_asr(
        str(subtitle_path),
        [("embedded: English [eng]", "1\n00:00:01,000 --> 00:00:02,000\nHello\n")],
        "A Nightmare on Elm Street (1984).mkv",
        "eng",
        ocr_references=[("embedded: OCR English stream 7", "1\n00:00:01,000 --> 00:00:02,000\nHello\n")],
    )

    assert result is None
    assert asr_calls == []


def test_alass_audio_aligns_asr_transcript_against_movie(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    movie_path.touch()
    transcript = "1\n00:00:20,000 --> 00:00:21,000\nASR words\n"
    aligned_transcript = "1\n00:00:10,000 --> 00:00:11,000\nASR words\n"
    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        assert command[1] == str(movie_path)
        with open(command[2], encoding="utf-8-sig") as source:
            assert source.read() == transcript
        with open(command[3], "w", encoding="utf-8") as output:
            output.write(aligned_transcript)

    monkeypatch.setattr(cli, "_find_alass_executable", lambda: "alass-cli.exe")
    monkeypatch.setattr(cli, "run_interruptible", fake_run)

    assert cli._align_asr_transcript_to_audio(str(movie_path), transcript) == aligned_transcript
    assert len(commands) == 1


def test_alass_audio_alignment_idle_timeout_falls_back_to_unaligned_transcript(tmp_path, monkeypatch):
    import subprocess

    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    movie_path.touch()
    transcript = "1\n00:00:20,000 --> 00:00:21,000\nASR words\n"
    timeout_values = []

    def fake_run(command, **kwargs):
        timeout_values.append(kwargs["idle_timeout"])
        raise subprocess.TimeoutExpired(command, kwargs["idle_timeout"])

    monkeypatch.setattr(cli, "_find_alass_executable", lambda: "alass-cli.exe")
    monkeypatch.setattr(cli, "run_interruptible", fake_run)

    assert cli._align_asr_transcript_to_audio(str(movie_path), transcript) == transcript
    assert timeout_values == [cli.ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS]


def test_ocr_without_pgs_tracks_skips_extraction(monkeypatch):
    import json

    import napi.subtitle_sync as sync

    def fake_run(command, **kwargs):
        assert command[0] == "ffprobe"
        return type("Result", (), {"stdout": json.dumps({"streams": []})})()

    monkeypatch.setattr(sync, "find_executable", lambda name: name)
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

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
    monkeypatch.setattr(sync, "run_interruptible", fake_run)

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

    def fake_sync(subtitle_path, *_args, **kwargs):
        with open(subtitle_path, "r", encoding="utf-8-sig") as subtitle_file:
            text = subtitle_file.read()
        alignment_attempts.append(text)
        if text == good_subtitle:
            kwargs["on_alignment_source"]("embedded: reference")
            return False
        return None

    monkeypatch.setattr(cli, "NapiPy", FakeNapi)
    monkeypatch.setattr(cli, "get_video_duration", lambda _: 3600)
    monkeypatch.setattr(cli, "search_candidates", lambda *args, **kwargs: candidates)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)
    selected_sources = []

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
        alignment_source=selected_sources,
    )

    assert used_alternative is True
    assert selected_sources == ["embedded: reference"]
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


def test_alass_uses_the_selected_synchronization_reference(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    subtitle_path = tmp_path / "Episode.processing.srt"
    subtitle_path.write_text("1\n00:00:20,000 --> 00:00:21,000\nPolish cue\n", encoding="utf-8")
    reference = "1\n00:00:10,000 --> 00:00:11,000\nEnglish transcript\n"
    embedded_reference = "1\n00:00:02,000 --> 00:00:03,000\nEmbedded English\n"
    ocr_reference = "1\n00:00:05,000 --> 00:00:06,000\nOCR English\n"
    commands = []
    reference_texts = []
    timeout_values = []

    def fake_run(command, **kwargs):
        commands.append(command)
        timeout_values.append(kwargs["idle_timeout"])
        with open(command[1], encoding="utf-8-sig") as reference_file:
            reference_texts.append(reference_file.read())
        with open(command[-1], "w", encoding="utf-8") as aligned_file:
            aligned_file.write("1\n00:00:10,000 --> 00:00:11,000\nPolish cue\n")

    original_mkstemp = cli.tempfile.mkstemp

    def mkstemp(*, prefix, suffix, dir):
        assert dir == str(tmp_path)
        return original_mkstemp(prefix=prefix, suffix=suffix, dir=dir)

    monkeypatch.setattr(cli, "_find_alass_executable", lambda: "alass-cli.exe")
    monkeypatch.setattr(cli, "run_interruptible", fake_run)
    monkeypatch.setattr(cli.tempfile, "mkstemp", mkstemp)

    assert cli._try_alass_alignment(
        str(movie_path),
        str(subtitle_path),
        ("embedded: OCR English stream 3", ocr_reference),
    )

    assert cli.path.basename(commands[0][1]).startswith(".napi-alass-reference-")
    assert commands[0][2] == str(subtitle_path)
    assert ocr_reference in reference_texts[0]
    assert embedded_reference not in reference_texts[0]
    assert reference not in reference_texts[0]
    assert subtitle_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert subtitle_path.read_text(encoding="utf-8-sig") == "1\n00:00:10,000 --> 00:00:11,000\nPolish cue\n"
    assert not list(tmp_path.glob(".napi-alass-*"))

    subtitle_path.write_text("1\n00:00:20,000 --> 00:00:21,000\nPolish cue\n", encoding="utf-8")
    assert cli._try_alass_alignment(
        str(movie_path),
        str(subtitle_path),
        ("asr: stable-ts large-v3", reference),
    )
    assert reference in reference_texts[1]
    assert ocr_reference not in reference_texts[1]

    subtitle_path.write_text("1\n00:00:20,000 --> 00:00:21,000\nPolish cue\n", encoding="utf-8")
    assert cli._try_alass_alignment(
        str(movie_path),
        str(subtitle_path),
        ("asr: stable-ts large-v3", reference),
    )
    assert reference in reference_texts[2]
    assert not cli._try_alass_alignment(str(movie_path), str(subtitle_path), None)
    assert timeout_values == [cli.ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS] * 3


def test_find_alass_executable_checks_repo_local_tools_directory(tmp_path, monkeypatch):
    import napi.main as cli

    project_root = tmp_path / "project"
    module_path = project_root / "napi" / "main.py"
    module_path.parent.mkdir(parents=True)
    module_path.touch()
    executable = project_root / "tools" / "alass" / "alass.bat"
    executable.parent.mkdir(parents=True)
    executable.touch()
    monkeypatch.setattr(cli, "__file__", str(module_path))
    monkeypatch.setattr(cli, "find_executable", lambda _: None)

    assert cli._find_alass_executable() == str(executable)


def test_alass_noop_is_not_reported_as_a_successful_realignment(tmp_path, monkeypatch):
    import napi.main as cli

    movie_path = tmp_path / "Episode.mkv"
    subtitle_path = tmp_path / "Episode.processing.srt"
    original = "1\n00:00:20,000 --> 00:00:21,000\nPolish cue\n"
    subtitle_path.write_text(original, encoding="utf-8")

    def fake_run(command, **_kwargs):
        with open(command[-1], "w", encoding="utf-8") as output_file:
            output_file.write(original)

    monkeypatch.setattr(cli, "_find_alass_executable", lambda: "alass-cli.exe")
    monkeypatch.setattr(cli, "run_interruptible", fake_run)

    assert not cli._try_alass_alignment(
        str(movie_path),
        str(subtitle_path),
        ("asr: stable-ts large-v3", "1\n00:00:10,000 --> 00:00:11,000\nASR words\n"),
    )
    assert subtitle_path.read_text(encoding="utf-8") == original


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

    def fake_retry(*args, **kwargs):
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


@pytest.mark.parametrize(
    ("alass_succeeded", "fix_durations"),
    [(True, True), (False, True), (True, False)],
)
def test_batch_alass_result_controls_verified_output_name(tmp_path, monkeypatch, alass_succeeded, fix_durations):
    import argparse
    from concurrent.futures import ThreadPoolExecutor

    import napi.main as cli

    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)
    folder = tmp_path / "series"
    folder.mkdir()
    movie_path = folder / "Episode.S01E01.mkv"
    movie_path.write_bytes(b"video")
    signature = "Synchro: <i>Bonaducci</i>"
    alass_calls = []
    timing_steps = []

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
            alass=True,
            alass_asr=False,
            fix_durations=fix_durations,
        ),
    )
    monkeypatch.setattr(cli, "_download_batch_movie", fake_download)
    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        lambda _: [("embedded: English [eng]", "1\n00:00:01,000 --> 00:00:02,000\nA line\n")],
    )

    def fake_sync(_subtitle_path, _references, **kwargs):
        kwargs["on_alignment_source"]("embedded: English [eng]")
        return True

    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)
    monkeypatch.setattr(
        cli,
        "_generate_asr_transcript",
        lambda *_args, **_kwargs: pytest.fail("--alass should not generate an ASR reference"),
    )
    monkeypatch.setattr(
        cli,
        "_try_alternative_catalog_subtitles",
        lambda *_args, **_kwargs: pytest.fail("A successfully aligned subtitle should not be retried"),
    )

    def fake_alass(movie, subtitle, reference, content_verified=False):
        assert content_verified
        alass_calls.append((movie, subtitle, reference))
        assert reference[0] == "embedded: English [eng]"
        timing_steps.append("alass")
        return alass_succeeded

    monkeypatch.setattr(cli, "_try_alass_alignment", fake_alass)
    monkeypatch.setattr(
        cli,
        "_normalize_downloaded_subtitle_durations",
        lambda *_args: timing_steps.append("duration normalization"),
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    output_path = (
        movie_path.with_suffix(".srt") if alass_succeeded else movie_path.with_name("Episode.S01E01.unverified.srt")
    )
    content = output_path.read_text(encoding="utf-8-sig")
    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert "A line" in content
    assert signature in content
    assert len(alass_calls) == 1
    assert timing_steps == ["alass"] + (["duration normalization"] if fix_durations else [])
    assert not movie_path.with_name("Episode.S01E01.processing.srt").exists()
    if alass_succeeded:
        assert not movie_path.with_name("Episode.S01E01.unverified.srt").exists()
    else:
        assert not movie_path.with_suffix(".srt").exists()


def test_download_batch_maps_alass_asr_option_to_audio_reference_alignment(monkeypatch):
    import argparse

    import napi.main as cli

    captured = {}
    monkeypatch.setattr(cli, "main", lambda *_args, **kwargs: captured.update(kwargs))
    args = argparse.Namespace(
        target="Episode.processing.srt",
        hash=None,
        from_enc=None,
        catalog_url=None,
        year=None,
        signature=None,
        no_sync=False,
        subdir=False,
        suffix=None,
        src=None,
        lang="pol",
        alass=False,
        alass_asr=True,
    )

    assert cli._download_batch_movie("Episode.mkv", args, None) == cli.EXIT_CODE_OK
    assert captured["refine_asr"] is True


def test_benchmark_reuses_asr_runs_and_references_for_all_24_variants(tmp_path, monkeypatch, caplog):
    import argparse
    import logging

    import napi.main as cli

    movie_path = tmp_path / "Movie.mkv"
    movie_path.touch()
    subtitle = "1\n00:00:10,000 --> 00:00:11,000\nBenchmark line\n"
    asr_calls = []
    audio_alass_calls = []
    sync_calls = []
    polish_alass_calls = []

    def fake_download(_movie, download_args, _browser_catalog):
        with open(download_args.target, "w", encoding="utf-8") as subtitle_file:
            subtitle_file.write(subtitle)
        return cli.EXIT_CODE_OK

    def fake_generate(_movie, engine, model, phase, hints, **_kwargs):
        asr_calls.append((engine, model, phase, hints))
        return "1\n00:00:20,000 --> 00:00:21,000\n{} {}\n".format(engine, model)

    def fake_audio_alass(_movie, transcript):
        audio_alass_calls.append(transcript)
        return transcript.replace("00:00:20,000 --> 00:00:21,000", "00:00:19,000 --> 00:00:20,000")

    def fake_sync(output_path, references, **kwargs):
        sync_calls.append((output_path, references))
        kwargs["on_alignment_source"](references[0][0])
        return True

    def fake_polish_alass(movie, output_path, reference, content_verified=False):
        assert content_verified
        polish_alass_calls.append((movie, output_path, reference))
        return True

    monkeypatch.setattr(cli, "_download_batch_movie", fake_download)
    monkeypatch.setattr(cli, "_generate_asr_transcript", fake_generate)
    monkeypatch.setattr(cli, "_align_asr_transcript_to_audio", fake_audio_alass)
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)
    monkeypatch.setattr(cli, "_try_alass_alignment", fake_polish_alass)
    caplog.set_level(logging.INFO)
    args = argparse.Namespace(
        target=None,
        suffix=None,
        subdir=False,
        hash=None,
        no_sync=False,
        signature="Benchmark signature",
        lang="pol",
        asr_samples=None,
        save_asr_audio=False,
    )

    assert cli._run_benchmark_movie(str(movie_path), args, None) == cli.EXIT_CODE_OK

    assert len(asr_calls) == 6
    assert len(audio_alass_calls) == 6
    assert len(sync_calls) == 24
    assert len(polish_alass_calls) == 12
    assert len(list(tmp_path.glob("Movie.*.eng.srt"))) == 12
    assert len(list(tmp_path.glob("Movie.[sfw][lt][na][na].srt"))) == 24
    assert (tmp_path / "Movie.slna.srt").exists()
    assert (tmp_path / "Movie.slnn.srt").exists()
    assert "Benchmark slna:" in caplog.text
    assert "ASR Alass" in caplog.text
    assert "sum" in caplog.text
    assert not list(tmp_path.glob(".napi-benchmark-source-*.srt"))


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
        "Downloading subs for The Office S01E01 (hash: movie-hash)\n" "Title: The Office | Episode: S01E01"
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
        asr_engine="stable-ts",
        asr_model="large-v3",
        save_asr_audio=False,
        asr_samples=None,
        refine_asr=False,
        announce=True,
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
    start_messages = [
        record.getMessage() for record in caplog.records if "Starting video processing" in record.getMessage()
    ]
    assert start_messages == [
        "[1/3] Episode 1 | Starting video processing",
        "[2/3] Episode 2 | Starting video processing",
        "[3/3] Episode 3 | Starting video processing",
    ]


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


def test_cli_batch_runs_synchronization_jobs_in_parallel(tmp_path, monkeypatch, caplog):
    import argparse
    import logging
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    import napi.main as cli

    caplog.set_level(logging.INFO)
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
            debug=True,
        ),
    )
    monkeypatch.setattr(cli, "_collect_video_files", lambda _: [str(movie_path) for movie_path in movie_paths])
    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(cli, "available_system_memory_gib", lambda: 64.0)
    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        lambda _: [("embedded: English text stream", "reference cues")],
    )
    monkeypatch.setattr(cli, "synchronize_subtitle_file", fake_sync)

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert maximum_active_sync_jobs == 2
    batch_logs = [record.message for record in caplog.records if "Starting video processing" in record.message]
    completion_logs = [record.message for record in caplog.records if "Completed:" in record.message]
    assert batch_logs == ["[1/2] Episode1 | Starting video processing", "[2/2] Episode2 | Starting video processing"]
    assert [message.split(" | ", 1)[0] for message in completion_logs] == ["[1/2] Episode1", "[2/2] Episode2"]
    assert all("verified" in message and "English text stream" in message for message in completion_logs)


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
        assert "00:00:10,000 --> 00:00:11,000" in movie_path.with_suffix(".srt").read_text(encoding="utf-8")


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

    def fake_read_references(movie, save_extracted, subdir, **_kwargs):
        extracted_calls.append((movie, save_extracted, subdir))
        return []

    monkeypatch.setattr(
        cli,
        "read_reference_subtitles",
        fake_read_references,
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
            "--asr",
            "whisperx",
            "--asr-model",
            "large-v3",
            "--save-extracted",
            "--save-asr-audio",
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
    assert args.asr_engine == "whisperx"
    assert args.asr_model == "large-v3"
    assert args.save_extracted is True
    assert args.save_asr_audio is True
    assert args.extract is True
    assert args.update is True
    assert args.debug is True


def test_asr_cli_defaults_and_legacy_whisperx_model_alias(monkeypatch):
    import sys

    import napi.main as cli

    monkeypatch.setattr(sys, "argv", ["napi-py", "Example.mkv"])
    defaults = cli._parse_args()
    assert (defaults.asr_engine, defaults.asr_model) == ("stable-ts", "large-v3-turbo")
    assert defaults.asr_samples is None
    assert defaults.save_asr_audio is False
    assert defaults.alass is False
    assert defaults.alass_asr is True
    assert defaults.fix_durations is True
    assert defaults.benchmark is False

    monkeypatch.setattr(sys, "argv", ["napi-py", "--benchmark", "Example.mkv"])
    assert cli._parse_args().benchmark is True

    monkeypatch.setattr(sys, "argv", ["napi-py", "--alass", "1", "Example.mkv"])
    assert cli._parse_args().alass is True

    monkeypatch.setattr(sys, "argv", ["napi-py", "--alass", "0", "Example.mkv"])
    assert cli._parse_args().alass is False

    monkeypatch.setattr(sys, "argv", ["napi-py", "--alass-asr", "1", "Example.mkv"])
    assert cli._parse_args().alass_asr is True

    monkeypatch.setattr(sys, "argv", ["napi-py", "--alass-asr", "0", "Example.mkv"])
    assert cli._parse_args().alass_asr is False

    monkeypatch.setattr(sys, "argv", ["napi-py", "--fix-durations", "0", "Example.mkv"])
    assert cli._parse_args().fix_durations is False

    monkeypatch.setattr(sys, "argv", ["napi-py", "--fix-durations", "1", "Example.mkv"])
    assert cli._parse_args().fix_durations is True

    monkeypatch.setattr(sys, "argv", ["napi-py", "--asr-samples", "50", "Example.mkv"])
    assert cli._parse_args().asr_samples == 50

    monkeypatch.setattr(sys, "argv", ["napi-py", "--whisperx-model", "large-v3-turbo", "Example.mkv"])
    legacy = cli._parse_args()
    assert (legacy.asr_engine, legacy.asr_model) == ("whisperx", "large-v3-turbo")


@pytest.mark.parametrize("value", ["0", "101", "1.5", "all"])
def test_asr_samples_rejects_invalid_percentages(monkeypatch, value):
    import sys

    import napi.main as cli

    monkeypatch.setattr(sys, "argv", ["napi-py", "--asr-samples", value, "Example.mkv"])
    with pytest.raises(SystemExit) as exit_info:
        cli._parse_args()

    assert exit_info.value.code == 2


def test_extracted_subtitle_cannot_overwrite_download_output(tmp_path):
    import argparse

    import napi.main as cli

    movie_path = str(tmp_path / "Example.mkv")
    args = argparse.Namespace(save_extracted=True, subdir=False, target=None, suffix="eng")

    cli._validate_extracted_subtitle_target(movie_path, args)
    args.target = str(tmp_path / "Example.eng.2.srt")
    args.suffix = None
    with pytest.raises(ValueError, match="overwrite the extracted"):
        cli._validate_extracted_subtitle_target(movie_path, args)
    args.target = str(tmp_path / "Example.alt.eng-stable-ts-large-v3.srt")
    args.suffix = "alt"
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
        lambda movie, subdir, suffix: extracted.append((movie, subdir, suffix)) or True,
    )
    monkeypatch.setattr(
        cli,
        "transcribe_english_reference",
        lambda *_args: pytest.fail("WhisperX should not run when an embedded subtitle was extracted"),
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


def test_cli_extract_transcribes_english_when_no_embedded_subtitle_exists(tmp_path, monkeypatch):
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
        asr_engine="stable-ts-fw",
        asr_model="large-v3-turbo",
        save_asr_audio=True,
    )
    transcript = "1\n00:00:01,000 --> 00:00:02,000\nSpoken words\n"
    monkeypatch.setattr(cli, "_parse_args", lambda: args)
    monkeypatch.setattr(cli, "extract_embedded_subtitles", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        cli,
        "_generate_asr_transcript",
        lambda _movie, engine, model, phase, save_asr_audio=False, refine_asr=False: (
            transcript
            if (engine, model, phase) == ("stable-ts-fw", "large-v3-turbo", "uniform") and save_asr_audio and refine_asr
            else pytest.fail("wrong ASR configuration")
        ),
    )
    monkeypatch.setattr(cli, "_align_asr_transcript_to_audio", lambda _movie, text: text)
    monkeypatch.setattr(
        cli,
        "_process_batch_pipeline",
        lambda *_args, **_kwargs: pytest.fail("--extract must not run the download pipeline"),
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.cli_main()

    assert exit_info.value.code == cli.EXIT_CODE_OK
    assert (
        movie_path.with_name("Example.eng-stable-ts-fw-large-v3-turbo.srt").read_text(encoding="utf-8-sig")
        == transcript
    )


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
    assert "Run summary: 1 skipped, 1 verified" in caplog.text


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
    from concurrent.futures import ThreadPoolExecutor

    import napi.main as cli

    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)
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


def test_batch_pipeline_skips_download_when_requested_embedded_subtitle_is_extracted(tmp_path, monkeypatch):
    import argparse
    from concurrent.futures import ThreadPoolExecutor

    import napi.main as cli

    monkeypatch.setattr(cli, "ThreadPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(cli, "available_system_memory_gib", lambda: 16.0)
    movie_path = tmp_path / "Movie.mkv"
    movie_path.touch()
    target_path = movie_path.with_suffix(".srt")
    extraction_calls = []
    postprocessing = []

    def fake_extract(movie, language, target):
        extraction_calls.append((movie, language, target))
        target_path.write_text("embedded subtitle", encoding="utf-8")
        return True

    def fake_normalize(_movie, _target):
        postprocessing.append("durations")

    def fake_signature(_target, _signature):
        postprocessing.append("signature")
        return True

    def unexpected_download(*_args, **_kwargs):
        raise AssertionError("A catalogue download should not be scheduled")

    monkeypatch.setattr(cli, "extract_embedded_subtitle_for_language", fake_extract)
    monkeypatch.setattr(cli, "_normalize_downloaded_subtitle_durations", fake_normalize)
    monkeypatch.setattr(cli, "append_signature", fake_signature)
    monkeypatch.setattr(cli, "_download_batch_movie", unexpected_download)
    args = argparse.Namespace(
        target=None,
        no_sync=False,
        update=False,
        subdir=False,
        suffix=None,
        save_extracted=False,
        signature="signature",
        lang="pol",
        src=None,
        hash=None,
        catalog_url=None,
        fix_durations=True,
    )
    summary = []

    exit_code = cli._process_batch_pipeline([(str(movie_path), None)], args, None, summary)

    assert exit_code == cli.EXIT_CODE_OK
    assert extraction_calls == [(str(movie_path), "pol", str(target_path))]
    assert target_path.read_text(encoding="utf-8") == "embedded subtitle"
    assert postprocessing == ["durations", "signature"]
    assert summary == [("EXTRACTED", str(target_path))]


def test_batch_interrupt_cancels_queued_futures_and_stops_submissions(monkeypatch):
    from concurrent.futures import Future

    import napi.main as cli

    class FakeExecutor:
        def __init__(self):
            self.shutdown_calls = []

        def shutdown(self, wait=True, *, cancel_futures=False):
            self.shutdown_calls.append((wait, cancel_futures))

    class FakeBrowserCatalog:
        def __init__(self):
            self.cancel_calls = 0

        def cancel(self):
            self.cancel_calls += 1

    def interrupt_wait(*_args, **_kwargs):
        raise KeyboardInterrupt

    future = Future()
    job = cli._BatchPipelineJob("Movie.mkv", "Movie.srt", None, "Movie.srt")
    executor = FakeExecutor()
    browser_catalog = FakeBrowserCatalog()
    cancellations = []
    monkeypatch.setattr(cli, "wait", interrupt_wait)
    monkeypatch.setattr(cli, "cancel_active_subprocesses", lambda: cancellations.append(True))

    with pytest.raises(KeyboardInterrupt):
        cli._wait_for_batch_completion({future: (job, "download")}, (executor,), browser_catalog)

    assert future.cancelled()
    assert executor.shutdown_calls == [(False, True)]
    assert cancellations == [True]
    assert browser_catalog.cancel_calls == 1


def test_batch_wait_reports_active_stages_after_heartbeat(monkeypatch, caplog):
    from concurrent.futures import Future

    import napi.main as cli
    from napi.logging_utils import PROGRESS_LEVEL

    class FakeExecutor:
        def shutdown(self, wait=True, *, cancel_futures=False):
            pass

    future = Future()
    job = cli._BatchPipelineJob("Movie.mkv", "Movie.srt", None, "Movie.srt")
    monkeypatch.setattr(cli, "wait", lambda *_args, **_kwargs: (set(), set()))
    caplog.set_level(PROGRESS_LEVEL)

    completed, pending = cli._wait_for_batch_completion(
        {future: (job, "synchronize")},
        (FakeExecutor(),),
    )

    assert not completed
    assert not pending
    assert "Still processing 1 subtitle job(s): synchronize: Movie (queued)" in caplog.text


def test_batch_schedules_asr_fallback_on_its_separate_executor(tmp_path, monkeypatch):
    import argparse
    from concurrent.futures import ThreadPoolExecutor

    import napi.main as cli

    movie_path = tmp_path / "Movie.mkv"
    movie_path.touch()
    retry_path = tmp_path / "Movie.unverified.srt"
    retry_path.write_text("subtitle", encoding="utf-8")
    calls = []

    def fake_process(_movie, _subtitle, **kwargs):
        calls.append(kwargs)
        if not kwargs["allow_asr_sampling"]:
            return cli._SubtitleProcessResult(
                cli.EXIT_CODE_OK,
                alignment_failed=True,
                references=[],
                asr_required=True,
            )
        assert kwargs["skip_initial_alignment"]
        assert kwargs["asr_fallback"]
        return cli._SubtitleProcessResult(
            cli.EXIT_CODE_OK,
            alignment_succeeded=True,
            references=[],
            alignment=True,
        )

    monkeypatch.setattr(cli, "ThreadPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(cli, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(cli, "asr_video_concurrency", lambda *_args: 1)
    monkeypatch.setattr(cli, "available_system_memory_gib", lambda: 32.0)
    monkeypatch.setattr(cli, "extract_embedded_subtitle_for_language", lambda *_args: False)
    monkeypatch.setattr(cli, "read_reference_subtitles", lambda *_args: [])
    monkeypatch.setattr(cli, "_process_existing_subtitle", fake_process)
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
        hash="provided",
        catalog_url=None,
        year=None,
        from_enc=None,
        alass=False,
        fix_durations=False,
        asr_engine=cli.ASR_DEFAULT_ENGINE,
        asr_model=cli.ASR_DEFAULT_MODEL,
        save_asr_audio=False,
        asr_samples=None,
        alass_asr=True,
    )

    summary = []
    exit_code = cli._process_batch_pipeline([(str(movie_path), str(retry_path))], args, None, summary)

    assert exit_code == cli.EXIT_CODE_OK
    assert [call["allow_asr_sampling"] for call in calls] == [False, True]
    assert summary == [("VERIFIED", str(movie_path.with_suffix(".srt")))]


def test_batch_executor_context_does_not_wait_after_interrupt():
    import napi.main as cli

    class FakeExecutor:
        def __init__(self):
            self.shutdown_calls = []

        def shutdown(self, wait=True, *, cancel_futures=False):
            self.shutdown_calls.append((wait, cancel_futures))

    executor = FakeExecutor()
    context = cli._InterruptibleExecutor(executor)
    context.shutdown(wait=False, cancel_futures=True)
    context.__exit__(None, None, None)

    assert executor.shutdown_calls == [(False, True)]


def test_batch_executor_context_cancels_when_keyboard_interrupt_escapes():
    import napi.main as cli

    class FakeExecutor:
        def __init__(self):
            self.shutdown_calls = []

        def shutdown(self, wait=True, *, cancel_futures=False):
            self.shutdown_calls.append((wait, cancel_futures))

    executor = FakeExecutor()
    context = cli._InterruptibleExecutor(executor)
    context.__exit__(KeyboardInterrupt, None, None)

    assert executor.shutdown_calls == [(False, True)]


def test_completion_details_report_the_reference_used_by_alass():
    import argparse

    import napi.main as cli

    job = cli._BatchPipelineJob("Movie.mkv", "Movie.srt", None, "Movie.srt")
    job.alignment_succeeded = True
    job.alignment_source = "embedded: OCR English stream 3"
    job.ocr_references = [("embedded: OCR English stream 3", "OCR cues")]
    job.alass_applied = True
    job.alass_reference = "embedded: OCR English stream 3"

    assert cli._completion_sync_details(
        job,
        argparse.Namespace(asr_engine="stable-ts", asr_model="large-v3"),
    ) == (
        "embedded English bitmap subtitle",
        "OCR; Alass timing refinement",
    )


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
    caplog.set_level(logging.DEBUG, logger="napi.browser_catalog")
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
    caplog.set_level(logging.DEBUG, logger="napi.browser_catalog")

    assert catalog.search_candidates("White Vengeance 2011.mkv") == []
    assert "Using Napiprojekt catalog page: {}".format(catalog_url) in caplog.text
    assert "Napiprojekt selected title: White Vengeance" in caplog.text
    assert "matches the Filmweb movie ID 640023" in caplog.text
    assert jobs[0]["filmweb_titles"] == ["Podstępna gra", "White Vengeance"]
    assert jobs[0]["filmweb_id"] == "640023"
    assert jobs[0]["filmweb_url"] == "https://www.filmweb.pl/film/Podst%C4%99pna+gra-2011-640023"


def test_browser_catalog_logs_when_no_title_or_filmweb_link_is_selected(monkeypatch, caplog):
    import logging

    import napi.browser_catalog as browser_catalog_module
    from napi.catalog import FilmwebMatch
    from napi.browser_catalog import NapiprojektBrowserCatalog

    class FakeBridge:
        def request(self, _job):
            return {"status": "ok", "candidates": []}

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    monkeypatch.setattr(
        browser_catalog_module,
        "search_filmweb_match",
        lambda *_args, **_kwargs: FilmwebMatch((), None, None),
    )
    caplog.set_level(logging.DEBUG, logger="napi.browser_catalog")

    assert catalog.search_candidates("Wes Cravens New Nightmare (1994).mkv") == []
    assert "Napiprojekt search did not select a catalog title or Filmweb link" in caplog.text


def test_browser_catalog_does_not_compare_result_to_missing_filmweb_id(monkeypatch, caplog):
    import logging

    import napi.browser_catalog as browser_catalog_module
    from napi.catalog import FilmwebMatch
    from napi.browser_catalog import NapiprojektBrowserCatalog

    filmweb_url = "https://www.filmweb.pl/film/Nowy+koszmar+Wesa+Cravena-1994-8223"

    class FakeBridge:
        def request(self, _job):
            return {
                "status": "ok",
                "catalog_url": "https://www.napiprojekt.pl/napisy1,7,0-dla-now",
                "catalog_title": "Nowy koszmar Wesa Cravena",
                "catalog_title_matcher": "filmweb-link-v2",
                "filmweb_id_match": False,
                "filmweb_link_url": filmweb_url,
                "candidates": [],
            }

    catalog = NapiprojektBrowserCatalog()
    catalog._bridge = FakeBridge()
    monkeypatch.setattr(
        browser_catalog_module,
        "search_filmweb_match",
        lambda *_args, **_kwargs: FilmwebMatch((), None, None),
    )
    caplog.set_level(logging.DEBUG, logger="napi.browser_catalog")

    assert catalog.search_candidates("Wes Cravens New Nightmare (1994).mkv") == []
    assert "Napiprojekt result Filmweb link: {}".format(filmweb_url) in caplog.text
    assert "does not link to the Filmweb movie ID None" not in caplog.text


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
