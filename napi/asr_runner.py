import argparse
import gc
import json
import math
import os
import re
import sys
import threading
import wave
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional

_worker_state = threading.local()
_model_load_lock = threading.Lock()
WHISPERX_MIN_AVG_LOG_PROB = -0.5
WHISPERX_MIN_WORD_ALIGNMENT_SCORE = 0.65
WHISPERX_MIN_WORD_ALIGNMENT_SCORE_FLOOR = 0.25


def _load_pcm_wav(audio_path: str):
    import numpy as np

    with wave.open(audio_path, "rb") as audio_file:
        if audio_file.getnchannels() != 1 or audio_file.getsampwidth() != 2 or audio_file.getframerate() != 16000:
            raise ValueError("ASR chunks must be 16 kHz mono PCM audio")
        samples = np.frombuffer(audio_file.readframes(audio_file.getnframes()), dtype="<i2")
    return samples.astype(np.float32) / 32768.0


def _confident_whisperx_segment(transcribed: object, aligned: object) -> Optional[Dict[str, object]]:
    if not isinstance(transcribed, dict) or not isinstance(aligned, dict):
        return None
    text = str(transcribed.get("text", "")).strip()
    avg_logprob = transcribed.get("avg_logprob")
    words = aligned.get("words")
    if (
        len(re.findall(r"\w+", text)) < 2
        or not isinstance(avg_logprob, (int, float))
        or not math.isfinite(avg_logprob)
        or avg_logprob < WHISPERX_MIN_AVG_LOG_PROB
        or not isinstance(words, list)
    ):
        return None

    aligned_words = []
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
            return None
        aligned_words.append((start, end, score))
    if len(aligned_words) < 2:
        return None

    scores = [word[2] for word in aligned_words]
    if (
        sum(scores) / len(scores) < WHISPERX_MIN_WORD_ALIGNMENT_SCORE
        or min(scores) < WHISPERX_MIN_WORD_ALIGNMENT_SCORE_FLOOR
    ):
        return None
    start = aligned_words[0][0]
    end = aligned_words[-1][1]
    return {"start": start, "end": end, "text": text} if end > start else None


def _load_worker(engine: str, model_name: str, device: str, compute_type: str, threads: int):
    import torch

    if engine == "stable-ts":
        import stable_whisper  # type: ignore[import-not-found,import-untyped]

        model = stable_whisper.load_model(model_name, device=device)
        return model, None, stable_whisper
    if engine == "stable-ts-fw":
        import stable_whisper  # type: ignore[import-not-found,import-untyped]

        model = stable_whisper.load_faster_whisper(
            model_name,
            device=device,
            compute_type=compute_type,
            cpu_threads=threads,
            num_workers=1,
        )
        return model, None, stable_whisper
    if engine == "whisperx":
        import whisperx  # type: ignore[import-untyped]

        model = whisperx.load_model(
            model_name,
            device=device,
            compute_type=compute_type,
            language="en",
            task="transcribe",
            threads=threads,
            asr_options={
                "beam_size": 5,
                "repetition_penalty": 1.15,
                "no_repeat_ngram_size": 3,
                "condition_on_previous_text": False,
            },
            vad_method="pyannote",
            vad_options={"chunk_size": 5, "vad_onset": 0.6, "vad_offset": 0.45},
        )
        align_model, metadata = whisperx.load_align_model(language_code="en", device=device)
        return (model, align_model), metadata, whisperx
    raise ValueError("Unsupported ASR backend: {}".format(engine))


def _worker_transcribe(job: Dict[str, object], args: argparse.Namespace) -> List[Dict[str, object]]:
    if not hasattr(_worker_state, "runtime"):
        with _model_load_lock:
            if not hasattr(_worker_state, "runtime"):
                _worker_state.runtime = _load_worker(
                    args.backend,
                    args.model,
                    args.device,
                    args.compute_type,
                    args.threads,
                )
    model_bundle, metadata, library = _worker_state.runtime
    audio_path = str(job["audio"])
    if args.backend == "whisperx":
        model, align_model = model_bundle
        audio = library.load_audio(audio_path)
        result = model.transcribe(
            audio,
            batch_size=args.batch_size if args.device == "cuda" else 1,
            chunk_size=5,
            language="en",
            print_progress=False,
            verbose=False,
        )
        transcribed_segments = result.get("segments", [])
        result = library.align(
            transcribed_segments,
            align_model,
            metadata,
            audio,
            args.device,
            print_progress=False,
        )
        raw_segments = result.get("segments", [])
    else:
        batch_options = (
            {"batch_size": args.batch_size} if args.backend == "stable-ts-fw" and args.device == "cuda" else {}
        )
        audio = _load_pcm_wav(audio_path) if args.backend == "stable-ts-fw" else audio_path
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r"Cannot clamp due to missing/no word-timestamps",
                category=UserWarning,
            )
            warnings.filterwarnings(
                "ignore",
                message=r"Failed to transcribe audio\. Result contains no text",
                category=UserWarning,
            )
            result = model_bundle.transcribe(
                audio,
                language="en",
                vad={"cache": False},
                vad_threshold=0.5,
                only_voice_freq=True,
                verbose=None,
                condition_on_previous_text=False,
                **batch_options,
            )
            if args.backend == "stable-ts" and getattr(args, "refine_asr", False) and result.segments:
                result = model_bundle.refine(audio, result, verbose=None, only_voice_freq=True)
        raw_segments = result.segments

    raw_duration = job.get("duration")
    raw_offset = job.get("offset")
    if not isinstance(raw_duration, (int, float)) or not isinstance(raw_offset, (int, float)):
        raise ValueError("ASR job has invalid duration or offset")
    duration = float(raw_duration)
    offset = float(raw_offset)
    segments = []
    for index, segment in enumerate(raw_segments):
        if args.backend == "whisperx":
            if not isinstance(transcribed_segments, list) or index >= len(transcribed_segments):
                continue
            segment = _confident_whisperx_segment(transcribed_segments[index], segment)
            if segment is None:
                continue
        start = getattr(segment, "start", None) if not isinstance(segment, dict) else segment.get("start")
        end = getattr(segment, "end", None) if not isinstance(segment, dict) else segment.get("end")
        text = getattr(segment, "text", None) if not isinstance(segment, dict) else segment.get("text")
        if (
            not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
            or start <= 0.3
            or end >= duration - 0.3
            or end <= start
            or not isinstance(text, str)
            or not text.strip()
        ):
            continue
        segments.append({"start": offset + start, "end": offset + end, "text": text.strip()})
    return segments


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("stable-ts", "stable-ts-fw", "whisperx"), required=True)
    parser.add_argument("--model", choices=("large-v3", "large-v3-turbo"), required=True)
    parser.add_argument("--device", choices=("cpu", "cuda"), required=True)
    parser.add_argument("--compute-type", required=True)
    parser.add_argument("--threads", type=int, required=True)
    parser.add_argument("--batch-size", type=int, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--progress-position", type=int, default=None)
    parser.add_argument("--refine-asr", action="store_true")
    parser.add_argument("--jobs", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    import torch

    torch.set_num_threads(max(1, args.threads))
    with open(args.jobs, "r", encoding="utf-8") as jobs_file:
        jobs = json.load(jobs_file)
    segments = []
    completed_jobs = []
    failures = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {executor.submit(_worker_transcribe, job, args): job for job in jobs}
        completed_futures = as_completed(futures)
        if args.progress_position is not None and sys.stderr.isatty():
            try:
                from tqdm import tqdm  # type: ignore[import-untyped]

                completed_futures = tqdm(
                    completed_futures,
                    total=len(futures),
                    desc="ASR",
                    unit="chunk",
                    position=args.progress_position,
                    leave=False,
                    dynamic_ncols=True,
                )
            except ImportError:
                pass
        for future in completed_futures:
            job = futures[future]
            try:
                segments.extend(future.result())
                completed_jobs.append({"offset": job["offset"], "duration": job["duration"]})
            except Exception as error:
                failures.append(
                    {
                        "offset": job["offset"],
                        "duration": job["duration"],
                        "error": str(error),
                    }
                )
    segments.sort(key=lambda segment: (segment["start"], segment["end"]))
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as result_file:
        json.dump({"segments": segments, "completed": completed_jobs, "failures": failures}, result_file)
    gc.collect()
    if args.device == "cuda":
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
