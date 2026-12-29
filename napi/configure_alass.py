"""Install the pinned Alass release used by subtitle synchronization."""

import hashlib
import os
import platform
import shutil
import stat
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Optional, Tuple

ALASS_VERSION = "v2.0.0"
ALASS_INSTALL_DIRECTORY = Path(__file__).resolve().parent.parent / "tools" / "alass"
ALASS_RELEASE_BASE_URL = "https://github.com/kaegi/alass/releases/download/{}".format(ALASS_VERSION)
ALASS_WINDOWS_URL = ALASS_RELEASE_BASE_URL + "/alass-windows64.zip"
ALASS_WINDOWS_SHA256 = "e81a72f97f592910e909a2352d6b8c0de0801c51ac1383bad4ebf3f2ecdd2fd8"
ALASS_LINUX_URL = ALASS_RELEASE_BASE_URL + "/alass-linux64"
ALASS_LINUX_SHA256 = "7bd0b9ae7e035d3ba940eacffb21243614df36231d47f21f0b4ce42001ab7fcd"
DOWNLOAD_TIMEOUT_SECONDS = 120
WINDOWS_ARCHIVE_ROOT = "alass-windows64"


def _release_asset() -> Optional[Tuple[str, str, bool]]:
    machine = platform.machine().casefold()
    if machine not in ("amd64", "x86_64"):
        return None
    if sys.platform == "win32":
        return ALASS_WINDOWS_URL, ALASS_WINDOWS_SHA256, True
    if sys.platform.startswith("linux"):
        return ALASS_LINUX_URL, ALASS_LINUX_SHA256, False
    return None


def _download_asset(url: str, expected_sha256: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "napi-py-configure"})
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            with destination.open("wb") as downloaded_file:
                while chunk := response.read(1024 * 1024):
                    digest.update(chunk)
                    downloaded_file.write(chunk)
    except (OSError, urllib.error.URLError) as error:
        raise RuntimeError(
            "Could not download Alass {} from its official GitHub release".format(ALASS_VERSION)
        ) from error
    actual_sha256 = digest.hexdigest()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            "Alass {} archive checksum mismatch: expected {}, received {}".format(
                ALASS_VERSION, expected_sha256, actual_sha256
            )
        )


def _extract_windows_archive(archive_path: Path, destination: Path) -> None:
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for member in archive.infolist():
                member_path = PurePosixPath(member.filename)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise RuntimeError("Alass release archive contains an unsafe path")
                if not member_path.parts or member_path.parts[0] != WINDOWS_ARCHIVE_ROOT:
                    raise RuntimeError("Alass release archive has an unexpected layout")
                relative_path = member_path.parts[1:]
                if not relative_path:
                    continue
                mode = member.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise RuntimeError("Alass release archive contains a symbolic link")
                output_path = destination.joinpath(*relative_path)
                if member.is_dir():
                    output_path.mkdir(parents=True, exist_ok=True)
                    continue
                output_path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, output_path.open("wb") as target:
                    shutil.copyfileobj(source, target)
    except (OSError, zipfile.BadZipFile) as error:
        raise RuntimeError("Could not extract the official Alass Windows release") from error

    required_files = (
        destination / "alass.bat",
        destination / "bin" / "alass-cli.exe",
        destination / "ffmpeg" / "bin" / "ffmpeg.exe",
        destination / "ffmpeg" / "bin" / "ffprobe.exe",
    )
    if not all(file_path.is_file() for file_path in required_files):
        raise RuntimeError("The Alass Windows release is missing required executable files")


def _is_installed(directory: Path, windows: bool) -> bool:
    marker = directory / ".napi-version"
    if not marker.is_file() or marker.read_text(encoding="ascii").strip() != ALASS_VERSION:
        return False
    if windows:
        return all(
            file_path.is_file()
            for file_path in (
                directory / "alass.bat",
                directory / "bin" / "alass-cli.exe",
                directory / "ffmpeg" / "bin" / "ffmpeg.exe",
                directory / "ffmpeg" / "bin" / "ffprobe.exe",
            )
        )
    executable = directory / "alass-cli"
    return executable.is_file() and os.access(executable, os.X_OK)


def configure_alass() -> None:
    release_asset = _release_asset()
    if release_asset is None:
        print(
            "No pinned Alass {} binary is available for {} {}; skipping Alass installation.".format(
                ALASS_VERSION, platform.system(), platform.machine()
            )
        )
        return
    url, expected_sha256, windows = release_asset
    if _is_installed(ALASS_INSTALL_DIRECTORY, windows):
        print("Alass {} is already installed.".format(ALASS_VERSION))
        return

    with tempfile.TemporaryDirectory(prefix="napi-alass-configure-") as temporary_directory:
        temporary_path = Path(temporary_directory)
        downloaded_path = temporary_path / ("alass.zip" if windows else "alass-cli")
        staged_directory = temporary_path / "alass"
        staged_directory.mkdir()
        _download_asset(url, expected_sha256, downloaded_path)
        if windows:
            _extract_windows_archive(downloaded_path, staged_directory)
        else:
            staged_executable = staged_directory / "alass-cli"
            shutil.copyfile(downloaded_path, staged_executable)
            staged_executable.chmod(staged_executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        (staged_directory / ".napi-version").write_text(ALASS_VERSION + "\n", encoding="ascii")
        ALASS_INSTALL_DIRECTORY.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staged_directory, ALASS_INSTALL_DIRECTORY, dirs_exist_ok=True)

    if not _is_installed(ALASS_INSTALL_DIRECTORY, windows):
        raise RuntimeError("Alass installation did not produce the expected executable files")
    print("Installed Alass {} in {}.".format(ALASS_VERSION, ALASS_INSTALL_DIRECTORY))


def main() -> None:
    configure_alass()


if __name__ == "__main__":
    main()
