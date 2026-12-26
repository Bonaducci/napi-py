import json
import logging
import os
import struct
import sys
import threading
import time
from typing import Any, Dict, Optional
from urllib import parse, request
from urllib.error import HTTPError, URLError

MAX_NATIVE_MESSAGE_BYTES = 2 * 1024 * 1024
log = logging.getLogger(__name__)
_write_lock = threading.Lock()


def _read_exact(stream, length: int) -> Optional[bytes]:
    chunks = []
    remaining = length
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_message() -> Optional[Dict[str, Any]]:
    header = _read_exact(sys.stdin.buffer, 4)
    if header is None:
        return None
    length = struct.unpack("<I", header)[0]
    if length > MAX_NATIVE_MESSAGE_BYTES:
        raise ValueError("Native messaging request exceeded the size limit")
    payload = _read_exact(sys.stdin.buffer, length)
    if payload is None:
        return None
    message = json.loads(payload.decode("utf-8"))
    if not isinstance(message, dict):
        raise ValueError("Native messaging request must be a JSON object")
    return message


def _write_message(message: Dict[str, Any]) -> None:
    payload = json.dumps(message).encode("utf-8")
    if len(payload) > MAX_NATIVE_MESSAGE_BYTES:
        raise ValueError("Native messaging response exceeded the size limit")
    with _write_lock:
        sys.stdout.buffer.write(struct.pack("<I", len(payload)))
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()


def _send_http(base_url: str, endpoint: str, token: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = base_url + endpoint + "?token=" + parse.quote(token)
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = request.Request(url, data=data, headers=headers)
    try:
        with request.urlopen(req, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError("Browser bridge returned HTTP {}".format(error.code)) from error
    except URLError as error:
        raise RuntimeError("Browser bridge connection failed: {}".format(error.reason)) from error
    if not isinstance(result, dict):
        raise RuntimeError("Browser bridge returned invalid JSON")
    return result


def _poll_jobs(base_url: str, token: str, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            result = _send_http(base_url, "/next", token)
        except RuntimeError as error:
            log.error("%s", error)
            time.sleep(1)
            continue
        job = result.get("job")
        if not isinstance(job, dict):
            continue
        _write_message({"type": "job", "job": job})
        if job.get("action") == "shutdown":
            break


def _configure_logging() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    app_data = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    log_directory = os.path.join(app_data, "napi-py", "browser")
    os.makedirs(log_directory, exist_ok=True)
    handler = logging.FileHandler(os.path.join(log_directory, "native-host.log"), encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def main() -> None:
    _configure_logging()
    log.info("Native host started (Python %s; cwd %s)", sys.executable, os.getcwd())
    try:
        attach = _read_message()
    except (ValueError, struct.error) as error:
        log.exception("Could not read native messaging request")
        _write_message({"type": "error", "message": str(error)})
        return
    if attach is None:
        log.warning("Native host input closed before bridge attachment")
        return
    if attach.get("type") != "attach":
        log.error("Native host received an unexpected initial message")
        _write_message({"type": "error", "message": "Unexpected native messaging request"})
        return
    base_url = attach.get("base_url")
    token = attach.get("token")
    if (
        not isinstance(base_url, str)
        or not base_url.startswith("http://127.0.0.1:")
        or not isinstance(token, str)
        or len(token) < 32
    ):
        log.error("Received invalid browser bridge attachment")
        _write_message({"type": "error", "message": "Invalid browser bridge attachment"})
        return

    try:
        _send_http(base_url, "/connected", token)
    except RuntimeError as error:
        log.exception("Could not connect to the local CLI bridge")
        _write_message({"type": "error", "message": str(error)})
        return
    log.info("Native host connected to local bridge")
    _write_message({"type": "connected"})
    stop = threading.Event()
    poller = threading.Thread(target=_poll_jobs, args=(base_url, token, stop), daemon=True)
    poller.start()
    try:
        while not stop.is_set():
            message = _read_message()
            if message is None:
                break
            if message.get("type") == "result" and isinstance(message.get("result"), dict):
                _send_http(base_url, "/result", token, message["result"])
            elif message.get("type") == "shutdown_ack":
                _send_http(base_url, "/disconnected", token)
                stop.set()
    finally:
        stop.set()
        poller.join(timeout=2)


if __name__ == "__main__":
    main()
