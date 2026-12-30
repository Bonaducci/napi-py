import importlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from statistics import median
from threading import Lock
from typing import Callable, Dict, Iterator, List, Optional, Set, Tuple

from napi.catalog import parse_video_name
from napi.encoding import decode_subs
from napi.logging_utils import PROGRESS_LEVEL
from napi.media_tools import find_executable
from napi.store_subs import get_target_path_for_subtitle
from napi.subprocess_utils import run_interruptible
from napi.subtitle_format import normalize_ocr_subtitle_markup

log = logging.getLogger(__name__)
_translation_lock = Lock()
_media_extraction_lock = Lock()
TIMESTAMP_PATTERN = re.compile(
    r"(?P<start>(?:\d{2}:)?\d{2}:\d{2}[,.]\d{3})\s*-->\s*" r"(?P<end>(?:\d{2}:)?\d{2}:\d{2}[,.]\d{3})"
)
DURATION_MARKUP_PATTERN = re.compile(r"<[^>]*>|{\\[^}]*}")
MIN_CUE_DURATION_SECONDS = 1.0
MAX_CUE_DURATION_SECONDS = 7.0
MIN_CUE_CHARACTERS_PER_SECOND = 5.0
MAX_CUE_CHARACTERS_PER_SECOND = 20.0
MIN_CUE_GAP_SECONDS = 0.05
MIN_SYNC_SCALE = 0.95
MAX_SYNC_SCALE = 1.05
START_MATCH_TOLERANCE_SECONDS = 2.5
BITMAP_SUBTITLE_CODECS = {"dvd_subtitle", "dvb_subtitle", "hdmv_pgs_subtitle", "xsub"}
UNKNOWN_TRACK_LANGUAGES = {"", "mis", "mul", "und", "unknown", "zxx"}
ENGLISH_SAMPLE_WORDS = {
    "and",
    "are",
    "because",
    "been",
    "but",
    "can",
    "could",
    "did",
    "do",
    "does",
    "for",
    "from",
    "had",
    "has",
    "have",
    "he",
    "her",
    "him",
    "his",
    "how",
    "if",
    "into",
    "is",
    "it",
    "its",
    "not",
    "of",
    "on",
    "our",
    "said",
    "she",
    "that",
    "the",
    "their",
    "them",
    "there",
    "they",
    "this",
    "to",
    "was",
    "we",
    "were",
    "what",
    "when",
    "where",
    "who",
    "will",
    "with",
    "would",
    "you",
    "your",
}


def _video_label(movie_path: str) -> str:
    title, _, season, episode, year = parse_video_name(movie_path)
    if season is not None and episode is not None:
        return "{} S{:02d}E{:02d}".format(title, season, episode).strip()
    if year is not None:
        return "{} {}".format(title, year).strip()
    return title or os.path.splitext(os.path.basename(movie_path))[0]


def _video_log_prefix(movie_path: Optional[str]) -> str:
    return "{} | ".format(_video_label(movie_path)) if movie_path else ""


class Cue:
    def __init__(self, start: float, end: float, text: str) -> None:
        self.start = start
        self.end = end
        self.text = text


def _timestamp_seconds(value: str) -> float:
    value = value.replace(",", ".")
    parts = value.split(":")
    if len(parts) == 2:
        hours_text = "0"
        minutes, seconds = parts
    else:
        hours_text, minutes, seconds = parts
    return int(hours_text) * 3600 + int(minutes) * 60 + float(seconds)


def _format_timestamp(value: float) -> str:
    milliseconds = max(0, int(round(value * 1000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return "{:02d}:{:02d}:{:02d},{:03d}".format(hours, minutes, seconds, milliseconds)


def parse_subtitles(content: str) -> List[Cue]:
    cues = []
    lines = content.lstrip("\ufeff").splitlines()
    index = 0
    while index < len(lines):
        match = TIMESTAMP_PATTERN.search(lines[index])
        if match is None:
            index += 1
            continue
        start = _timestamp_seconds(match.group("start"))
        end = _timestamp_seconds(match.group("end"))
        text = []
        index += 1
        while index < len(lines) and lines[index].strip():
            text.append(lines[index].strip())
            index += 1
        cues.append(Cue(start, end, "\n".join(text)))
    return cues


def _normalized_words(text: str) -> List[str]:
    text = re.sub(r"<[^>]+>", " ", text)
    return re.findall(r"\w+", text.casefold())


def _is_english_text_reference(name: str) -> bool:
    if name.startswith(("asr:", "whisperx:")):
        return True
    if name.startswith("embedded: OCR English "):
        return True
    if not name.startswith("embedded:") or "image subtitle start times" in name:
        return False
    return bool({"english", "eng", "en"}.intersection(_normalized_words(name)))


def _match_start_times(
    reference_times: List[float], candidate_times: List[float], scale: float, offset: float
) -> List[Tuple[float, float]]:
    matches = []
    reference_index = 0
    candidate_index = 0
    while reference_index < len(reference_times) and candidate_index < len(candidate_times):
        candidate_time = scale * candidate_times[candidate_index] + offset
        reference_time = reference_times[reference_index]
        difference = candidate_time - reference_time
        if abs(difference) <= START_MATCH_TOLERANCE_SECONDS:
            matches.append((candidate_times[candidate_index], reference_time))
            reference_index += 1
            candidate_index += 1
        elif difference < 0:
            candidate_index += 1
        else:
            reference_index += 1
    return matches


def _fit_transform(anchors: List[Tuple[float, float]]) -> Optional[Tuple[float, float]]:
    candidate_mean = sum(pair[0] for pair in anchors) / len(anchors)
    reference_mean = sum(pair[1] for pair in anchors) / len(anchors)
    variance = sum((pair[0] - candidate_mean) ** 2 for pair in anchors)
    if not variance:
        return None
    scale = (
        sum(
            (candidate_time - candidate_mean) * (reference_time - reference_mean)
            for candidate_time, reference_time in anchors
        )
        / variance
    )
    if not MIN_SYNC_SCALE <= scale <= MAX_SYNC_SCALE:
        return None
    return scale, reference_mean - scale * candidate_mean


def _estimate_start_transform(reference: List[Cue], candidate: List[Cue]) -> Optional[Tuple[float, float, int]]:
    reference_times = sorted(cue.start for cue in reference)
    candidate_times = sorted(cue.start for cue in candidate)
    if min(len(reference_times), len(candidate_times)) < 3:
        return None

    quantiles = [index / 20 for index in range(1, 20)]
    reference_quantiles = [reference_times[round(q * (len(reference_times) - 1))] for q in quantiles]
    candidate_quantiles = [candidate_times[round(q * (len(candidate_times) - 1))] for q in quantiles]
    minimum_matches = min(len(reference_times), max(3, int(min(len(reference_times), len(candidate_times)) * 0.1)))
    best = None

    for scale_step in range(201):
        scale = MIN_SYNC_SCALE + scale_step * 0.0005
        offset = median(
            reference_time - scale * candidate_time
            for candidate_time, reference_time in zip(candidate_quantiles, reference_quantiles)
        )
        anchors = _match_start_times(reference_times, candidate_times, scale, offset)
        if len(anchors) < minimum_matches:
            continue
        errors = [abs(reference_time - (scale * candidate_time + offset)) for candidate_time, reference_time in anchors]
        score = (len(anchors), -median(errors), -abs(scale - 1.0))
        if best is None or score > best[0]:
            best = (score, scale, offset)

    if best is None:
        return None

    scale, offset = best[1], best[2]
    identity_anchors = _match_start_times(reference_times, candidate_times, 1.0, 0.0)
    best_anchors = _match_start_times(reference_times, candidate_times, scale, offset)
    identity_error = (
        median(abs(reference_time - candidate_time) for candidate_time, reference_time in identity_anchors)
        if identity_anchors
        else float("inf")
    )
    best_error = median(
        abs(reference_time - (scale * candidate_time + offset)) for candidate_time, reference_time in best_anchors
    )
    minimum_gain = max(3, int(min(len(reference_times), len(candidate_times)) * 0.02))
    if len(best_anchors) < len(identity_anchors) + minimum_gain and identity_error - best_error < 0.75:
        return None

    anchors = []
    for _ in range(4):
        anchors = _match_start_times(reference_times, candidate_times, scale, offset)
        if len(anchors) < minimum_matches:
            return None
        fitted = _fit_transform(anchors)
        if fitted is None:
            return None
        scale, offset = fitted
        residuals = [reference_time - (scale * candidate_time + offset) for candidate_time, reference_time in anchors]
        residual_center = median(residuals)
        median_deviation = median(abs(residual - residual_center) for residual in residuals)
        cutoff = min(START_MATCH_TOLERANCE_SECONDS, max(0.5, 3 * 1.4826 * median_deviation))
        anchors = [pair for pair, residual in zip(anchors, residuals) if abs(residual - residual_center) <= cutoff]
        if len(anchors) < minimum_matches:
            return None
        fitted = _fit_transform(anchors)
        if fitted is None:
            return None
        scale, offset = fitted

    final_anchors = _match_start_times(reference_times, candidate_times, scale, offset)
    if len(final_anchors) < minimum_matches:
        return None
    return scale, offset, len(final_anchors)


def _estimate_text_transform(reference: List[Cue], candidate: List[Cue]) -> Optional[Tuple[float, float, int]]:
    reference_text = [(word, index) for index, cue in enumerate(reference) for word in _normalized_words(cue.text)]
    candidate_text = [(word, index) for index, cue in enumerate(candidate) for word in _normalized_words(cue.text)]
    matcher = SequenceMatcher(
        None,
        [word for word, _ in reference_text],
        [word for word, _ in candidate_text],
        autojunk=False,
    )
    matched_cue_pairs = set()
    last_candidate_index = -1
    last_reference_index = -1
    for block in matcher.get_matching_blocks():
        if block.size < 2:
            continue
        for match_offset in range(block.size):
            candidate_index = candidate_text[block.b + match_offset][1]
            reference_index = reference_text[block.a + match_offset][1]
            if candidate_index > last_candidate_index and reference_index > last_reference_index:
                matched_cue_pairs.add((candidate_index, reference_index))
                last_candidate_index = candidate_index
                last_reference_index = reference_index

    anchors = [
        (candidate[candidate_index].start, reference[reference_index].start)
        for candidate_index, reference_index in matched_cue_pairs
    ]
    minimum_consensus = max(3, len(matched_cue_pairs) // 7)
    best = None
    for scale_step in range(201):
        scale = MIN_SYNC_SCALE + scale_step * 0.0005
        offsets = sorted(reference_time - scale * candidate_time for candidate_time, reference_time in anchors)
        left = 0
        window = (0, float("inf"), 0, 0)
        for right, offset in enumerate(offsets):
            while offset - offsets[left] > START_MATCH_TOLERANCE_SECONDS * 2:
                left += 1
            count = right - left + 1
            spread = offset - offsets[left]
            if count > window[0] or (count == window[0] and spread < window[1]):
                window = (count, spread, left, right)

        if window[0] < minimum_consensus:
            continue
        offset = median(offsets[window[2] : window[3] + 1])
        inliers = [
            (candidate_time, reference_time)
            for candidate_time, reference_time in anchors
            if abs(reference_time - (scale * candidate_time + offset)) <= START_MATCH_TOLERANCE_SECONDS
        ]
        errors = [abs(reference_time - (scale * candidate_time + offset)) for candidate_time, reference_time in inliers]
        score = (len(inliers), -median(errors), -abs(scale - 1.0))
        if best is None or score > best[0]:
            best = (score, scale, offset, inliers)

    if best is not None:
        _, scale, offset, inliers = best
        for _ in range(4):
            fitted = _fit_transform(inliers)
            if fitted is None:
                return None
            scale, offset = fitted
            refined = [
                (candidate_time, reference_time)
                for candidate_time, reference_time in anchors
                if abs(reference_time - (scale * candidate_time + offset)) <= START_MATCH_TOLERANCE_SECONDS
            ]
            if len(refined) < minimum_consensus:
                return None
            if refined == inliers:
                inliers = refined
                break
            inliers = refined
        return scale, offset, len(matched_cue_pairs)

    return None


def _estimate_text_cue_matches(reference: List[Cue], candidate: List[Cue]) -> List[Tuple[int, int]]:
    reference_text = [(word, index) for index, cue in enumerate(reference) for word in _normalized_words(cue.text)]
    candidate_text = [(word, index) for index, cue in enumerate(candidate) for word in _normalized_words(cue.text)]
    matcher = SequenceMatcher(
        None,
        [word for word, _ in reference_text],
        [word for word, _ in candidate_text],
        autojunk=False,
    )
    pair_counts: Dict[Tuple[int, int], int] = {}
    last_candidate_word = -1
    last_reference_word = -1
    for block in matcher.get_matching_blocks():
        if block.size < 2:
            continue
        for match_offset in range(block.size):
            candidate_word = block.b + match_offset
            reference_word = block.a + match_offset
            candidate_index = candidate_text[block.b + match_offset][1]
            reference_index = reference_text[block.a + match_offset][1]
            if candidate_word > last_candidate_word and reference_word > last_reference_word:
                pair = candidate_index, reference_index
                pair_counts[pair] = pair_counts.get(pair, 0) + 1
                last_candidate_word = candidate_word
                last_reference_word = reference_word

    matches_by_candidate: Dict[int, List[Tuple[int, int]]] = {}
    for (candidate_index, reference_index), match_count in pair_counts.items():
        matches_by_candidate.setdefault(candidate_index, []).append((reference_index, match_count))

    best_matches = []
    for candidate_index, matches in matches_by_candidate.items():
        highest_count = max(match_count for _, match_count in matches)
        best = [reference_index for reference_index, match_count in matches if match_count == highest_count]
        if len(best) == 1:
            best_matches.append((candidate_index, best[0], highest_count))

    selected = []
    used_references = set()
    for candidate_index, reference_index, match_count in sorted(best_matches, key=lambda match: -match[2]):
        if reference_index not in used_references:
            selected.append((candidate_index, reference_index, match_count))
            used_references.add(reference_index)

    monotonic_matches = []
    last_reference_index = -1
    for candidate_index, reference_index, _ in sorted(selected):
        if reference_index > last_reference_index:
            monotonic_matches.append((candidate_index, reference_index))
            last_reference_index = reference_index
    return monotonic_matches


def _has_distributed_asr_alignment(reference: List[Cue], candidate: List[Cue], scale: float, offset: float) -> bool:
    matched_pairs = _estimate_text_cue_matches(reference, candidate)
    aligned = [
        (candidate[candidate_index].start, reference[reference_index].start)
        for candidate_index, reference_index in matched_pairs
        if abs(reference[reference_index].start - (scale * candidate[candidate_index].start + offset))
        <= START_MATCH_TOLERANCE_SECONDS
    ]
    if len(aligned) < 12:
        return False
    reference_span = max(reference_time for _, reference_time in aligned) - min(
        reference_time for _, reference_time in aligned
    )
    candidate_span = max(candidate_time for candidate_time, _ in aligned) - min(
        candidate_time for candidate_time, _ in aligned
    )
    subtitle_span = max(reference[-1].start, candidate[-1].start) - min(reference[0].start, candidate[0].start)
    minimum_span = min(600.0, max(120.0, subtitle_span * 0.25))
    return reference_span >= minimum_span and candidate_span >= minimum_span


def _correct_candidate_starts_from_reference(
    candidate: List[Cue],
    reference: List[Cue],
    cue_matches: List[Tuple[int, int]],
    scale: float = 1.0,
    offset: float = 0.0,
) -> Optional[Tuple[List[Cue], int, float]]:
    if len(cue_matches) < 3:
        return None

    offsets_by_time: Dict[float, List[float]] = {}
    for candidate_index, reference_index in cue_matches:
        candidate_time = candidate[candidate_index].start
        fitted_time = scale * candidate_time + offset
        offsets_by_time.setdefault(candidate_time, []).append(reference[reference_index].start - fitted_time)
    anchors = sorted((time, median(offsets)) for time, offsets in offsets_by_time.items())
    if len(anchors) < 3:
        return None

    global_center = median(value for _, value in anchors)
    global_deviation = median(abs(value - global_center) for _, value in anchors)
    filtered_anchors = []
    for index, anchor in enumerate(anchors):
        neighbors = anchors[max(0, index - 2) : index] + anchors[index + 1 : index + 3]
        center = median(value for _, value in neighbors)
        deviation = median(abs(value - center) for _, value in neighbors)
        outlier_limit = max(1.0, 3 * 1.4826 * deviation, 3 * 1.4826 * global_deviation)
        if abs(anchor[1] - center) <= outlier_limit:
            filtered_anchors.append(anchor)
    if len(filtered_anchors) < 5:
        return None

    candidate_span = max(cue.start for cue in candidate) - min(cue.start for cue in candidate)
    required_anchor_span = min(600.0, max(30.0, candidate_span * 0.2))
    if filtered_anchors[-1][0] - filtered_anchors[0][0] < required_anchor_span:
        return None
    anchors = filtered_anchors

    def offset_at(time: float) -> float:
        if time <= anchors[0][0]:
            return anchors[0][1]
        if time >= anchors[-1][0]:
            return anchors[-1][1]
        for (left_time, left_offset), (right_time, right_offset) in zip(anchors, anchors[1:]):
            if time <= right_time:
                fraction = (time - left_time) / (right_time - left_time)
                return left_offset + fraction * (right_offset - left_offset)
        return anchors[-1][1]

    corrected = []
    adjusted_count = 0
    maximum_adjustment = 0.0
    for cue in candidate:
        local_offset = offset_at(cue.start)
        start = max(0.0, scale * cue.start + offset + local_offset)
        end = max(start, start + cue.end - cue.start)
        corrected.append(Cue(start, end, cue.text))
        if abs(start - cue.start) >= 0.001:
            adjusted_count += 1
        maximum_adjustment = max(maximum_adjustment, abs(start - cue.start))
    return corrected, adjusted_count, maximum_adjustment


def _estimate_transform(reference: List[Cue], candidate: List[Cue]) -> Optional[Tuple[float, float, int]]:
    return _estimate_text_transform(reference, candidate) or _estimate_start_transform(reference, candidate)


class _SingleSentenceBoundary:
    def split_sentences(self, text: str) -> List[str]:
        return [text] if text.strip() else []


def _get_installed_translation_languages(translate_module):
    argos_logger = logging.getLogger("argostranslate.utils")
    previous_log_level = argos_logger.level
    argos_logger.setLevel(logging.WARNING)
    try:
        return translate_module.get_installed_languages()
    finally:
        argos_logger.setLevel(previous_log_level)


def _translate_polish_candidate(candidate: List[Cue]) -> Optional[List[Cue]]:
    with _translation_lock:
        return _translate_polish_candidate_locked(candidate)


def _translate_polish_candidate_locked(candidate: List[Cue]) -> Optional[List[Cue]]:
    try:
        package = importlib.import_module("argostranslate.package")
        translate = importlib.import_module("argostranslate.translate")
        requests = importlib.import_module("requests")
    except ImportError as error:
        log.warning("Local Polish-to-English translation is unavailable: %s", error)
        return None

    request_error = requests.exceptions.RequestException
    try:
        languages = _get_installed_translation_languages(translate)
        source_language = next((language for language in languages if language.code == "pl"), None)
        target_language = next((language for language in languages if language.code == "en"), None)
        translator = (
            source_language.get_translation(target_language)
            if source_language is not None and target_language is not None
            else None
        )
        if translator is None:
            model = next(
                (item for item in package.get_available_packages() if item.from_code == "pl" and item.to_code == "en"),
                None,
            )
            if model is None:
                log.warning("No local Polish-to-English translation model is available")
                return None
            log.log(PROGRESS_LEVEL, "Downloading the local Polish-to-English translation model")
            package.install_from_path(model.download())
            languages = _get_installed_translation_languages(translate)
            source_language = next((language for language in languages if language.code == "pl"), None)
            target_language = next((language for language in languages if language.code == "en"), None)
            translator = (
                source_language.get_translation(target_language)
                if source_language is not None and target_language is not None
                else None
            )
        if translator is None:
            log.warning("The local Polish-to-English translation model could not be initialized")
            return None

        underlying = translator
        while getattr(underlying, "underlying", None) is not None:
            underlying = underlying.underlying
        if not hasattr(underlying, "sentencizer"):
            log.warning("The local translation model has an unsupported sentence segmenter")
            return None
        underlying.sentencizer = _SingleSentenceBoundary()

        argos_logger = logging.getLogger("argostranslate.utils")
        previous_log_level = argos_logger.level
        argos_logger.setLevel(logging.WARNING)
        cache = {}
        translated = []
        try:
            for cue in candidate:
                text = re.sub(r"<[^>]+>", " ", cue.text)
                text = " ".join(text.split())
                pieces = [piece.strip() for piece in re.split(r"(?<=[.!?])\s+", text) if piece.strip()]
                translated_text = []
                for piece in pieces:
                    if piece not in cache:
                        cache[piece] = translator.translate(piece)
                    translated_text.append(cache[piece])
                translated.append(Cue(cue.start, cue.end, " ".join(translated_text)))
        finally:
            argos_logger.setLevel(previous_log_level)
        return translated
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, request_error) as error:
        log.warning("Local Polish-to-English translation failed: %s", error)
        return None


def _ocr_worker_count(concurrent_jobs: int) -> int:
    process_cpu_count = getattr(os, "process_cpu_count", None)
    cpu_count = process_cpu_count() if process_cpu_count is not None else os.cpu_count()
    cpu_count = cpu_count or os.cpu_count() or 1
    return max(1, min(50, cpu_count // max(1, concurrent_jobs)))


@dataclass
class OcrTrackBatch:
    directory: tempfile.TemporaryDirectory[str]
    sup_paths: Dict[int, str]
    sample_streams: Set[int] = field(default_factory=set)
    english_streams: Set[int] = field(default_factory=set)
    ocr_language: str = "en"
    vobsub_streams: Set[int] = field(default_factory=set)

    def cleanup(self) -> None:
        self.directory.cleanup()


def _pgsrip_python(movie_path: Optional[str] = None) -> str:
    marker_path = os.path.join(sys.prefix, "napi-pgsrip-python.txt")
    prefix = _video_log_prefix(movie_path)
    try:
        with open(marker_path, "r", encoding="utf-8") as marker_file:
            gpu_python = marker_file.read().strip()
    except FileNotFoundError:
        return sys.executable
    except OSError as error:
        log.warning("%sCould not read the configured GPU OCR environment: %s", prefix, error)
        return sys.executable

    if gpu_python and os.path.isfile(gpu_python):
        log.log(PROGRESS_LEVEL, "%sUsing DirectML GPU environment for embedded subtitle OCR", prefix)
        return gpu_python

    log.warning("%sConfigured GPU OCR interpreter is unavailable; using the current Python environment", prefix)
    return sys.executable


def _is_language_track(stream: Dict, expected_language: str) -> Optional[bool]:
    language_tags = {
        "eng": {"en", "eng", "english"},
        "pol": {"pl", "pol", "polish", "polski"},
    }
    language_titles = {
        "eng": r"(?<![a-z])(?:eng|english)(?![a-z])",
        "pol": r"(?<![a-z])(?:pol|polish|polski|polska|polskie)(?![a-z])",
    }
    if expected_language not in language_tags:
        raise ValueError("Unsupported subtitle language: {}".format(expected_language))
    tags = stream.get("tags") or {}
    language = str(tags.get("language") or "").strip().casefold().replace("_", "-")
    primary_language = language.split("-", 1)[0]
    if primary_language in language_tags[expected_language]:
        return True
    if language and language not in UNKNOWN_TRACK_LANGUAGES:
        return False

    title = str(tags.get("title") or "").casefold()
    if re.search(language_titles[expected_language], title):
        return True
    for other_language, pattern in language_titles.items():
        if other_language != expected_language and re.search(pattern, title):
            return False
    return None


def _is_english_track(stream: Dict) -> Optional[bool]:
    return _is_language_track(stream, "eng")


def _sample_is_clearly_non_english(text: str) -> bool:
    letters = [character for character in text if character.isalpha()]
    if len(letters) < 12:
        return False

    non_latin_letters = sum("LATIN" not in unicodedata.name(character, "") for character in letters)
    if non_latin_letters / len(letters) >= 0.5:
        return True

    words = re.findall(r"[a-z]+", text.casefold())
    return len(words) >= 24 and not ENGLISH_SAMPLE_WORDS.intersection(words)


def _sample_ocr_tracks(movie_path: str, extracted_tracks: OcrTrackBatch, pgsrip_python: str) -> Dict[int, str]:
    prefix = _video_log_prefix(movie_path)
    tracks = [
        (stream_index, sup_path)
        for stream_index, sup_path in extracted_tracks.sup_paths.items()
        if stream_index in extracted_tracks.sample_streams and os.path.isfile(sup_path)
    ]
    if not tracks:
        return {}

    command = [pgsrip_python, "-m", "napi.pgsrip_runner", "probe", "--workers", "1"]
    command.extend("{}={}".format(stream_index, sup_path) for stream_index, sup_path in tracks)
    try:
        result = run_interruptible(
            command,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        samples = json.loads(result.stdout)
        if not isinstance(samples, dict):
            raise ValueError("PGS OCR preflight returned invalid sample data")
        return {int(stream_index): str(text) for stream_index, text in samples.items()}
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        log.debug(
            "%sCould not sample PGS tracks for language detection; retaining them for full OCR: %s", prefix, error
        )
        return {}


def _read_vobsub_ocr_tracks(
    movie_path: str,
    stream_indices: Set[int],
    language: str,
    concurrent_jobs: int,
) -> Dict[int, str]:
    if not stream_indices:
        return {}
    prefix = _video_log_prefix(movie_path)
    command = [
        _pgsrip_python(movie_path),
        "-m",
        "napi.vobsub_ocr_runner",
        "--language",
        language,
        "--workers",
        str(_ocr_worker_count(concurrent_jobs)),
        "--streams",
        ",".join(str(index) for index in sorted(stream_indices)),
        movie_path,
    ]
    try:
        result = run_interruptible(
            command,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
        decoded = json.loads(result.stdout)
        if not isinstance(decoded, dict):
            raise ValueError("VobSub OCR returned invalid stream data")
        return {
            int(stream_index): text
            for stream_index, text in decoded.items()
            if str(stream_index).isdigit() and isinstance(text, str) and text.strip()
        }
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() if isinstance(error.stderr, str) and error.stderr.strip() else str(error)
        log.warning("%sCould not OCR embedded VobSub subtitles: %s", prefix, detail)
        return {}
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        log.warning("%sCould not OCR embedded VobSub subtitles: %s", prefix, error)
        return {}


def extract_ocr_tracks(
    movie_path: str,
    language: str = "eng",
    stream_indices: Optional[Set[int]] = None,
) -> Optional[OcrTrackBatch]:
    if language not in ("eng", "pol"):
        raise ValueError("Unsupported subtitle language: {}".format(language))
    prefix = _video_log_prefix(movie_path)
    ffprobe = find_executable("ffprobe")
    if ffprobe is None:
        log.warning("%sOCR of embedded image subtitles needs ffprobe; skipping OCR-based synchronization", prefix)
        return None

    with _media_extraction_lock:
        try:
            probe = run_interruptible(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "s",
                    "-show_entries",
                    "stream=index,codec_name:stream_tags=language,title",
                    "-of",
                    "json",
                    movie_path,
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                encoding="utf-8",
                errors="replace",
            )
            streams = json.loads(probe.stdout).get("streams", [])
        except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
            log.warning("%sCould not inspect embedded image subtitles for OCR: %s", prefix, error)
            return None

    bitmap_streams = [
        stream
        for stream in streams
        if stream.get("codec_name") in ("hdmv_pgs_subtitle", "dvd_subtitle") and stream.get("index") is not None
    ]
    if not bitmap_streams:
        return None

    ocr_language = "en" if language == "eng" else "pl"
    if stream_indices is not None:
        selected_streams = [
            stream
            for stream in bitmap_streams
            if stream["index"] in stream_indices and _is_language_track(stream, language) is True
        ]
        sample_streams = set()
    elif language == "eng":
        english_tracks = {stream["index"] for stream in bitmap_streams if _is_english_track(stream) is True}
        if english_tracks:
            selected_streams = [stream for stream in bitmap_streams if _is_english_track(stream) is not False]
            sample_streams = {
                stream["index"]
                for stream in selected_streams
                if stream.get("codec_name") == "hdmv_pgs_subtitle" and _is_english_track(stream) is None
            }
        else:
            selected_streams = bitmap_streams
            sample_streams = {
                stream["index"] for stream in selected_streams if stream.get("codec_name") == "hdmv_pgs_subtitle"
            }
    else:
        selected_streams = [stream for stream in bitmap_streams if _is_language_track(stream, language) is True]
        sample_streams = set()
    if not selected_streams:
        return None

    pgs_streams = [stream for stream in selected_streams if stream.get("codec_name") == "hdmv_pgs_subtitle"]
    vobsub_streams = {stream["index"] for stream in selected_streams if stream.get("codec_name") == "dvd_subtitle"}
    ffmpeg = find_executable("ffmpeg") if pgs_streams else None
    pgsrip = find_executable("pgsrip") if pgs_streams else None
    if pgs_streams and (ffmpeg is None or pgsrip is None):
        log.warning("%sPGS OCR needs ffmpeg and pgsrip; skipping OCR of PGS tracks", prefix)
        pgs_streams = []
        sample_streams.clear()
    if not pgs_streams and not vobsub_streams:
        return None

    skipped_stream_count = len(bitmap_streams) - len(selected_streams)
    if skipped_stream_count:
        log.log(
            PROGRESS_LEVEL,
            "%sSkipped %s bitmap tracks tagged as non-%s",
            prefix,
            skipped_stream_count,
            "English" if language == "eng" else "Polish",
        )

    temporary_directory = tempfile.TemporaryDirectory(prefix="napi-pgs-ocr-")
    try:
        sup_paths = {
            stream["index"]: os.path.join(
                temporary_directory.name, "stream-{}.{}.sup".format(stream["index"], ocr_language)
            )
            for stream in pgs_streams
        }
        if sup_paths and ffmpeg is not None:
            extraction_command = [ffmpeg, "-y", "-nostdin", "-hide_banner", "-v", "error", "-i", movie_path]
            for stream_index, sup_path in sup_paths.items():
                extraction_command.extend(["-map", "0:{}".format(stream_index), "-c:s", "copy", "-f", "sup", sup_path])
            try:
                with _media_extraction_lock:
                    run_interruptible(
                        extraction_command,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=600,
                    )
            except (OSError, subprocess.SubprocessError) as error:
                log.debug("%sCould not extract all PGS streams together; retrying individually: %s", prefix, error)
                for stream_index, sup_path in sup_paths.items():
                    try:
                        with _media_extraction_lock:
                            run_interruptible(
                                [
                                    ffmpeg,
                                    "-y",
                                    "-nostdin",
                                    "-hide_banner",
                                    "-v",
                                    "error",
                                    "-i",
                                    movie_path,
                                    "-map",
                                    "0:{}".format(stream_index),
                                    "-c:s",
                                    "copy",
                                    "-f",
                                    "sup",
                                    sup_path,
                                ],
                                check=True,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                timeout=600,
                            )
                    except (OSError, subprocess.SubprocessError) as stream_error:
                        log.debug(
                            "%sCould not extract embedded subtitle stream %s: %s",
                            prefix,
                            stream_index,
                            stream_error,
                        )
        english_streams = {stream["index"] for stream in selected_streams if _is_english_track(stream) is True}
        return OcrTrackBatch(
            directory=temporary_directory,
            sup_paths=sup_paths,
            sample_streams=sample_streams,
            english_streams=english_streams,
            ocr_language=ocr_language,
            vobsub_streams=vobsub_streams,
        )
    except BaseException:
        temporary_directory.cleanup()
        raise


def _iter_ocr_references(
    movie_path: str, concurrent_jobs: int, extracted_tracks: OcrTrackBatch
) -> Iterator[Tuple[int, str]]:
    prefix = _video_log_prefix(movie_path)
    pgsrip_python = _pgsrip_python(movie_path)
    sample_texts = _sample_ocr_tracks(movie_path, extracted_tracks, pgsrip_python)
    skipped_streams = {
        stream_index
        for stream_index in extracted_tracks.sample_streams
        if _sample_is_clearly_non_english(sample_texts.get(stream_index, ""))
    }
    if skipped_streams:
        log.log(
            PROGRESS_LEVEL,
            "%sSkipped full OCR for %s PGS tracks after sample language check",
            prefix,
            len(skipped_streams),
        )

    successful = 0
    for stream_index, sup_path in extracted_tracks.sup_paths.items():
        if stream_index in skipped_streams:
            continue
        try:
            run_interruptible(
                [
                    pgsrip_python,
                    "-m",
                    "napi.pgsrip_runner",
                    "rip",
                    "--language",
                    extracted_tracks.ocr_language,
                    "--workers",
                    str(_ocr_worker_count(concurrent_jobs)),
                    "--engine",
                    "rapidocr",
                    "--no-post-processor",
                    sup_path,
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=600,
            )
            srt_path = os.path.splitext(sup_path)[0] + ".srt"
            with open(srt_path, "r", encoding="utf-8-sig") as subtitle_file:
                text = normalize_ocr_subtitle_markup(subtitle_file.read())
        except (OSError, subprocess.SubprocessError) as error:
            log.debug("%sCould not OCR embedded subtitle stream %s: %s", prefix, stream_index, error)
            continue

        if parse_subtitles(text):
            successful += 1
            yield stream_index, text
    if extracted_tracks.sup_paths:
        candidate_count = len(extracted_tracks.sup_paths) - len(skipped_streams)
        if skipped_streams:
            log.log(
                PROGRESS_LEVEL,
                "%sOCR succeeded for %s/%s selected PGS tracks; %s skipped by language preflight",
                prefix,
                successful,
                candidate_count,
                len(skipped_streams),
            )
        else:
            log.log(
                PROGRESS_LEVEL,
                "%sOCR succeeded for %s/%s embedded PGS subtitle tracks",
                prefix,
                successful,
                len(extracted_tracks.sup_paths),
            )

    if extracted_tracks.vobsub_streams:
        vobsub_texts = _read_vobsub_ocr_tracks(
            movie_path,
            extracted_tracks.vobsub_streams,
            extracted_tracks.ocr_language,
            concurrent_jobs,
        )
        successful_vobsub = 0
        for stream_index, text in vobsub_texts.items():
            if parse_subtitles(text):
                successful_vobsub += 1
                yield stream_index, text
        log.log(
            PROGRESS_LEVEL,
            "%sOCR succeeded for %s/%s embedded VobSub subtitle tracks",
            prefix,
            successful_vobsub,
            len(extracted_tracks.vobsub_streams),
        )


def read_ocr_references(
    movie_path: str,
    concurrent_jobs: int = 1,
    extracted_tracks: Optional[OcrTrackBatch] = None,
) -> List[Tuple[str, str]]:
    owns_tracks = extracted_tracks is None
    extracted_tracks = extracted_tracks or extract_ocr_tracks(movie_path)
    if extracted_tracks is None:
        return []
    try:
        return [
            (
                "embedded: OCR {}stream {}".format(
                    "English " if stream_index in extracted_tracks.english_streams else "",
                    stream_index,
                ),
                text,
            )
            for stream_index, text in _iter_ocr_references(movie_path, concurrent_jobs, extracted_tracks)
        ]
    finally:
        if owns_tracks:
            extracted_tracks.cleanup()


def _read_ocr_reference(
    movie_path: str, translated_candidate: List[Cue], concurrent_jobs: int = 1
) -> Optional[Tuple[str, str]]:
    prefix = _video_log_prefix(movie_path)
    extracted_tracks = extract_ocr_tracks(movie_path)
    if extracted_tracks is None:
        return None
    try:
        for stream_index, text in _iter_ocr_references(movie_path, concurrent_jobs, extracted_tracks):
            ocr_cues = parse_subtitles(text)
            transform = _estimate_text_transform(ocr_cues, translated_candidate)
            minimum_matches = max(3, int(min(len(ocr_cues), len(translated_candidate)) * 0.05))
            if transform is None or transform[2] < minimum_matches:
                log.log(
                    PROGRESS_LEVEL,
                    "%sOCR text from stream %s did not match enough translated subtitle cues",
                    prefix,
                    stream_index,
                )
                continue
            description = "embedded: OCR stream {}".format(stream_index)
            log.log(
                PROGRESS_LEVEL,
                "%sOCR matched %s translated subtitle cues against embedded stream %s",
                prefix,
                transform[2],
                stream_index,
            )
            return description, text

        log.warning("%sOCR found no embedded subtitle track matching the downloaded Polish subtitles", prefix)
        return None
    finally:
        extracted_tracks.cleanup()


def _render_subtitles(cues: List[Cue], scale: float, offset: float) -> str:
    rendered = []
    for index, cue in enumerate(cues, 1):
        start = max(0.0, scale * cue.start + offset)
        end = max(start, scale * cue.end + offset)
        rendered.append(
            "{}\n{} --> {}\n{}".format(
                index,
                _format_timestamp(start),
                _format_timestamp(end),
                cue.text,
            )
        )
    return "\n\n".join(rendered) + "\n"


def normalize_cue_durations(cues: List[Cue]) -> Tuple[int, int, int, int]:
    original_ends = {id(cue): cue.end for cue in cues}
    for cue in cues:
        visible_text = DURATION_MARKUP_PATTERN.sub("", cue.text).replace("\n", " ")
        visible_characters = len(visible_text.strip())
        if not visible_characters:
            continue

        minimum_duration = max(
            MIN_CUE_DURATION_SECONDS,
            visible_characters / MAX_CUE_CHARACTERS_PER_SECOND,
        )
        maximum_duration = min(
            MAX_CUE_DURATION_SECONDS,
            max(
                MIN_CUE_DURATION_SECONDS,
                visible_characters / MIN_CUE_CHARACTERS_PER_SECOND,
            ),
        )
        current_duration = max(0.0, cue.end - cue.start)
        cue.end = cue.start + min(max(current_duration, minimum_duration), maximum_duration)

    overlapping_cues = 0
    ordered_cues = sorted(cues, key=lambda cue: (cue.start, cue.end))
    for cue, next_cue in zip(ordered_cues, ordered_cues[1:]):
        latest_end = next_cue.start - MIN_CUE_GAP_SECONDS
        if cue.end <= latest_end:
            continue
        if latest_end <= cue.start:
            overlapping_cues += 1
            continue
        cue.end = latest_end
        overlapping_cues += 1

    shortened = sum(cue.end < original_ends[id(cue)] - 0.001 for cue in cues)
    extended = sum(cue.end > original_ends[id(cue)] + 0.001 for cue in cues)
    unresolved_overlaps = sum(
        cue.end > next_cue.start - MIN_CUE_GAP_SECONDS for cue, next_cue in zip(ordered_cues, ordered_cues[1:])
    )
    return shortened, extended, overlapping_cues - unresolved_overlaps, unresolved_overlaps


def normalize_subtitle_file_durations(subtitle_path: str) -> Tuple[int, int, int, int]:
    with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
        cues = parse_subtitles(subtitle_file.read())
    if not cues:
        log.warning("Subtitle has no recognizable SRT cues; skipping cue-duration normalization")
        return 0, 0, 0, 0

    result = normalize_cue_durations(cues)
    if any(result[:3]):
        with open(subtitle_path, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
            subtitle_file.write(_render_subtitles(cues, 1.0, 0.0))
    return result


def _read_sidecar(movie_path: str) -> List[Tuple[str, str]]:
    sidecar = os.path.splitext(movie_path)[0] + ".srt"
    if not os.path.isfile(sidecar):
        return []
    with open(sidecar, "rb") as subtitle_file:
        _, text = decode_subs(subtitle_file.read())
    return [(sidecar, text)]


def _read_subtitle_frame_starts(ffprobe: str, movie_path: str, stream_index: int) -> List[float]:
    prefix = _video_log_prefix(movie_path)
    try:
        result = run_interruptible(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                str(stream_index),
                "-show_frames",
                "-show_entries",
                "frame=pts_time,num_rects",
                "-of",
                "json",
                movie_path,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as error:
        log.warning("%sCould not read embedded subtitle timestamps: %s", prefix, error.stderr.strip())
        return []

    try:
        frames = json.loads(result.stdout).get("frames", [])
    except (TypeError, ValueError):
        log.warning("%sffprobe returned invalid subtitle frame data", prefix)
        return []

    timestamps = []
    for frame in frames:
        try:
            timestamp = float(frame["pts_time"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            if int(frame.get("num_rects", 1)) == 0:
                continue
        except (TypeError, ValueError):
            pass
        timestamps.append(timestamp)
    return timestamps


def _render_subtitle_frame_starts(timestamps: List[float]) -> str:
    lines: List[str] = []
    for index, timestamp in enumerate(sorted(set(timestamps)), 1):
        formatted = _format_timestamp(timestamp)
        lines.extend((str(index), "{} --> {}".format(formatted, formatted), ""))
    return "\n".join(lines)


def _extract_text_subtitles(
    ffmpeg: str,
    movie_path: str,
    streams: List[Dict[str, object]],
    prefix: str,
) -> Tuple[Dict[int, str], Dict[int, str]]:
    stream_indices: List[int] = []
    for stream in streams:
        stream_index = stream.get("index")
        if isinstance(stream_index, int):
            stream_indices.append(stream_index)
    if not stream_indices:
        return {}, {}

    def error_message(error: Exception) -> str:
        stderr = getattr(error, "stderr", None)
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace").strip()
        return stderr or str(error)

    def extract_one(stream_index: int) -> str:
        result = run_interruptible(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                movie_path,
                "-map",
                "0:{}".format(stream_index),
                "-f",
                "srt",
                "pipe:1",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return result.stdout.decode("utf-8", errors="replace")

    with tempfile.TemporaryDirectory(prefix="napi-embedded-subs-") as temporary_directory:
        subtitle_paths = {
            stream_index: os.path.join(temporary_directory, "stream-{}.srt".format(stream_index))
            for stream_index in stream_indices
        }
        command = [ffmpeg, "-y", "-nostdin", "-v", "error", "-i", movie_path]
        for stream_index, subtitle_path in subtitle_paths.items():
            command.extend(["-map", "0:{}".format(stream_index), "-f", "srt", subtitle_path])

        subtitles: Dict[int, str] = {}
        errors: Dict[int, str] = {}
        try:
            run_interruptible(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except (OSError, subprocess.SubprocessError) as error:
            log.debug("%sCould not extract text subtitle streams together; retrying individually: %s", prefix, error)
            for stream_index in stream_indices:
                try:
                    subtitles[stream_index] = extract_one(stream_index)
                except (OSError, subprocess.SubprocessError) as stream_error:
                    errors[stream_index] = error_message(stream_error)
        else:
            for stream_index, subtitle_path in subtitle_paths.items():
                try:
                    with open(subtitle_path, "rb") as subtitle_file:
                        subtitles[stream_index] = subtitle_file.read().decode("utf-8", errors="replace")
                except OSError:
                    try:
                        subtitles[stream_index] = extract_one(stream_index)
                    except (OSError, subprocess.SubprocessError) as stream_error:
                        errors[stream_index] = error_message(stream_error)

    return subtitles, errors


def save_extracted_subtitle(
    movie_path: str,
    text: str,
    subdir: bool,
    track_number: int,
    suffix_prefix: Optional[str] = "eng",
    overwrite: bool = False,
    language_label: str = "English",
    target_path: Optional[str] = None,
) -> bool:
    if suffix_prefix is None:
        suffix = None if track_number == 1 else str(track_number)
    else:
        suffix = suffix_prefix if track_number == 1 else "{}.{}".format(suffix_prefix, track_number)
    target_path = target_path or get_target_path_for_subtitle(movie_path, subdir=subdir, suffix=suffix)
    prefix = _video_log_prefix(movie_path)
    try:
        directory = os.path.dirname(target_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(target_path, "x", encoding="utf-8-sig", newline="\n") as subtitle_file:
            subtitle_file.write(normalize_ocr_subtitle_markup(text))
    except FileExistsError:
        try:
            if overwrite:
                normalized_text = normalize_ocr_subtitle_markup(text)
                with open(target_path, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
                    subtitle_file.write(normalized_text)
                log.log(
                    PROGRESS_LEVEL,
                    "%sUpdated extracted %s subtitle to %s",
                    prefix,
                    language_label,
                    target_path,
                )
                return bool(normalized_text.strip())
            with open(target_path, "r", encoding="utf-8-sig") as subtitle_file:
                existing_text = subtitle_file.read()
            normalized_text = normalize_ocr_subtitle_markup(existing_text)
            if normalized_text != existing_text:
                with open(target_path, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
                    subtitle_file.write(normalized_text)
                log.log(PROGRESS_LEVEL, "%sRemoved OCR font markup from %s", prefix, target_path)
            else:
                log.warning("%sNot overwriting existing extracted English subtitle %s", prefix, target_path)
        except OSError as error:
            log.warning("%sCould not clean existing extracted subtitle %s: %s", prefix, target_path, error)
            return False
        return bool(normalized_text.strip())
    except OSError as error:
        log.warning("%sCould not save extracted %s subtitle %s: %s", prefix, language_label, target_path, error)
        return False
    else:
        log.log(PROGRESS_LEVEL, "%sSaved extracted %s subtitle to %s", prefix, language_label, target_path)
        return bool(text.strip())


def _read_embedded(
    movie_path: str,
    save_extracted: bool = False,
    subdir: bool = False,
    extracted_suffix: Optional[str] = "eng",
    extraction_results: Optional[List[bool]] = None,
) -> List[Tuple[str, str]]:
    prefix = _video_log_prefix(movie_path)
    ffprobe = find_executable("ffprobe")
    if ffprobe is None:
        log.warning("%sffprobe is not available; cannot inspect embedded subtitles", prefix)
        return []
    try:
        probe = run_interruptible(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=index,codec_name:stream_tags=language,title",
                "-of",
                "json",
                movie_path,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as error:
        log.warning("%sCould not inspect embedded subtitles: %s", prefix, error.stderr.strip())
        return []

    try:
        streams = json.loads(probe.stdout).get("streams", [])
    except (TypeError, ValueError):
        log.warning("%sffprobe returned invalid subtitle stream data", prefix)
        return []

    if not streams:
        return []
    ffmpeg = find_executable("ffmpeg")
    if ffmpeg is None:
        log.warning("%sffmpeg is not available; cannot extract embedded subtitles", prefix)
        return []
    subtitles = []
    frame_timestamps: Dict[int, List[float]] = {}
    english_candidate_number = 0
    text_streams = [stream for stream in streams if stream.get("codec_name") not in BITMAP_SUBTITLE_CODECS]
    text_subtitles, text_errors = _extract_text_subtitles(ffmpeg, movie_path, text_streams, prefix)
    for stream in streams:
        stream_index = stream.get("index")
        if stream_index is None:
            continue
        tags = stream.get("tags", {})
        description = tags.get("title") or tags.get("language") or "stream {}".format(stream_index)
        if _is_english_track(stream) is True and not re.search(
            r"(?i)(?:^|[\W_])(?:english|eng|en)(?:$|[\W_])", str(description)
        ):
            description = "{} [eng]".format(description)
        if stream.get("codec_name") in BITMAP_SUBTITLE_CODECS:
            frame_timestamps[stream_index] = _read_subtitle_frame_starts(ffprobe, movie_path, stream_index)
            times = frame_timestamps[stream_index]
            if times:
                log.log(
                    PROGRESS_LEVEL,
                    "%sUsing embedded image subtitle start times for %s",
                    prefix,
                    description,
                )
                subtitles.append(
                    ("{} (image subtitle start times)".format(description), _render_subtitle_frame_starts(times))
                )
            else:
                log.warning("%sCould not read timestamps for embedded image subtitle %s", prefix, description)
            continue
        text = text_subtitles.get(stream_index)
        if text is None:
            if stream_index not in frame_timestamps:
                frame_timestamps[stream_index] = _read_subtitle_frame_starts(ffprobe, movie_path, stream_index)
            times = frame_timestamps[stream_index]
            if times:
                log.log(
                    PROGRESS_LEVEL,
                    "%sUsing embedded image subtitle start times for %s",
                    prefix,
                    description,
                )
                subtitles.append(
                    ("{} (image subtitle start times)".format(description), _render_subtitle_frame_starts(times))
                )
            else:
                log.warning(
                    "%sCould not extract embedded subtitle %s: %s",
                    prefix,
                    description,
                    text_errors.get(stream_index, "no subtitle text was extracted"),
                )
            continue
        if text.strip():
            subtitles.append((str(description), text))
            if save_extracted and _is_english_track(stream) is not False:
                english_candidate_number += 1
                if extraction_results is not None:
                    extraction_results.append(
                        save_extracted_subtitle(
                            movie_path,
                            text,
                            subdir,
                            english_candidate_number,
                            suffix_prefix=extracted_suffix,
                        )
                    )
                else:
                    save_extracted_subtitle(
                        movie_path,
                        text,
                        subdir,
                        english_candidate_number,
                        suffix_prefix=extracted_suffix,
                    )
    if save_extracted and english_candidate_number == 0:
        log.warning("%sNo embedded English or language-unknown text subtitle tracks were found", prefix)
    return subtitles


def read_reference_subtitles(
    movie_path: str,
    save_extracted: bool = False,
    subdir: bool = False,
    extracted_suffix: Optional[str] = "eng",
    extraction_results: Optional[List[bool]] = None,
) -> List[Tuple[str, str]]:
    with _media_extraction_lock:
        embedded = [
            ("embedded: {}".format(name), text)
            for name, text in _read_embedded(
                movie_path,
                save_extracted=save_extracted,
                subdir=subdir,
                extracted_suffix=extracted_suffix,
                extraction_results=extraction_results,
            )
        ]
    return embedded + _read_sidecar(movie_path)


def extract_embedded_subtitle_for_language(
    movie_path: str,
    language: str,
    target_path: str,
    ocr_concurrency: int = 1,
) -> bool:
    if language not in ("pol", "eng"):
        raise ValueError("Unsupported subtitle language: {}".format(language))

    prefix = _video_log_prefix(movie_path)
    language_label = "Polish" if language == "pol" else "English"
    ffprobe = find_executable("ffprobe")
    if ffprobe is None:
        log.warning("%sffprobe is not available; cannot check embedded %s subtitles", prefix, language_label)
        return False
    try:
        probe = run_interruptible(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "s",
                "-show_entries",
                "stream=index,codec_name:stream_tags=language,title",
                "-of",
                "json",
                movie_path,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
        )
        streams = json.loads(probe.stdout).get("streams", [])
    except (OSError, subprocess.SubprocessError, TypeError, ValueError) as error:
        log.warning("%sCould not inspect embedded %s subtitles: %s", prefix, language_label, error)
        return False

    matching_streams = [
        stream for stream in streams if _is_language_track(stream, language) is True and stream.get("index") is not None
    ]
    if not matching_streams:
        return False

    text_streams = [stream for stream in matching_streams if stream.get("codec_name") not in BITMAP_SUBTITLE_CODECS]
    if text_streams:
        ffmpeg = find_executable("ffmpeg")
        if ffmpeg is None:
            log.warning("%sffmpeg is not available; cannot extract embedded %s text subtitles", prefix, language_label)
        else:
            subtitles, errors = _extract_text_subtitles(ffmpeg, movie_path, text_streams, prefix)
            for stream in text_streams:
                stream_index = stream["index"]
                text = subtitles.get(stream_index, "")
                if parse_subtitles(text):
                    if save_extracted_subtitle(
                        movie_path,
                        text,
                        False,
                        1,
                        suffix_prefix=None,
                        language_label=language_label,
                        target_path=target_path,
                    ):
                        log.log(
                            PROGRESS_LEVEL,
                            "%sUsing embedded %s text subtitle stream %s instead of downloading",
                            prefix,
                            language_label,
                            stream_index,
                        )
                        return True
                else:
                    log.warning(
                        "%sTagged %s subtitle stream %s could not be extracted: %s",
                        prefix,
                        language_label,
                        stream_index,
                        errors.get(stream_index, "no readable subtitle cues"),
                    )

    bitmap_streams = [stream for stream in matching_streams if stream.get("codec_name") in BITMAP_SUBTITLE_CODECS]
    ocr_stream_indices = {
        stream["index"]
        for stream in bitmap_streams
        if stream.get("codec_name") in ("hdmv_pgs_subtitle", "dvd_subtitle")
    }
    if ocr_stream_indices:
        extracted_tracks = extract_ocr_tracks(movie_path, language=language, stream_indices=ocr_stream_indices)
        if extracted_tracks is not None:
            try:
                ocr_subtitles = read_ocr_references(movie_path, ocr_concurrency, extracted_tracks)
                for _, text in ocr_subtitles:
                    if parse_subtitles(text) and save_extracted_subtitle(
                        movie_path,
                        text,
                        False,
                        1,
                        suffix_prefix=None,
                        language_label=language_label,
                        target_path=target_path,
                    ):
                        log.log(
                            PROGRESS_LEVEL,
                            "%sUsing OCR of embedded %s PGS subtitle instead of downloading",
                            prefix,
                            language_label,
                        )
                        return True
            finally:
                extracted_tracks.cleanup()

    unsupported_bitmap_streams = [
        stream for stream in bitmap_streams if stream.get("codec_name") not in ("hdmv_pgs_subtitle", "dvd_subtitle")
    ]
    if unsupported_bitmap_streams:
        codecs = ", ".join(sorted({str(stream.get("codec_name")) for stream in unsupported_bitmap_streams}))
        log.warning("%sCannot OCR embedded %s subtitle codec(s): %s", prefix, language_label, codecs)
    return False


def extract_embedded_subtitles(movie_path: str, subdir: bool = False, suffix: Optional[str] = None) -> bool:
    extraction_results: List[bool] = []
    references = read_reference_subtitles(
        movie_path,
        save_extracted=True,
        subdir=subdir,
        extracted_suffix=suffix,
        extraction_results=extraction_results,
    )
    if not any("image subtitle start times" in name for name, _ in references):
        return any(extraction_results)

    extracted_tracks = extract_ocr_tracks(movie_path)
    if extracted_tracks is None:
        return any(extraction_results)
    try:
        ocr_references = read_ocr_references(movie_path, extracted_tracks=extracted_tracks)
        for track_number, (_, text) in enumerate(ocr_references, 1):
            extraction_results.append(
                save_extracted_subtitle(
                    movie_path,
                    text,
                    subdir,
                    track_number,
                    suffix_prefix="ocr" if suffix is None else "{}.ocr".format(suffix),
                )
            )
    finally:
        extracted_tracks.cleanup()
    return any(extraction_results)


def append_signature(subtitle_path: str, signature: str) -> bool:
    if not signature.strip():
        raise ValueError("Subtitle signature cannot be empty")
    with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
        content = subtitle_file.read()
    cues = parse_subtitles(content)
    if not cues:
        raise ValueError("Cannot append a signature to a subtitle with no recognizable SRT cues")
    last_cue = max(cues, key=lambda cue: cue.end)
    if last_cue.text == signature:
        return False
    signature_start = last_cue.end + 3
    cues.append(Cue(signature_start, signature_start + 5, signature))
    with open(subtitle_path, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
        subtitle_file.write(_render_subtitles(cues, 1.0, 0.0))
    return True


def synchronize_subtitle_file(
    subtitle_path: str,
    references: List[Tuple[str, str]],
    movie_path: Optional[str] = None,
    language: str = "pol",
    ocr_concurrency: int = 1,
    ocr_references: Optional[List[Tuple[str, str]]] = None,
    on_english_text_mismatch: Optional[Callable[[int], None]] = None,
    on_alignment_source: Optional[Callable[[str], None]] = None,
) -> Optional[bool]:
    prefix = _video_log_prefix(movie_path)
    if language not in ("pol", "eng"):
        raise ValueError("Unsupported subtitle language: {}".format(language))
    with open(subtitle_path, "r", encoding="utf-8-sig", errors="replace") as subtitle_file:
        candidate_text = subtitle_file.read()
    candidate = parse_subtitles(candidate_text)
    if not candidate:
        log.warning("%sDownloaded subtitle has no recognizable SRT cues; skipping synchronization", prefix)
        return None

    working_translated_candidate = None
    needs_translated_candidate = any(
        _is_english_text_reference(name) or "image subtitle start times" in name for name, _ in references
    )
    if movie_path and needs_translated_candidate:
        working_translated_candidate = candidate if language == "eng" else _translate_polish_candidate(candidate)
        if working_translated_candidate is not None and any(
            "image subtitle start times" in name for name, _ in references
        ):
            if ocr_references is None:
                ocr_reference = _read_ocr_reference(movie_path, working_translated_candidate, ocr_concurrency)
                if ocr_reference is not None:
                    references = references + [ocr_reference]
            else:
                references = references + ocr_references

    parsed_references = [(name, parse_subtitles(reference_text)) for name, reference_text in references]
    parsed_references = [(name, reference) for name, reference in parsed_references if reference]
    transcript_references = [
        (name, reference)
        for name, reference in parsed_references
        if _is_english_text_reference(name) and any(_normalized_words(cue.text) for cue in reference)
    ]
    if transcript_references:
        translated_candidate = working_translated_candidate
        if translated_candidate is None:
            translated_candidate = candidate if language == "eng" else _translate_polish_candidate(candidate)
        if translated_candidate is None:
            log.warning("%sCould not translate subtitle text for WhisperX content verification", prefix)
            return None
        content_matches = False
        partial_match_count = 0
        for _, reference in transcript_references:
            transform = _estimate_text_transform(reference, translated_candidate)
            reference_size = min(len(reference), len(translated_candidate))
            required_matches = min(reference_size, max(3, int(reference_size * 0.08)))
            if transform is not None and transform[2] >= required_matches:
                content_matches = True
                break
            if transform is not None:
                partial_match_count = max(partial_match_count, transform[2])
            else:
                partial_match_count = max(
                    partial_match_count,
                    len(_estimate_text_cue_matches(reference, translated_candidate)),
                )
        if not content_matches:
            if on_english_text_mismatch is not None:
                on_english_text_mismatch(partial_match_count)
            reference_names = ", ".join(name for name, _ in transcript_references)
            log.warning("%sSubtitle text did not match English reference %s", prefix, reference_names)
            return None

    working_candidate = candidate
    total_scale = 1.0
    total_offset = 0.0
    last_alignment: Optional[Tuple[str, List[Cue]]] = None
    last_match_count = 0
    selected_reference_name: Optional[str] = None

    for _ in range(8):
        transforms: List[Tuple[int, str, float, float, List[Cue]]] = []
        embedded_text_transforms: List[Tuple[int, str, float, float, List[Cue]]] = []
        ocr_transforms: List[Tuple[int, str, float, float, List[Cue]]] = []
        asr_transforms: List[Tuple[int, str, float, float, List[Cue]]] = []
        embedded_transforms: List[Tuple[int, str, float, float, List[Cue]]] = []
        other_transforms: List[Tuple[int, str, float, float, List[Cue]]] = []
        for name, reference in parsed_references:
            if selected_reference_name is not None and name != selected_reference_name:
                continue
            is_ocr_reference = name.startswith("embedded: OCR ")
            is_transcript_reference = _is_english_text_reference(name)
            is_asr_reference = name.startswith(("asr:", "whisperx:"))
            is_embedded_text_reference = (
                name.startswith("embedded:") and not is_ocr_reference and "image subtitle start times" not in name
            )
            alignment_candidate = (
                working_translated_candidate
                if (is_ocr_reference or is_transcript_reference) and working_translated_candidate is not None
                else working_candidate
            )
            transform = (
                _estimate_text_transform(reference, alignment_candidate)
                if is_ocr_reference or is_transcript_reference
                else _estimate_transform(reference, working_candidate)
            )
            if transform is not None:
                if (
                    name.startswith(("asr:", "whisperx:"))
                    and (abs(transform[0] - 1.0) > 0.01 or abs(transform[1]) > 120.0)
                    and not _has_distributed_asr_alignment(
                        reference,
                        alignment_candidate,
                        transform[0],
                        transform[1],
                    )
                ):
                    log.warning(
                        "%sRejecting suspicious %s timing correction "
                        "(scale %.5f, offset %.2f seconds, %d text matches)",
                        prefix,
                        name,
                        transform[0],
                        transform[1],
                        transform[2],
                    )
                    continue
                reference_size = min(len(reference), len(alignment_candidate))
                required_fraction = 0.05 if is_ocr_reference else 0.08 if is_transcript_reference else 0.1
                required_matches = min(reference_size, max(3, int(reference_size * required_fraction)))
                result = (transform[2], name, transform[0], transform[1], reference)
                if is_embedded_text_reference and transform[2] >= required_matches:
                    embedded_text_transforms.append(result)
                elif is_ocr_reference and transform[2] >= required_matches:
                    ocr_transforms.append(result)
                elif is_asr_reference and transform[2] >= required_matches:
                    asr_transforms.append(result)
                elif name.startswith("embedded: ") and transform[2] >= required_matches:
                    embedded_transforms.append(result)
                else:
                    other_transforms.append(result)
        transforms = (
            embedded_text_transforms
            or ocr_transforms
            or asr_transforms
            or embedded_transforms
            or (other_transforms if total_scale == 1.0 and total_offset == 0.0 else [])
        )
        if not transforms:
            break

        last_match_count, name, scale, offset, reference = max(transforms, key=lambda value: value[0])
        selected_reference_name = name
        last_alignment = (name, reference)
        if on_alignment_source is not None:
            on_alignment_source(name)

        working_candidate = [
            Cue(scale * cue.start + offset, scale * cue.end + offset, cue.text) for cue in working_candidate
        ]
        if working_translated_candidate is not None:
            working_translated_candidate = [
                Cue(scale * cue.start + offset, scale * cue.end + offset, cue.text)
                for cue in working_translated_candidate
            ]
        total_scale = scale * total_scale
        total_offset = scale * total_offset + offset
        if abs(scale - 1.0) < 0.0001 and abs(offset) < 0.25:
            break

    if last_alignment is None:
        log.warning("%sCould not align downloaded subtitles with the original timestamps", prefix)
        return None

    name, reference = last_alignment
    text_alignment_candidate = working_translated_candidate
    if text_alignment_candidate is None and language == "eng":
        text_alignment_candidate = working_candidate
    if _is_english_text_reference(name) and text_alignment_candidate is not None:
        cue_matches = _estimate_text_cue_matches(reference, text_alignment_candidate)
        correction = _correct_candidate_starts_from_reference(
            candidate,
            reference,
            cue_matches,
            total_scale,
            total_offset,
        )
        if correction is not None:
            corrected_candidate, adjusted_count, maximum_adjustment = correction
            if maximum_adjustment < 0.01:
                log.log(
                    PROGRESS_LEVEL,
                    "%sDownloaded subtitle starts already match %s (%d text-matched English cues)",
                    prefix,
                    name,
                    len(cue_matches),
                )
                return False
            with open(subtitle_path, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
                subtitle_file.write(_render_subtitles(corrected_candidate, 1.0, 0.0))
            log.log(
                PROGRESS_LEVEL,
                "%sRefined subtitle starts against %s (%d text-matched English cues, adjusted %d starts)",
                prefix,
                name,
                len(cue_matches),
                adjusted_count,
            )
            return True

    if abs(total_scale - 1.0) < 0.000001 and abs(total_offset) < 0.01:
        log.log(
            PROGRESS_LEVEL,
            "%sDownloaded subtitle timestamps already match %s "
            "(scale %.5f, offset %.2f seconds, %d alignment matches)",
            prefix,
            name,
            total_scale,
            total_offset,
            last_match_count,
        )
        return False

    matched_starts = _match_start_times(
        [cue.start for cue in reference],
        [cue.start for cue in working_candidate],
        1.0,
        0.0,
    )
    with open(subtitle_path, "w", encoding="utf-8-sig", newline="\n") as subtitle_file:
        subtitle_file.write(_render_subtitles(candidate, total_scale, total_offset))
    log.log(
        PROGRESS_LEVEL,
        "%sSynchronized subtitle to %s (scale %.5f, offset %.2f seconds, %d alignment matches, %d matched starts; "
        "%d candidate and %d reference starts unmatched)",
        prefix,
        name,
        total_scale,
        total_offset,
        last_match_count,
        len(matched_starts),
        len(working_candidate) - len(matched_starts),
        len(reference) - len(matched_starts),
    )
    return True
