"""Install CUDA-enabled PyTorch when WhisperX can use an NVIDIA GPU."""

import importlib.util
import shutil
import subprocess
import sys

CUDA_WHEEL_INDEX = "https://download.pytorch.org/whl/cu128"
CUDA_WHEELS = (
    "torch==2.8.0+cu128",
    "torchvision==0.23.0+cu128",
    "torchaudio==2.8.0+cu128",
)


def _nvidia_gpus() -> list[str]:
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi is None:
        return []
    result = subprocess.run(
        [nvidia_smi, "--query-gpu=name", "--format=csv,noheader"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return [name.strip() for name in result.stdout.splitlines() if name.strip()]


def _cuda_device() -> str:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import torch; print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _install_cuda_torch() -> None:
    if importlib.util.find_spec("pip") is None:
        subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"], check=True)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--index-url",
            CUDA_WHEEL_INDEX,
            "--no-deps",
            *CUDA_WHEELS,
        ],
        check=True,
    )


def main() -> None:
    gpus = _nvidia_gpus()
    if not gpus:
        print("No NVIDIA GPU detected; WhisperX will use CPU.")
        return

    device = _cuda_device()
    if not device:
        _install_cuda_torch()
        device = _cuda_device()
    if not device:
        raise RuntimeError("CUDA PyTorch was installed, but WhisperX cannot access an NVIDIA GPU")
    print("WhisperX CUDA is ready on {}.".format(device))


if __name__ == "__main__":
    main()
