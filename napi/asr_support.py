import atexit
import ctypes
import importlib
import importlib.util
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections import OrderedDict
from typing import Dict, List, Optional, Sequence, Tuple

from napi.catalog import get_video_year, parse_video_name
from napi.logging_utils import PROGRESS_LEVEL
from napi.media_tools import find_executable

log = logging.getLogger(__name__)
ASR_ENGINES = ("stable-ts", "stable-ts-fw", "whisperx")
ASR_MODELS = ("large-v3", "large-v3-turbo")
ASR_DEFAULT_ENGINE = "stable-ts"
ASR_DEFAULT_MODEL = "large-v3-turbo"
ASR_SAMPLE_SECONDS = 15
ASR_SAMPLE_INTERVAL_SECONDS = 300
ASR_HINT_INTERVAL_SECONDS = 600
ASR_SAMPLING_PHASES = (
    "hint",
    "uniform",
    "shifted",
    "grid-030-045-060-075",
    "grid-090-105-120-135",
    "grid-150-165-180-195",
    "grid-210-225-240-255",
    "grid-270-285",
)
ASR_MAX_WORKERS = 2
ASR_MAX_THREADS = 32
ASR_AC3_CACHE_LIMIT = 4
ASR_GPU_BATCH_SIZES = {
    "large-v3": ((20, 16), (12, 8), (8, 4), (0, 2)),
    "large-v3-turbo": ((20, 32), (12, 16), (8, 8), (0, 4)),
}
GIBIBYTE = 1024**3
ASR_MEMORY_PER_CONCURRENT_VIDEO_GIB = 16.0
ASR_MIN_AVAILABLE_MEMORY_FOR_PARALLEL_WORKERS_GIB = 20.0
TIMESTAMP_PATTERN = re.compile(
    r"(?m)^\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*" r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*$"
)
_INFERENCE_LOCK = threading.Lock()
_ASR_CACHE_LOCK = threading.Lock()
_ASR_SAMPLE_CACHE: Dict[Tuple[str, int, int, str, str, bool], Tuple[set[Tuple[int, int]], str]] = {}
_ASR_AC3_SOURCE_CACHE: OrderedDict[Tuple[str, int, int], Tuple[tempfile.TemporaryDirectory[str], str]] = OrderedDict()


def _video_log_prefix(movie_path: str) -> str:
    title, _, season, episode, _ = parse_video_name(movie_path)
    year = get_video_year(movie_path)
    if season is not None and episode is not None:
        label = "{} S{:02d}E{:02d}".format(title, season, episode).strip()
    elif year is not None:
        label = "{} ({})".format(title, year).strip()
    else:
        label = title or os.path.splitext(os.path.basename(movie_path))[0]
    return "{} | ".format(label)


def available_system_memory_gib() -> Optional[float]:
    if sys.platform == "win32":

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_ulong),
                ("memory_load", ctypes.c_ulong),
                ("total_physical", ctypes.c_ulonglong),
                ("available_physical", ctypes.c_ulonglong),
                ("total_page_file", ctypes.c_ulonglong),
                ("available_page_file", ctypes.c_ulonglong),
                ("total_virtual", ctypes.c_ulonglong),
                ("available_virtual", ctypes.c_ulonglong),
                ("available_extended_virtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(MemoryStatus)
        try:
            succeeded = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        except (AttributeError, OSError):
            return None
        return status.available_physical / GIBIBYTE if succeeded else None

    try:
        available_pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    if available_pages <= 0 or page_size <= 0:
        return None
    return available_pages * page_size / GIBIBYTE


def memory_limited_asr_video_concurrency(max_videos: int, available_memory_gib: Optional[float]) -> int:
    if max_videos <= 1 or available_memory_gib is None:
        return 1
    return min(max_videos, max(1, int(available_memory_gib // ASR_MEMORY_PER_CONCURRENT_VIDEO_GIB)))


def asr_video_concurrency(max_videos: int, available_memory_gib: Optional[float]) -> int:
    if max_videos <= 1:
        return 1
    cuda_available, _ = _cuda_details()
    if cuda_available:
        return 1
    return memory_limited_asr_video_concurrency(max_videos, available_memory_gib)


def _audio_stream(movie_path: str, ffprobe: str) -> Optional[Tuple[int, Optional[str], float, str]]:
    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index,codec_name:stream_tags=language:stream_disposition=default:format=duration",
            "-of",
            "json",
            movie_path,
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    result = json.loads(probe.stdout)
    streams = result.get("streams", [])
    if not streams:
        return None

    def stream_language(stream: Dict[str, object]) -> Optional[str]:
        tags = stream.get("tags")
        language = str(tags.get("language", "") if isinstance(tags, dict) else "").casefold()
        if language in ("en", "eng", "english") or language.startswith("en-"):
            return "en"
        if language in ("", "mis", "mul", "und", "unknown", "zxx"):
            return None
        return language

    stream = next((item for item in streams if stream_language(item) == "en"), None)
    if stream is None:
        stream = next(
            (
                item
                for item in streams
                if isinstance(item.get("disposition"), dict) and item["disposition"].get("default") == 1
            ),
            streams[0],
        )
    stream_index = stream.get("index")
    duration_value = result.get("format", {}).get("duration") if isinstance(result.get("format"), dict) else None
    if not isinstance(duration_value, (str, int, float)):
        return None
    try:
        duration = float(duration_value)
    except (TypeError, ValueError):
        return None
    if not isinstance(stream_index, int) or not math.isfinite(duration) or duration <= 0:
        return None
    return stream_index, stream_language(stream), duration, str(stream.get("codec_name", "")).casefold()


def _cuda_details() -> Tuple[bool, Optional[float]]:
    if importlib.util.find_spec("torch") is None:
        return False, None
    torch = importlib.import_module("torch")
    if not torch.cuda.is_available():
        return False, None
    try:
        free_bytes, _ = torch.cuda.mem_get_info()
    except (AttributeError, RuntimeError) as error:
        log.warning("Could not inspect available CUDA VRAM: %s", error)
        return True, None
    return True, free_bytes / GIBIBYTE


def _window_start(value: float, duration: float) -> float:
    return round(max(0.0, min(value, duration)), 3)


def _sample_windows(
    duration: float,
    phase: str,
    subtitle_hints: Optional[Sequence[Tuple[float, int]]] = None,
) -> List[Tuple[float, float]]:
    if duration <= 0:
        return []
    sample_duration = min(float(ASR_SAMPLE_SECONDS), duration)

    def add_window(windows: List[Tuple[float, float]], start: float) -> None:
        normalized_start = _window_start(start, duration)
        length = min(sample_duration, duration - normalized_start)
        window = (normalized_start, length)
        if length > 0 and window not in windows:
            windows.append(window)

    windows: List[Tuple[float, float]] = []
    if duration <= ASR_SAMPLE_SECONDS:
        return [(0.0, duration)]

    if phase in ("hint", "hint-all"):
        hints = [
            (float(start), int(word_count))
            for start, word_count in subtitle_hints or []
            if math.isfinite(start) and 0 <= start < duration and word_count > 0
        ]
        if phase == "hint-all":
            for cue_start, _ in hints:
                grid_start = math.floor(cue_start / ASR_SAMPLE_SECONDS) * ASR_SAMPLE_SECONDS
                add_window(windows, grid_start - ASR_SAMPLE_SECONDS)
                add_window(windows, grid_start)
            return sorted(windows)
        for bucket_start in range(0, int(duration), ASR_HINT_INTERVAL_SECONDS):
            target = bucket_start + ASR_HINT_INTERVAL_SECONDS / 2
            bucket = [hint for hint in hints if bucket_start <= hint[0] < bucket_start + ASR_HINT_INTERVAL_SECONDS]
            if not bucket:
                continue
            cue_start, _ = min(bucket, key=lambda hint: (hint[1] > 10, abs(hint[0] - target), hint[1]))
            grid_start = math.floor(cue_start / ASR_SAMPLE_SECONDS) * ASR_SAMPLE_SECONDS
            add_window(windows, grid_start - ASR_SAMPLE_SECONDS)
            add_window(windows, grid_start)
        if windows:
            return windows
        phase = "uniform"

    if phase == "uniform":
        offsets = [0]
    elif phase == "shifted":
        offsets = [ASR_SAMPLE_SECONDS]
    elif phase.startswith("grid-"):
        try:
            offsets = [int(value) for value in phase[5:].split("-")]
        except ValueError as error:
            raise ValueError("Unsupported ASR sampling phase: {}".format(phase)) from error
        if any(
            offset < 0 or offset >= ASR_SAMPLE_INTERVAL_SECONDS or offset % ASR_SAMPLE_SECONDS for offset in offsets
        ):
            raise ValueError("Unsupported ASR sampling phase: {}".format(phase))
    else:
        raise ValueError("Unsupported ASR sampling phase: {}".format(phase))

    for offset in offsets:
        start = float(offset)
        while start + sample_duration <= duration:
            add_window(windows, start)
            start += ASR_SAMPLE_INTERVAL_SECONDS
    if phase == ASR_SAMPLING_PHASES[-1]:
        tail_start = math.floor(duration / ASR_SAMPLE_SECONDS) * ASR_SAMPLE_SECONDS
        if tail_start < duration:
            add_window(windows, tail_start)
    return windows


def _format_timestamp(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return "{:02d}:{:02d}:{:02d},{:03d}".format(hours, minutes, whole_seconds, milliseconds)


def _parse_srt(text: str) -> List[Tuple[float, float, str]]:
    cues: List[Tuple[float, float, str]] = []
    lines = text.lstrip("\ufeff").splitlines()
    for index, line in enumerate(lines):
        match = TIMESTAMP_PATTERN.match(line)
        if match is None:
            continue
        values = [int(value) for value in match.groups()]
        start = values[0] * 3600 + values[1] * 60 + values[2] + values[3] / 1000
        end = values[4] * 3600 + values[5] * 60 + values[6] + values[7] / 1000
        body = []
        for following in lines[index + 1 :]:
            if not following.strip():
                break
            body.append(following.strip())
        if end > start and body:
            cues.append((start, end, "\n".join(body)))
    return cues


def merge_transcripts(*transcripts: str) -> str:
    cues: List[Tuple[float, float, str, str]] = []
    for transcript in transcripts:
        for cue in _parse_srt(transcript):
            normalized_text = re.sub(r"<[^>]+>", " ", cue[2]).casefold()
            normalized_text = " ".join(re.findall(r"\w+", normalized_text))
            if any(
                normalized_text == previous_text and abs(cue[0] - previous_start) <= 2
                for previous_start, _, previous_text, _ in cues
            ):
                continue
            cues.append((cue[0], cue[1], normalized_text, cue[2]))

    cues.sort(key=lambda cue: (cue[0], cue[1]))
    return "\n\n".join(
        "{}\n{} --> {}\n{}".format(index, _format_timestamp(start), _format_timestamp(end), text)
        for index, (start, end, _, text) in enumerate(cues, start=1)
    )


def asr_reference_name(engine: str, model: str) -> str:
    return "asr: {} {}".format(engine, model)


def asr_subtitle_suffix(engine: str, model: str) -> str:
    return "eng-{}-{}".format(engine, model)


def _backend_available(engine: str) -> bool:
    required_modules = {
        "stable-ts": ("stable_whisper",),
        "stable-ts-fw": ("stable_whisper", "faster_whisper"),
        "whisperx": ("whisperx",),
    }[engine]
    missing = [module for module in required_modules if importlib.util.find_spec(module) is None]
    if not missing:
        return True
    log.warning(
        "ASR backend %s is missing %s; install napi-py[%s] to enable it",
        engine,
        ", ".join(missing),
        engine,
    )
    return False


def _gpu_batch_size(model: str, free_vram: Optional[float], workers: int) -> int:
    tiers = ASR_GPU_BATCH_SIZES[model]
    if free_vram is None:
        batch_size = tiers[1][1]
    else:
        batch_size = next(size for minimum_vram, size in tiers if free_vram >= minimum_vram)
    return max(1, batch_size // max(1, workers))


def _audio_sample_output_path(movie_path: str, phase: str, start: float, duration: float) -> str:
    samples_directory = os.path.join(os.path.dirname(os.path.abspath(movie_path)), "samples")
    movie_name = os.path.basename(movie_path)
    base_path = "{}.asr-{}-{:012d}-{}ms.wav".format(
        os.path.join(samples_directory, movie_name),
        phase,
        int(round(start * 1000)),
        int(round(duration * 1000)),
    )
    output_path = base_path
    suffix = 2
    while os.path.exists(output_path):
        output_path = "{}.{}.wav".format(os.path.splitext(base_path)[0], suffix)
        suffix += 1
    return output_path


def _asr_cache_key(
    movie_path: str, engine: str, model: str, refine_asr: bool = False
) -> Optional[Tuple[str, int, int, str, str, bool]]:
    try:
        metadata = os.stat(movie_path)
    except OSError:
        return None
    return (
        os.path.normcase(os.path.abspath(movie_path)),
        metadata.st_size,
        metadata.st_mtime_ns,
        engine,
        model,
        refine_asr,
    )


def _ac3_source_path(
    ffmpeg: str,
    movie_path: str,
    stream_index: int,
    source_cache_key: Optional[Tuple[str, int, int]],
    fallback_directory: str,
) -> str:
    cached_directory = None
    if source_cache_key is not None:
        cached = _ASR_AC3_SOURCE_CACHE.get(source_cache_key)
        if cached is not None and os.path.isfile(cached[1]):
            _ASR_AC3_SOURCE_CACHE.move_to_end(source_cache_key)
            return cached[1]
        if cached is not None:
            cached[0].cleanup()
            del _ASR_AC3_SOURCE_CACHE[source_cache_key]
        cached_directory = tempfile.TemporaryDirectory(prefix="napi-asr-ac3-")
        audio_path = os.path.join(cached_directory.name, "source.ac3")
    else:
        audio_path = os.path.join(fallback_directory, "source.ac3")

    try:
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-i",
                movie_path,
                "-map",
                "0:{}".format(stream_index),
                "-c:a",
                "copy",
                "-f",
                "ac3",
                "-y",
                audio_path,
            ],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        if cached_directory is not None:
            cached_directory.cleanup()
        raise

    if source_cache_key is not None and cached_directory is not None:
        _ASR_AC3_SOURCE_CACHE[source_cache_key] = (cached_directory, audio_path)
        while len(_ASR_AC3_SOURCE_CACHE) > ASR_AC3_CACHE_LIMIT:
            _, (expired_directory, _) = _ASR_AC3_SOURCE_CACHE.popitem(last=False)
            expired_directory.cleanup()
    return audio_path


def _cleanup_ac3_source_cache() -> None:
    for temporary_directory, _ in _ASR_AC3_SOURCE_CACHE.values():
        temporary_directory.cleanup()
    _ASR_AC3_SOURCE_CACHE.clear()


atexit.register(_cleanup_ac3_source_cache)


def cached_asr_reference(movie_path: str, engine: str, model: str, refine_asr: bool = False) -> Optional[str]:
    cache_key = _asr_cache_key(movie_path, engine, model, refine_asr)
    if cache_key is None:
        return None
    with _ASR_CACHE_LOCK:
        state = _ASR_SAMPLE_CACHE.get(cache_key)
        return state[1] if state and state[1] else None


def transcribe_english_reference(
    movie_path: str,
    engine: str = ASR_DEFAULT_ENGINE,
    model: str = ASR_DEFAULT_MODEL,
    phase: str = "uniform",
    subtitle_hints: Optional[Sequence[Tuple[float, int]]] = None,
    save_audio: bool = False,
    sample_percentage: int = 100,
    refine_asr: bool = False,
    progress_position: Optional[int] = None,
    video_concurrency: int = 1,
) -> Optional[str]:
    prefix = _video_log_prefix(movie_path)
    if not 1 <= sample_percentage <= 100:
        raise ValueError("ASR sample percentage must be between 1 and 100")
    if engine not in ASR_ENGINES:
        raise ValueError("Unsupported ASR engine: {}".format(engine))
    if model not in ASR_MODELS:
        raise ValueError("Unsupported ASR model: {}".format(model))
    if not _backend_available(engine):
        return None

    ffmpeg = find_executable("ffmpeg")
    ffprobe = find_executable("ffprobe")
    if ffmpeg is None or ffprobe is None:
        log.warning("%sASR transcription needs ffmpeg and ffprobe", prefix)
        return None

    try:
        audio = _audio_stream(movie_path, ffprobe)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        log.warning("%sCould not inspect audio tracks for ASR: %s", prefix, error)
        return None
    if audio is None:
        log.warning("%sNo audio track or readable duration is available for ASR transcription", prefix)
        return None
    stream_index, audio_language, duration, audio_codec = audio
    if audio_language is not None and audio_language != "en":
        log.log(
            PROGRESS_LEVEL,
            "%sSkipping ASR timing reference for non-English audio (%s); translated words cannot be precisely aligned",
            prefix,
            audio_language,
        )
        return None

    planned_windows = _sample_windows(duration, phase, subtitle_hints)
    if not planned_windows:
        return None

    cache_key = _asr_cache_key(movie_path, engine, model, refine_asr)
    window_keys = [(round(start * 1000), round(length * 1000)) for start, length in planned_windows]
    with _INFERENCE_LOCK:
        with _ASR_CACHE_LOCK:
            cached_state = _ASR_SAMPLE_CACHE.get(cache_key) if cache_key is not None else None
            sampled_windows = cached_state[0] if cached_state is not None else set()
            previous_transcript = cached_state[1] if cached_state is not None else ""
            new_indices = [index for index, window_key in enumerate(window_keys) if window_key not in sampled_windows]
        minimum_budget = min(float(ASR_SAMPLE_SECONDS), duration)
        sample_budget = max(minimum_budget, duration * sample_percentage / 100.0)
        sampled_seconds = sum(length for _, length in sampled_windows) / 1000.0
        remaining_budget = max(0.0, sample_budget - sampled_seconds)
        if not new_indices or remaining_budget <= 0:
            return None

        windows: List[Tuple[float, float]] = []
        cache_window_keys: List[Tuple[int, int]] = []
        for index in new_indices:
            start, length = planned_windows[index]
            sample_length = min(length, remaining_budget)
            if sample_length <= 0 or (sample_length < 1.0 and sample_length < length):
                break
            sample_length = round(sample_length, 3)
            windows.append((start, sample_length))
            cache_window_keys.append((round(start * 1000), round(sample_length * 1000)))
            remaining_budget -= sample_length
        if not windows:
            return None

        cuda_available, free_vram = _cuda_details()
        workers = min(ASR_MAX_WORKERS, len(windows))
        available_memory_gib = available_system_memory_gib()
        if available_memory_gib is None or available_memory_gib < ASR_MIN_AVAILABLE_MEMORY_FOR_PARALLEL_WORKERS_GIB:
            if workers > 1:
                log.log(
                    PROGRESS_LEVEL,
                    "%sUsing one ASR worker because available system memory is unknown or below 20 GiB",
                    prefix,
                )
            workers = 1
        if cuda_available and (free_vram is None or free_vram < 20):
            workers = 1
        process_cpu_count = getattr(os, "process_cpu_count", None)
        cpu_count = process_cpu_count() if process_cpu_count is not None else os.cpu_count()
        threads = max(
            1,
            min(
                ASR_MAX_THREADS,
                (cpu_count or os.cpu_count() or 1) // (workers * max(1, video_concurrency)),
            ),
        )
        device = "cuda" if cuda_available else "cpu"
        compute_type = "float16" if cuda_available else ("int8" if engine == "stable-ts-fw" else "float32")
        batch_size = _gpu_batch_size(model, free_vram, workers) if cuda_available else 8
        log.log(
            PROGRESS_LEVEL,
            "%sSampling %d new %s-second chunks in phase %s (%d planned) with %s/%s on %s using %d parallel workers",
            prefix,
            len(windows),
            ASR_SAMPLE_SECONDS,
            phase,
            len(planned_windows),
            engine,
            model,
            device,
            workers,
        )
        if cuda_available and engine != "stable-ts":
            log.log(PROGRESS_LEVEL, "%sUsing GPU batch size %d per ASR worker", prefix, batch_size)

        with tempfile.TemporaryDirectory(prefix="napi-asr-") as temporary_directory:
            chunk_paths = [
                os.path.join(temporary_directory, "chunk-{:04d}.wav".format(index)) for index in range(len(windows))
            ]
            audio_input_path = movie_path
            audio_input_map = "0:{}".format(stream_index)

            def extract_chunk(index: int) -> None:
                start, length = windows[index]
                subprocess.run(
                    [
                        ffmpeg,
                        "-nostdin",
                        "-hide_banner",
                        "-v",
                        "error",
                        "-ss",
                        "{:.3f}".format(start),
                        "-i",
                        audio_input_path,
                        "-map",
                        audio_input_map,
                        "-t",
                        "{:.3f}".format(length),
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-c:a",
                        "pcm_s16le",
                        "-y",
                        chunk_paths[index],
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

            try:
                if audio_codec == "ac3":
                    log.log(
                        PROGRESS_LEVEL,
                        "%sRepacking AC-3 stream before decoding to preserve valid frame boundaries",
                        prefix,
                    )
                    audio_input_path = _ac3_source_path(
                        ffmpeg,
                        movie_path,
                        stream_index,
                        cache_key[:3] if cache_key is not None else None,
                        temporary_directory,
                    )
                    audio_input_map = "0:a:0"
                for index in range(len(windows)):
                    extract_chunk(index)
                    if save_audio:
                        sample_start, sample_length = windows[index]
                        output_path = _audio_sample_output_path(movie_path, phase, sample_start, sample_length)
                        os.makedirs(os.path.dirname(output_path), exist_ok=True)
                        shutil.copyfile(chunk_paths[index], output_path)
                        log.log(PROGRESS_LEVEL, "%sSaved ASR audio sample: %s", prefix, output_path)
                jobs_path = os.path.join(temporary_directory, "jobs.json")
                result_path = os.path.join(temporary_directory, "result.json")
                with open(jobs_path, "w", encoding="utf-8") as jobs_file:
                    json.dump(
                        [
                            {"audio": audio_path, "offset": start, "duration": length}
                            for audio_path, (start, length) in zip(chunk_paths, windows)
                        ],
                        jobs_file,
                    )
                runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asr_runner.py")
                runner_environment = os.environ.copy()
                runner_environment["PATH"] = (
                    os.path.dirname(os.path.abspath(ffmpeg)) + os.pathsep + runner_environment.get("PATH", "")
                )
                runner_command = [
                    sys.executable,
                    runner,
                    "--backend",
                    engine,
                    "--model",
                    model,
                    "--device",
                    device,
                    "--compute-type",
                    compute_type,
                    "--threads",
                    str(threads),
                    "--batch-size",
                    str(batch_size),
                    "--workers",
                    str(workers),
                    "--jobs",
                    jobs_path,
                    "--output",
                    result_path,
                ]
                if progress_position is not None and sys.stderr.isatty():
                    runner_command.extend(["--progress-position", str(max(0, progress_position))])
                if refine_asr and engine == "stable-ts":
                    runner_command.append("--refine-asr")

                def run_runner() -> None:
                    if "--progress-position" in runner_command:
                        subprocess.run(
                            runner_command,
                            check=True,
                            stdout=subprocess.DEVNULL,
                            env=runner_environment,
                        )
                    else:
                        subprocess.run(
                            runner_command,
                            check=True,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=runner_environment,
                        )

                try:
                    run_runner()
                except subprocess.CalledProcessError:
                    if workers < 2:
                        raise
                    log.warning(
                        "%s%s/%s ASR batch failed with %d workers; retrying its chunks serially",
                        prefix,
                        engine,
                        model,
                        workers,
                    )
                    runner_command[runner_command.index("--workers") + 1] = "1"
                    run_runner()
                with open(result_path, "r", encoding="utf-8") as result_file:
                    runner_result = json.load(result_file)
                if isinstance(runner_result, dict):
                    segments = runner_result.get("segments", [])
                    completed_jobs = runner_result.get("completed", [])
                    failed_jobs = runner_result.get("failures", [])
                else:
                    segments = runner_result
                    completed_jobs = [{"offset": start, "duration": length} for start, length in windows]
                    failed_jobs = []
                if failed_jobs:
                    failure_details = "; ".join(
                        "{}s: {}".format(job.get("offset", "?"), job.get("error", "unknown error"))
                        for job in failed_jobs[:3]
                        if isinstance(job, dict)
                    )
                    log.warning(
                        "%s%s/%s failed to transcribe %d of %d sampled audio chunks%s",
                        prefix,
                        engine,
                        model,
                        len(failed_jobs),
                        len(windows),
                        ": {}".format(failure_details) if failure_details else "",
                    )
                completed_keys = {
                    (round(job["offset"] * 1000), round(job["duration"] * 1000))
                    for job in completed_jobs
                    if isinstance(job, dict)
                    and isinstance(job.get("offset"), (int, float))
                    and isinstance(job.get("duration"), (int, float))
                }
                successful_window_keys = [
                    window_key for window_key in cache_window_keys if window_key in completed_keys
                ]
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                detail = (
                    error.stderr.strip()
                    if isinstance(error, subprocess.CalledProcessError) and error.stderr
                    else str(error)
                )
                log.warning("%s%s/%s could not generate an English reference: %s", prefix, engine, model, detail)
                return None

    srt_entries = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        segment_start = segment.get("start")
        segment_end = segment.get("end")
        text = str(segment.get("text", "")).strip()
        if (
            not isinstance(segment_start, (int, float))
            or not isinstance(segment_end, (int, float))
            or not math.isfinite(segment_start)
            or not math.isfinite(segment_end)
            or segment_end <= segment_start
            or not text
        ):
            continue
        srt_entries.append((segment_start, segment_end, text))
    srt_entries.sort(key=lambda cue: (cue[0], cue[1]))
    new_transcript = "\n\n".join(
        "{}\n{} --> {}\n{}".format(index, _format_timestamp(start), _format_timestamp(end), text)
        for index, (start, end, text) in enumerate(srt_entries, start=1)
    )
    with _ASR_CACHE_LOCK:
        if cache_key is not None:
            sampled_windows, previous_transcript = _ASR_SAMPLE_CACHE.get(cache_key, (set(), ""))
            sampled_windows.update(successful_window_keys)
            transcript = merge_transcripts(previous_transcript, new_transcript)
            _ASR_SAMPLE_CACHE[cache_key] = (sampled_windows, transcript)
            total_sampled = len(sampled_windows)
        else:
            transcript = merge_transcripts(previous_transcript, new_transcript)
            total_sampled = len(cache_window_keys)

    if not srt_entries:
        log.log(PROGRESS_LEVEL, "%s%s/%s found no speech in %d new audio samples", prefix, engine, model, len(windows))
        return None
    if transcript == previous_transcript:
        return None
    log.log(
        PROGRESS_LEVEL,
        "%sASR produced %d new transcript cues from %d new chunks (%d unique chunks sampled)",
        prefix,
        len(srt_entries),
        len(windows),
        total_sampled,
    )
    return transcript
