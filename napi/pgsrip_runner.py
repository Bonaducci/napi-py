"""Run pgsrip with a GPU provider enabled when ONNX Runtime can provide it."""

from importlib import import_module
from typing import Any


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


def main() -> None:
    _enable_cuda()

    import_module("pgsrip.cli").pgsrip()


if __name__ == "__main__":
    main()
