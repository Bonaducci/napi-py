import json
import os
import struct
import subprocess
import sys
import threading
from urllib import request
from urllib.parse import parse_qs, urlparse

import pytest

from napi import browser_bridge
from napi.browser_catalog import NapiprojektBrowserCatalog
from napi.catalog import CatalogError


def test_browser_bridge_delivers_jobs_and_receives_extension_results(monkeypatch):
    bridge = browser_bridge.BrowserBridge()
    extension_thread = []

    def fake_open(_):
        def run_extension():
            base_url = bridge.base_url
            token = bridge.token
            request.urlopen("{}/connected?token={}".format(base_url, token), timeout=5).read()
            queued = json.loads(
                request.urlopen("{}/next?token={}".format(base_url, token), timeout=5).read().decode("utf-8")
            )
            job = queued["job"]
            result = json.dumps({"request_id": job["request_id"], "status": "ok", "candidates": []}).encode("utf-8")
            req = request.Request(
                "{}/result?token={}".format(base_url, token),
                data=result,
                headers={"Content-Type": "application/json"},
            )
            request.urlopen(req, timeout=5).read()
            shutdown = json.loads(
                request.urlopen("{}/next?token={}".format(base_url, token), timeout=5).read().decode("utf-8")
            )
            assert shutdown["job"]["action"] == "shutdown"
            request.urlopen("{}/disconnected?token={}".format(base_url, token), timeout=5).read()

        thread = threading.Thread(target=run_extension, daemon=True)
        extension_thread.append(thread)
        thread.start()
        return True

    monkeypatch.setattr(browser_bridge.webbrowser, "open", fake_open)

    try:
        bridge.start()
        result = bridge.request({"action": "search"}, timeout=5)
    finally:
        bridge.close()

    assert result["status"] == "ok"
    assert result["candidates"] == []
    extension_thread[0].join(timeout=2)


def test_native_host_completes_browser_bridge_handshake(monkeypatch, tmp_path):
    bridge = browser_bridge.BrowserBridge()
    process = []
    connected = threading.Event()
    reader = []

    def open_with_native_host(url):
        parsed = urlparse(url)
        attach = {
            "type": "attach",
            "base_url": "{}://{}".format(parsed.scheme, parsed.netloc),
            "token": parse_qs(parsed.query)["token"][0],
        }
        host = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "from napi.native_host import main; main()",
                "chrome-extension://test/",
                "--parent-window=0",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(tmp_path),
            env=dict(os.environ, LOCALAPPDATA=str(tmp_path / "localappdata")),
        )
        process.append(host)
        payload = json.dumps(attach).encode("utf-8")
        host.stdin.write(struct.pack("<I", len(payload)) + payload)
        host.stdin.flush()

        def receive_messages():
            header = host.stdout.read(4)
            if len(header) != 4:
                return
            message_length = struct.unpack("<I", header)[0]
            message = json.loads(host.stdout.read(message_length).decode("utf-8"))
            if message.get("type") == "connected":
                connected.set()
            header = host.stdout.read(4)
            if len(header) != 4:
                return
            message_length = struct.unpack("<I", header)[0]
            message = json.loads(host.stdout.read(message_length).decode("utf-8"))
            if message.get("job", {}).get("action") == "shutdown":
                response = json.dumps({"type": "shutdown_ack"}).encode("utf-8")
                host.stdin.write(struct.pack("<I", len(response)) + response)
                host.stdin.flush()

        thread = threading.Thread(target=receive_messages, daemon=True)
        reader.append(thread)
        thread.start()
        return True

    monkeypatch.setattr(browser_bridge.webbrowser, "open", open_with_native_host)

    try:
        bridge.start()
        assert connected.wait(timeout=5)
    finally:
        bridge.close()
        process[0].wait(timeout=5)
        reader[0].join(timeout=2)

    assert process[0].returncode == 0


def test_browser_catalog_caches_bridge_startup_failure(monkeypatch):
    starts = []
    closes = []

    class FailedBridge:
        def start(self):
            starts.append(True)
            raise CatalogError("extension not connected")

        def close(self, graceful=True):
            closes.append(True)

    monkeypatch.setattr("napi.browser_catalog.BrowserBridge", FailedBridge)
    browser_catalog = NapiprojektBrowserCatalog()

    for _ in range(2):
        try:
            browser_catalog.search_candidates("Example.mkv")
        except CatalogError as error:
            assert "extension not connected" in str(error)
        else:
            raise AssertionError("Expected the missing extension to be reported")

    assert len(starts) == 1
    assert len(closes) == 1


def test_browser_bridge_closes_server_when_startup_is_interrupted(monkeypatch):
    bridge = browser_bridge.BrowserBridge()

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(browser_bridge.webbrowser, "open", lambda _: True)
    monkeypatch.setattr(bridge.connected, "wait", interrupt)

    with pytest.raises(KeyboardInterrupt):
        bridge.start()

    assert bridge._server is None


def test_browser_bridge_cancels_waiting_request(monkeypatch):
    bridge = browser_bridge.BrowserBridge()
    errors = []

    def connect(_):
        request.urlopen("{}/connected?token={}".format(bridge.base_url, bridge.token), timeout=5).read()
        return True

    def wait_for_result():
        try:
            bridge.request({"action": "search"}, timeout=30)
        except CatalogError as error:
            errors.append(str(error))

    monkeypatch.setattr(browser_bridge.webbrowser, "open", connect)
    bridge.start()
    request_thread = threading.Thread(target=wait_for_result)
    request_thread.start()
    bridge.close(graceful=False)
    request_thread.join(timeout=2)

    assert not request_thread.is_alive()
    assert errors == ["Browser bridge request cancelled"]
