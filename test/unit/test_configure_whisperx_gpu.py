def test_gpu_setup_installs_cuda_torch_when_gpu_is_detected(monkeypatch):
    import napi.configure_whisperx_gpu as configure

    install_calls = []
    device_names = iter(("", "NVIDIA GeForce RTX 4090"))
    monkeypatch.setattr(configure, "_nvidia_gpus", lambda: ["NVIDIA GeForce RTX 4090"])
    monkeypatch.setattr(configure, "_cuda_device", lambda: next(device_names))
    monkeypatch.setattr(configure, "_install_cuda_torch", lambda: install_calls.append(True))

    configure.main()

    assert install_calls == [True]


def test_gpu_setup_keeps_an_existing_cuda_torch_install(monkeypatch):
    import napi.configure_whisperx_gpu as configure

    def fail_install():
        raise AssertionError("CUDA PyTorch should already be configured")

    monkeypatch.setattr(configure, "_nvidia_gpus", lambda: ["NVIDIA GeForce RTX 4090"])
    monkeypatch.setattr(configure, "_cuda_device", lambda: "NVIDIA GeForce RTX 4090")
    monkeypatch.setattr(configure, "_install_cuda_torch", fail_install)

    configure.main()
