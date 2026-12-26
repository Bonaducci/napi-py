import json
import sys
import types

from napi import browser_install


def test_install_native_host_registers_chrome_edge_and_brave(monkeypatch, tmp_path):
    registry_paths = []
    script_directory = tmp_path / "Scripts"
    script_directory.mkdir()
    native_host_path = script_directory / "napi-py-native-host.exe"
    native_host_path.touch()

    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

    fake_winreg = types.ModuleType("winreg")
    fake_winreg.HKEY_CURRENT_USER = object()
    fake_winreg.REG_SZ = 1
    fake_winreg.CreateKey = lambda _, path: (registry_paths.append(path), FakeKey())[1]
    fake_winreg.SetValueEx = lambda *_: None

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(browser_install.sysconfig, "get_path", lambda _: str(script_directory))
    with monkeypatch.context() as patch:
        patch.setattr(browser_install.os, "name", "nt")
        patch.setitem(sys.modules, "winreg", fake_winreg)
        manifest_path = browser_install.install_native_host("a" * 32)

    assert registry_paths == [
        r"Software\Google\Chrome\NativeMessagingHosts\com.napi_py.browser",
        r"Software\Microsoft\Edge\NativeMessagingHosts\com.napi_py.browser",
        r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.napi_py.browser",
    ]
    with open(manifest_path, encoding="utf-8") as manifest_file:
        manifest = json.load(manifest_file)
    assert manifest["path"] == str(native_host_path)
    assert "args" not in manifest
