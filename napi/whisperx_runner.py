import argparse
import gc
import os

import torch
import whisperx  # type: ignore[import-untyped]
from whisperx.utils import get_writer  # type: ignore[import-untyped]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("audio")
    parser.add_argument("--model", required=True)
    parser.add_argument("--language", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--compute_type", required=True)
    parser.add_argument("--batch_size", type=int, required=True)
    parser.add_argument("--threads", type=int, required=True)
    parser.add_argument("--vad_onset", type=float, required=True)
    parser.add_argument("--vad_offset", type=float, required=True)
    parser.add_argument("--chunk_size", type=int, required=True)
    parser.add_argument("--beam_size", type=int, required=True)
    parser.add_argument("--repetition_penalty", type=float, required=True)
    parser.add_argument("--no_repeat_ngram_size", type=int, required=True)
    parser.add_argument("--output_dir", required=True)
    args = parser.parse_args()

    if args.threads > 0:
        torch.set_num_threads(args.threads)

    audio = whisperx.load_audio(args.audio)
    model = whisperx.load_model(
        args.model,
        device=args.device,
        compute_type=args.compute_type,
        language=args.language,
        task="transcribe",
        threads=args.threads,
        asr_options={
            "beam_size": args.beam_size,
            "repetition_penalty": args.repetition_penalty,
            "no_repeat_ngram_size": args.no_repeat_ngram_size,
            "condition_on_previous_text": False,
        },
        vad_method="pyannote",
        vad_options={
            "chunk_size": args.chunk_size,
            "vad_onset": args.vad_onset,
            "vad_offset": args.vad_offset,
        },
    )
    result = model.transcribe(
        audio,
        batch_size=args.batch_size,
        chunk_size=args.chunk_size,
        print_progress=False,
        verbose=False,
    )
    del model
    gc.collect()
    if args.device == "cuda":
        torch.cuda.empty_cache()

    align_language = result.get("language", args.language)
    align_model, metadata = whisperx.load_align_model(language_code=align_language, device=args.device)
    if align_model is not None:
        result = whisperx.align(
            result["segments"],
            align_model,
            metadata,
            audio,
            args.device,
            print_progress=False,
        )
        result["language"] = align_language
    del align_model
    gc.collect()
    if args.device == "cuda":
        torch.cuda.empty_cache()

    os.makedirs(args.output_dir, exist_ok=True)
    writer = get_writer("json", args.output_dir)
    writer(result, args.audio, {})


if __name__ == "__main__":
    main()
