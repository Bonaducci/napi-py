from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, Executor, Future, ProcessPoolExecutor, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass
from os import path
from typing import Dict, List, Optional, Set, Tuple
from urllib.error import URLError

from napi import NapiPy
from napi.browser_catalog import NapiprojektBrowserCatalog
from napi.catalog import (
    CatalogError,
    CatalogVerificationError,
    SubtitleCandidate,
    get_video_year,
    get_video_duration,
    get_video_frame_rate,
    is_duration_similar,
    parse_video_name,
    rank_candidates_by_duration,
    search_candidates,
)
from napi.encoding import decode_subs, encode_subs
from napi.logging_utils import PROGRESS_LEVEL
from napi.media_tools import find_executable
from napi.store_subs import get_target_path_for_subtitle
from napi.subtitle_format import (
    convert_subtitle_to_srt,
    is_microdvd_subtitle,
    normalize_legacy_italics,
    remove_download_promo_cues,
)
from napi.subtitle_sync import (
    OcrTrackBatch,
    append_signature,
    extract_embedded_subtitles,
    extract_ocr_tracks,
    read_ocr_references,
    read_reference_subtitles,
    parse_subtitles,
    synchronize_subtitle_file,
)
from napi.whisperx_support import transcribe_english_reference

EXIT_CODE_OK = 0
EXIT_CODE_WRONG_ARGS = 1
EXIT_CODE_NO_SUCH_MOVIE = 2
EXIT_SUBS_NOT_FOUND = 4
EXIT_CODE_FAILED = 5
MAX_PARALLEL_DOWNLOADS = 2
MAX_PARALLEL_OCR_JOBS = 2
MAX_PARALLEL_SYNCHRONIZATION_JOBS = 4
MAX_OCR_PIPELINE_JOBS = MAX_PARALLEL_OCR_JOBS + 1
VIDEO_EXTENSIONS = {
    ".3gp",
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
}
SUBTITLE_EXTENSIONS = {
    ".srt": 0,
    ".sub": 1,
    ".ass": 2,
    ".ssa": 3,
    ".vtt": 4,
    ".sbv": 5,
    ".mpl2": 6,
    ".txt": 7,
}


class _ColorFormatter(logging.Formatter):
    COLORS = {
        PROGRESS_LEVEL: "\x1b[32m",
        logging.INFO: "\x1b[1;36m",
        logging.WARNING: "\x1b[33m",
    }
    RESET = "\x1b[0m"

    def __init__(self, color_enabled: bool) -> None:
        super().__init__("%(asctime)s UTC | %(levelname)s | %(message)s")
        self.color_enabled = color_enabled

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        color = self.COLORS.get(record.levelno)
        if not self.color_enabled or color is None:
            return formatted
        timestamp, separator, remainder = formatted.partition(" | ")
        level, separator, message = remainder.partition(" | ")
        if not separator:
            return formatted
        return "{} | {}{}{} | {}{}{}".format(timestamp, color, level, self.RESET, color, message, self.RESET)


def setup_logger(level: int = PROGRESS_LEVEL) -> None:
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(_ColorFormatter(sys.stderr.isatty()))
        root_logger.addHandler(handler)
    root_logger.setLevel(level)
    logging.Formatter.converter = time.gmtime


class NoMatchingSubtitle(Exception):
    pass


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="napi-py", description="Download and synchronize video subtitles")
    parser.add_argument("movie_path", type=str, help="Path to a video file or a directory of videos")
    parser.add_argument(
        "--target",
        type=str,
        required=False,
        default=None,
        help="Exact output path (overrides --subdir and --suffix)",
    )
    parser.add_argument(
        "--signature",
        type=str,
        default=None,
        help="Append this text 3 seconds after the final subtitle, displayed for 5 seconds",
    )
    parser.add_argument(
        "--subdir",
        action="store_true",
        help="Save subtitles in a 'subtitles' subdirectory instead of beside each video",
    )
    parser.add_argument(
        "--suffix",
        type=str,
        default=None,
        help="Add a filename suffix before .srt (for example: --suffix pol)",
    )
    parser.add_argument(
        "--src",
        type=str,
        default=None,
        help="Use this subtitle file or a directory of subtitles instead of downloading",
    )
    parser.add_argument(
        "--lang",
        choices=("pol", "eng"),
        default="pol",
        help="Subtitle language to download/use for alignment (default: pol)",
    )
    parser.add_argument(
        "--save-extracted",
        action="store_true",
        help="Save embedded English or language-unknown text subtitle candidates as .eng.srt files",
    )
    parser.add_argument(
        "--extract",
        action="store_true",
        help="Extract embedded English or unknown subtitles (including OCR) without downloading subtitles",
    )
    parser.add_argument("--debug", action="store_true", help="Show detailed DEBUG logging")
    parser.add_argument(
        "--hash",
        type=str,
        required=False,
        default=None,
        help="Use given hash for this movie",
    )
    parser.add_argument(
        "--from-enc",
        type=str,
        required=False,
        default=None,
        help="Treat downloaded subs as this encoding instead of guessing",
    )
    parser.add_argument(
        "--catalog-url",
        type=str,
        required=False,
        default=None,
        help="Use this Napiprojekt catalog page when searching for alternative subtitles",
    )
    parser.add_argument(
        "--year",
        type=int,
        default=None,
        help="Use this year when searching Napiprojekt for a title",
    )
    catalog_group = parser.add_mutually_exclusive_group()
    catalog_group.add_argument(
        "--browser-catalog",
        dest="browser_catalog",
        action="store_true",
        help="Search Napiprojekt in your browser (the default)",
    )
    catalog_group.add_argument(
        "--no-browser-catalog",
        dest="browser_catalog",
        action="store_false",
        help="Search Napiprojekt directly instead of using the browser",
    )
    parser.set_defaults(browser_catalog=True)
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Save the downloaded subtitle without adjusting its timestamps",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Retry .processing.srt and .unverified.srt files, download missing subtitles, and skip normal .srt files",
    )
    return parser.parse_args()


def _collect_video_files(folder_path: str) -> List[str]:
    movie_paths = []
    for current_path, directories, filenames in os.walk(folder_path):
        directories.sort(key=str.casefold)
        for filename in sorted(filenames, key=str.casefold):
            if path.splitext(filename)[1].lower() in VIDEO_EXTENSIONS:
                movie_paths.append(path.join(current_path, filename))
    return movie_paths


def _validate_extracted_subtitle_target(movie_path: str, args: argparse.Namespace) -> None:
    if not getattr(args, "save_extracted", False):
        return
    extracted_path = path.normcase(
        path.abspath(get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix="eng"))
    )
    extracted_root = path.splitext(extracted_path)[0]
    output_path = path.normcase(
        path.abspath(args.target or get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix=args.suffix))
    )
    output_root, output_extension = path.splitext(output_path)
    numbered_extracted_path = (
        output_extension == ".srt"
        and output_root.startswith(extracted_root + ".")
        and output_root[len(extracted_root) + 1 :].isdigit()
    )
    if extracted_path == output_path or numbered_extracted_path:
        raise ValueError("The downloaded subtitle output would overwrite the extracted .eng.srt file")


def _subtitle_path_with_status(subtitle_path: str, status: str) -> str:
    root, extension = path.splitext(subtitle_path)
    return "{}.{}{}".format(root, status, extension)


def _video_details(movie_path: str) -> str:
    title, _, season, episode, _ = parse_video_name(movie_path)
    year = get_video_year(movie_path)
    details = "Title: {}".format(title)
    if season is not None and episode is not None:
        details += " | Episode: S{:02d}E{:02d}".format(season, episode)
    if year is not None:
        details += " | Year: {}".format(year)
    return details


def _resolve_source_subtitle(src: str, movie_path: str, language: str) -> str:
    source_path = path.abspath(src)
    if path.isfile(source_path):
        return source_path
    if not path.isdir(source_path):
        raise FileNotFoundError("Subtitle source does not exist: {}".format(source_path))

    movie_name = path.splitext(path.basename(movie_path))[0].casefold()
    language_aliases = {
        "pol": {"pol", "pl", "polish"},
        "eng": {"eng", "en", "english"},
    }[language]
    matches = []
    for current_path, directories, filenames in os.walk(source_path):
        directories.sort(key=str.casefold)
        for filename in filenames:
            extension = path.splitext(filename)[1].casefold()
            if extension not in SUBTITLE_EXTENSIONS:
                continue
            subtitle_name = path.splitext(filename)[0].casefold()
            if subtitle_name == movie_name:
                name_priority = 1
            else:
                separator = next(
                    (separator for separator in (".", "_", " ") if subtitle_name.startswith(movie_name + separator)),
                    None,
                )
                if separator is None:
                    continue
                label = subtitle_name[len(movie_name) + 1 :].split(separator, 1)[0]
                if label in language_aliases:
                    name_priority = 0
                else:
                    continue
            matches.append(
                (
                    name_priority,
                    SUBTITLE_EXTENSIONS[extension],
                    path.join(current_path, filename),
                )
            )
    if not matches:
        raise FileNotFoundError(
            "No {} subtitle matching {} was found under {}".format(language, path.basename(movie_path), source_path)
        )
    matches.sort(key=lambda item: (item[0], item[1], item[2].casefold()))
    best_priority = matches[0][:2]
    best_matches = [item[2] for item in matches if item[:2] == best_priority]
    if len(best_matches) > 1:
        raise ValueError(
            "Multiple matching subtitle files found for {}; pass one subtitle file with --src".format(
                path.basename(movie_path)
            )
        )
    return best_matches[0]


def _stage_source_subtitle(source_path: str, use_enc: Optional[str] = None) -> Tuple[str, str, str]:
    with open(source_path, "rb") as source_file:
        source_encoding, content = decode_subs(source_file.read(), use_enc=use_enc)
    target_encoding, encoded_content = encode_subs(normalize_legacy_italics(content))
    with tempfile.NamedTemporaryFile(delete=False) as temporary_file:
        temporary_file.write(encoded_content)
    return source_encoding, target_encoding, temporary_file.name


def _normalize_downloaded_subtitle(tmp_file: str, movie_path: str) -> None:
    log = logging.getLogger()
    with open(tmp_file, "r", encoding="utf-8-sig") as subtitle_file:
        downloaded_subtitles = subtitle_file.read()
    frame_rate = get_video_frame_rate(movie_path) if is_microdvd_subtitle(downloaded_subtitles) else None
    subtitle_format, converted_subtitles = convert_subtitle_to_srt(downloaded_subtitles, frame_rate)
    converted_subtitles, removed_promo_cues = remove_download_promo_cues(converted_subtitles)
    if removed_promo_cues:
        log.log(PROGRESS_LEVEL, "Removed %s promotional subtitle cues", removed_promo_cues)
    if subtitle_format != "unknown" or converted_subtitles != downloaded_subtitles:
        with open(tmp_file, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
            subtitle_file.write(converted_subtitles)
        if subtitle_format == "MicroDVD" and frame_rate is not None:
            log.log(
                PROGRESS_LEVEL,
                "Converted frame-based subtitles to SRT using the video's %.3f fps",
                frame_rate,
            )
        elif subtitle_format not in ("unknown", "SubRip/WebVTT"):
            log.log(PROGRESS_LEVEL, "Converted %s subtitles to SRT", subtitle_format)
    if subtitle_format == "unknown":
        log.warning("Downloaded subtitle format is not recognized; saving without format conversion")


def _search_catalog_candidates(
    movie_path: str,
    catalog_url: Optional[str],
    year: Optional[int],
    browser_catalog: Optional[NapiprojektBrowserCatalog],
) -> List[SubtitleCandidate]:
    log = logging.getLogger()
    try:
        if browser_catalog is not None:
            return browser_catalog.search_candidates(movie_path, year=year, catalog_url=catalog_url)
        return search_candidates(movie_path, catalog_url=catalog_url, year=year)
    except CatalogVerificationError as error:
        log.warning("Napiprojekt browser verification was not completed: %s", error)
        return []
    except CatalogError as error:
        log.warning("Napiprojekt catalog search failed: %s", error)
        if browser_catalog is None:
            return []
        try:
            return search_candidates(movie_path, catalog_url=catalog_url, year=year)
        except CatalogError as fallback_error:
            log.warning("Direct Napiprojekt catalog fallback failed: %s", fallback_error)
            return []


def _try_alternative_catalog_subtitles(
    movie_path: str,
    subtitle_path: str,
    references: List[Tuple[str, str]],
    language: str,
    ocr_concurrency: int,
    ocr_references: Optional[List[Tuple[str, str]]],
    catalog_url: Optional[str],
    year: Optional[int],
    browser_catalog: Optional[NapiprojektBrowserCatalog],
    from_enc: Optional[str],
) -> bool:
    log = logging.getLogger()
    candidates = _search_catalog_candidates(movie_path, catalog_url, year, browser_catalog)
    if not candidates:
        log.warning("%sNo alternate catalog subtitles were found", path.basename(movie_path))
        return False

    try:
        video_duration = get_video_duration(movie_path)
    except CatalogError as error:
        log.warning("%sCould not compare alternate subtitle runtimes: %s", path.basename(movie_path), error)
        return False
    ranked_candidates = rank_candidates_by_duration(candidates, video_duration)
    if not ranked_candidates:
        log.warning(
            "%sCatalog returned %s candidates, but none included a known runtime",
            path.basename(movie_path),
            len(candidates),
        )
        return False
    if not any(is_duration_similar(candidate, video_duration) for candidate in candidates):
        log.warning(
            "%sNo alternate catalog candidates matched its %s-second runtime; trying candidates from closest to farthest",
            path.basename(movie_path),
            video_duration,
        )

    with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
        current_subtitles = subtitle_file.read()
    napi_client = NapiPy()
    for candidate in ranked_candidates:
        log.log(
            PROGRESS_LEVEL,
            "%sTrying alternate catalog subtitle %s (%s downloads, %s seconds)",
            path.basename(movie_path),
            candidate.movie_hash,
            candidate.downloads if candidate.downloads is not None else "unknown",
            candidate.duration_seconds,
        )
        candidate_file = None
        try:
            _, _, candidate_file = napi_client.download_subs(candidate.movie_hash, use_enc=from_enc, lang=language)
            if candidate_file is None:
                continue
            _normalize_downloaded_subtitle(candidate_file, movie_path)
            with open(candidate_file, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
                alternate_subtitles = subtitle_file.read()
            if alternate_subtitles == current_subtitles:
                log.debug(
                    "%sAlternate candidate %s duplicates the current subtitle",
                    path.basename(movie_path),
                    candidate.movie_hash,
                )
                continue
            alignment = synchronize_subtitle_file(
                candidate_file,
                references,
                movie_path=movie_path,
                language=language,
                ocr_concurrency=ocr_concurrency,
                ocr_references=ocr_references,
            )
            if alignment is None:
                continue
            napi_client.move_subs(candidate_file, subtitle_path)
            log.log(
                PROGRESS_LEVEL,
                "%sUsing alternate catalog subtitle %s after successful alignment",
                path.basename(movie_path),
                candidate.movie_hash,
            )
            return True
        except (CatalogError, OSError, subprocess.SubprocessError, URLError, ValueError) as error:
            log.warning(
                "%sCould not use alternate catalog subtitle %s: %s",
                path.basename(movie_path),
                candidate.movie_hash,
                error,
            )
        finally:
            if candidate_file is not None and os.path.exists(candidate_file):
                os.remove(candidate_file)
    log.warning("%sNo alternate catalog subtitle aligned; keeping the initial download", path.basename(movie_path))
    return False


def main(
    movie_path: str,
    subtitles_path: Optional[str] = None,
    use_hash: Optional[str] = None,
    from_enc: Optional[str] = None,
    catalog_url: Optional[str] = None,
    browser_catalog: Optional[NapiprojektBrowserCatalog] = None,
    sync_subtitles: bool = True,
    signature: Optional[str] = None,
    subdir: bool = False,
    suffix: Optional[str] = None,
    src: Optional[str] = None,
    lang: str = "pol",
    ocr_concurrency: int = 1,
    defer_sync: bool = False,
    year: Optional[int] = None,
) -> None:
    log = logging.getLogger()
    if lang not in ("pol", "eng"):
        raise ValueError("Unsupported subtitle language: {}".format(lang))
    movie_path = path.abspath(movie_path)
    subtitles_path = path.abspath(
        subtitles_path or get_target_path_for_subtitle(movie_path, subdir=subdir, suffix=suffix)
    )
    reference_executor: Optional[ThreadPoolExecutor] = None
    reference_future: Optional[Future[List[Tuple[str, str]]]] = None
    if path.exists(movie_path):
        if use_hash and use_hash.startswith("napiprojekt:"):
            use_hash = use_hash.partition("napiprojekt:")[-1]
        try:
            napi_client = NapiPy()
            details = _video_details(movie_path)
            if src is None:
                movie_hash = use_hash or napi_client.calc_hash(movie_path)
                log.info(
                    "Downloading subs for %s (hash: %s)\n%s",
                    path.basename(movie_path),
                    movie_hash,
                    details,
                )
            else:
                source_path = _resolve_source_subtitle(src, movie_path, lang)
                log.info("Using source subtitle %s\n%s", source_path, details)

            if sync_subtitles:
                reference_executor = ThreadPoolExecutor(max_workers=1)
                reference_future = reference_executor.submit(_read_sync_references, movie_path)

            if src is None:
                src_enc, tgt_src, tmp_file = napi_client.download_subs(movie_hash, use_enc=from_enc, lang=lang)
            else:
                src_enc, tgt_src, tmp_file = _stage_source_subtitle(source_path, use_enc=from_enc)
            if src is None and tmp_file is None:
                video_duration = get_video_duration(movie_path)
                candidates = _search_catalog_candidates(movie_path, catalog_url, year, browser_catalog)
                if candidates and all(candidate.downloads is None for candidate in candidates):
                    log.warning(
                        "Napiprojekt did not expose download counts; using runtime closeness to rank candidates"
                    )
                duration_ranked_candidates = rank_candidates_by_duration(candidates, video_duration)
                if candidates and not duration_ranked_candidates:
                    log.warning(
                        "Napiprojekt returned %s catalog candidates for %s, but none included a known runtime",
                        len(candidates),
                        path.basename(movie_path),
                    )
                elif candidates and not any(is_duration_similar(candidate, video_duration) for candidate in candidates):
                    log.warning(
                        "No Napiprojekt candidates matched %s's %s-second runtime; trying candidates from closest to farthest",
                        path.basename(movie_path),
                        video_duration,
                    )
                for candidate in duration_ranked_candidates:
                    log.log(
                        PROGRESS_LEVEL,
                        "Trying catalog subtitle %s (%s downloads, %s seconds)",
                        candidate.movie_hash,
                        candidate.downloads if candidate.downloads is not None else "unknown",
                        candidate.duration_seconds,
                    )
                    src_enc, tgt_src, tmp_file = napi_client.download_subs(
                        candidate.movie_hash, use_enc=from_enc, lang=lang
                    )
                    if tmp_file is not None:
                        break
            if src_enc is not None and tmp_file is not None:
                _normalize_downloaded_subtitle(tmp_file, movie_path)
                if sync_subtitles:
                    references = reference_future.result() if reference_future is not None else []
                    references = _exclude_current_subtitle_reference(references, subtitles_path)
                    if references:
                        synchronize_subtitle_file(
                            tmp_file,
                            references,
                            movie_path=movie_path,
                            language=lang,
                            ocr_concurrency=ocr_concurrency,
                        )
                    else:
                        log.log(PROGRESS_LEVEL, "No original subtitle tracks found; skipping timestamp synchronization")
                elif not defer_sync:
                    log.log(PROGRESS_LEVEL, "Skipping timestamp synchronization (--no-sync)")
                if signature is not None and append_signature(tmp_file, signature):
                    log.log(PROGRESS_LEVEL, "Appended subtitle signature")
                subs_path = (
                    napi_client.move_subs(tmp_file, subtitles_path)
                    if subtitles_path
                    else napi_client.move_subs_to_movie(tmp_file, movie_path)
                )
                log.log(PROGRESS_LEVEL, "Saved subs ({} -> {}) in {}".format(src_enc, tgt_src, subs_path))
            else:
                log.error("No suitable subtitle was found on Napiprojekt")
                exit(EXIT_SUBS_NOT_FOUND)
        except CatalogError as e:
            log.error(e)
            exit(EXIT_CODE_FAILED)
        except Exception as e:
            traceback.print_exc()
            log.error(e)
            exit(EXIT_CODE_FAILED)
        finally:
            if reference_executor is not None:
                reference_executor.shutdown(wait=True)
    else:
        log.error("No such file: {}".format(movie_path))
        exit(EXIT_CODE_NO_SUCH_MOVIE)


def _exclude_current_subtitle_reference(references: List[Tuple[str, str]], subtitle_path: str) -> List[Tuple[str, str]]:
    excluded_path = os.path.normcase(os.path.abspath(subtitle_path))
    return [(name, text) for name, text in references if os.path.normcase(os.path.abspath(name)) != excluded_path]


def _is_english_reference(name: str) -> bool:
    words = set(name.casefold().replace("_", " ").replace("-", " ").split())
    return "english" in words or "eng" in words or "en" in words


def _read_sync_references(movie_path: str, save_extracted: bool = False, subdir: bool = False) -> List[Tuple[str, str]]:
    if save_extracted:
        references = read_reference_subtitles(movie_path, True, subdir)
    else:
        references = read_reference_subtitles(movie_path)
    english_references = [
        name for name, _ in references if name.startswith("embedded:") and _is_english_reference(name)
    ]
    if english_references:
        logging.getLogger().info("Using embedded English subtitle reference: %s", ", ".join(english_references))
        return references

    transcript = transcribe_english_reference(movie_path)
    if transcript and parse_subtitles(transcript):
        log = logging.getLogger()
        log.info("Using WhisperX-generated English transcript as a subtitle reference")
        return references + [("whisperx: English transcript", transcript)]
    return references


def _try_alass_alignment(movie_path: str, subtitle_path: str, references: List[Tuple[str, str]]) -> bool:
    transcript = next(
        (
            text
            for name, text in references
            if (name.startswith("whisperx:") or (_is_english_reference(name) and name.startswith("embedded:")))
            and parse_subtitles(text)
        ),
        None,
    )
    if transcript is None:
        return False
    executable = next(
        (tool for name in ("alass-cli", "alass", "alass.bat") if (tool := find_executable(name)) is not None),
        None,
    )
    if executable is None:
        logging.getLogger().warning("alass is unavailable; leaving the subtitle unverified")
        return False

    command = [executable]
    if os.name == "nt" and executable.casefold().endswith((".bat", ".cmd")):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", executable]
    with tempfile.TemporaryDirectory(prefix="napi-alass-") as temporary_directory:
        reference_path = path.join(temporary_directory, "reference.srt")
        output_path = path.join(temporary_directory, "aligned.srt")
        try:
            with open(reference_path, "w", encoding="utf-8-sig", newline="\n") as reference_file:
                reference_file.write(transcript)
            subprocess.run(
                command + [reference_path, subtitle_path, output_path],
                check=True,
                capture_output=True,
                text=True,
            )
            with open(output_path, "r", encoding="utf-8-sig") as aligned_file:
                aligned_subtitle = aligned_file.read()
            if not parse_subtitles(aligned_subtitle):
                raise ValueError("alass did not produce a recognizable SRT")
            os.replace(output_path, subtitle_path)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            detail = (
                error.stderr.strip()
                if isinstance(error, subprocess.CalledProcessError) and error.stderr
                else str(error)
            )
            logging.getLogger().warning("alass could not align subtitle timings: %s", detail)
            return False

    logging.getLogger().warning("alass adjusted timings, but subtitle content could not be verified")
    return True


def _process_existing_subtitle(
    movie_path: str,
    subtitle_path: str,
    no_sync: bool,
    signature: Optional[str],
    language: str,
    ocr_concurrency: int,
    references: Optional[List[Tuple[str, str]]] = None,
    announce: bool = True,
    existing_subtitle: bool = True,
    ocr_references: Optional[List[Tuple[str, str]]] = None,
    defer_signature_on_alignment_failure: bool = False,
) -> _SubtitleProcessResult:
    log = logging.getLogger()
    alignment_failed = False
    alignment_succeeded = False
    try:
        if no_sync:
            if signature is not None and announce:
                log.info(
                    "Processing existing subtitles for %s\n%s",
                    path.basename(movie_path),
                    _video_details(movie_path),
                )
            log.log(
                PROGRESS_LEVEL,
                "Skipping synchronization for existing subtitle (--no-sync): %s",
                movie_path,
            )
        else:
            if announce:
                log.info(
                    "Processing existing subtitles for %s\n%s",
                    path.basename(movie_path),
                    _video_details(movie_path),
                )
            progress_message = (
                "Rechecking synchronization for existing subtitle: %s"
                if existing_subtitle
                else "Synchronizing downloaded subtitle: %s"
            )
            log.log(PROGRESS_LEVEL, progress_message, movie_path)
            if references is None:
                references = read_reference_subtitles(movie_path)
            references = _exclude_current_subtitle_reference(references, subtitle_path)
            if references:
                alignment = synchronize_subtitle_file(
                    subtitle_path,
                    references,
                    movie_path=movie_path,
                    language=language,
                    ocr_concurrency=ocr_concurrency,
                    ocr_references=ocr_references,
                )
                alignment_failed = alignment is None
                alignment_succeeded = alignment is not None
            else:
                message = (
                    "No original subtitle tracks found; leaving existing subtitle unchanged"
                    if existing_subtitle
                    else "No original subtitle tracks found; skipping timestamp synchronization"
                )
                log.log(PROGRESS_LEVEL, message)
        if (
            signature is not None
            and not (alignment_failed and defer_signature_on_alignment_failure)
            and append_signature(subtitle_path, signature)
        ):
            log.log(PROGRESS_LEVEL, "Appended subtitle signature")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        log.error("Could not update existing subtitle for %s: %s", movie_path, error)
        return _SubtitleProcessResult(EXIT_CODE_FAILED)
    return _SubtitleProcessResult(EXIT_CODE_OK, alignment_failed, alignment_succeeded)


@dataclass
class _SubtitleProcessResult:
    exit_code: int
    alignment_failed: bool = False
    alignment_succeeded: bool = False


@dataclass
class _BatchPipelineJob:
    movie_path: str
    subtitle_path: str
    existing_subtitle_path: Optional[str]
    final_subtitle_path: str
    download_code: Optional[int] = None
    references: Optional[List[Tuple[str, str]]] = None
    ocr_references: Optional[List[Tuple[str, str]]] = None
    ocr_tracks: Optional[OcrTrackBatch] = None
    ocr_required: bool = False
    ocr_extraction_scheduled: bool = False
    reference_failed: bool = False
    sync_scheduled: bool = False
    alignment_succeeded: bool = False
    finalized: bool = False
    retry_intermediate: bool = False
    alass_applied: bool = False


def _wait_for_batch_completion(
    active: Dict[Future, Tuple[_BatchPipelineJob, str]], executors: Tuple[Executor, ...]
) -> Tuple[Set[Future], Set[Future]]:
    try:
        return wait(active, return_when=FIRST_COMPLETED)
    except KeyboardInterrupt:
        logging.getLogger().warning("Ctrl+C received; cancelling queued subtitle jobs")
        for future in active:
            future.cancel()
        for executor in executors:
            executor.shutdown(wait=False, cancel_futures=True)
        raise


def _finalize_downloaded_subtitle(job: _BatchPipelineJob) -> bool:
    verified = job.alignment_succeeded
    destination = (
        job.final_subtitle_path if verified else _subtitle_path_with_status(job.final_subtitle_path, "unverified")
    )
    try:
        if os.path.normcase(os.path.abspath(job.subtitle_path)) != os.path.normcase(os.path.abspath(destination)):
            os.replace(job.subtitle_path, destination)
    except OSError as error:
        logging.getLogger().error("Could not finalize subtitle %s: %s", job.subtitle_path, error)
        return False
    if verified:
        logging.getLogger().log(PROGRESS_LEVEL, "Saved synchronized subtitle in %s", destination)
    elif job.alass_applied:
        logging.getLogger().warning(
            "alass adjusted timings but could not verify subtitle content; saved in %s",
            destination,
        )
    else:
        logging.getLogger().warning("Subtitle was not verified as synchronized; saved in %s", destination)
    return True


def _download_batch_movie(
    movie_path: str,
    args: argparse.Namespace,
    browser_catalog: Optional[NapiprojektBrowserCatalog],
) -> int:
    try:
        main(
            movie_path,
            subtitles_path=args.target,
            use_hash=args.hash,
            from_enc=args.from_enc,
            catalog_url=args.catalog_url,
            year=getattr(args, "year", None),
            browser_catalog=browser_catalog,
            sync_subtitles=False,
            signature=args.signature if args.no_sync else None,
            subdir=args.subdir,
            suffix=args.suffix,
            src=args.src,
            lang=args.lang,
            defer_sync=not args.no_sync,
        )
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else EXIT_CODE_FAILED
        if code != EXIT_CODE_OK:
            logging.getLogger().error("Subtitle processing failed for %s (exit code %s)", movie_path, code)
        return code
    return EXIT_CODE_OK


def _process_batch_pipeline(
    video_jobs: List[Tuple[str, Optional[str]]],
    args: argparse.Namespace,
    browser_catalog: Optional[NapiprojektBrowserCatalog],
    summary: Optional[List[Tuple[str, str]]] = None,
) -> int:
    log = logging.getLogger()
    download_count = sum(existing_subtitle_path is None for _, existing_subtitle_path in video_jobs)
    download_workers = max(1, min(MAX_PARALLEL_DOWNLOADS, download_count))
    exit_code = EXIT_CODE_OK
    jobs: List[_BatchPipelineJob] = []
    active: Dict[Future, Tuple[_BatchPipelineJob, str]] = {}
    synchronization_workers = min(MAX_PARALLEL_SYNCHRONIZATION_JOBS, max(1, len(video_jobs)))
    synchronization_executor: Executor
    if synchronization_workers > 1 and not args.no_sync and args.target is None:
        synchronization_executor = ProcessPoolExecutor(
            max_workers=synchronization_workers,
            initializer=setup_logger,
            initargs=(PROGRESS_LEVEL,),
        )
    else:
        synchronization_executor = ThreadPoolExecutor(max_workers=synchronization_workers)

    with ThreadPoolExecutor(max_workers=1) as extraction_executor:
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_OCR_JOBS) as ocr_executor:
            with ThreadPoolExecutor(max_workers=1) as ocr_extraction_executor:
                with ThreadPoolExecutor(max_workers=download_workers) as download_executor:
                    with synchronization_executor:
                        for movie_path, existing_subtitle_path in video_jobs:
                            final_subtitle_path = (
                                path.abspath(args.target)
                                if args.target
                                else get_target_path_for_subtitle(
                                    movie_path,
                                    subdir=args.subdir,
                                    suffix=args.suffix,
                                )
                            )
                            if getattr(args, "update", False) and existing_subtitle_path is not None:
                                subtitle_path = existing_subtitle_path
                            elif existing_subtitle_path is not None:
                                subtitle_path = final_subtitle_path
                            else:
                                subtitle_path = _subtitle_path_with_status(final_subtitle_path, "processing")
                            job = _BatchPipelineJob(
                                movie_path,
                                subtitle_path,
                                existing_subtitle_path,
                                final_subtitle_path,
                                retry_intermediate=bool(getattr(args, "update", False) and existing_subtitle_path),
                            )
                            jobs.append(job)

                            if existing_subtitle_path is None:
                                download_args = argparse.Namespace(**vars(args))
                                download_args.target = subtitle_path
                                download_future = download_executor.submit(
                                    _download_batch_movie,
                                    movie_path,
                                    download_args,
                                    browser_catalog,
                                )
                                active[download_future] = (job, "download")
                            else:
                                job.download_code = EXIT_CODE_OK

                            save_extracted = getattr(args, "save_extracted", False)
                            if not args.no_sync or save_extracted:
                                if save_extracted:
                                    reference_future = extraction_executor.submit(
                                        _read_sync_references if not args.no_sync else read_reference_subtitles,
                                        movie_path,
                                        True,
                                        args.subdir,
                                    )
                                elif not args.no_sync:
                                    reference_future = extraction_executor.submit(_read_sync_references, movie_path)
                                else:
                                    reference_future = extraction_executor.submit(read_reference_subtitles, movie_path)
                                active[reference_future] = (job, "references")
                            if args.no_sync and existing_subtitle_path is not None:
                                job.sync_scheduled = True
                                sync_future = synchronization_executor.submit(
                                    _process_existing_subtitle,
                                    movie_path,
                                    subtitle_path,
                                    no_sync=True,
                                    signature=args.signature,
                                    language=args.lang,
                                    ocr_concurrency=1,
                                )
                                active[sync_future] = (job, "synchronize")

                        while active:
                            completed, _ = _wait_for_batch_completion(
                                active,
                                (
                                    extraction_executor,
                                    ocr_executor,
                                    ocr_extraction_executor,
                                    download_executor,
                                    synchronization_executor,
                                ),
                            )
                            for future in completed:
                                job, stage = active.pop(future)
                                try:
                                    if stage == "download":
                                        job.download_code = future.result()
                                        exit_code = max(exit_code, job.download_code)
                                    elif stage == "references":
                                        job.references = _exclude_current_subtitle_reference(
                                            future.result(), job.final_subtitle_path
                                        )
                                        job.ocr_required = not args.no_sync and any(
                                            "image subtitle start times" in name for name, _ in job.references
                                        )
                                        if not job.ocr_required:
                                            job.ocr_references = []
                                    elif stage == "ocr_extract":
                                        job.ocr_tracks = future.result()
                                        if job.ocr_tracks is None:
                                            job.ocr_references = []
                                        else:
                                            ocr_future = ocr_executor.submit(
                                                read_ocr_references,
                                                job.movie_path,
                                                MAX_PARALLEL_OCR_JOBS,
                                                job.ocr_tracks,
                                            )
                                            active[ocr_future] = (job, "ocr")
                                    elif stage == "ocr":
                                        job.ocr_references = future.result()
                                        if job.ocr_tracks is not None:
                                            job.ocr_tracks.cleanup()
                                            job.ocr_tracks = None
                                    elif stage == "synchronize":
                                        result = future.result()
                                        exit_code = max(exit_code, result.exit_code)
                                        job.alignment_succeeded = (
                                            result.exit_code == EXIT_CODE_OK and result.alignment_succeeded
                                        )
                                        if (
                                            result.alignment_failed
                                            and (job.existing_subtitle_path is None or job.retry_intermediate)
                                            and args.src is None
                                        ):
                                            job.alignment_succeeded = _try_alternative_catalog_subtitles(
                                                job.movie_path,
                                                job.subtitle_path,
                                                job.references or [],
                                                args.lang,
                                                1,
                                                job.ocr_references,
                                                args.catalog_url,
                                                getattr(args, "year", None),
                                                browser_catalog,
                                                args.from_enc,
                                            )
                                            if args.signature and append_signature(job.subtitle_path, args.signature):
                                                log.log(PROGRESS_LEVEL, "Appended subtitle signature")
                                        if (
                                            result.alignment_failed
                                            and not job.alignment_succeeded
                                            and (job.existing_subtitle_path is None or job.retry_intermediate)
                                            and args.src is None
                                        ):
                                            job.alass_applied = _try_alass_alignment(
                                                job.movie_path,
                                                job.subtitle_path,
                                                job.references or [],
                                            )
                                except Exception as error:
                                    if stage in ("ocr", "ocr_extract"):
                                        if job.ocr_tracks is not None:
                                            job.ocr_tracks.cleanup()
                                            job.ocr_tracks = None
                                        log.warning(
                                            "OCR pipeline failed for %s; synchronizing without OCR: %s",
                                            job.movie_path,
                                            error,
                                        )
                                        job.ocr_references = []
                                    else:
                                        log.error("Subtitle %s failed for %s: %s", stage, job.movie_path, error)
                                        exit_code = max(exit_code, EXIT_CODE_FAILED)
                                        if stage == "download":
                                            job.download_code = EXIT_CODE_FAILED
                                        elif stage == "references":
                                            job.reference_failed = True
                                        elif stage == "synchronize":
                                            job.alignment_succeeded = False

                            active_ocr_jobs = sum(stage in ("ocr_extract", "ocr") for _, stage in active.values())
                            ocr_extraction_active = any(stage == "ocr_extract" for _, stage in active.values())
                            if active_ocr_jobs < MAX_OCR_PIPELINE_JOBS and not ocr_extraction_active:
                                for job in jobs:
                                    if (
                                        job.ocr_required
                                        and not job.ocr_extraction_scheduled
                                        and job.download_code in (None, EXIT_CODE_OK)
                                        and job.references is not None
                                        and not job.reference_failed
                                    ):
                                        job.ocr_extraction_scheduled = True
                                        ocr_extract_future = ocr_extraction_executor.submit(
                                            extract_ocr_tracks,
                                            job.movie_path,
                                        )
                                        active[ocr_extract_future] = (job, "ocr_extract")
                                        break

                            for job in jobs:
                                if job.sync_scheduled or job.download_code is None:
                                    continue
                                if (
                                    not args.no_sync
                                    and (job.references is None or job.ocr_references is None)
                                    and not job.reference_failed
                                ):
                                    continue
                                job.sync_scheduled = True
                                if job.download_code != EXIT_CODE_OK or job.reference_failed or args.no_sync:
                                    continue
                                sync_future = synchronization_executor.submit(
                                    _process_existing_subtitle,
                                    job.movie_path,
                                    job.subtitle_path,
                                    no_sync=False,
                                    signature=args.signature,
                                    language=args.lang,
                                    ocr_concurrency=1,
                                    references=job.references,
                                    announce=job.existing_subtitle_path is not None and not job.retry_intermediate,
                                    existing_subtitle=job.existing_subtitle_path is not None
                                    and not job.retry_intermediate,
                                    ocr_references=job.ocr_references,
                                    defer_signature_on_alignment_failure=(
                                        job.existing_subtitle_path is None and args.src is None
                                    ),
                                )
                                active[sync_future] = (job, "synchronize")

                            for job in jobs:
                                if (
                                    (job.existing_subtitle_path is not None and not job.retry_intermediate)
                                    or job.finalized
                                    or job.download_code != EXIT_CODE_OK
                                    or not job.sync_scheduled
                                    or any(
                                        active_job is job and stage == "synchronize"
                                        for active_job, stage in active.values()
                                    )
                                ):
                                    continue
                                if not _finalize_downloaded_subtitle(job):
                                    exit_code = max(exit_code, EXIT_CODE_FAILED)
                                job.finalized = True

    if summary is not None:
        for job in jobs:
            if job.retry_intermediate or job.existing_subtitle_path is None:
                if job.download_code != EXIT_CODE_OK:
                    summary.append(("FAILED", job.movie_path))
                elif job.alignment_succeeded:
                    summary.append(("VERIFIED", job.final_subtitle_path))
                elif job.alass_applied:
                    summary.append(
                        (
                            "UNVERIFIED (alass timing only)",
                            _subtitle_path_with_status(job.final_subtitle_path, "unverified"),
                        )
                    )
                else:
                    summary.append(("UNVERIFIED", _subtitle_path_with_status(job.final_subtitle_path, "unverified")))
            elif job.alignment_succeeded:
                summary.append(("VERIFIED", job.existing_subtitle_path))
            else:
                summary.append(("EXISTING", job.existing_subtitle_path))

    return exit_code


def _log_run_summary(summary: List[Tuple[str, str]]) -> None:
    log = logging.getLogger()
    counts: Dict[str, int] = {}
    for status, _ in summary:
        counts[status] = counts.get(status, 0) + 1
    totals = ", ".join("{} {}".format(count, status.casefold()) for status, count in sorted(counts.items()))
    log.info("Run summary: %s", totals or "no files processed")
    for status, file_path in summary:
        log.info("%s: %s", status, file_path)


def cli_main():
    log = logging.getLogger()
    try:
        args = _parse_args()
        setup_logger(logging.DEBUG if args.debug else PROGRESS_LEVEL)
        if getattr(args, "extract", False):
            if args.target or args.hash or args.catalog_url or args.src is not None:
                raise ValueError("--target, --hash, --catalog-url, and --src cannot be used with --extract")
            if path.isdir(args.movie_path):
                movie_paths = _collect_video_files(path.abspath(args.movie_path))
                if not movie_paths:
                    log.error("No supported video files found in {}".format(args.movie_path))
                    exit(EXIT_CODE_NO_SUCH_MOVIE)
            else:
                movie_path = path.abspath(args.movie_path)
                if not path.isfile(movie_path):
                    log.error("No such file: {}".format(movie_path))
                    exit(EXIT_CODE_NO_SUCH_MOVIE)
                movie_paths = [movie_path]
            for movie_path in movie_paths:
                extract_embedded_subtitles(movie_path, subdir=args.subdir, suffix=args.suffix)
            exit(EXIT_CODE_OK)
        if path.isdir(args.movie_path):
            if args.target or args.hash:
                raise ValueError("--target and --hash are only supported for a single video file")
            if args.src is not None and not path.isdir(args.src):
                raise ValueError("--src must be a subtitle directory when processing a video directory")
            if getattr(args, "update", False) and (args.no_sync or args.src is not None):
                raise ValueError("--update cannot be used with --no-sync or --src")
            movie_paths = _collect_video_files(path.abspath(args.movie_path))
            if not movie_paths:
                log.error("No supported video files found in {}".format(args.movie_path))
                exit(EXIT_CODE_NO_SUCH_MOVIE)
            video_jobs: List[Tuple[str, Optional[str]]] = []
            pending_paths = []
            summary: List[Tuple[str, str]] = []
            for movie_path in movie_paths:
                _validate_extracted_subtitle_target(movie_path, args)
                subtitle_path = get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix=args.suffix)
                if getattr(args, "update", False):
                    if path.exists(subtitle_path):
                        summary.append(("SKIPPED", "{} (existing subtitle)".format(movie_path)))
                        continue
                    processing_path = _subtitle_path_with_status(subtitle_path, "processing")
                    unverified_path = _subtitle_path_with_status(subtitle_path, "unverified")
                    retry_path = next(
                        (candidate for candidate in (processing_path, unverified_path) if path.exists(candidate)), None
                    )
                    if retry_path is None:
                        video_jobs.append((movie_path, None))
                        pending_paths.append(movie_path)
                        continue
                    video_jobs.append((movie_path, retry_path))
                    pending_paths.append(movie_path)
                    continue
                existing_subtitle_path = subtitle_path if path.exists(subtitle_path) and args.src is None else None
                video_jobs.append((movie_path, existing_subtitle_path))
                if existing_subtitle_path is None:
                    pending_paths.append(movie_path)

            browser_context = (
                NapiprojektBrowserCatalog()
                if pending_paths and args.src is None and args.browser_catalog is not False
                else nullcontext(None)
            )
            exit_code = EXIT_CODE_OK
            with browser_context as browser_catalog:
                exit_code = _process_batch_pipeline(video_jobs, args, browser_catalog, summary=summary)
            if not pending_paths:
                log.log(PROGRESS_LEVEL, "No videos need subtitles")
            _log_run_summary(summary)
            exit(exit_code)

        if args.src is not None and (args.hash or args.catalog_url):
            raise ValueError("--hash and --catalog-url cannot be used with --src")
        if getattr(args, "update", False) and (args.no_sync or args.src is not None):
            raise ValueError("--update cannot be used with --no-sync or --src")
        movie_path = path.abspath(args.movie_path)
        _validate_extracted_subtitle_target(movie_path, args)
        subtitle_path = path.abspath(
            args.target or get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix=args.suffix)
        )
        summary = []
        if getattr(args, "update", False):
            if path.exists(subtitle_path):
                summary.append(("SKIPPED", "{} (existing subtitle)".format(movie_path)))
                video_jobs = []
            else:
                processing_path = _subtitle_path_with_status(subtitle_path, "processing")
                unverified_path = _subtitle_path_with_status(subtitle_path, "unverified")
                retry_path = next(
                    (candidate for candidate in (processing_path, unverified_path) if path.exists(candidate)), None
                )
                video_jobs = [(movie_path, retry_path)]
        else:
            existing_subtitle_path = subtitle_path if path.exists(subtitle_path) and args.src is None else None
            video_jobs = [(movie_path, existing_subtitle_path)]
        use_browser_catalog = (
            any(existing_subtitle_path is None for _, existing_subtitle_path in video_jobs)
            and args.src is None
            and args.browser_catalog
        )
        browser_context = NapiprojektBrowserCatalog() if use_browser_catalog else nullcontext(None)
        with browser_context as browser_catalog:
            exit_code = _process_batch_pipeline(video_jobs, args, browser_catalog, summary=summary)
        _log_run_summary(summary)
        exit(exit_code)
    except KeyboardInterrupt:
        exit(130)
    except Exception as e:
        log.error("Parameters error: {}".format(e))
        exit(EXIT_CODE_WRONG_ARGS)
    exit(EXIT_CODE_OK)
