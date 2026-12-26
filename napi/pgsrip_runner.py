"""Run pgsrip with a GPU provider enabled when ONNX Runtime can provide it."""

import argparse
import json
from importlib import import_module
import sys
from typing import Any

SAMPLE_ITEM_LIMIT = 8


def _enable_cuda() -> None:
    try:
        onnxruntime = import_module("onnxruntime")
    except ImportError:
        return

    providers = onnxruntime.get_available_providers()
    if "DmlExecutionProvider" in providers:
        use_cuda = False
        use_dml = True
    elif "CUDAExecutionProvider" in providers:
        preload_dlls = getattr(onnxruntime, "preload_dlls", None)
        if preload_dlls is not None:
            preload_dlls()
        use_cuda = True
        use_dml = False
    else:
        return

    rapidocr_engine_module = import_module("pgsrip.engines.rapidocr")
    rapidocr_engine = rapidocr_engine_module.RapidOcrEngine

    original_config = rapidocr_engine.config

    def gpu_config(self: Any, version: str, lang: str, size: str) -> Any:
        config = original_config(self, version, lang, size)
        config.engine_cfg.use_cuda = use_cuda
        config.engine_cfg.use_dml = use_dml
        return config

    rapidocr_engine.config = gpu_config


def _sample_tracks(arguments: list[str]) -> None:
    Language = import_module("babelfish").Language
    RapidOcrEngine = import_module("pgsrip.engines.rapidocr").RapidOcrEngine
    pgs_formats = import_module("pgsrip.formats.pgs")
    read_display_sets = pgs_formats.read_display_sets
    read_items = pgs_formats.read_items

    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("tracks", nargs="+", help="Tracks in stream-index=path form")
    options = parser.parse_args(arguments)

    sample_items = []
    sample_streams = []
    results = {}
    for track in options.tracks:
        stream_index, separator, sup_path = track.partition("=")
        if not separator:
            parser.error("Tracks must use stream-index=path form")
        with open(sup_path, "rb") as subtitle_file:
            items = read_items(read_display_sets(subtitle_file.read(), sup_path), sup_path)
        if len(items) > SAMPLE_ITEM_LIMIT:
            sample_indices = {
                round(index * (len(items) - 1) / (SAMPLE_ITEM_LIMIT - 1)) for index in range(SAMPLE_ITEM_LIMIT)
            }
            items = [item for index, item in enumerate(items) if index in sample_indices]
        results[stream_index] = ""
        sample_items.extend(items)
        sample_streams.extend([stream_index] * len(items))

    if sample_items:
        language = Language.fromietf("en")
        engine = RapidOcrEngine(workers=max(1, options.workers))
        engine.prepare([language])
        if engine.supports(language):
            for stream_index, reading in zip(
                sample_streams,
                engine.recognize(sample_items, language, None),
            ):
                if reading.text:
                    results[stream_index] += reading.text + "\n"

    json.dump(results, sys.stdout)


def main() -> None:
    _enable_cuda()

    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        _sample_tracks(sys.argv[2:])
        return

    import_module("pgsrip.cli").pgsrip()


if __name__ == "__main__":
    main()
