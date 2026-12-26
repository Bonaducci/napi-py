import argparse
import json
import os
import re
import sys
import sysconfig

NATIVE_HOST_NAME = "com.napi_py.browser"
EXTENSION_ID_PATTERN = re.compile(r"^[a-p]{32}$")


def install_native_host(extension_id: str) -> str:
    if os.name != "nt":
        raise RuntimeError("Automatic native host registration is currently supported on Windows only")
    if not EXTENSION_ID_PATTERN.match(extension_id):
        raise ValueError("Extension ID must be the 32-character ID shown on chrome://extensions")

    import winreg

    app_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    host_directory = os.path.join(app_data, "napi-py", "browser")
    os.makedirs(host_directory, exist_ok=True)
    manifest_path = os.path.join(host_directory, NATIVE_HOST_NAME + ".json")
    native_host_path = os.path.join(sysconfig.get_path("scripts"), "napi-py-native-host.exe")
    if not os.path.isfile(native_host_path):
        raise RuntimeError("Native host launcher not found; refresh the editable install and try again")
    manifest = {
        "name": NATIVE_HOST_NAME,
        "description": "napi-py browser catalog bridge",
        "path": native_host_path,
        "type": "stdio",
        "allowed_origins": ["chrome-extension://{}/".format(extension_id)],
    }
    with open(manifest_path, "w", encoding="utf-8") as manifest_file:
        json.dump(manifest, manifest_file, indent=2)

    registry_paths = (
        r"Software\Google\Chrome\NativeMessagingHosts\{}".format(NATIVE_HOST_NAME),
        r"Software\Microsoft\Edge\NativeMessagingHosts\{}".format(NATIVE_HOST_NAME),
        r"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\{}".format(NATIVE_HOST_NAME),
    )
    for registry_path in registry_paths:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_path) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, manifest_path)
    return manifest_path


def cli_main() -> None:
    parser = argparse.ArgumentParser(description="Register the napi-py browser extension's native host")
    parser.add_argument(
        "--extension-id", required=True, help="ID shown for the loaded extension on your browser's extensions page"
    )
    args = parser.parse_args()
    try:
        manifest_path = install_native_host(args.extension_id)
    except (OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))
    print("Registered native host manifest: {}".format(manifest_path))
