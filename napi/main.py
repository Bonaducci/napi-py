import argparse
import logging
import os
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import nullcontext
from os import path
from typing import List, Optional, Tuple

from napi import NapiPy
from napi.browser_catalog import NapiprojektBrowserCatalog
from napi.catalog import (
    CatalogError,
    get_video_duration,
    get_video_frame_rate,
    parse_video_name,
    rank_candidates_by_duration,
    search_candidates,
)
from napi.encoding import decode_subs, encode_subs
from napi.logging_utils import PROGRESS_LEVEL
from napi.store_subs import get_target_path_for_subtitle
from napi.subtitle_format import convert_subtitle_to_srt, is_microdvd_subtitle, normalize_legacy_italics
from napi.subtitle_sync import append_signature, read_reference_subtitles, synchronize_subtitle_file

EXIT_CODE_OK = 0
EXIT_CODE_WRONG_ARGS = 1
EXIT_CODE_NO_SUCH_MOVIE = 2
EXIT_SUBS_NOT_FOUND = 4
EXIT_CODE_FAILED = 5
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
    return parser.parse_args()


def _collect_video_files(folder_path: str) -> List[str]:
    movie_paths = []
    for current_path, directories, filenames in os.walk(folder_path):
        directories.sort(key=str.casefold)
        for filename in sorted(filenames, key=str.casefold):
            if path.splitext(filename)[1].lower() in VIDEO_EXTENSIONS:
                movie_paths.append(path.join(current_path, filename))
    return movie_paths


def _video_details(movie_path: str) -> str:
    title, _, season, episode, year = parse_video_name(movie_path)
    details = "Title: {}".format(title)
    if season is not None and episode is not None:
        details += " | Episode: S{:02d}E{:02d}".format(season, episode)
    elif year is not None:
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
) -> None:
    log = logging.getLogger()
    if lang not in ("pol", "eng"):
        raise ValueError("Unsupported subtitle language: {}".format(lang))
    movie_path = path.abspath(movie_path)
    subtitles_path = path.abspath(
        subtitles_path or get_target_path_for_subtitle(movie_path, subdir=subdir, suffix=suffix)
    )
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
                src_enc, tgt_src, tmp_file = napi_client.download_subs(movie_hash, use_enc=from_enc, lang=lang)
            else:
                source_path = _resolve_source_subtitle(src, movie_path, lang)
                log.info("Using source subtitle %s\n%s", source_path, details)
                src_enc, tgt_src, tmp_file = _stage_source_subtitle(source_path, use_enc=from_enc)
            if src is None and tmp_file is None:
                video_duration = get_video_duration(movie_path)
                try:
                    candidates = (
                        browser_catalog.search_candidates(movie_path)
                        if browser_catalog is not None
                        else search_candidates(movie_path, catalog_url=catalog_url)
                    )
                except CatalogError as error:
                    log.warning("Napiprojekt catalog search failed: %s", error)
                    candidates = []
                    if browser_catalog is not None:
                        try:
                            candidates = search_candidates(movie_path, catalog_url=catalog_url)
                        except CatalogError as fallback_error:
                            log.warning("Direct Napiprojekt catalog fallback failed: %s", fallback_error)
                if candidates and all(candidate.downloads is None for candidate in candidates):
                    log.warning(
                        "Napiprojekt did not expose download counts; using runtime closeness to rank candidates"
                    )
                for candidate in rank_candidates_by_duration(candidates, video_duration):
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
                with open(tmp_file, "r", encoding="utf-8-sig") as subtitle_file:
                    downloaded_subtitles = subtitle_file.read()
                frame_rate = get_video_frame_rate(movie_path) if is_microdvd_subtitle(downloaded_subtitles) else None
                subtitle_format, converted_subtitles = convert_subtitle_to_srt(downloaded_subtitles, frame_rate)
                if subtitle_format != "unknown":
                    with open(tmp_file, "w", encoding="utf-8", newline="\n") as subtitle_file:
                        subtitle_file.write(converted_subtitles)
                    if subtitle_format == "MicroDVD" and frame_rate is not None:
                        log.log(
                            PROGRESS_LEVEL,
                            "Converted frame-based subtitles to SRT using the video's %.3f fps",
                            frame_rate,
                        )
                    elif subtitle_format != "SubRip/WebVTT":
                        log.log(PROGRESS_LEVEL, "Converted %s subtitles to SRT", subtitle_format)
                else:
                    log.warning("Downloaded subtitle format is not recognized; saving without format conversion")
                if sync_subtitles:
                    references = read_reference_subtitles(movie_path)
                    if references:
                        synchronize_subtitle_file(tmp_file, references, movie_path=movie_path, language=lang)
                    else:
                        log.log(PROGRESS_LEVEL, "No original subtitle tracks found; skipping timestamp synchronization")
                else:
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
    else:
        log.error("No such file: {}".format(movie_path))
        exit(EXIT_CODE_NO_SUCH_MOVIE)


def cli_main():
    log = logging.getLogger()
    try:
        args = _parse_args()
        setup_logger(logging.DEBUG if args.debug else PROGRESS_LEVEL)
        if path.isdir(args.movie_path):
            if args.target or args.hash or args.catalog_url:
                raise ValueError("--target, --hash, and --catalog-url are only supported for a single video file")
            if args.src is not None and not path.isdir(args.src):
                raise ValueError("--src must be a subtitle directory when processing a video directory")
            movie_paths = _collect_video_files(path.abspath(args.movie_path))
            if not movie_paths:
                log.error("No supported video files found in {}".format(args.movie_path))
                exit(EXIT_CODE_NO_SUCH_MOVIE)
            pending_paths = []
            for movie_path in movie_paths:
                subtitle_path = get_target_path_for_subtitle(movie_path, subdir=args.subdir, suffix=args.suffix)
                if path.exists(subtitle_path) and args.src is None:
                    try:
                        if args.no_sync:
                            if args.signature is not None:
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
                            log.info(
                                "Processing existing subtitles for %s\n%s",
                                path.basename(movie_path),
                                _video_details(movie_path),
                            )
                            log.log(
                                PROGRESS_LEVEL,
                                "Rechecking synchronization for existing subtitle: %s",
                                movie_path,
                            )
                            references = read_reference_subtitles(movie_path)
                            if references:
                                synchronize_subtitle_file(
                                    subtitle_path, references, movie_path=movie_path, language=args.lang
                                )
                            else:
                                log.log(
                                    PROGRESS_LEVEL,
                                    "No original subtitle tracks found; leaving existing subtitle unchanged",
                                )
                        if args.signature is not None and append_signature(subtitle_path, args.signature):
                            log.log(PROGRESS_LEVEL, "Appended subtitle signature")
                    except (OSError, subprocess.SubprocessError, ValueError) as error:
                        log.error("Could not update existing subtitle for %s: %s", movie_path, error)
                else:
                    pending_paths.append(movie_path)
            if not pending_paths:
                log.log(PROGRESS_LEVEL, "No videos need subtitles")
                exit(EXIT_CODE_OK)

            browser_context = (
                NapiprojektBrowserCatalog()
                if args.src is None and args.browser_catalog is not False
                else nullcontext(None)
            )
            exit_code = EXIT_CODE_OK
            with browser_context as browser_catalog:
                for movie_path in pending_paths:
                    try:
                        main(
                            movie_path,
                            from_enc=args.from_enc,
                            browser_catalog=browser_catalog,
                            sync_subtitles=not args.no_sync,
                            signature=args.signature,
                            subdir=args.subdir,
                            suffix=args.suffix,
                            src=args.src,
                            lang=args.lang,
                        )
                    except SystemExit as error:
                        code = error.code if isinstance(error.code, int) else EXIT_CODE_FAILED
                        if code != EXIT_CODE_OK:
                            log.error("Subtitle processing failed for %s (exit code %s)", movie_path, code)
                            exit_code = max(exit_code, code)
            exit(exit_code)

        if args.src is not None and (args.hash or args.catalog_url):
            raise ValueError("--hash and --catalog-url cannot be used with --src")
        use_browser_catalog = args.src is None and args.browser_catalog and not args.catalog_url
        browser_context = NapiprojektBrowserCatalog() if use_browser_catalog else nullcontext(None)
        with browser_context as browser_catalog:
            main(
                args.movie_path,
                subtitles_path=args.target,
                use_hash=args.hash,
                from_enc=args.from_enc,
                catalog_url=args.catalog_url,
                browser_catalog=browser_catalog,
                sync_subtitles=not args.no_sync,
                signature=args.signature,
                subdir=args.subdir,
                suffix=args.suffix,
                src=args.src,
                lang=args.lang,
            )
    except Exception as e:
        log.error("Parameters error: {}".format(e))
        exit(EXIT_CODE_WRONG_ARGS)
    exit(EXIT_CODE_OK)
