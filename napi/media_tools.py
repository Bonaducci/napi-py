import os
import shutil
from typing import Optional


def find_executable(name: str) -> Optional[str]:
    extension = ".exe" if os.name == "nt" else ""
    local_executable = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "tools",
        "ffmpeg",
        "bin",
        name + extension,
    )
    if os.path.isfile(local_executable):
        return local_executable
    return shutil.which(name)
