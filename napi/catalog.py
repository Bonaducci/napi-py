import json
import logging
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib import parse, request
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from napi.logging_utils import PROGRESS_LEVEL
from napi.media_tools import find_executable

NAPIPROJEKT_ROOT = "https://www.napiprojekt.pl"
CATALOG_SEARCH_URL = NAPIPROJEKT_ROOT + "/ajax/search_catalog.php"
CATALOG_PAGE_PREFIX = NAPIPROJEKT_ROOT + "/napisy1,7,0-dla-"
FILMWEB_SEARCH_URL = "https://www.filmweb.pl/api/v1/search"
FILMWEB_ROOT = "https://www.filmweb.pl"
VIDEO_DURATION_TOLERANCE_SECONDS = 45
VIDEO_DURATION_TOLERANCE_RATIO = 0.01
log = logging.getLogger(__name__)


@dataclass
class SubtitleCandidate:
    movie_hash: str
    duration_seconds: Optional[int]
    downloads: Optional[int]
    catalog_order: int


@dataclass(frozen=True)
class FilmwebMatch:
    titles: Tuple[str, ...]
    filmweb_id: Optional[str]
    filmweb_url: Optional[str]


class CatalogError(Exception):
    pass


class CatalogVerificationError(CatalogError):
    pass


class _FilmwebMetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title: Optional[str] = None
        self.url: Optional[str] = None

    def handle_starttag(self, tag, attrs) -> None:
        attributes = dict(attrs)
        if tag == "meta" and (attributes.get("name") or "").casefold() == "title":
            self.title = attributes.get("content")
        elif tag == "meta" and (attributes.get("property") or "").casefold() == "og:url":
            self.url = attributes.get("content")
        elif tag == "link" and "canonical" in (attributes.get("rel") or "").casefold().split():
            self.url = attributes.get("href")


class _CatalogParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title_links: List[Tuple[str, str, List[str], List[str]]] = []
        self.rows: List[Dict[str, Any]] = []
        self.row: Optional[Dict[str, Any]] = None
        self.in_paragraph = False
        self.paragraph: List[str] = []
        self.title_link_href: Optional[str] = None
        self.title_link_text: List[str] = []
        self.title_link_context: Optional[List[str]] = None
        self.title_link_filmweb_urls: Optional[List[str]] = None
        self.context_stack: List[Dict[str, Any]] = []

    def handle_starttag(self, tag, attrs) -> None:
        attributes = dict(attrs)
        classes = attributes.get("class", "").split()
        if tag in {"article", "div", "li", "section", "tr"}:
            self.context_stack.append({"tag": tag, "text": [], "filmweb_urls": []})
        href = attributes.get("href", "")
        if tag == "a" and re.search(r"https?://(?:www\.)?filmweb\.pl/(?:film|serial)/", href):
            for frame in self.context_stack:
                frame["filmweb_urls"].append(href)
        if tag == "a" and "movieTitleCat" in classes:
            self.title_link_href = attributes.get("href", "")
            self.title_link_text = []
            context = next(
                (
                    frame
                    for frame in reversed(self.context_stack)
                    if frame["tag"] in {"article", "div", "li", "section"}
                ),
                None,
            )
            self.title_link_context = context["text"] if context else None
            self.title_link_filmweb_urls = context["filmweb_urls"] if context else None
        if tag == "tr":
            self.row = {"attributes": [attributes.get("title", "")], "paragraphs": [], "text": [], "hashes": []}
        elif self.row is not None:
            if attributes.get("title"):
                self.row["attributes"].append(attributes["title"])
            href = attributes.get("href", "")
            match = re.match(r"^napiprojekt:([0-9a-fA-F]{32})$", href)
            if tag == "a" and match:
                self.row["hashes"].append(match.group(1))
            if tag == "p":
                self.in_paragraph = True
                self.paragraph = []

    def handle_endtag(self, tag) -> None:
        if tag == "p" and self.row is not None and self.in_paragraph:
            self.row["paragraphs"].append(" ".join(self.paragraph).strip())
            self.in_paragraph = False
            self.paragraph = []
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == "a" and self.title_link_href is not None:
            context = self.title_link_context or self.title_link_text
            self.title_links.append(
                (
                    self.title_link_href,
                    " ".join(self.title_link_text).strip(),
                    context,
                    self.title_link_filmweb_urls if self.title_link_filmweb_urls is not None else [],
                )
            )
            self.title_link_href = None
            self.title_link_text = []
            self.title_link_context = None
            self.title_link_filmweb_urls = None
        if tag in {"article", "div", "li", "section", "tr"}:
            for index in range(len(self.context_stack) - 1, -1, -1):
                if self.context_stack[index]["tag"] == tag:
                    del self.context_stack[index:]
                    break

    def handle_data(self, data) -> None:
        for frame in self.context_stack:
            frame["text"].append(data)
        if self.row is not None:
            self.row["text"].append(data.strip())
            if self.in_paragraph:
                self.paragraph.append(data.strip())
        if self.title_link_href is not None:
            self.title_link_text.append(data.strip())


def parse_video_name(movie_path: str) -> Tuple[str, bool, Optional[int], Optional[int], Optional[int]]:
    name = os.path.splitext(os.path.basename(movie_path))[0]
    episode = re.search(r"(?i)[ ._-]+s(\d{1,2})[ ._-]*e(\d{1,2})\b", name)
    if episode:
        title = name[: episode.start()]
        return (
            _clean_title(title),
            True,
            int(episode.group(1)),
            int(episode.group(2)),
            None,
        )

    anime_episode = re.search(r"\s+[-–—]\s+(\d{1,3})\s+[-–—]\s+", name)
    if anime_episode:
        title = name[: anime_episode.start()]
        title, year = _split_title_year(title)
        return _clean_title(title), True, 1, int(anime_episode.group(1)), year

    title, year = _split_title_year(name)
    return _clean_title(title), False, None, None, year


def _title_aliases(title: str) -> Tuple[str, ...]:
    parenthetical_titles = re.findall(r"\(([^()]*)\)", title)
    primary_title = re.sub(r"\s*\([^()]*\)", " ", title)
    aliases = []
    seen = set()
    for candidate in parenthetical_titles + [primary_title]:
        candidate = _clean_title(candidate)
        normalized = _normalize_catalog_text(candidate)
        if candidate and normalized not in seen:
            seen.add(normalized)
            aliases.append(candidate)
    return tuple(aliases)


def _directory_title_hints(movie_path: str) -> Tuple[Optional[int], Tuple[str, ...]]:
    parent_directory = os.path.dirname(os.path.abspath(movie_path))
    if not parent_directory:
        return None, ()
    directory_title, _, _, _, directory_year = parse_video_name(parent_directory)
    if directory_year is None:
        return None, ()

    video_title, _, _, _, _ = parse_video_name(movie_path)
    aliases = _title_aliases(directory_title)
    normalized_video_title = _normalize_catalog_text(video_title)
    if not normalized_video_title or normalized_video_title not in {
        _normalize_catalog_text(alias) for alias in aliases
    }:
        return None, ()
    return directory_year, aliases


def get_video_year(movie_path: str, year: Optional[int] = None) -> Optional[int]:
    if year is not None:
        return year
    parsed_year = parse_video_name(movie_path)[4]
    if parsed_year is not None:
        return parsed_year
    return _directory_title_hints(movie_path)[0]


def _split_title_year(value: str) -> Tuple[str, Optional[int]]:
    leading_year = re.match(r"^\s*(19\d{2}|20\d{2})\s*[-–—]\s+(.+)$", value)
    if leading_year:
        return leading_year.group(2).strip(), int(leading_year.group(1))

    year_matches = list(re.finditer(r"\b(19\d{2}|20\d{2})\b", value))
    if not year_matches:
        return value, None
    if year_matches[0].start() == 0:
        if len(year_matches) == 1:
            return value, None
        year_match = year_matches[-1]
    else:
        year_match = year_matches[0]
    return value[: year_match.start()].rstrip(" (["), int(year_match.group(1))


def _clean_title(title: str) -> str:
    title = re.sub(r"[._]+", " ", title)
    title = re.sub(r"\s+", " ", title)
    return title.strip(" ._-")


def _download(url: str, data: Optional[bytes] = None) -> bytes:
    headers = {"User-Agent": "napi-py/1.2.4"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = request.Request(
        url,
        data=data,
        headers=headers,
    )
    try:
        with request.urlopen(req, timeout=15) as response:
            return response.read()
    except HTTPError as error:
        raise CatalogError("Napiprojekt catalog request failed (HTTP {})".format(error.code)) from error
    except URLError as error:
        raise CatalogError("Napiprojekt catalog request failed: {}".format(error.reason)) from error


def catalog_search_data(movie_path: str, year: Optional[int] = None) -> Dict[str, str]:
    title, is_episode, _, _, _ = parse_video_name(movie_path)
    if not title:
        raise CatalogError("Could not infer a title from the video filename")

    search_year = get_video_year(movie_path, year=year)
    return {
        "queryString": title,
        "queryKind": "1" if is_episode else "2",
        "queryYear": str(search_year) if search_year is not None else "",
        "associate": "",
    }


@lru_cache(maxsize=128)
def _filmweb_search_hit(query: str, entity_type: str) -> Tuple[Optional[str], Optional[str]]:
    url = "{}?{}".format(
        FILMWEB_SEARCH_URL,
        parse.urlencode({"query": query, "type": entity_type, "page": 1, "pageSize": 10, "groupType": "web"}),
    )
    req = request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "napi-py", "x-locale": "pl_PL"},
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, URLError, UnicodeDecodeError, ValueError) as error:
        log.warning("Filmweb title lookup failed; using Napiprojekt title matching: %s", error)
        return None, None

    if not isinstance(payload, dict) or not isinstance(payload.get("searchHits"), list):
        log.warning("Filmweb returned invalid title search data; using Napiprojekt title matching")
        return None, None

    expected_title = _normalize_catalog_text(_split_title_year(query)[0])
    fallback = None
    for hit in payload["searchHits"]:
        if not isinstance(hit, dict):
            continue
        hit_type = hit.get("type")
        if isinstance(hit_type, str) and hit_type.casefold() != entity_type:
            continue
        title = hit.get("matchedTitle") or hit.get("name")
        raw_id = hit.get("id")
        filmweb_id = str(raw_id) if isinstance(raw_id, (int, str)) and str(raw_id).isdigit() else None
        if isinstance(title, str) and title.strip():
            candidate = (title.strip(), filmweb_id)
            if _normalize_catalog_text(title) == expected_title:
                return candidate
            if fallback is None:
                fallback = candidate
    return fallback if fallback is not None else (None, None)


@lru_cache(maxsize=128)
def _filmweb_page_metadata(
    title: str, year: int, filmweb_id: str, entity_type: str
) -> Tuple[Optional[str], Optional[str], Optional[int]]:
    entity = "serial" if entity_type == "serial" else "film"
    page_url = "{}/{}/{}-{}-{}".format(FILMWEB_ROOT, entity, parse.quote_plus(title), year, filmweb_id)
    req = request.Request(
        page_url,
        headers={"Accept": "text/html", "User-Agent": "napi-py", "x-locale": "pl_PL"},
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            html = response.read().decode("utf-8", errors="replace")
            final_url = response.geturl()
    except (OSError, URLError) as error:
        log.warning("Filmweb details lookup failed; using matched title: %s", error)
        return None, None, None

    parser = _FilmwebMetadataParser()
    parser.feed(html)
    local_title = parser.title.split("|", 1)[0].strip() if parser.title else None
    canonical_url = parser.url or final_url
    page_year_match = re.search(r"\b(?:19|20)\d{2}\b", parser.title or "")
    if page_year_match is None:
        page_year_match = re.search(r"(?:19|20)\d{2}", urlparse(canonical_url).path)
    page_year = int(page_year_match.group(0)) if page_year_match else None
    return local_title, canonical_url, page_year


def search_filmweb_match(movie_path: str, year: Optional[int] = None) -> FilmwebMatch:
    title, is_episode, _, _, _ = parse_video_name(movie_path)
    if not title:
        return FilmwebMatch((), None, None)
    search_year = get_video_year(movie_path, year=year)
    entity_type = "serial" if is_episode else "film"
    _, directory_aliases = _directory_title_hints(movie_path)
    search_titles = list(directory_aliases) + [title]
    normalized_search_titles = []
    seen_search_titles = set()
    for candidate in search_titles:
        normalized = _normalize_catalog_text(candidate)
        if normalized and normalized not in seen_search_titles:
            normalized_search_titles.append(candidate)
            seen_search_titles.add(normalized)

    fallback = None
    fallback_is_exact = False
    for search_title in normalized_search_titles:
        for query_title in _filmweb_search_query_variants(search_title):
            query = "{} {}".format(query_title, search_year) if search_year is not None else query_title
            matched_title, filmweb_id = _filmweb_search_hit(query, entity_type)
            if not matched_title:
                continue
            exact_title_match = _normalize_catalog_text(matched_title) == _normalize_catalog_text(search_title)
            local_title = None
            filmweb_url = None
            page_year = None
            if search_year is not None and filmweb_id is not None:
                local_title, filmweb_url, page_year = _filmweb_page_metadata(
                    matched_title, search_year, filmweb_id, entity_type
                )
            titles = []
            seen_titles = set()
            for title_candidate in (local_title, matched_title, *directory_aliases, title):
                normalized = _normalize_catalog_text(title_candidate) if title_candidate else ""
                if title_candidate and normalized not in seen_titles:
                    titles.append(title_candidate)
                    seen_titles.add(normalized)
            candidate_match = FilmwebMatch(tuple(titles), filmweb_id, filmweb_url)
            if page_year is not None and page_year != search_year:
                continue
            if fallback is None or (exact_title_match and not fallback_is_exact):
                fallback = candidate_match
                fallback_is_exact = exact_title_match
            if exact_title_match and (search_year is None or page_year is not None):
                fallback = candidate_match
                fallback_is_exact = True
                break
        if fallback_is_exact and fallback and (search_year is None or fallback.filmweb_url is not None):
            break

    if fallback:
        log.log(
            PROGRESS_LEVEL,
            "%s | Filmweb matched Napiprojekt search title: %s%s",
            os.path.basename(movie_path),
            ", ".join(fallback.titles),
            " (Filmweb ID: {})".format(fallback.filmweb_id) if fallback.filmweb_id else "",
        )
    else:
        log.log(
            PROGRESS_LEVEL,
            "%s | Filmweb title search returned no match",
            os.path.basename(movie_path),
        )
    return fallback or FilmwebMatch((), None, None)


def search_filmweb_titles(movie_path: str, year: Optional[int] = None) -> List[str]:
    return list(search_filmweb_match(movie_path, year=year).titles)


def catalog_page_from_search_html(
    movie_path: str,
    html: str,
    year: Optional[int] = None,
    preferred_titles: Optional[List[str]] = None,
    preferred_filmweb_id: Optional[str] = None,
) -> str:
    title, is_episode, season, episode, _ = parse_video_name(movie_path)
    parser = _CatalogParser()
    parser.feed(html)
    if not parser.title_links:
        raise CatalogError("Napiprojekt did not return a catalog title for {!r}".format(title))

    search_year = get_video_year(movie_path, year=year)
    href, _, _, _ = _best_catalog_title(parser.title_links, title, search_year, preferred_titles, preferred_filmweb_id)
    slug = href.rsplit("napisy-", 1)[-1].strip("/")
    page_url = CATALOG_PAGE_PREFIX + slug
    if is_episode and season is not None and episode is not None:
        page_url += "-s{:02d}e{:02d}".format(season, episode)
    return page_url


def _find_catalog_page(movie_path: str, year: Optional[int] = None) -> str:
    match = search_filmweb_match(movie_path, year=year)
    search_data = catalog_search_data(movie_path, year=year)
    original_query = search_data["queryString"]
    search_year = int(search_data["queryYear"]) if search_data["queryYear"] else None
    queries = list(match.titles) + [original_query]
    best_page_url = None
    best_selection = None
    for query in dict.fromkeys(queries):
        form_data = dict(search_data, queryString=query)
        form = parse.urlencode(form_data).encode("utf-8")
        search_html = _download(CATALOG_SEARCH_URL, data=form).decode("utf-8", errors="replace")
        parser = _CatalogParser()
        parser.feed(search_html)
        if not parser.title_links:
            continue
        selected = _best_catalog_title(
            parser.title_links,
            original_query,
            search_year,
            list(match.titles),
            match.filmweb_id,
        )
        href = selected[0]
        if match.filmweb_id and any(_filmweb_id_from_url(url) == match.filmweb_id for url in selected[3]):
            _log_catalog_title_selection(movie_path, selected)
            return _catalog_page_url(movie_path, href)
        if best_page_url is None:
            best_page_url = _catalog_page_url(movie_path, href)
            best_selection = selected
    if best_page_url is not None:
        if best_selection is not None:
            _log_catalog_title_selection(movie_path, best_selection)
        return best_page_url
    raise CatalogError("Napiprojekt did not return a catalog title for {!r}".format(parse_video_name(movie_path)[0]))


def _log_catalog_title_selection(movie_path: str, selected: Tuple[str, str, List[str], List[str]]) -> None:
    filename = os.path.basename(movie_path)
    log.log(PROGRESS_LEVEL, "%s | Napiprojekt selected title: %s", filename, selected[1])
    if selected[3]:
        log.log(PROGRESS_LEVEL, "%s | Napiprojekt result Filmweb link: %s", filename, selected[3][0])
    else:
        log.log(PROGRESS_LEVEL, "%s | Napiprojekt result has no linked Filmweb page", filename)


def _catalog_page_url(movie_path: str, href: str) -> str:
    _, is_episode, season, episode, _ = parse_video_name(movie_path)
    slug = href.rsplit("napisy-", 1)[-1].strip("/")
    page_url = CATALOG_PAGE_PREFIX + slug
    if is_episode and season is not None and episode is not None:
        page_url += "-s{:02d}e{:02d}".format(season, episode)
    return page_url


def _filmweb_id_from_url(url: str) -> Optional[str]:
    match = re.search(r"/(?:film|serial)/.+-(\d+)(?:/|$)", url)
    return match.group(1) if match else None


def _normalize_catalog_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").casefold()
    normalized = normalized.replace("'", "")
    return re.sub(r"[^a-z0-9]+", " ", normalized).strip()


def _filmweb_search_query_variants(title: str) -> List[str]:
    words = title.split()
    variants = [title]
    for index, word in enumerate(words):
        if len(word) > 3 and word[-1].casefold() == "s" and word[-2].isalpha() and "'" not in word:
            variant_words = words.copy()
            variant_words[index] = word[:-1] + "'s"
            variants.append(" ".join(variant_words))
    return list(dict.fromkeys(variants))


def _best_catalog_title(
    title_links: List[Tuple[str, str, List[str], List[str]]],
    title: str,
    year: Optional[int],
    preferred_titles: Optional[List[str]] = None,
    preferred_filmweb_id: Optional[str] = None,
) -> Tuple[str, str, List[str], List[str]]:
    query = _normalize_catalog_text(title)
    query_tokens = set(query.split())
    normalized_preferred_titles = [_normalize_catalog_text(value) for value in preferred_titles or []]

    def score(index: int, link: Tuple[str, str, List[str], List[str]]):
        href, link_title, context_parts, filmweb_urls = link
        filmweb_context = " ".join(parse.unquote_plus(urlparse(url).path) for url in filmweb_urls)
        context = " ".join((href, link_title, *context_parts, filmweb_context))
        normalized_link_title = _normalize_catalog_text(link_title)
        normalized_link = _normalize_catalog_text("{} {} {}".format(link_title, href, filmweb_context))
        link_tokens = set(normalized_link.split())
        context_tokens = set(_normalize_catalog_text(context).split())
        years = {int(value[:4]) for value in re.findall(r"\b(?:19|20)\d{2}r?\b", context, re.IGNORECASE)}
        year_matches = year is not None and year in years
        year_conflicts = year is not None and bool(years) and year not in years
        preferred_title_matches = any(
            normalized_link_title == value or _normalize_catalog_text(href) == value
            for value in normalized_preferred_titles
        )
        preferred_title_contains = any(value in normalized_link for value in normalized_preferred_titles)
        title_matches = bool(query) and query in normalized_link
        token_matches = len(query_tokens.intersection(link_tokens))
        context_token_matches = len(query_tokens.intersection(context_tokens))
        filmweb_id_matches = preferred_filmweb_id is not None and any(
            _filmweb_id_from_url(url) == preferred_filmweb_id for url in filmweb_urls
        )
        return (
            filmweb_id_matches,
            preferred_title_matches,
            preferred_title_contains,
            year_matches,
            not year_conflicts,
            title_matches,
            token_matches,
            context_token_matches,
            -index,
        )

    return max(enumerate(title_links), key=lambda item: score(*item))[1]


def _parse_duration(value: str) -> Optional[int]:
    value = value.strip()
    match = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?:[.,]\d+)?", value)
    if match:
        first, second, third = match.groups()
        if third is not None:
            return int(first) * 3600 + int(second) * 60 + int(third)
        return int(first) * 60 + int(second)

    match = re.search(r"(\d+)\s*(?:h|godz)", value, re.IGNORECASE)
    hours = int(match.group(1)) if match else 0
    match = re.search(r"(\d+)\s*(?:m|min)", value, re.IGNORECASE)
    minutes = int(match.group(1)) if match else 0
    match = re.search(r"(\d+)\s*(?:s|sek)", value, re.IGNORECASE)
    seconds = int(match.group(1)) if match else 0
    if hours or minutes or seconds:
        return hours * 3600 + minutes * 60 + seconds
    return None


def _parse_download_count(value: str) -> Optional[int]:
    label = r"(?:pobrań|pobrania|pobrano|downloads?)"
    count = r"[\d.,]+(?:\s+\d{3})*"
    patterns = (
        r"{}\s*[:\-]?\s*({})".format(label, count),
        r"({})\s*{}".format(count, label),
    )
    for pattern in patterns:
        match = re.search(pattern, value, re.IGNORECASE)
        if match:
            digits = re.sub(r"\D", "", match.group(1))
            if digits:
                return int(digits)
    return None


def _parse_plain_download_count(value: str) -> Optional[int]:
    value = value.strip()
    if re.fullmatch(r"\d+(?:[\s.,]\d{3})*", value):
        return int(re.sub(r"\D", "", value))
    return None


def _catalog_candidates(html: str) -> List[SubtitleCandidate]:
    parser = _CatalogParser()
    parser.feed(html)
    candidates: List[SubtitleCandidate] = []
    seen = set()
    for row in parser.rows:
        row_text = " ".join(row["attributes"] + row["paragraphs"] + row["text"])
        duration = None
        if len(row["paragraphs"]) > 3:
            duration = _parse_duration(row["paragraphs"][3])
        if duration is None:
            duration = _parse_duration(row_text)
        downloads = _parse_download_count(row_text)
        if downloads is None and row["paragraphs"]:
            downloads = _parse_plain_download_count(row["paragraphs"][-1])
        for movie_hash in row["hashes"]:
            if movie_hash not in seen:
                seen.add(movie_hash)
                candidates.append(
                    SubtitleCandidate(
                        movie_hash=movie_hash,
                        duration_seconds=duration,
                        downloads=downloads,
                        catalog_order=len(candidates),
                    )
                )
    return candidates


def validate_catalog_url(catalog_url: str) -> None:
    parsed_url = urlparse(catalog_url)
    if parsed_url.scheme != "https" or parsed_url.hostname not in ("napiprojekt.pl", "www.napiprojekt.pl"):
        raise CatalogError("Catalog URL must be an HTTPS Napiprojekt page")


def search_candidates(
    movie_path: str, catalog_url: Optional[str] = None, year: Optional[int] = None
) -> List[SubtitleCandidate]:
    if catalog_url:
        validate_catalog_url(catalog_url)
        page_url = catalog_url
    else:
        page_url = _find_catalog_page(movie_path, year=year)

    log.log(
        PROGRESS_LEVEL,
        "%s | Using Napiprojekt catalog page: %s",
        os.path.basename(movie_path),
        page_url,
    )
    html = _download(page_url).decode("utf-8", errors="replace")
    candidates = _catalog_candidates(html)
    return rank_candidates(candidates)


def rank_candidates(candidates: List[SubtitleCandidate]) -> List[SubtitleCandidate]:
    return sorted(
        candidates,
        key=lambda candidate: (
            candidate.downloads is None,
            -(candidate.downloads or 0),
            candidate.catalog_order,
        ),
    )


def find_best_candidate(candidates: List[SubtitleCandidate], video_duration: int) -> Optional[SubtitleCandidate]:
    ranked = rank_candidates_by_duration(candidates, video_duration)
    return ranked[0] if ranked else None


def rank_candidates_by_duration(candidates: List[SubtitleCandidate], video_duration: int) -> List[SubtitleCandidate]:
    suitable = [candidate for candidate in candidates if is_duration_similar(candidate, video_duration)]
    ranked_candidates = suitable or [candidate for candidate in candidates if candidate.duration_seconds is not None]

    def candidate_order(candidate: SubtitleCandidate):
        duration = candidate.duration_seconds
        assert duration is not None
        return (
            abs(duration - video_duration),
            candidate.downloads is None,
            -(candidate.downloads or 0),
            candidate.catalog_order,
        )

    return sorted(
        ranked_candidates,
        key=candidate_order,
    )


def is_duration_similar(candidate: SubtitleCandidate, video_duration: int) -> bool:
    return is_duration_within_tolerance(candidate.duration_seconds, video_duration)


def is_duration_within_tolerance(duration_seconds: Optional[int], video_duration: int) -> bool:
    if duration_seconds is None:
        return False
    tolerance = max(VIDEO_DURATION_TOLERANCE_SECONDS, int(video_duration * VIDEO_DURATION_TOLERANCE_RATIO))
    return abs(duration_seconds - video_duration) <= tolerance


def get_video_duration(movie_path: str) -> int:
    ffprobe = find_executable("ffprobe")
    if ffprobe is None:
        raise CatalogError("ffprobe is required to compare subtitle and video durations")
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                movie_path,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
    except FileNotFoundError as error:
        raise CatalogError("ffprobe is required to compare subtitle and video durations") from error
    except subprocess.CalledProcessError as error:
        raise CatalogError("ffprobe could not read the video duration: {}".format(error.stderr.strip())) from error

    try:
        duration = float(result.stdout.strip())
    except ValueError as error:
        raise CatalogError("ffprobe returned an invalid video duration") from error
    if duration <= 0:
        raise CatalogError("ffprobe returned a non-positive video duration")
    return int(round(duration))


def get_video_frame_rate(movie_path: str) -> float:
    ffprobe = find_executable("ffprobe")
    if ffprobe is None:
        raise CatalogError("ffprobe is required to convert frame-based subtitles to SRT")
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=avg_frame_rate,r_frame_rate",
                "-of",
                "default=noprint_wrappers=1",
                movie_path,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
    except FileNotFoundError as error:
        raise CatalogError("ffprobe is required to convert frame-based subtitles to SRT") from error
    except subprocess.CalledProcessError as error:
        raise CatalogError("ffprobe could not read the video frame rate: {}".format(error.stderr.strip())) from error

    rates = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            rates[key] = value.strip()
    for rate_name in ("avg_frame_rate", "r_frame_rate"):
        value = rates.get(rate_name, "")
        if not value or value == "0/0":
            continue
        try:
            numerator, denominator = value.split("/", 1)
            frame_rate = float(numerator) / float(denominator)
        except (ValueError, ZeroDivisionError):
            continue
        if frame_rate > 0:
            return frame_rate
    raise CatalogError("ffprobe returned an invalid video frame rate")
