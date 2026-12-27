import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib import parse, request
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from napi.media_tools import find_executable

NAPIPROJEKT_ROOT = "https://www.napiprojekt.pl"
CATALOG_SEARCH_URL = NAPIPROJEKT_ROOT + "/ajax/search_catalog.php"
CATALOG_PAGE_PREFIX = NAPIPROJEKT_ROOT + "/napisy1,7,0-dla-"
VIDEO_DURATION_TOLERANCE_SECONDS = 45
VIDEO_DURATION_TOLERANCE_RATIO = 0.01


@dataclass
class SubtitleCandidate:
    movie_hash: str
    duration_seconds: Optional[int]
    downloads: Optional[int]
    catalog_order: int


class CatalogError(Exception):
    pass


class _CatalogParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title_links: List[Tuple[str, str, List[str]]] = []
        self.rows: List[Dict[str, Any]] = []
        self.row: Optional[Dict[str, Any]] = None
        self.in_paragraph = False
        self.paragraph: List[str] = []
        self.title_link_href: Optional[str] = None
        self.title_link_text: List[str] = []
        self.title_link_context: Optional[List[str]] = None
        self.context_stack: List[Dict[str, Any]] = []

    def handle_starttag(self, tag, attrs) -> None:
        attributes = dict(attrs)
        classes = attributes.get("class", "").split()
        if tag in {"article", "div", "li", "section", "tr"}:
            self.context_stack.append({"tag": tag, "text": []})
        if tag == "a" and "movieTitleCat" in classes:
            self.title_link_href = attributes.get("href", "")
            self.title_link_text = []
            self.title_link_context = next(
                (
                    frame["text"]
                    for frame in reversed(self.context_stack)
                    if frame["tag"] in {"article", "div", "li", "section"}
                ),
                None,
            )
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
            self.title_links.append((self.title_link_href, " ".join(self.title_link_text).strip(), context))
            self.title_link_href = None
            self.title_link_text = []
            self.title_link_context = None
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


def _split_title_year(value: str) -> Tuple[str, Optional[int]]:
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
    title, is_episode, season, episode, parsed_year = parse_video_name(movie_path)
    if not title:
        raise CatalogError("Could not infer a title from the video filename")

    search_year = year if year is not None else parsed_year
    return {
        "queryString": title,
        "queryKind": "1" if is_episode else "2",
        "queryYear": str(search_year) if search_year is not None else "",
        "associate": "",
    }


def catalog_page_from_search_html(movie_path: str, html: str, year: Optional[int] = None) -> str:
    title, is_episode, season, episode, parsed_year = parse_video_name(movie_path)
    parser = _CatalogParser()
    parser.feed(html)
    if not parser.title_links:
        raise CatalogError("Napiprojekt did not return a catalog title for {!r}".format(title))

    search_year = year if year is not None else parsed_year
    href, _, _ = _best_catalog_title(parser.title_links, title, search_year)
    slug = href.rsplit("napisy-", 1)[-1].strip("/")
    page_url = CATALOG_PAGE_PREFIX + slug
    if is_episode and season is not None and episode is not None:
        page_url += "-s{:02d}e{:02d}".format(season, episode)
    return page_url


def _find_catalog_page(movie_path: str, year: Optional[int] = None) -> str:
    form = parse.urlencode(catalog_search_data(movie_path, year=year)).encode("utf-8")
    search_html = _download(CATALOG_SEARCH_URL, data=form).decode("utf-8", errors="replace")
    return catalog_page_from_search_html(movie_path, search_html, year=year)


def _normalize_catalog_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]+", " ", normalized).strip()


def _best_catalog_title(
    title_links: List[Tuple[str, str, List[str]]], title: str, year: Optional[int]
) -> Tuple[str, str, List[str]]:
    query = _normalize_catalog_text(title)
    query_tokens = set(query.split())

    def score(index: int, link: Tuple[str, str, List[str]]):
        href, link_title, context_parts = link
        context = " ".join((href, link_title, *context_parts))
        normalized_context = _normalize_catalog_text(context)
        context_tokens = set(normalized_context.split())
        years = {int(value) for value in re.findall(r"\b(?:19|20)\d{2}\b", context)}
        year_matches = year is not None and year in years
        year_conflicts = year is not None and bool(years) and year not in years
        title_matches = bool(query) and query in normalized_context
        token_matches = len(query_tokens.intersection(context_tokens))
        return (
            year_matches,
            not year_conflicts,
            title_matches,
            token_matches,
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
        except ValueError, ZeroDivisionError:
            continue
        if frame_rate > 0:
            return frame_rate
    raise CatalogError("ffprobe returned an invalid video frame rate")
