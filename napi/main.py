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
from typing import Callable, Dict, List, Optional, Set, Tuple
from urllib.error import URLError

from napi import NapiPy
from napi.asr_support import (
    ASR_DEFAULT_ENGINE,
    ASR_DEFAULT_MODEL,
    ASR_ENGINES,
    ASR_MODELS,
    ASR_SAMPLING_PHASES,
    asr_video_concurrency,
    available_system_memory_gib,
    asr_reference_name,
    asr_subtitle_suffix,
    cached_asr_reference,
    merge_transcripts,
    transcribe_english_reference,
)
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
from napi.store_subs import get_target_path_for_subtitle, store_subtitles
from napi.subtitle_format import (
    convert_subtitle_to_srt,
    is_microdvd_subtitle,
    normalize_legacy_italics,
    remove_download_promo_cues,
)
from napi.subprocess_utils import (
    cancel_active_subprocesses,
    check_cancellation_requested,
    reset_subprocess_cancellation,
    run_interruptible,
    terminate_process_tree,
)
from napi.subtitle_sync import (
    OcrTrackBatch,
    append_signature,
    extract_embedded_subtitle_for_language,
    extract_embedded_subtitles,
    extract_ocr_tracks,
    read_ocr_references,
    read_reference_subtitles,
    normalize_subtitle_file_durations,
    normalize_subtitle_file_durations,
    parse_subtitles,
    save_extracted_subtitle,
    synchronize_subtitle_file,
)

EXIT_CODE_OK = 0
EXIT_CODE_WRONG_ARGS = 1
EXIT_CODE_NO_SUCH_MOVIE = 2
EXIT_SUBS_NOT_FOUND = 4
EXIT_CODE_FAILED = 5
MAX_PARALLEL_DOWNLOADS = 2
MAX_PARALLEL_OCR_JOBS = 2
MAX_PARALLEL_SYNCHRONIZATION_JOBS = 16
MAX_PARALLEL_ASR_JOBS = 4
MAX_OCR_PIPELINE_JOBS = MAX_PARALLEL_OCR_JOBS + 1
BATCH_WAIT_HEARTBEAT_SECONDS = 60
ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS = 600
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
        help="Prefer embedded subtitles in this language, then download/use it for alignment (default: pol)",
    )
    parser.add_argument(
        "--save-extracted",
        action="store_true",
        help="Save embedded English/unknown tracks and model-tagged ASR transcripts as .srt files",
    )
    parser.add_argument(
        "--save-asr-audio",
        action="store_true",
        help="Force ASR sampling and save each exact 16 kHz mono clip next to its video",
    )
    parser.add_argument(
        "--asr",
        "--asr-engine",
        dest="asr_engine",
        choices=ASR_ENGINES,
        default=ASR_DEFAULT_ENGINE,
        help="Speech recognition backend (default: {})".format(ASR_DEFAULT_ENGINE),
    )
    parser.add_argument(
        "--asr-model",
        choices=ASR_MODELS,
        default=ASR_DEFAULT_MODEL,
        help="Speech recognition model (default: {})".format(ASR_DEFAULT_MODEL),
    )
    parser.add_argument(
        "--asr-samples",
        type=_parse_asr_samples,
        default=None,
        metavar="PERCENT",
        help="Sample this percentage of the audio (1-100), prioritizing subtitle times; default is adaptive",
    )
    parser.add_argument(
        "--whisperx-model",
        choices=ASR_MODELS,
        default=None,
        help=argparse.SUPPRESS,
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
        "--fix-durations",
        type=_parse_alass_option,
        default=True,
        metavar="{0,1}",
        help="Adjust cue durations to text length and prevent sequential overlaps (default: 1; ignored with --no-sync)",
    )
    parser.add_argument(
        "--alass",
        type=_parse_alass_option,
        default=False,
        metavar="{0,1}",
        help="Align the downloaded subtitle against its English reference (default: 0; use 1 to enable)",
    )
    parser.add_argument(
        "--alass-asr",
        type=_parse_alass_option,
        default=True,
        metavar="{0,1}",
        help="Align the ASR-generated English reference against movie audio (default: 1; use 0 to disable)",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Generate all 24 ASR/Alass combinations regardless of selected engine, model, or Alass settings",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="Retry .processing.srt and .unverified.srt files, download missing subtitles, and skip normal .srt files",
    )
    args = parser.parse_args()
    if args.whisperx_model is not None:
        args.asr_engine = "whisperx"
        args.asr_model = args.whisperx_model
    return args


def _parse_asr_samples(value: str) -> int:
    try:
        percentage = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("ASR sample percentage must be an integer from 1 to 100") from error
    if not 1 <= percentage <= 100:
        raise argparse.ArgumentTypeError("ASR sample percentage must be from 1 to 100")
    return percentage


def _parse_alass_option(value: str) -> bool:
    if value == "1":
        return True
    if value == "0":
        return False
    raise argparse.ArgumentTypeError("Alass option must be 1 (enabled) or 0 (disabled)")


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
    suffix = getattr(args, "suffix", None)
    extracted_suffixes = ("eng",) + tuple(
        asr_subtitle_suffix(engine, model) for engine in ASR_ENGINES for model in ASR_MODELS
    )
    extracted_paths = [
        path.normcase(
            path.abspath(
                get_target_path_for_subtitle(
                    movie_path,
                    subdir=args.subdir,
                    suffix=_suffix_with_label(suffix, extracted_suffix),
                )
            )
        )
        for extracted_suffix in extracted_suffixes
    ]
    output_path = path.normcase(
        path.abspath(args.target or get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix=args.suffix))
    )
    output_root, output_extension = path.splitext(output_path)
    for extracted_path in extracted_paths:
        extracted_root = path.splitext(extracted_path)[0]
        numbered_extracted_path = (
            output_extension == ".srt"
            and output_root.startswith(extracted_root + ".")
            and output_root[len(extracted_root) + 1 :].isdigit()
        )
        if extracted_path == output_path or numbered_extracted_path:
            raise ValueError("The downloaded subtitle output would overwrite the extracted subtitle file")


def _suffix_with_label(suffix: Optional[str], label: str) -> str:
    if suffix is None:
        return label
    return "{}.{}".format(suffix.strip("."), label)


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


def _video_label(movie_path: str) -> str:
    title, _, season, episode, _ = parse_video_name(movie_path)
    year = get_video_year(movie_path)
    if season is not None and episode is not None:
        return "{} S{:02d}E{:02d}".format(title, season, episode).strip()
    if year is not None:
        return "{} ({})".format(title, year).strip()
    return title or path.splitext(path.basename(movie_path))[0]


def _batch_video_prefix(position: int, total: int, movie_path: str) -> str:
    return "[{}/{}] {}".format(position, total, _video_label(movie_path))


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
        log.warning(
            "%s | Downloaded subtitle format is not recognized; saving without format conversion",
            _video_label(movie_path),
        )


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
    save_extracted: bool = False,
    subdir: bool = False,
    asr_engine: str = ASR_DEFAULT_ENGINE,
    asr_model: str = ASR_DEFAULT_MODEL,
    save_asr_audio: bool = False,
    asr_samples: Optional[int] = None,
    refine_asr: bool = True,
    suffix: Optional[str] = None,
    alignment_source: Optional[List[str]] = None,
) -> bool:
    log = logging.getLogger()
    candidates = _search_catalog_candidates(movie_path, catalog_url, year, browser_catalog)
    if not candidates:
        log.warning("%s | No alternate catalog subtitles were found", _video_label(movie_path))
        return False

    try:
        video_duration = get_video_duration(movie_path)
    except CatalogError as error:
        log.warning("%s | Could not compare alternate subtitle runtimes: %s", _video_label(movie_path), error)
        return False
    ranked_candidates = rank_candidates_by_duration(candidates, video_duration)
    if not ranked_candidates:
        log.warning(
            "%s | Catalog returned %s candidates, but none included a known runtime",
            _video_label(movie_path),
            len(candidates),
        )
        return False
    if not any(is_duration_similar(candidate, video_duration) for candidate in candidates):
        log.warning(
            "%s | No alternate catalog candidates matched its %s-second runtime; "
            "trying candidates from closest to farthest",
            _video_label(movie_path),
            video_duration,
        )

    with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
        current_subtitles = subtitle_file.read()
    napi_client = NapiPy()
    for candidate in ranked_candidates:
        log.log(
            PROGRESS_LEVEL,
            "%s | Trying alternate catalog subtitle %s (%s downloads, %s seconds)",
            _video_label(movie_path),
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
                    "%s | Alternate candidate %s duplicates the current subtitle",
                    _video_label(movie_path),
                    candidate.movie_hash,
                )
                continue
            candidate_alignment_sources: List[str] = []
            alignment = _synchronize_subtitle_with_asr(
                candidate_file,
                references,
                movie_path,
                language,
                ocr_concurrency=ocr_concurrency,
                ocr_references=ocr_references,
                save_extracted=save_extracted,
                subdir=subdir,
                asr_engine=asr_engine,
                asr_model=asr_model,
                save_asr_audio=save_asr_audio,
                asr_samples=asr_samples,
                refine_asr=refine_asr,
                alignment_source=candidate_alignment_sources,
                allow_asr_sampling=False,
                suffix=suffix,
            )
            if alignment is None:
                continue
            if alignment_source is not None:
                alignment_source.extend(candidate_alignment_sources)
            napi_client.move_subs(candidate_file, subtitle_path)
            log.log(
                PROGRESS_LEVEL,
                "%s | Using alternate catalog subtitle %s after successful alignment",
                _video_label(movie_path),
                candidate.movie_hash,
            )
            return True
        except (CatalogError, OSError, subprocess.SubprocessError, URLError, ValueError) as error:
            log.warning(
                "%s | Could not use alternate catalog subtitle %s: %s",
                _video_label(movie_path),
                candidate.movie_hash,
                error,
            )
        finally:
            if candidate_file is not None and os.path.exists(candidate_file):
                os.remove(candidate_file)
    log.warning(
        "%s | No alternate catalog subtitle aligned; keeping the initial download",
        _video_label(movie_path),
    )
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
    asr_engine: str = ASR_DEFAULT_ENGINE,
    asr_model: str = ASR_DEFAULT_MODEL,
    save_asr_audio: bool = False,
    asr_samples: Optional[int] = None,
    refine_asr: bool = True,
    announce: bool = True,
    fix_durations: bool = True,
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
                if announce:
                    logging.getLogger().info(
                        "Downloading subs for %s (hash: %s)\n%s",
                        _video_label(movie_path),
                        movie_hash,
                        details,
                    )
            else:
                source_path = _resolve_source_subtitle(src, movie_path, lang)
                if announce:
                    log.info("Using source subtitle %s for %s\n%s", source_path, _video_label(movie_path), details)

            if sync_subtitles:
                reference_executor = ThreadPoolExecutor(max_workers=1)
                reference_future = reference_executor.submit(
                    _read_sync_references,
                    movie_path,
                    False,
                    False,
                )

            if src is None:
                src_enc, tgt_src, tmp_file = napi_client.download_subs(movie_hash, use_enc=from_enc, lang=lang)
            else:
                src_enc, tgt_src, tmp_file = _stage_source_subtitle(source_path, use_enc=from_enc)
            if src is None and tmp_file is None:
                check_cancellation_requested()
                video_duration = get_video_duration(movie_path)
                candidates = _search_catalog_candidates(movie_path, catalog_url, year, browser_catalog)
                check_cancellation_requested()
                if candidates and all(candidate.downloads is None for candidate in candidates):
                    log.warning(
                        "Napiprojekt did not expose download counts; using runtime closeness to rank candidates"
                    )
                duration_ranked_candidates = rank_candidates_by_duration(candidates, video_duration)
                if candidates and not duration_ranked_candidates:
                    log.warning(
                        "Napiprojekt returned %s catalog candidates for %s, but none included a known runtime",
                        len(candidates),
                        _video_label(movie_path),
                    )
                elif candidates and not any(is_duration_similar(candidate, video_duration) for candidate in candidates):
                    log.warning(
                        "No Napiprojekt candidates matched %s's %s-second runtime; trying candidates from closest to farthest",
                        _video_label(movie_path),
                        video_duration,
                    )
                for candidate in duration_ranked_candidates:
                    check_cancellation_requested()
                    log.log(
                        PROGRESS_LEVEL,
                        "%s | Trying catalog subtitle %s (%s downloads, %s seconds)",
                        _video_label(movie_path),
                        candidate.movie_hash,
                        candidate.downloads if candidate.downloads is not None else "unknown",
                        candidate.duration_seconds,
                    )
                    src_enc, tgt_src, tmp_file = napi_client.download_subs(
                        candidate.movie_hash, use_enc=from_enc, lang=lang
                    )
                    check_cancellation_requested()
                    if tmp_file is not None:
                        break
            if src_enc is not None and tmp_file is not None:
                check_cancellation_requested()
                _normalize_downloaded_subtitle(tmp_file, movie_path)
                if sync_subtitles:
                    references = reference_future.result() if reference_future is not None else []
                    references = _exclude_current_subtitle_reference(references, subtitles_path)
                    _synchronize_subtitle_with_asr(
                        tmp_file,
                        references,
                        movie_path,
                        lang,
                        ocr_concurrency=ocr_concurrency,
                        asr_engine=asr_engine,
                        asr_model=asr_model,
                        save_asr_audio=save_asr_audio,
                        asr_samples=asr_samples,
                        refine_asr=refine_asr,
                        suffix=suffix,
                    )
                    if fix_durations:
                        _normalize_downloaded_subtitle_durations(movie_path, tmp_file)
                elif not defer_sync:
                    log.log(PROGRESS_LEVEL, "Skipping timestamp synchronization (--no-sync)")
                if signature is not None and append_signature(tmp_file, signature):
                    log.log(PROGRESS_LEVEL, "Appended subtitle signature")
                check_cancellation_requested()
                subs_path = (
                    napi_client.move_subs(tmp_file, subtitles_path)
                    if subtitles_path
                    else napi_client.move_subs_to_movie(tmp_file, movie_path)
                )
                log.log(PROGRESS_LEVEL, "Saved subs ({} -> {}) in {}".format(src_enc, tgt_src, subs_path))
            else:
                log.error("%s | No suitable subtitle was found on Napiprojekt", _video_label(movie_path))
                exit(EXIT_SUBS_NOT_FOUND)
        except CatalogError as e:
            log.error("%s | %s", _video_label(movie_path), e)
            exit(EXIT_CODE_FAILED)
        except Exception as e:
            traceback.print_exc()
            log.error("%s | %s", _video_label(movie_path), e)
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


def _generate_asr_transcript(
    movie_path: str,
    engine: str,
    model: str,
    phase: str,
    subtitle_hints: Optional[List[Tuple[float, int]]] = None,
    save_asr_audio: bool = False,
    sample_percentage: int = 100,
    refine_asr: bool = False,
    progress_position: Optional[int] = None,
    asr_concurrency: int = 1,
) -> Optional[str]:
    concurrency_options = {"video_concurrency": asr_concurrency} if asr_concurrency > 1 else {}
    transcript = transcribe_english_reference(
        movie_path,
        engine=engine,
        model=model,
        phase=phase,
        subtitle_hints=subtitle_hints,
        save_audio=save_asr_audio,
        sample_percentage=sample_percentage,
        refine_asr=refine_asr,
        progress_position=progress_position,
        **concurrency_options,
    )
    if not transcript or not parse_subtitles(transcript):
        return None
    return transcript


def _save_asr_transcript(
    movie_path: str,
    transcript: str,
    engine: str,
    model: str,
    subdir: bool,
    suffix: Optional[str] = None,
) -> None:
    save_extracted_subtitle(
        movie_path,
        transcript,
        subdir,
        1,
        suffix_prefix=_suffix_with_label(suffix, asr_subtitle_suffix(engine, model)),
        overwrite=True,
    )


def _read_sync_references(
    movie_path: str,
    save_extracted: bool = False,
    subdir: bool = False,
    suffix: Optional[str] = None,
) -> List[Tuple[str, str]]:
    if save_extracted:
        references = read_reference_subtitles(
            movie_path,
            True,
            subdir,
            extracted_suffix=_suffix_with_label(suffix, "eng"),
        )
    else:
        references = read_reference_subtitles(movie_path)
    english_references = [
        name for name, _ in references if name.startswith("embedded:") and _is_english_reference(name)
    ]
    if english_references:
        logging.getLogger().debug(
            "%s | Embedded English subtitle reference detected: %s",
            _video_label(movie_path),
            ", ".join(english_references),
        )
    return references


def _subtitle_hint_cues(subtitle_path: str) -> List[Tuple[float, int]]:
    try:
        with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
            subtitle_text = subtitle_file.read()
    except OSError as error:
        logging.getLogger().warning("Could not use subtitle timestamps as ASR sampling hints: %s", error)
        return []
    return [(cue.start, len(cue.text.split())) for cue in parse_subtitles(subtitle_text)]


def _synchronize_subtitle_with_asr(
    subtitle_path: str,
    references: List[Tuple[str, str]],
    movie_path: str,
    language: str,
    ocr_concurrency: int = 1,
    ocr_references: Optional[List[Tuple[str, str]]] = None,
    save_extracted: bool = False,
    subdir: bool = False,
    asr_engine: str = ASR_DEFAULT_ENGINE,
    asr_model: str = ASR_DEFAULT_MODEL,
    save_asr_audio: bool = False,
    asr_samples: Optional[int] = None,
    refine_asr: bool = True,
    alignment_source: Optional[List[str]] = None,
    asr_progress_position: Optional[int] = None,
    asr_concurrency: int = 1,
    allow_asr_sampling: bool = True,
    on_asr_required: Optional[Callable[[], None]] = None,
    skip_initial_alignment: bool = False,
    initial_alignment: Optional[bool] = None,
    suffix: Optional[str] = None,
) -> Optional[bool]:
    log = logging.getLogger()
    partial_match_counts: List[int] = []
    asr_name = asr_reference_name(asr_engine, asr_model)
    available_references = references + (ocr_references or [])
    english_subtitle_available = any(
        name.startswith("embedded:")
        and _is_english_reference(name)
        and (parse_subtitles(text) or "image subtitle start times" in name)
        for name, text in available_references
    )
    explicit_asr_request = save_extracted or save_asr_audio or asr_samples is not None
    cached_transcript = cached_asr_reference(movie_path, asr_engine, asr_model, refine_asr)
    asr_index = next((index for index, (name, _) in enumerate(references) if name == asr_name), None)
    if cached_transcript:
        if refine_asr and (not english_subtitle_available or explicit_asr_request):
            cached_transcript = _align_asr_transcript_to_audio(movie_path, cached_transcript)
        if asr_index is None:
            references.append((asr_name, cached_transcript))
            asr_index = len(references) - 1
        else:
            references[asr_index] = (
                asr_name,
                merge_transcripts(references[asr_index][1], cached_transcript),
            )

    def synchronize() -> Optional[bool]:
        partial_match_counts.clear()
        return synchronize_subtitle_file(
            subtitle_path,
            references,
            movie_path=movie_path,
            language=language,
            ocr_concurrency=ocr_concurrency,
            ocr_references=ocr_references,
            on_english_text_mismatch=partial_match_counts.append,
            on_alignment_source=alignment_source.append if alignment_source is not None else None,
        )

    alignment = initial_alignment if skip_initial_alignment else synchronize()
    if refine_asr and (alignment is None or not english_subtitle_available):
        log.log(
            PROGRESS_LEVEL,
            "%s | Preparing an ASR reference because no usable English subtitle reference matched",
            _video_label(movie_path),
        )
    if english_subtitle_available and not explicit_asr_request:
        return alignment
    if (
        alignment is not None
        and not explicit_asr_request
        and (not refine_asr or english_subtitle_available or asr_index is not None)
    ):
        return alignment

    subtitle_hints = _subtitle_hint_cues(subtitle_path)
    if (
        not subtitle_hints
        and alignment is None
        and not (save_extracted or save_asr_audio or refine_asr)
        and asr_samples is None
    ):
        return alignment
    if not allow_asr_sampling:
        if on_asr_required is not None:
            on_asr_required()
        return alignment
    phases = list(ASR_SAMPLING_PHASES if subtitle_hints else ASR_SAMPLING_PHASES[1:])
    if subtitle_hints and asr_samples is None:
        phases[0] = "hint-all"
    if asr_samples is not None:
        phases *= 2
    accumulated = references[asr_index][1] if asr_index is not None else ""
    if alignment is not None and (save_extracted or save_asr_audio or refine_asr) and asr_samples is None:
        phases = phases[:1]
    verified_alignment = alignment

    for phase in phases:
        concurrency_options = {"asr_concurrency": asr_concurrency} if asr_concurrency > 1 else {}
        transcript = _generate_asr_transcript(
            movie_path,
            asr_engine,
            asr_model,
            phase,
            subtitle_hints,
            save_asr_audio=save_asr_audio,
            sample_percentage=100 if asr_samples is None else asr_samples,
            refine_asr=refine_asr,
            progress_position=asr_progress_position,
            **concurrency_options,
        )
        if not transcript:
            continue
        if refine_asr:
            transcript = _align_asr_transcript_to_audio(movie_path, transcript)
        accumulated = merge_transcripts(accumulated, transcript)
        reference = (asr_reference_name(asr_engine, asr_model), accumulated)
        if asr_index is None:
            references.append(reference)
            asr_index = len(references) - 1
        else:
            references[asr_index] = reference
        if save_extracted:
            _save_asr_transcript(movie_path, accumulated, asr_engine, asr_model, subdir, suffix)
        if verified_alignment is not None and asr_samples is not None:
            continue
        log.log(
            PROGRESS_LEVEL,
            "%s | Trying %s/%s English reference after the %s audio sample",
            _video_label(movie_path),
            asr_engine,
            asr_model,
            phase,
        )
        alignment = synchronize()
        if alignment is not None:
            verified_alignment = alignment
            if asr_samples is None:
                return alignment
    return verified_alignment


def _find_alass_executable() -> Optional[str]:
    project_root = path.dirname(path.dirname(path.abspath(__file__)))
    tool_names = ("alass-cli.exe", "alass.exe", "alass.bat", "alass-cli", "alass")
    local_candidates = (path.join(project_root, "tools", "alass", name) for name in tool_names)
    for candidate in local_candidates:
        if path.isfile(candidate):
            return candidate
    return next(
        (tool for name in ("alass-cli", "alass", "alass.bat") if (tool := find_executable(name)) is not None),
        None,
    )


def _align_asr_transcript_to_audio(movie_path: str, transcript: str) -> str:
    log = logging.getLogger()
    executable = _find_alass_executable()
    if executable is None:
        log.warning("alass is unavailable; using the unaligned ASR reference")
        return transcript

    try:
        with tempfile.TemporaryDirectory(prefix="napi-alass-audio-") as directory:
            reference_path = path.join(directory, "asr.srt")
            output_path = path.join(directory, "aligned.srt")
            with open(reference_path, "w", encoding="utf-8-sig", newline="\n") as reference_file:
                reference_file.write(transcript)
            command = [executable]
            if os.name == "nt" and executable.casefold().endswith((".bat", ".cmd")):
                command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", executable]
            log.log(
                PROGRESS_LEVEL,
                "%s | Aligning ASR reference to movie audio with alass (watching output and process activity; "
                "idle timeout: %d minutes)",
                _video_label(movie_path),
                ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS // 60,
            )
            run_interruptible(
                command + [movie_path, reference_path, output_path],
                check=True,
                capture_output=True,
                text=True,
                watch_paths=[output_path],
                idle_timeout=ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS,
            )
            with open(output_path, "r", encoding="utf-8-sig") as aligned_file:
                aligned_transcript = aligned_file.read()
        if not parse_subtitles(aligned_transcript):
            raise ValueError("alass did not produce a recognizable ASR SRT")
        log.log(PROGRESS_LEVEL, "%s | Alass aligned the ASR reference to the movie audio", _video_label(movie_path))
        return aligned_transcript
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        detail = (
            error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
        )
        log.warning("%s | alass could not align the ASR reference to movie audio: %s", _video_label(movie_path), detail)
        return transcript


def _find_alignment_reference(
    alignment_source: Optional[str], references: List[Tuple[str, str]]
) -> Optional[Tuple[str, str]]:
    if alignment_source is None:
        return None
    return next(
        ((name, text) for name, text in references if name == alignment_source and parse_subtitles(text)),
        None,
    )


def _try_alass_alignment(
    movie_path: str,
    subtitle_path: str,
    reference: Optional[Tuple[str, str]],
    content_verified: bool = False,
) -> bool:
    if reference is None or not parse_subtitles(reference[1]):
        logging.getLogger().warning("No synchronization reference was selected for alass")
        return False
    reference_name, transcript = reference
    executable = _find_alass_executable()
    if executable is None:
        logging.getLogger().warning("alass is unavailable; install it on PATH or place its executable in tools\\alass")
        return False

    with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
        original_cues = parse_subtitles(subtitle_file.read())
    if not original_cues:
        logging.getLogger().warning("Downloaded subtitle has no recognizable cues for alass")
        return False

    command = [executable]
    if os.name == "nt" and executable.casefold().endswith((".bat", ".cmd")):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", executable]
    temporary_paths = []
    try:
        destination_directory = path.dirname(path.abspath(subtitle_path))
        reference_fd, reference_path = tempfile.mkstemp(
            prefix=".napi-alass-reference-",
            suffix=".srt",
            dir=destination_directory,
        )
        temporary_paths.append(reference_path)
        os.close(reference_fd)
        output_fd, output_path = tempfile.mkstemp(
            prefix=".napi-alass-output-",
            suffix=".srt",
            dir=destination_directory,
        )
        temporary_paths.append(output_path)
        os.close(output_fd)
        os.unlink(output_path)
        with open(reference_path, "w", encoding="utf-8-sig", newline="\n") as reference_file:
            reference_file.write(transcript)
        logging.getLogger().log(
            PROGRESS_LEVEL,
            "%s | Aligning subtitle with alass (watchdog: %d minutes without output or process activity)",
            _video_label(movie_path),
            ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS // 60,
        )
        run_interruptible(
            command + [reference_path, subtitle_path, output_path],
            check=True,
            capture_output=True,
            text=True,
            watch_paths=[output_path],
            idle_timeout=ALASS_AUDIO_ALIGNMENT_IDLE_TIMEOUT_SECONDS,
        )
        with open(output_path, "r", encoding="utf-8-sig") as aligned_file:
            aligned_subtitle = aligned_file.read()
        aligned_cues = parse_subtitles(aligned_subtitle)
        if not aligned_cues:
            raise ValueError("alass did not produce a recognizable SRT")
        with open(output_path, "w", encoding="utf-8-sig", newline="\n") as aligned_file:
            aligned_file.write(aligned_subtitle)
        timings_changed = len(original_cues) != len(aligned_cues) or any(
            (original.start, original.end) != (aligned.start, aligned.end)
            for original, aligned in zip(original_cues, aligned_cues)
        )
        if not timings_changed:
            logging.getLogger().warning(
                "alass produced no timestamp changes against %s; keeping the downloaded subtitle unchanged",
                reference_name,
            )
            return False
        os.replace(output_path, subtitle_path)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        detail = (
            error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
        )
        logging.getLogger().warning("alass could not align subtitle timings: %s", detail)
        return False
    finally:
        for temporary_path in temporary_paths:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
            except OSError as error:
                logging.getLogger().warning("Could not remove temporary Alass file %s: %s", temporary_path, error)

    if content_verified:
        logging.getLogger().log(
            PROGRESS_LEVEL, "%s | alass adjusted subtitle timings against %s", _video_label(movie_path), reference_name
        )
    else:
        logging.getLogger().warning(
            "alass adjusted subtitle timings against %s, but content remains unverified",
            reference_name,
        )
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
    save_extracted: bool = False,
    subdir: bool = False,
    asr_engine: str = ASR_DEFAULT_ENGINE,
    asr_model: str = ASR_DEFAULT_MODEL,
    save_asr_audio: bool = False,
    asr_samples: Optional[int] = None,
    refine_asr: bool = True,
    asr_progress_position: Optional[int] = None,
    asr_concurrency: int = 1,
    allow_asr_sampling: bool = True,
    skip_initial_alignment: bool = False,
    initial_alignment: Optional[bool] = None,
    asr_fallback: bool = False,
    suffix: Optional[str] = None,
) -> _SubtitleProcessResult:
    log = logging.getLogger()
    alignment_failed = False
    alignment_succeeded = False
    alignment: Optional[bool] = None
    alignment_sources: List[str] = []
    asr_required: List[bool] = []
    try:
        if no_sync:
            if signature is not None and announce:
                log.info(
                    "Processing existing subtitles for %s\n%s",
                    _video_label(movie_path),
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
                    _video_label(movie_path),
                    _video_details(movie_path),
                )
            progress_message = (
                "Running resource-limited ASR fallback: %s"
                if asr_fallback
                else (
                    "Rechecking synchronization for existing subtitle: %s"
                    if existing_subtitle
                    else "Synchronizing downloaded subtitle: %s"
                )
            )
            log.log(PROGRESS_LEVEL, progress_message, movie_path)
            if references is None:
                references = read_reference_subtitles(movie_path)
            references = _exclude_current_subtitle_reference(references, subtitle_path)
            with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
                has_candidate_cues = bool(parse_subtitles(subtitle_file.read()))
            if not references and not has_candidate_cues:
                log.log(PROGRESS_LEVEL, "No original subtitle tracks or valid subtitle cues; skipping synchronization")
            else:
                alignment = _synchronize_subtitle_with_asr(
                    subtitle_path,
                    references,
                    movie_path,
                    language,
                    ocr_concurrency=ocr_concurrency,
                    ocr_references=ocr_references,
                    save_extracted=save_extracted,
                    subdir=subdir,
                    asr_engine=asr_engine,
                    asr_model=asr_model,
                    save_asr_audio=save_asr_audio,
                    asr_samples=asr_samples,
                    refine_asr=refine_asr,
                    alignment_source=alignment_sources,
                    asr_progress_position=asr_progress_position,
                    asr_concurrency=asr_concurrency,
                    allow_asr_sampling=allow_asr_sampling,
                    on_asr_required=lambda: asr_required.append(True),
                    skip_initial_alignment=skip_initial_alignment,
                    initial_alignment=initial_alignment,
                    suffix=suffix,
                )
                alignment_failed = alignment is None
                alignment_succeeded = alignment is not None
        if (
            signature is not None
            and not (alignment_failed and defer_signature_on_alignment_failure)
            and append_signature(subtitle_path, signature)
        ):
            log.log(PROGRESS_LEVEL, "Appended subtitle signature")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        log.error("Could not update existing subtitle for %s: %s", _video_label(movie_path), error)
        return _SubtitleProcessResult(EXIT_CODE_FAILED)
    return _SubtitleProcessResult(
        EXIT_CODE_OK,
        alignment_failed,
        alignment_succeeded,
        references,
        alignment_sources[-1] if alignment_sources else None,
        bool(asr_required),
        alignment,
    )


@dataclass
class _SubtitleProcessResult:
    exit_code: int
    alignment_failed: bool = False
    alignment_succeeded: bool = False
    references: Optional[List[Tuple[str, str]]] = None
    alignment_source: Optional[str] = None
    asr_required: bool = False
    alignment: Optional[bool] = None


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
    alass_reference: Optional[str] = None
    position: int = 0
    total: int = 0
    alignment_source: Optional[str] = None


def _wait_for_batch_completion(
    active: Dict[Future, Tuple[_BatchPipelineJob, str]],
    executors: Tuple[_InterruptibleExecutor, ...],
    browser_catalog: Optional[NapiprojektBrowserCatalog] = None,
) -> Tuple[Set[Future], Set[Future]]:
    try:
        completed, pending = wait(
            active,
            timeout=BATCH_WAIT_HEARTBEAT_SECONDS,
            return_when=FIRST_COMPLETED,
        )
        if not completed:
            waiting_on = ", ".join(
                "{}: {} ({})".format(
                    stage,
                    _video_label(job.movie_path),
                    "running" if future.running() else "queued",
                )
                for future, (job, stage) in active.items()
            )
            logging.getLogger().log(
                PROGRESS_LEVEL,
                "Still processing %d subtitle job(s): %s",
                len(active),
                waiting_on,
            )
        return completed, pending
    except KeyboardInterrupt:
        logging.getLogger().warning("Ctrl+C received; cancelling queued subtitle jobs")
        cancel_active_subprocesses()
        if browser_catalog is not None:
            browser_catalog.cancel()
        for future in active:
            future.cancel()
        for executor in executors:
            executor.shutdown(wait=False, cancel_futures=True)
        raise


class _InterruptibleExecutor:
    def __init__(self, executor: Executor) -> None:
        self.executor = executor
        self.interrupted = False

    def __enter__(self) -> _InterruptibleExecutor:
        return self

    def __exit__(self, exc_type: object, *_exc_info: object) -> None:
        if exc_type is KeyboardInterrupt and not self.interrupted:
            self.shutdown(wait=False, cancel_futures=True)
        elif not self.interrupted:
            self.executor.shutdown(wait=True)

    def submit(self, fn: object, /, *args: object, **kwargs: object) -> Future:
        return self.executor.submit(fn, *args, **kwargs)  # type: ignore[arg-type]

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        if cancel_futures:
            self.interrupted = True
            processes = getattr(self.executor, "_processes", None)
            workers = list(processes.values()) if isinstance(processes, dict) else []
            self.executor.shutdown(wait=False, cancel_futures=True)
            for worker in workers:
                try:
                    if worker.is_alive():
                        if worker.pid is not None:
                            terminate_process_tree(worker.pid)
                            worker.join(timeout=1)
                        if worker.is_alive():
                            worker.terminate()
                            worker.join(timeout=1)
                        if worker.is_alive() and hasattr(worker, "kill"):
                            worker.kill()
                except (OSError, ValueError):
                    pass
            return
        self.executor.shutdown(wait=wait, cancel_futures=cancel_futures)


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


def _normalize_downloaded_subtitle_durations(movie_path: str, subtitle_path: str) -> None:
    shortened, extended, overlap_clipped, unresolved_overlaps = normalize_subtitle_file_durations(subtitle_path)
    if shortened or extended or overlap_clipped:
        logging.getLogger().log(
            PROGRESS_LEVEL,
            "%s | Normalized cue durations: shortened %d, extended %d, overlap-clipped %d",
            _video_label(movie_path),
            shortened,
            extended,
            overlap_clipped,
        )
    if unresolved_overlaps:
        logging.getLogger().warning(
            "%s | Could not resolve %d overlaps without changing subtitle start times",
            _video_label(movie_path),
            unresolved_overlaps,
        )


def _completion_sync_details(job: _BatchPipelineJob, args: argparse.Namespace) -> Tuple[str, str]:
    references = (job.references or []) + (job.ocr_references or [])
    selected = job.alignment_source
    alass_reference = job.alass_reference if job.alass_applied else None

    def details(source: str, method: str, source_is_asr: bool = False) -> Tuple[str, str]:
        if job.alass_applied:
            if alass_reference is not None and alass_reference.startswith(("asr:", "whisperx:")) and not source_is_asr:
                source += " + ASR {}".format(alass_reference.partition(":")[2].strip())
            method += "; Alass timing refinement"
        return source, method

    if selected is None and job.alignment_succeeded:
        selected = next(
            (name for name, _ in references if name.startswith("embedded: OCR English ")),
            None,
        )
    if selected is None and job.alignment_succeeded:
        selected = next(
            (name for name, _ in references if name.startswith("embedded:") and _is_english_reference(name)),
            None,
        )
    if selected is not None and selected.startswith(("asr:", "whisperx:")):
        return details(
            selected.partition(":")[2].strip(),
            "sampled ASR ({}/{})".format(
                getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
                getattr(args, "asr_model", ASR_DEFAULT_MODEL),
            ),
            source_is_asr=True,
        )
    if selected is not None and selected.startswith("embedded: OCR "):
        language = "English " if " OCR English " in selected else ""
        return details("embedded {}bitmap subtitle".format(language), "OCR")
    if selected is not None and "image subtitle start times" in selected:
        return details("embedded bitmap subtitle timestamps", "timestamp alignment (no OCR)")
    if selected is not None and selected.startswith("embedded:"):
        return details(selected.partition(":")[2].strip(), "embedded subtitle text (no OCR)")
    if getattr(args, "no_sync", False):
        return "not used", "--no-sync"
    if references:
        bitmap = next(
            (name for name, _ in references if "image subtitle start times" in name),
            None,
        )
        if bitmap is not None:
            return "embedded bitmap subtitle timestamps", "timestamp alignment; OCR unavailable or no usable OCR text"
        return "no usable embedded reference", "ASR {}/{} attempted".format(
            getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
            getattr(args, "asr_model", ASR_DEFAULT_MODEL),
        )
    return "no reference", "ASR {}/{} attempted".format(
        getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
        getattr(args, "asr_model", ASR_DEFAULT_MODEL),
    )


def _log_batch_completion(job: _BatchPipelineJob, args: argparse.Namespace) -> None:
    if job.download_code not in (None, EXIT_CODE_OK):
        status = "failed"
    elif getattr(args, "no_sync", False):
        status = "unverified"
    else:
        status = "verified" if job.alignment_succeeded else "unverified"
    source, method = _completion_sync_details(job, args)
    logging.getLogger().info(
        "%s | Completed: %s; synchronization source: %s; method: %s",
        _batch_video_prefix(job.position, job.total, job.movie_path),
        status,
        source,
        method,
    )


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
            asr_engine=getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
            asr_model=getattr(args, "asr_model", ASR_DEFAULT_MODEL),
            save_asr_audio=getattr(args, "save_asr_audio", False),
            asr_samples=getattr(args, "asr_samples", None),
            refine_asr=getattr(args, "alass_asr", True),
            announce=False,
        )
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else EXIT_CODE_FAILED
        if code != EXIT_CODE_OK:
            logging.getLogger().error(
                "%s | Subtitle processing failed (exit code %s)",
                _video_label(movie_path),
                code,
            )
        return code
    return EXIT_CODE_OK


def _benchmark_output_path(base_path: str, suffix: str) -> str:
    root, extension = path.splitext(base_path)
    return "{}.{}{}".format(root, suffix, extension or ".srt")


def _run_benchmark_movie(
    movie_path: str,
    args: argparse.Namespace,
    browser_catalog: Optional[NapiprojektBrowserCatalog],
) -> int:
    log = logging.getLogger()
    engine_codes = {"stable-ts": "s", "stable-ts-fw": "f", "whisperx": "w"}
    model_codes = {"large-v3": "l", "large-v3-turbo": "t"}
    output_base = path.abspath(
        args.target or get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix=args.suffix)
    )
    output_root = path.splitext(output_base)[0]
    output_directory = path.dirname(output_root) or os.getcwd()
    os.makedirs(output_directory, exist_ok=True)
    source_path = output_base if path.isfile(output_base) and args.src is None else None
    temporary_source = source_path is None
    if temporary_source:
        source_fd, source_path = tempfile.mkstemp(
            prefix=".napi-benchmark-source-",
            suffix=".srt",
            dir=output_directory,
        )
        os.close(source_fd)
    assert source_path is not None
    log.info("%s | Starting subtitle benchmark", _video_label(movie_path))
    benchmark_failed = False
    try:
        if temporary_source:
            download_args = argparse.Namespace(**vars(args))
            download_args.target = source_path
            download_args.no_sync = False
            download_args.signature = None
            download_code = _download_batch_movie(movie_path, download_args, browser_catalog)
            if download_code != EXIT_CODE_OK or not path.isfile(source_path):
                log.error("%s | Benchmark could not prepare a downloaded subtitle", _video_label(movie_path))
                return download_code if download_code != EXIT_CODE_OK else EXIT_CODE_FAILED

        with open(source_path, "rb") as source_file:
            source_subtitle = source_file.read()
        subtitle_hints = _subtitle_hint_cues(source_path)
        phase = "hint-all" if subtitle_hints else "uniform"
        sample_percentage = getattr(args, "asr_samples", None) or 100

        for engine, engine_code in engine_codes.items():
            for model, model_code in model_codes.items():
                asr_started = time.perf_counter()
                try:
                    transcript = _generate_asr_transcript(
                        movie_path,
                        engine,
                        model,
                        phase,
                        subtitle_hints,
                        save_asr_audio=getattr(args, "save_asr_audio", False),
                        sample_percentage=sample_percentage,
                    )
                except Exception as error:
                    log.error(
                        "%s | Benchmark ASR %s/%s failed: %s",
                        _video_label(movie_path),
                        engine,
                        model,
                        error,
                    )
                    benchmark_failed = True
                    continue
                asr_seconds = time.perf_counter() - asr_started
                if not transcript:
                    log.error(
                        "%s | Benchmark ASR %s/%s produced no usable reference",
                        _video_label(movie_path),
                        engine,
                        model,
                    )
                    benchmark_failed = True
                    continue

                for asr_alass in (False, True):
                    audio_alass_seconds = 0.0
                    reference_transcript = transcript
                    if asr_alass:
                        audio_alass_started = time.perf_counter()
                        reference_transcript = _align_asr_transcript_to_audio(movie_path, transcript)
                        audio_alass_seconds = time.perf_counter() - audio_alass_started

                    reference_suffix = "{}.eng".format(
                        "{}{}{}".format(engine_code, model_code, "a" if asr_alass else "n")
                    )
                    reference_path = _benchmark_output_path(output_base, reference_suffix)
                    try:
                        store_subtitles(reference_path, reference_transcript.encode("utf-8-sig"))
                    except OSError as error:
                        log.error(
                            "%s | Could not save benchmark reference %s: %s",
                            _video_label(movie_path),
                            reference_path,
                            error,
                        )
                        benchmark_failed = True
                        continue
                    reference = (asr_reference_name(engine, model), reference_transcript)

                    for subtitle_alass in (False, True):
                        variant_suffix = "{}{}{}{}".format(
                            engine_code,
                            model_code,
                            "a" if asr_alass else "n",
                            "a" if subtitle_alass else "n",
                        )
                        output_path = _benchmark_output_path(output_base, variant_suffix)
                        source_names: List[str] = []
                        sync_started = time.perf_counter()
                        try:
                            store_subtitles(output_path, source_subtitle)
                            alignment = synchronize_subtitle_file(
                                output_path,
                                [reference],
                                movie_path=movie_path,
                                language=args.lang,
                                ocr_concurrency=1,
                                on_alignment_source=source_names.append,
                            )
                            sync_seconds = time.perf_counter() - sync_started
                            subtitle_alass_seconds = 0.0
                            duration_fix_seconds = 0.0
                            alass_succeeded = True
                            if subtitle_alass:
                                subtitle_alass_started = time.perf_counter()
                                selected_reference = _find_alignment_reference(
                                    source_names[-1] if source_names else None,
                                    [reference],
                                )
                                alass_succeeded = _try_alass_alignment(
                                    movie_path,
                                    output_path,
                                    selected_reference,
                                    content_verified=alignment is not None,
                                )
                                subtitle_alass_seconds = time.perf_counter() - subtitle_alass_started
                            if getattr(args, "fix_durations", True):
                                duration_fix_started = time.perf_counter()
                                _normalize_downloaded_subtitle_durations(movie_path, output_path)
                                duration_fix_seconds = time.perf_counter() - duration_fix_started
                            if args.signature is not None:
                                append_signature(output_path, args.signature)
                        except Exception as error:
                            log.error(
                                "%s | Benchmark variant %s failed: %s",
                                _video_label(movie_path),
                                variant_suffix,
                                error,
                            )
                            benchmark_failed = True
                            continue

                        verified = alignment is not None and (not subtitle_alass or alass_succeeded)
                        status = "verified" if verified else "unverified"
                        total_seconds = (
                            asr_seconds
                            + audio_alass_seconds
                            + sync_seconds
                            + subtitle_alass_seconds
                            + duration_fix_seconds
                        )
                        log.info(
                            "%s | Benchmark %s: %s; ASR %.2fs; ASR Alass %.2fs; "
                            "subtitle sync %.2fs; subtitle Alass %.2fs; duration fix %.2fs; sum %.2fs; output %s",
                            _video_label(movie_path),
                            variant_suffix,
                            status,
                            asr_seconds,
                            audio_alass_seconds,
                            sync_seconds,
                            subtitle_alass_seconds,
                            duration_fix_seconds,
                            total_seconds,
                            output_path,
                        )
                        if source_names:
                            log.debug(
                                "%s | Benchmark %s used reference %s",
                                _video_label(movie_path),
                                variant_suffix,
                                source_names[-1],
                            )
    finally:
        if temporary_source:
            try:
                os.unlink(source_path)
            except FileNotFoundError:
                pass
            except OSError as error:
                log.warning(
                    "%s | Could not remove benchmark source file %s: %s",
                    _video_label(movie_path),
                    source_path,
                    error,
                )

    return EXIT_CODE_FAILED if benchmark_failed else EXIT_CODE_OK


def _process_batch_pipeline(
    video_jobs: List[Tuple[str, Optional[str]]],
    args: argparse.Namespace,
    browser_catalog: Optional[NapiprojektBrowserCatalog],
    summary: Optional[List[Tuple[str, str]]] = None,
) -> int:
    log = logging.getLogger()
    reset_subprocess_cancellation()
    if (
        getattr(args, "src", None) is None
        and not getattr(args, "hash", None)
        and not getattr(args, "catalog_url", None)
    ):
        remaining_video_jobs = []
        for movie_path, existing_subtitle_path in video_jobs:
            if existing_subtitle_path is None:
                target_override = getattr(args, "target", None)
                language = getattr(args, "lang", "pol")
                target_path = path.abspath(
                    target_override
                    or get_target_path_for_subtitle(
                        movie_path,
                        subdir=getattr(args, "subdir", False),
                        suffix=getattr(args, "suffix", None),
                    )
                )
                if extract_embedded_subtitle_for_language(
                    movie_path,
                    language,
                    target_path,
                ):
                    if getattr(args, "fix_durations", True) and not getattr(args, "no_sync", False):
                        _normalize_downloaded_subtitle_durations(movie_path, target_path)
                    signature = getattr(args, "signature", None)
                    if signature and append_signature(target_path, signature):
                        log.log(PROGRESS_LEVEL, "Appended subtitle signature")
                    log.log(
                        PROGRESS_LEVEL,
                        "%s | Using embedded %s subtitle; skipping Napiprojekt download",
                        _video_label(movie_path),
                        "Polish" if language == "pol" else "English",
                    )
                    if summary is not None:
                        summary.append(("EXTRACTED", target_path))
                    continue
            remaining_video_jobs.append((movie_path, existing_subtitle_path))
        video_jobs = remaining_video_jobs

    download_count = sum(existing_subtitle_path is None for _, existing_subtitle_path in video_jobs)
    download_workers = max(1, min(MAX_PARALLEL_DOWNLOADS, download_count))
    exit_code = EXIT_CODE_OK
    jobs: List[_BatchPipelineJob] = []
    active: Dict[Future, Tuple[_BatchPipelineJob, str]] = {}
    cpu_count = getattr(os, "process_cpu_count", None)
    available_cpu_count = (cpu_count() if cpu_count is not None else os.cpu_count()) or 1
    synchronization_workers = min(MAX_PARALLEL_SYNCHRONIZATION_JOBS, max(1, len(video_jobs)), available_cpu_count)
    asr_workers = 1
    requested_asr_workers = min(MAX_PARALLEL_ASR_JOBS, max(1, len(video_jobs)))
    if not args.no_sync:
        available_memory_gib = available_system_memory_gib()
        asr_workers = asr_video_concurrency(
            requested_asr_workers,
            available_memory_gib,
        )
        log.log(
            PROGRESS_LEVEL,
            "Using up to %d CPU workers for subtitle matching and %d resource-limited worker(s) for ASR fallback",
            synchronization_workers,
            asr_workers,
        )
        if asr_workers == 1 and requested_asr_workers > 1:
            log.log(
                PROGRESS_LEVEL,
                "Limiting concurrent ASR fallbacks to one video based on available accelerator or system memory",
            )
        elif asr_workers < requested_asr_workers:
            if available_memory_gib is None:
                log.warning("Could not determine available system memory; limiting ASR fallback to one video")
            else:
                log.log(
                    PROGRESS_LEVEL,
                    "Limiting concurrent ASR fallbacks to %d videos with %.1f GiB available system memory",
                    asr_workers,
                    available_memory_gib,
                )
    synchronization_executor: Executor
    if not args.no_sync:
        synchronization_executor = ProcessPoolExecutor(
            max_workers=synchronization_workers,
            initializer=setup_logger,
            initargs=(PROGRESS_LEVEL,),
        )
    else:
        synchronization_executor = ThreadPoolExecutor(max_workers=synchronization_workers)
    asr_executor: Executor
    if not args.no_sync:
        asr_executor = ProcessPoolExecutor(
            max_workers=asr_workers,
            initializer=setup_logger,
            initargs=(PROGRESS_LEVEL,),
        )
    else:
        asr_executor = ThreadPoolExecutor(max_workers=1)

    with _InterruptibleExecutor(ThreadPoolExecutor(max_workers=1)) as extraction_executor:
        with _InterruptibleExecutor(ThreadPoolExecutor(max_workers=MAX_PARALLEL_OCR_JOBS)) as ocr_executor:
            with _InterruptibleExecutor(ThreadPoolExecutor(max_workers=1)) as ocr_extraction_executor:
                with _InterruptibleExecutor(ThreadPoolExecutor(max_workers=download_workers)) as download_executor:
                    with (
                        _InterruptibleExecutor(synchronization_executor) as interruptible_synchronization_executor,
                        _InterruptibleExecutor(asr_executor) as interruptible_asr_executor,
                    ):
                        for position, (movie_path, existing_subtitle_path) in enumerate(video_jobs, start=1):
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
                                position=position,
                                total=len(video_jobs),
                            )
                            jobs.append(job)
                            log.info(
                                "%s | Starting video processing",
                                _batch_video_prefix(position, len(video_jobs), movie_path),
                            )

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
                                        _read_sync_references,
                                        movie_path,
                                        True,
                                        args.subdir,
                                        args.suffix,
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
                                    interruptible_synchronization_executor,
                                    interruptible_asr_executor,
                                ),
                                browser_catalog,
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
                                    elif stage in ("synchronize", "asr"):
                                        result = future.result()
                                        if stage == "synchronize" and result.asr_required:
                                            job.references = result.references or job.references
                                            job.alignment_source = result.alignment_source or job.alignment_source
                                            log.log(
                                                PROGRESS_LEVEL,
                                                "%s | Queuing ASR fallback in the resource-limited worker pool",
                                                _video_label(job.movie_path),
                                            )
                                            asr_future = interruptible_asr_executor.submit(
                                                _process_existing_subtitle,
                                                job.movie_path,
                                                job.subtitle_path,
                                                no_sync=False,
                                                signature=None,
                                                language=args.lang,
                                                ocr_concurrency=1,
                                                references=job.references,
                                                announce=False,
                                                existing_subtitle=job.existing_subtitle_path is not None
                                                and not job.retry_intermediate,
                                                ocr_references=job.ocr_references,
                                                defer_signature_on_alignment_failure=(
                                                    job.existing_subtitle_path is None and args.src is None
                                                ),
                                                save_extracted=getattr(args, "save_extracted", False),
                                                subdir=args.subdir,
                                                asr_engine=getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
                                                asr_model=getattr(args, "asr_model", ASR_DEFAULT_MODEL),
                                                save_asr_audio=getattr(args, "save_asr_audio", False),
                                                asr_samples=getattr(args, "asr_samples", None),
                                                refine_asr=getattr(args, "alass_asr", True),
                                                asr_progress_position=(job.position - 1) % max(1, asr_workers),
                                                asr_concurrency=asr_workers,
                                                allow_asr_sampling=True,
                                                skip_initial_alignment=True,
                                                initial_alignment=result.alignment,
                                                asr_fallback=True,
                                                suffix=args.suffix,
                                            )
                                            active[asr_future] = (job, "asr")
                                            continue
                                        exit_code = max(exit_code, result.exit_code)
                                        job.alignment_succeeded = (
                                            result.exit_code == EXIT_CODE_OK and result.alignment_succeeded
                                        )
                                        job.alignment_source = result.alignment_source or job.alignment_source
                                        if result.references is not None:
                                            job.references = result.references
                                        if (
                                            result.alignment_failed
                                            and (job.existing_subtitle_path is None or job.retry_intermediate)
                                            and args.src is None
                                        ):
                                            alternate_alignment_sources: List[str] = []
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
                                                save_extracted=getattr(args, "save_extracted", False),
                                                subdir=args.subdir,
                                                asr_engine=getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
                                                asr_model=getattr(args, "asr_model", ASR_DEFAULT_MODEL),
                                                save_asr_audio=getattr(args, "save_asr_audio", False),
                                                asr_samples=getattr(args, "asr_samples", None),
                                                refine_asr=getattr(args, "alass_asr", True),
                                                suffix=args.suffix,
                                                alignment_source=alternate_alignment_sources,
                                            )
                                            job.alignment_source = (
                                                alternate_alignment_sources[-1]
                                                if job.alignment_succeeded and alternate_alignment_sources
                                                else None
                                            )
                                        if getattr(args, "alass", False):
                                            alass_references = (job.references or []) + (job.ocr_references or [])
                                            selected_alass_reference = _find_alignment_reference(
                                                job.alignment_source, alass_references
                                            )
                                            job.alass_reference = (
                                                selected_alass_reference[0] if selected_alass_reference else None
                                            )
                                            job.alass_applied = _try_alass_alignment(
                                                job.movie_path,
                                                job.subtitle_path,
                                                selected_alass_reference,
                                                content_verified=job.alignment_succeeded,
                                            )
                                            job.alignment_succeeded = job.alignment_succeeded and job.alass_applied
                                        if getattr(args, "fix_durations", True) and not args.no_sync:
                                            _normalize_downloaded_subtitle_durations(job.movie_path, job.subtitle_path)
                                        if args.signature and append_signature(job.subtitle_path, args.signature):
                                            log.log(PROGRESS_LEVEL, "Appended subtitle signature")
                                except Exception as error:
                                    if stage in ("ocr", "ocr_extract"):
                                        if job.ocr_tracks is not None:
                                            job.ocr_tracks.cleanup()
                                            job.ocr_tracks = None
                                        log.warning(
                                            "OCR pipeline failed for %s; synchronizing without OCR: %s",
                                            _video_label(job.movie_path),
                                            error,
                                        )
                                        job.ocr_references = []
                                    else:
                                        log.error(
                                            "Subtitle %s failed for %s: %s",
                                            stage,
                                            _video_label(job.movie_path),
                                            error,
                                        )
                                        exit_code = max(exit_code, EXIT_CODE_FAILED)
                                        if stage == "download":
                                            job.download_code = EXIT_CODE_FAILED
                                        elif stage == "references":
                                            job.reference_failed = True
                                        elif stage in ("synchronize", "asr"):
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
                                    signature=None,
                                    language=args.lang,
                                    ocr_concurrency=1,
                                    references=job.references,
                                    announce=False,
                                    existing_subtitle=job.existing_subtitle_path is not None
                                    and not job.retry_intermediate,
                                    ocr_references=job.ocr_references,
                                    defer_signature_on_alignment_failure=(
                                        job.existing_subtitle_path is None and args.src is None
                                    ),
                                    save_extracted=getattr(args, "save_extracted", False),
                                    subdir=args.subdir,
                                    asr_engine=getattr(args, "asr_engine", ASR_DEFAULT_ENGINE),
                                    asr_model=getattr(args, "asr_model", ASR_DEFAULT_MODEL),
                                    save_asr_audio=getattr(args, "save_asr_audio", False),
                                    asr_samples=getattr(args, "asr_samples", None),
                                    refine_asr=getattr(args, "alass_asr", True),
                                    asr_progress_position=(job.position - 1) % max(1, asr_workers),
                                    allow_asr_sampling=False,
                                    suffix=args.suffix,
                                )
                                active[sync_future] = (job, "synchronize")

                            for job in jobs:
                                if (
                                    (job.existing_subtitle_path is not None and not job.retry_intermediate)
                                    or job.finalized
                                    or job.download_code != EXIT_CODE_OK
                                    or not job.sync_scheduled
                                    or any(
                                        active_job is job and stage in ("synchronize", "asr")
                                        for active_job, stage in active.values()
                                    )
                                ):
                                    continue
                                if not _finalize_downloaded_subtitle(job):
                                    exit_code = max(exit_code, EXIT_CODE_FAILED)
                                job.finalized = True

    for job in jobs:
        _log_batch_completion(job, args)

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
        log.log(PROGRESS_LEVEL, "%s: %s", status, file_path)


def cli_main():
    log = logging.getLogger()
    reset_subprocess_cancellation()
    try:
        args = _parse_args()
        setup_logger(logging.DEBUG if args.debug else PROGRESS_LEVEL)
        benchmark = getattr(args, "benchmark", False)
        if benchmark and args.extract:
            raise ValueError("--benchmark cannot be used with --extract")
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
                has_embedded_subtitles = extract_embedded_subtitles(movie_path, subdir=args.subdir, suffix=args.suffix)
                asr_engine = getattr(args, "asr_engine", ASR_DEFAULT_ENGINE)
                asr_model = getattr(args, "asr_model", ASR_DEFAULT_MODEL)
                asr_samples = getattr(args, "asr_samples", None)
                if (
                    not has_embedded_subtitles
                    or asr_engine != ASR_DEFAULT_ENGINE
                    or asr_model != ASR_DEFAULT_MODEL
                    or getattr(args, "save_extracted", False)
                    or getattr(args, "save_asr_audio", False)
                    or asr_samples is not None
                ):
                    log.info(
                        "Generating a sampled English %s/%s transcript%s",
                        asr_engine,
                        asr_model,
                        " ({}% of audio)".format(asr_samples) if asr_samples is not None else "",
                    )
                    phases = list(ASR_SAMPLING_PHASES[1:]) if asr_samples is not None else ["uniform"]
                    if asr_samples is not None:
                        phases *= 2
                    transcript = ""
                    for phase in phases:
                        sample_options = {} if asr_samples is None else {"sample_percentage": asr_samples}
                        new_transcript = _generate_asr_transcript(
                            movie_path,
                            asr_engine,
                            asr_model,
                            phase,
                            save_asr_audio=getattr(args, "save_asr_audio", False),
                            refine_asr=getattr(args, "alass_asr", True),
                            **sample_options,
                        )
                        if new_transcript:
                            transcript = (
                                new_transcript
                                if not transcript and len(phases) == 1
                                else merge_transcripts(transcript, new_transcript)
                            )
                    if not transcript:
                        log.warning("%s | ASR did not produce a usable English transcript", _video_label(movie_path))
                    else:
                        if getattr(args, "alass_asr", True):
                            transcript = _align_asr_transcript_to_audio(movie_path, transcript)
                        _save_asr_transcript(
                            movie_path,
                            transcript,
                            asr_engine,
                            asr_model,
                            args.subdir,
                            args.suffix,
                        )
            exit(EXIT_CODE_OK)
        if benchmark:
            if args.no_sync or getattr(args, "update", False):
                raise ValueError("--benchmark cannot be used with --no-sync or --update")
            if path.isdir(args.movie_path):
                if args.target or args.hash:
                    raise ValueError("--target and --hash are only supported for one benchmark video")
                if args.src is not None and not path.isdir(args.src):
                    raise ValueError("--src must be a subtitle directory when benchmarking a video directory")
                movie_paths = _collect_video_files(path.abspath(args.movie_path))
            else:
                movie_path = path.abspath(args.movie_path)
                if not path.isfile(movie_path):
                    log.error("No such file: {}".format(movie_path))
                    exit(EXIT_CODE_NO_SUCH_MOVIE)
                movie_paths = [movie_path]
            if not movie_paths:
                log.error("No supported video files found in {}".format(args.movie_path))
                exit(EXIT_CODE_NO_SUCH_MOVIE)
            use_browser_catalog = args.src is None and args.browser_catalog is not False
            browser_context = NapiprojektBrowserCatalog() if use_browser_catalog else nullcontext(None)
            with browser_context as browser_catalog:
                exit_code = EXIT_CODE_OK
                for movie_path in movie_paths:
                    exit_code = max(exit_code, _run_benchmark_movie(movie_path, args, browser_catalog))
            exit(exit_code)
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
