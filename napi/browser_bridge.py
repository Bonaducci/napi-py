import hmac
import json
import logging
import queue
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, cast
from urllib.parse import parse_qs, urlparse

from napi.catalog import CatalogError

log = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 2 * 1024 * 1024


class _BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, bridge):
        self.bridge = bridge
        super().__init__(server_address, _BridgeHandler)


class _BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format_string, *args):
        log.debug("Browser bridge: " + format_string, *args)

    def _send_json(self, status: int, body: Dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return hmac.compare_digest(token, cast(_BridgeServer, self.server).bridge.token)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if not self._authorized():
            self._send_json(403, {"error": "unauthorized"})
        elif parsed.path == "/bootstrap":
            payload = b'<!doctype html><title>napi-py browser bridge</title><p id="status">Connecting to napi-py...</p>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif parsed.path == "/connected":
            cast(_BridgeServer, self.server).bridge.connected.set()
            self._send_json(200, {"ok": True})
        elif parsed.path == "/disconnected":
            cast(_BridgeServer, self.server).bridge.disconnected.set()
            self._send_json(200, {"ok": True})
        elif parsed.path == "/next":
            try:
                job = cast(_BridgeServer, self.server).bridge.jobs.get(timeout=5)
            except queue.Empty:
                job = None
            self._send_json(200, {"job": job})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._authorized():
            self._send_json(403, {"error": "unauthorized"})
            return
        if parsed.path != "/result":
            self._send_json(404, {"error": "not found"})
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid content length"})
            return
        if content_length < 1 or content_length > MAX_REQUEST_BYTES:
            self._send_json(413, {"error": "invalid request size"})
            return
        try:
            result = json.loads(self.rfile.read(content_length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "invalid JSON"})
            return
        if not isinstance(result, dict) or not isinstance(result.get("request_id"), str):
            self._send_json(400, {"error": "invalid result"})
            return
        cast(_BridgeServer, self.server).bridge.store_result(result)
        self._send_json(200, {"ok": True})


class BrowserBridge:
    def __init__(self) -> None:
        self.token = secrets.token_urlsafe(32)
        self.jobs: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.connected = threading.Event()
        self.disconnected = threading.Event()
        self._results: Dict[str, Dict[str, Any]] = {}
        self._condition = threading.Condition()
        self._closed = threading.Event()
        self._close_lock = threading.Lock()
        self._server: Optional[_BridgeServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise CatalogError("Browser bridge has not been started")
        port = self._server.server_address[1]
        return "http://127.0.0.1:{}".format(port)

    def start(self) -> None:
        if self._closed.is_set():
            raise CatalogError("Browser bridge was already closed")
        if self._server is not None:
            return
        self._server = _BridgeServer(("127.0.0.1", 0), self)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        bootstrap_url = "{}/bootstrap?token={}".format(self.base_url, self.token)
        if not webbrowser.open(bootstrap_url):
            self.close()
            raise CatalogError("Could not open the browser bridge; open the default browser and retry")
        deadline = time.monotonic() + 45
        try:
            while not self.connected.is_set():
                if self._closed.is_set():
                    raise CatalogError("Browser bridge was closed before the browser extension connected")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close()
                    raise CatalogError(
                        "The browser extension did not connect. Load the napi-py extension and register its native host."
                    )
                self.connected.wait(min(remaining, 0.25))
        except KeyboardInterrupt:
            self.close()
            raise

    def store_result(self, result: Dict[str, Any]) -> None:
        with self._condition:
            self._results[result["request_id"]] = result
            self._condition.notify_all()

    def request(self, job: Dict[str, Any], timeout: int = 300) -> Dict[str, Any]:
        if self._closed.is_set():
            raise CatalogError("Browser bridge request cancelled")
        request_id = secrets.token_hex(16)
        queued_job = dict(job)
        queued_job["request_id"] = request_id
        self.jobs.put(queued_job)
        deadline = time.time() + timeout
        with self._condition:
            while request_id not in self._results:
                if self._closed.is_set():
                    raise CatalogError("Browser bridge request cancelled")
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise CatalogError("Timed out waiting for the browser extension to return catalog results")
                self._condition.wait(min(remaining, 0.25))
            result = self._results.pop(request_id)
        return result

    def close(self, graceful: bool = True) -> None:
        with self._close_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            with self._condition:
                self._condition.notify_all()
            server = self._server
            if server is None:
                return
            if graceful and self.connected.is_set():
                self.jobs.put({"action": "shutdown"})
                self.disconnected.wait(3)
            server.shutdown()
            server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=2)
            self._server = None
            self._thread = None
