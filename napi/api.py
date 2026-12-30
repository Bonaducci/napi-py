import logging
import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from typing import Optional
from urllib import request
from urllib.error import HTTPError

from napi.subprocess_utils import check_cancellation_requested, wait_for_cancellation

log = logging.getLogger(__name__)
MIN_REQUEST_INTERVAL_SECONDS = 10
INITIAL_RETRY_SECONDS = 60
MAX_RETRY_SECONDS = 15 * 60
_request_lock = Lock()
_next_request_at = 0.0
NAPIPROJEKT_LANGUAGES = {"pol": "PL", "eng": "EN"}


def _retry_after_seconds(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())


def _wait_for_request_slot() -> None:
    global _next_request_at
    delay = _next_request_at - time.monotonic()
    if delay > 0 and wait_for_cancellation(delay):
        check_cancellation_requested()
    check_cancellation_requested()
    _next_request_at = time.monotonic() + MIN_REQUEST_INTERVAL_SECONDS


def _cipher(z):
    idx = [0xE, 0x3, 0x6, 0x8, 0x2]
    mul = [2, 2, 5, 4, 3]
    add = [0, 0xD, 0x10, 0xB, 0x5]

    b = []
    for i in range(len(idx)):
        a = add[i]
        m = mul[i]
        i = idx[i]

        t = a + int(z[i], 16)
        v = int(z[t : t + 2], 16)
        b.append(("%x" % (v * m))[-1])

    return "".join(b)


def _build_url(movie_hash: str, lang: str = "pol") -> str:
    try:
        language_code = NAPIPROJEKT_LANGUAGES[lang.lower()]
    except KeyError as error:
        raise ValueError("Unsupported subtitle language: {}".format(lang)) from error
    return "http://napiprojekt.pl/unit_napisy/dl.php?l={}&f={}&t={}&v=other&kolejka=false&nick=&pass=&napios={}".format(
        language_code, movie_hash, _cipher(movie_hash), os.name
    )


def download_for(movie_hash: str, lang: str = "pol") -> bytes:
    the_url = _build_url(movie_hash, lang)
    retry_delay = INITIAL_RETRY_SECONDS
    with _request_lock:
        while True:
            check_cancellation_requested()
            _wait_for_request_slot()
            try:
                with request.urlopen(the_url, timeout=15) as response:
                    result = response.read()
                check_cancellation_requested()
                return result
            except HTTPError as error:
                if error.code != 429:
                    raise
                retry_after_header = error.headers.get("Retry-After") if error.headers else None
                retry_after = _retry_after_seconds(retry_after_header)
                delay = retry_delay if retry_after is None else retry_after + 1
                log.warning(
                    "Napiprojekt rate limit reached; retrying subtitle download in %.0f seconds%s",
                    delay,
                    " (Retry-After header)" if retry_after is not None else " (exponential backoff)",
                )
                if wait_for_cancellation(delay):
                    check_cancellation_requested()
                if retry_after is None:
                    retry_delay = min(retry_delay * 2, MAX_RETRY_SECONDS)
