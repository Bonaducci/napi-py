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
from typing import List, Optional, Tuple

from napi.media_tools import find_executable

log = logging.getLogger(__name__)
WHISPERX_MODEL = "large-v3-turbo"
WHISPERX_FALLBACK_MODEL = "large-v3"
WHISPERX_GPU_BATCH_SIZE = 16
WHISPERX_FALLBACK_GPU_BATCH_SIZE = 8
WHISPERX_HIGH_VRAM_GPU_BATCH_SIZE = 32
WHISPERX_HIGH_VRAM_FALLBACK_GPU_BATCH_SIZE = 16
WHISPERX_CPU_BATCH_SIZE = 8
WHISPERX_MAX_THREADS = 32
WHISPERX_VAD_ONSET = 0.6
WHISPERX_VAD_OFFSET = 0.45
WHISPERX_CHUNK_SIZE = 5
WHISPERX_BEAM_SIZE = 5
WHISPERX_REPETITION_PENALTY = 1.15
WHISPERX_NO_REPEAT_NGRAM_SIZE = 3
WHISPERX_MIN_AVG_LOG_PROB = -0.5
WHISPERX_MIN_WORD_ALIGNMENT_SCORE = 0.65
WHISPERX_MIN_WORD_ALIGNMENT_SCORE_FLOOR = 0.25
GIBIBYTE = 1024**3


def _cuda_available() -> bool:
    if importlib.util.find_spec("torch") is None:
        return False
    torch = importlib.import_module("torch")
    return torch.cuda.is_available()


def _cuda_memory_gib() -> Optional[Tuple[float, float]]:
    torch = importlib.import_module("torch")
    try:
        free_bytes, total_bytes = torch.cuda.mem_get_info()
    except (AttributeError, RuntimeError) as error:
        log.warning("Could not inspect available CUDA VRAM: %s", error)
        return None
    return free_bytes / GIBIBYTE, total_bytes / GIBIBYTE


def _inference_options(model: str = WHISPERX_MODEL) -> List[str]:
    threads = min(WHISPERX_MAX_THREADS, os.process_cpu_count() or os.cpu_count() or 1)
    if _cuda_available():
        memory = _cuda_memory_gib()
        default_batch_size = (
            WHISPERX_FALLBACK_GPU_BATCH_SIZE if model == WHISPERX_FALLBACK_MODEL else WHISPERX_GPU_BATCH_SIZE
        )
        if memory is None:
            batch_size = default_batch_size
        else:
            free_gib, total_gib = memory
            if free_gib >= 20:
                batch_size = (
                    WHISPERX_HIGH_VRAM_FALLBACK_GPU_BATCH_SIZE
                    if model == WHISPERX_FALLBACK_MODEL
                    else WHISPERX_HIGH_VRAM_GPU_BATCH_SIZE
                )
            elif free_gib >= 12:
                batch_size = default_batch_size
            elif free_gib >= 8:
                batch_size = 4 if model == WHISPERX_FALLBACK_MODEL else 8
            else:
                batch_size = 2 if model == WHISPERX_FALLBACK_MODEL else 4
            log.info(
                "WhisperX CUDA VRAM: %.1f GiB free of %.1f GiB; using batch size %s",
                free_gib,
                total_gib,
                batch_size,
            )
        return [
            "--device",
            "cuda",
            "--compute_type",
            "float16",
            "--batch_size",
            str(batch_size),
            "--threads",
            str(threads),
        ]
    return ["--device", "cpu", "--batch_size", str(WHISPERX_CPU_BATCH_SIZE), "--threads", str(threads)]


def whisperx_command() -> Optional[List[str]]:
    executable = shutil.which("whisperx")
    if executable is not None:
        if os.name == "nt" and executable.lower().endswith((".bat", ".cmd")):
            return [os.environ.get("COMSPEC", "cmd.exe"), "/c", executable]
        return [executable]
    if importlib.util.find_spec("whisperx") is not None:
        return [sys.executable, "-m", "whisperx"]
    return None


def _audio_stream(movie_path: str, ffprobe: str) -> Optional[Tuple[int, Optional[str]]]:
    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index:stream_tags=language:stream_disposition=default",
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
    streams = json.loads(probe.stdout).get("streams", [])
    if not streams:
        return None

    def stream_language(stream) -> Optional[str]:
        language = str((stream.get("tags") or {}).get("language", "")).casefold()
        if language in ("en", "eng", "english") or language.startswith("en-"):
            return "en"
        if language in ("", "mis", "mul", "und", "unknown", "zxx"):
            return None
        return language

    stream = next((stream for stream in streams if stream_language(stream) == "en"), None)
    if stream is None:
        stream = next(
            (stream for stream in streams if (stream.get("disposition") or {}).get("default") == 1), streams[0]
        )
    stream_index = stream.get("index")
    return (stream_index, stream_language(stream)) if stream_index is not None else None


def _whisperx_python(command: List[str]) -> Optional[str]:
    executable = command[-1] if os.path.basename(command[0]).casefold() in ("cmd.exe", "command.com") else command[0]
    if os.path.basename(executable).casefold().startswith("python"):
        return executable

    resolved_executable = shutil.which(executable) or executable
    executable_directory = os.path.dirname(os.path.abspath(resolved_executable))
    python_name = "python.exe" if os.name == "nt" else "python"
    for directory in (executable_directory, os.path.dirname(executable_directory)):
        python_path = os.path.join(directory, python_name)
        if os.path.isfile(python_path):
            return python_path

    return sys.executable if importlib.util.find_spec("whisperx") is not None else None


def _format_timestamp(seconds: float) -> str:
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    return "{:02d}:{:02d}:{:02d},{:03d}".format(hours, minutes, whole_seconds, milliseconds)


def _high_confidence_srt(result: object) -> Tuple[str, int, int]:
    if not isinstance(result, dict) or not isinstance(result.get("segments"), list):
        raise ValueError("WhisperX JSON output has no segment list")

    segments = result["segments"]
    accepted = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        text = str(segment.get("text", "")).strip()
        tokens = re.findall(r"\w+", text)
        avg_log_prob = segment.get("avg_logprob")
        words = segment.get("words")
        if (
            len(tokens) < 2
            or not isinstance(avg_log_prob, (int, float))
            or not math.isfinite(avg_log_prob)
            or avg_log_prob < WHISPERX_MIN_AVG_LOG_PROB
            or not isinstance(words, list)
        ):
            continue

        aligned_words: List[Tuple[float, float, float]] = []
        for word in words:
            if not isinstance(word, dict) or not re.search(r"\w", str(word.get("word", ""))):
                continue
            start = word.get("start")
            end = word.get("end")
            score = word.get("score")
            if (
                not isinstance(start, (int, float))
                or not isinstance(end, (int, float))
                or not isinstance(score, (int, float))
                or not math.isfinite(start)
                or not math.isfinite(end)
                or not math.isfinite(score)
                or end < start
            ):
                aligned_words = []
                break
            aligned_words.append((start, end, score))

        if len(aligned_words) < 2:
            continue
        scores = [word[2] for word in aligned_words]
        if (
            sum(scores) / len(scores) < WHISPERX_MIN_WORD_ALIGNMENT_SCORE
            or min(scores) < WHISPERX_MIN_WORD_ALIGNMENT_SCORE_FLOOR
        ):
            continue

        start = aligned_words[0][0]
        end = aligned_words[-1][1]
        if end <= start:
            continue
        accepted.append((start, end, text))

    srt = "\n\n".join(
        "{}\n{} --> {}\n{}".format(index, _format_timestamp(start), _format_timestamp(end), text)
        for index, (start, end, text) in enumerate(accepted, start=1)
    )
    return srt, len(accepted), len(segments)


def transcribe_english_reference(movie_path: str, model: str = WHISPERX_MODEL) -> Optional[str]:
    command = whisperx_command()
    if command is None:
        log.warning(
            'WhisperX is unavailable; install it with `pip install "napi-py[whisperx]"` '
            "to enable transcript-based verification"
        )
        return None

    ffmpeg = find_executable("ffmpeg")
    ffprobe = find_executable("ffprobe")
    if ffmpeg is None or ffprobe is None:
        log.warning("WhisperX transcription needs ffmpeg and ffprobe")
        return None

    try:
        audio_stream = _audio_stream(movie_path, ffprobe)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        log.warning("Could not inspect audio tracks for WhisperX: %s", error)
        return None
    if audio_stream is None:
        log.warning("No audio track is available for WhisperX transcription")
        return None
    stream_index, audio_language = audio_stream
    if audio_language is not None and audio_language != "en":
        log.info(
            "Skipping WhisperX timing reference for non-English audio (%s); its translated words cannot be precisely aligned",
            audio_language,
        )
        return None

    with tempfile.TemporaryDirectory(prefix="napi-whisperx-") as temporary_directory:
        audio_path = os.path.join(temporary_directory, "audio.wav")
        output_directory = os.path.join(temporary_directory, "output")
        os.makedirs(output_directory, exist_ok=True)
        whisperx_environment = os.environ.copy()
        ffmpeg_directory = os.path.dirname(os.path.abspath(ffmpeg))
        whisperx_environment["PATH"] = os.pathsep.join(
            part for part in (ffmpeg_directory, whisperx_environment.get("PATH", "")) if part
        )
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
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "pcm_s16le",
                    audio_path,
                ],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            log.info("Generating an English audio reference with WhisperX %s", model)
            inference_options = _inference_options(model)
            option_value = lambda option, default: (
                inference_options[inference_options.index(option) + 1] if option in inference_options else default
            )
            runner_python = _whisperx_python(command)
            if runner_python is not None:
                runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "whisperx_runner.py")
                transcription_command = [
                    runner_python,
                    runner,
                    audio_path,
                    "--model",
                    model,
                    "--language",
                    "en",
                    "--device",
                    option_value("--device", "cpu"),
                    "--compute_type",
                    option_value("--compute_type", "default"),
                    "--batch_size",
                    option_value("--batch_size", str(WHISPERX_CPU_BATCH_SIZE)),
                    "--threads",
                    option_value("--threads", str(WHISPERX_MAX_THREADS)),
                    "--vad_onset",
                    str(WHISPERX_VAD_ONSET),
                    "--vad_offset",
                    str(WHISPERX_VAD_OFFSET),
                    "--chunk_size",
                    str(WHISPERX_CHUNK_SIZE),
                    "--beam_size",
                    str(WHISPERX_BEAM_SIZE),
                    "--repetition_penalty",
                    str(WHISPERX_REPETITION_PENALTY),
                    "--no_repeat_ngram_size",
                    str(WHISPERX_NO_REPEAT_NGRAM_SIZE),
                    "--output_dir",
                    output_directory,
                ]
            else:
                log.warning(
                    "Could not locate the Python environment for WhisperX; using its CLI without repetition controls"
                )
                transcription_command = (
                    command
                    + [
                        audio_path,
                        "--model",
                        model,
                        "--task",
                        "transcribe",
                        "--language",
                        "en",
                    ]
                    + inference_options
                    + [
                        "--vad_onset",
                        str(WHISPERX_VAD_ONSET),
                        "--vad_offset",
                        str(WHISPERX_VAD_OFFSET),
                        "--chunk_size",
                        str(WHISPERX_CHUNK_SIZE),
                        "--beam_size",
                        str(WHISPERX_BEAM_SIZE),
                        "--condition_on_previous_text",
                        "False",
                        "--output_format",
                        "json",
                        "--output_dir",
                        output_directory,
                        "--verbose",
                        "False",
                    ]
                )
            subprocess.run(
                transcription_command,
                check=True,
                capture_output=True,
                text=True,
                env=whisperx_environment,
                encoding="utf-8",
                errors="replace",
            )
            reference_path = os.path.join(output_directory, "audio.json")
            with open(reference_path, "r", encoding="utf-8-sig") as reference_file:
                result = json.load(reference_file)
            if not isinstance(result, dict) or result.get("language") != "en":
                detected_language = result.get("language") if isinstance(result, dict) else None
                log.warning(
                    "WhisperX detected %s audio instead of English; not using it as an English timing reference",
                    detected_language or "unknown-language",
                )
                return None
            transcript, retained_count, segment_count = _high_confidence_srt(result)
            if not retained_count:
                log.warning(
                    "WhisperX produced no high-confidence aligned cues; not using its %s segments as a timing reference",
                    segment_count,
                )
                return None
            log.info(
                "WhisperX retained %d high-confidence aligned cues from %d segments",
                retained_count,
                segment_count,
            )
            return transcript
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            detail = (
                error.stderr.strip()
                if isinstance(error, subprocess.CalledProcessError) and error.stderr
                else str(error)
            )
            log.warning("WhisperX could not generate an English reference: %s", detail)
            return None
