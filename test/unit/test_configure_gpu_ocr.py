from types import SimpleNamespace


def test_gpu_ocr_environment_uses_project_python_version(tmp_path, monkeypatch):
    import sys

    import napi.configure_gpu_ocr as configure

    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        if command == ["nvidia-smi.exe", "-L"]:
            return SimpleNamespace(stdout="GPU 0: Example GPU")
        if command == ["pdm", "venv", "list"]:
            return SimpleNamespace(stdout="- ocr-gpu: existing environment")
        if command[-1] == "import sys; print('{}.{}'.format(sys.version_info.major, sys.version_info.minor))":
            return SimpleNamespace(stdout="3.14\n")
        if command[-1] == "import sys; print(sys.executable)":
            return SimpleNamespace(stdout="gpu-python.exe\n")
        if command[-1] == "import onnxruntime; print(','.join(onnxruntime.get_available_providers()))":
            return SimpleNamespace(stdout="DmlExecutionProvider,CPUExecutionProvider\n")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(configure.sys, "platform", "win32")
    monkeypatch.setattr(configure, "GPU_PYTHON_MARKER", tmp_path / "napi-pgsrip-python.txt")
    monkeypatch.setattr(configure.shutil, "which", lambda _: "nvidia-smi.exe")
    monkeypatch.setattr(configure.subprocess, "run", fake_run)

    configure.main()

    assert ["pdm", "venv", "create", "--name", "ocr-gpu", "--force", sys.executable] in commands
    assert (tmp_path / "napi-pgsrip-python.txt").read_text(encoding="utf-8") == "gpu-python.exe"
