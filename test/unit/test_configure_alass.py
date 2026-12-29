import zipfile

import pytest


def _write_windows_alass_archive(archive_path):
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("alass-windows64/alass.bat", "@echo off\n")
        archive.writestr("alass-windows64/bin/alass-cli.exe", b"alass")
        archive.writestr("alass-windows64/ffmpeg/bin/ffmpeg.exe", b"ffmpeg")
        archive.writestr("alass-windows64/ffmpeg/bin/ffprobe.exe", b"ffprobe")


def test_configure_alass_downloads_extracts_and_skips_pinned_install(tmp_path, monkeypatch, capsys):
    import napi.configure_alass as configure

    install_directory = tmp_path / "tools" / "alass"
    monkeypatch.setattr(configure, "ALASS_INSTALL_DIRECTORY", install_directory)
    monkeypatch.setattr(configure, "_release_asset", lambda: ("https://release/alass.zip", "digest", True))
    downloads = []

    def fake_download(_url, _digest, destination):
        downloads.append(destination)
        _write_windows_alass_archive(destination)

    monkeypatch.setattr(configure, "_download_asset", fake_download)

    configure.configure_alass()
    assert (install_directory / "alass.bat").read_text(encoding="utf-8") == "@echo off\n"
    assert (install_directory / "bin" / "alass-cli.exe").read_bytes() == b"alass"
    assert (install_directory / ".napi-version").read_text(encoding="ascii").strip() == configure.ALASS_VERSION
    assert len(downloads) == 1
    assert "Installed Alass" in capsys.readouterr().out

    configure.configure_alass()
    assert len(downloads) == 1
    assert "already installed" in capsys.readouterr().out


def test_configure_alass_rejects_unsafe_windows_archive_paths(tmp_path):
    import napi.configure_alass as configure

    archive_path = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("alass-windows64/../../outside.exe", b"bad")

    with pytest.raises(RuntimeError, match="unsafe path"):
        configure._extract_windows_archive(archive_path, tmp_path / "stage")

    assert not (tmp_path / "outside.exe").exists()


def test_release_asset_selects_pinned_windows_build(monkeypatch):
    import napi.configure_alass as configure

    monkeypatch.setattr(configure.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(configure.sys, "platform", "win32")

    assert configure._release_asset() == (
        configure.ALASS_WINDOWS_URL,
        configure.ALASS_WINDOWS_SHA256,
        True,
    )
