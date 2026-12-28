"""Set up an isolated CUDA OCR environment without conflicting with Argos Translate."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

GPU_ENVIRONMENT = "ocr-gpu"
GPU_PYTHON_MARKER = Path(sys.prefix) / "napi-pgsrip-python.txt"


def _remove_gpu_python_marker() -> None:
    GPU_PYTHON_MARKER.unlink(missing_ok=True)


def main() -> None:
    if sys.platform != "win32":
        _remove_gpu_python_marker()
        print("Automatic GPU OCR setup is currently supported on Windows; embedded subtitle OCR will use CPU.")
        return

    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi is None:
        _remove_gpu_python_marker()
        print("NVIDIA GPU not detected; embedded subtitle OCR will use CPU.")
        return

    try:
        gpu_detection = subprocess.run(
            [nvidia_smi, "-L"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as error:
        _remove_gpu_python_marker()
        print("Could not verify an NVIDIA GPU; embedded subtitle OCR will use CPU.")
        print(error)
        return
    if not gpu_detection.stdout.strip():
        _remove_gpu_python_marker()
        print("No NVIDIA GPU detected; embedded subtitle OCR will use CPU.")
        return

    environments = subprocess.run(
        ["pdm", "venv", "list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    environment_exists = re.search(r"^\s*[-*]?\s*{}:".format(re.escape(GPU_ENVIRONMENT)), environments, re.MULTILINE)
    create_environment = ["pdm", "venv", "create", "--name", GPU_ENVIRONMENT]
    if environment_exists:
        environment_version = subprocess.run(
            [
                "pdm",
                "run",
                "--venv",
                GPU_ENVIRONMENT,
                "python",
                "-c",
                "import sys; print('{}.{}'.format(sys.version_info.major, sys.version_info.minor))",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if environment_version != "{}.{}".format(sys.version_info.major, sys.version_info.minor):
            create_environment.append("--force")
    create_environment.append(sys.executable)
    if not environment_exists or "--force" in create_environment:
        subprocess.run(create_environment, check=True)

    subprocess.run(
        [
            "pdm",
            "sync",
            "--venv",
            GPU_ENVIRONMENT,
            "--prod",
            "-G",
            GPU_ENVIRONMENT,
        ],
        check=True,
    )
    gpu_python = subprocess.run(
        ["pdm", "run", "--venv", GPU_ENVIRONMENT, "python", "-c", "import sys; print(sys.executable)"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        provider_result = subprocess.run(
            [
                "pdm",
                "run",
                "--venv",
                GPU_ENVIRONMENT,
                "python",
                "-c",
                "import onnxruntime; print(','.join(onnxruntime.get_available_providers()))",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        _remove_gpu_python_marker()
        print("GPU OCR could not initialize; embedded subtitle OCR will use CPU.")
        print((error.stderr or error.stdout).strip())
        return

    providers = provider_result.stdout.strip().split(",")
    if "DmlExecutionProvider" not in providers:
        _remove_gpu_python_marker()
        print("The DirectML GPU provider is unavailable; embedded subtitle OCR will use CPU.")
        return

    GPU_PYTHON_MARKER.write_text(gpu_python, encoding="utf-8")
    print("GPU OCR is ready; it uses a separate environment from local translation.")


if __name__ == "__main__":
    main()
