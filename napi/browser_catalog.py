import logging
import os
import select
import sys
import time
from threading import Lock
from typing import Any, Dict, List, Optional

from napi.browser_bridge import BrowserBridge
from napi.catalog import (
    CATALOG_PAGE_PREFIX,
    CATALOG_SEARCH_URL,
    CatalogError,
    SubtitleCandidate,
    catalog_search_data,
    parse_video_name,
    rank_candidates,
    validate_catalog_url,
)
from napi.logging_utils import PROGRESS_LEVEL

log = logging.getLogger(__name__)
VERIFICATION_TIMEOUT_SECONDS = 7


class NapiprojektBrowserCatalog:
    def __init__(self) -> None:
        self._bridge: Optional[BrowserBridge] = None
        self._startup_error: Optional[str] = None
        self._verification_acknowledged = False
        self._verification_prompt_error: Optional[str] = None
        self._search_lock = Lock()

    def __enter__(self) -> "NapiprojektBrowserCatalog":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._bridge is not None:
            self._bridge.close()
            self._bridge = None

    def _start(self) -> None:
        if self._bridge is not None:
            return
        if self._startup_error is not None:
            raise CatalogError(self._startup_error)
        bridge = BrowserBridge()
        try:
            bridge.start()
        except CatalogError as error:
            bridge.close()
            self._startup_error = str(error)
            raise
        self._bridge = bridge

    def search_candidates(
        self, movie_path: str, year: Optional[int] = None, catalog_url: Optional[str] = None
    ) -> List[SubtitleCandidate]:
        with self._search_lock:
            return self._search_candidates(movie_path, year=year, catalog_url=catalog_url)

    def _search_candidates(
        self, movie_path: str, year: Optional[int] = None, catalog_url: Optional[str] = None
    ) -> List[SubtitleCandidate]:
        if self._verification_prompt_error is not None:
            raise CatalogError(self._verification_prompt_error)
        if catalog_url is not None:
            validate_catalog_url(catalog_url)
        self._start()
        bridge = self._bridge
        if bridge is None:
            raise CatalogError("Browser bridge was not initialized")
        title, is_episode, season, episode, _ = parse_video_name(movie_path)
        if not title:
            raise CatalogError("Could not infer a title from the video filename")

        job: Dict[str, Any] = {
            "action": "search",
            "form": catalog_search_data(movie_path, year=year),
            "search_url": CATALOG_SEARCH_URL,
            "catalog_page_prefix": CATALOG_PAGE_PREFIX,
            "is_episode": is_episode,
            "season": season,
            "episode": episode,
        }
        if catalog_url is not None:
            job["catalog_url"] = catalog_url
        response = bridge.request(job)
        if response.get("status") == "verification":
            resume_page_url = response.get("resume_page_url")
            if isinstance(resume_page_url, str):
                try:
                    validate_catalog_url(resume_page_url)
                except CatalogError:
                    pass
                else:
                    job["resume_page_url"] = resume_page_url
            if not self._verification_acknowledged:
                try:
                    self._wait_for_user()
                except CatalogError as error:
                    self._verification_prompt_error = str(error)
                    raise
                self._verification_acknowledged = True
            response = bridge.request(job)
        if response.get("status") != "ok":
            detail = response.get("message") or response.get("status") or "unknown browser response"
            raise CatalogError("Napiprojekt browser search failed: {}".format(detail))

        candidate_data = response.get("candidates")
        if not isinstance(candidate_data, list):
            raise CatalogError("Napiprojekt browser returned an invalid candidate list")

        candidates = []
        for order, item in enumerate(candidate_data):
            if not isinstance(item, dict):
                continue
            movie_hash = item.get("movie_hash")
            if not isinstance(movie_hash, str) or not movie_hash:
                continue
            duration = item.get("duration_seconds")
            downloads = item.get("downloads")
            if not isinstance(duration, int):
                duration = None
            if not isinstance(downloads, int):
                downloads = None
            candidates.append(SubtitleCandidate(movie_hash, duration, downloads, order))
        log.log(
            PROGRESS_LEVEL,
            "Napiprojekt browser returned %s subtitle candidates for %s",
            len(candidates),
            os.path.basename(movie_path),
        )
        return rank_candidates(candidates)

    @staticmethod
    def _wait_for_user() -> None:
        try:
            interactive = sys.stdin.isatty()
        except (OSError, ValueError) as error:
            interactive = False
            log.warning("Could not access terminal input for browser verification: %s", error)
        if not interactive:
            log.warning(
                "Complete Napiprojekt verification in the browser; retrying automatically in %s seconds",
                VERIFICATION_TIMEOUT_SECONDS,
            )
            time.sleep(VERIFICATION_TIMEOUT_SECONDS)
            return
        print(
            "Complete Napiprojekt verification in your browser, then return here and press Enter "
            "(continues automatically in {} seconds).".format(VERIFICATION_TIMEOUT_SECONDS),
            flush=True,
        )
        try:
            if not NapiprojektBrowserCatalog._wait_for_enter(VERIFICATION_TIMEOUT_SECONDS):
                log.debug("Continuing after browser verification prompt timeout")
            print()
        except (EOFError, OSError, ValueError) as error:
            log.warning(
                "Could not read terminal input for browser verification: %s; retrying automatically in %s seconds",
                error,
                VERIFICATION_TIMEOUT_SECONDS,
            )
            time.sleep(VERIFICATION_TIMEOUT_SECONDS)

    @staticmethod
    def _wait_for_enter(timeout: int) -> bool:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if msvcrt.kbhit():
                    key = msvcrt.getwch()
                    if key in ("\r", "\n"):
                        return True
                    if key in ("\x00", "\xe0") and msvcrt.kbhit():
                        msvcrt.getwch()
                time.sleep(0.05)
            return False

        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if not ready:
            return False
        input()
        return True
