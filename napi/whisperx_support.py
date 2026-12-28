import importlib
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from typing import List, Optional, Tuple

from napi.media_tools import find_executable

log = logging.getLogger(__name__)
WHISPERX_MODEL = "large-v3-turbo"
WHISPERX_GPU_BATCH_SIZE = 16
WHISPERX_CPU_BATCH_SIZE = 8
WHISPERX_MAX_THREADS = 32


def _cuda_available() -> bool:
    if importlib.util.find_spec("torch") is None:
        return False
    torch = importlib.import_module("torch")
    return torch.cuda.is_available()


def _inference_options() -> List[str]:
    threads = min(WHISPERX_MAX_THREADS, os.process_cpu_count() or os.cpu_count() or 1)
    if _cuda_available():
        return [
            "--device",
            "cuda",
            "--compute_type",
            "float16",
            "--batch_size",
            str(WHISPERX_GPU_BATCH_SIZE),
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


def _audio_stream(movie_path: str, ffprobe: str) -> Optional[Tuple[int, bool]]:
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

    def is_english(stream) -> bool:
        language = str((stream.get("tags") or {}).get("language", "")).casefold()
        return language in ("en", "eng", "english") or language.startswith("en-")

    stream = next((stream for stream in streams if is_english(stream)), None)
    if stream is None:
        stream = next(
            (stream for stream in streams if (stream.get("disposition") or {}).get("default") == 1), streams[0]
        )
    stream_index = stream.get("index")
    return (stream_index, is_english(stream)) if stream_index is not None else None


def transcribe_english_reference(movie_path: str) -> Optional[str]:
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
    stream_index, english_audio = audio_stream

    with tempfile.TemporaryDirectory(prefix="napi-whisperx-") as temporary_directory:
        audio_path = os.path.join(temporary_directory, "audio.wav")
        output_directory = os.path.join(temporary_directory, "output")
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
            log.info("Generating an English audio reference with WhisperX %s", WHISPERX_MODEL)
            task = "transcribe" if english_audio else "translate"
            language_options = ["--language", "en"] if english_audio else []
            subprocess.run(
                command
                + [
                    audio_path,
                    "--model",
                    WHISPERX_MODEL,
                    "--task",
                    task,
                ]
                + language_options
                + _inference_options()
                + [
                    "--output_format",
                    "srt",
                    "--output_dir",
                    output_directory,
                    "--verbose",
                    "False",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=whisperx_environment,
                encoding="utf-8",
                errors="replace",
            )
            reference_path = os.path.join(output_directory, "audio.srt")
            with open(reference_path, "r", encoding="utf-8-sig") as reference_file:
                return reference_file.read()
        except (OSError, subprocess.SubprocessError) as error:
            detail = (
                error.stderr.strip()
                if isinstance(error, subprocess.CalledProcessError) and error.stderr
                else str(error)
            )
            log.warning("WhisperX could not generate an English reference: %s", detail)
            return None
