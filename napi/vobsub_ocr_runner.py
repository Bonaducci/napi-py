"""Run VobSub OCR with the configured CPU or GPU OCR environment."""

import argparse
import json
import logging
import sys

from napi.vobsub_ocr import recognize_vobsub_tracks


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--language", choices=("en", "pl"), required=True)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--streams", required=True, help="Comma-separated subtitle stream indexes")
    parser.add_argument("movie")
    args = parser.parse_args()

    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    stream_indices = [int(value) for value in args.streams.split(",") if value]
    json.dump(
        recognize_vobsub_tracks(args.movie, stream_indices, args.language, max(1, args.workers)),
        sys.stdout,
        ensure_ascii=True,
    )


if __name__ == "__main__":
    main()
