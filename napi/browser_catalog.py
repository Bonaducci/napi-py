import logging
import os
import select
import sys
import time
from threading import Event, Lock
from typing import Any, Dict, List, Optional

from napi.browser_bridge import BrowserBridge
from napi.catalog import (
    CATALOG_PAGE_PREFIX,
    CATALOG_SEARCH_URL,
    CatalogError,
    CatalogVerificationError,
    SubtitleCandidate,
    catalog_search_data,
    parse_video_name,
    rank_candidates,
    search_filmweb_match,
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
        self._cancelled = Event()

    def __enter__(self) -> "NapiprojektBrowserCatalog":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._bridge is not None:
            self._bridge.close(graceful=not self._cancelled.is_set())
            self._bridge = None

    def cancel(self) -> None:
        self._cancelled.set()
        if self._bridge is not None:
            self._bridge.close(graceful=False)
            self._bridge = None

    def _start(self) -> None:
        if self._cancelled.is_set():
            raise CatalogError("Napiprojekt browser search cancelled")
        if self._bridge is not None:
            return
        if self._startup_error is not None:
            raise CatalogError(self._startup_error)
        bridge = BrowserBridge()
        self._bridge = bridge
        try:
            bridge.start()
        except CatalogError as error:
            bridge.close(graceful=False)
            self._bridge = None
            self._startup_error = str(error)
            raise
        if self._cancelled.is_set():
            bridge.close(graceful=False)
            self._bridge = None
            raise CatalogError("Napiprojekt browser search cancelled")

    def search_candidates(
        self, movie_path: str, year: Optional[int] = None, catalog_url: Optional[str] = None
    ) -> List[SubtitleCandidate]:
        with self._search_lock:
            return self._search_candidates(movie_path, year=year, catalog_url=catalog_url)

    def _search_candidates(
        self, movie_path: str, year: Optional[int] = None, catalog_url: Optional[str] = None
    ) -> List[SubtitleCandidate]:
        if self._cancelled.is_set():
            raise CatalogError("Napiprojekt browser search cancelled")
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
        filmweb_match = None
        filmweb_titles: List[str] = []
        if catalog_url is not None:
            job["catalog_url"] = catalog_url
        else:
            filmweb_match = search_filmweb_match(movie_path, year=year)
            filmweb_titles = list(filmweb_match.titles)
            if filmweb_titles:
                job["filmweb_titles"] = filmweb_titles
            if filmweb_match.filmweb_id is not None:
                job["filmweb_id"] = filmweb_match.filmweb_id
            if filmweb_match.filmweb_url is not None:
                job["filmweb_url"] = filmweb_match.filmweb_url
        if self._cancelled.is_set():
            raise CatalogError("Napiprojekt browser search cancelled")
        response = bridge.request(job)
        if self._cancelled.is_set():
            raise CatalogError("Napiprojekt browser search cancelled")
        if response.get("status") == "verification":
            verification_message = response.get("message") or "Napiprojekt verification is required"
            verification_page = response.get("resume_page_url")
            if isinstance(verification_page, str):
                log.warning("Napiprojekt verification required on catalog page: %s", verification_page)
            else:
                log.warning("Napiprojekt verification required: %s", verification_message)
            resume_metadata = {
                key: response[key]
                for key in (
                    "catalog_title",
                    "catalog_title_matcher",
                    "filmweb_id_match",
                    "filmweb_link_url",
                    "filmweb_title_match",
                )
                if key in response
            }
            for key, value in resume_metadata.items():
                job["resume_" + key] = value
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
            for key, value in resume_metadata.items():
                response.setdefault(key, value)
            if response.get("status") == "verification":
                detail = response.get("message") or verification_message
                raise CatalogVerificationError(
                    "Napiprojekt verification is still required after retry; "
                    "complete the browser challenge and run again: {}".format(detail)
                )
        if response.get("status") != "ok":
            detail = response.get("message") or response.get("status") or "unknown browser response"
            raise CatalogError("Napiprojekt browser search failed: {}".format(detail))

        candidate_data = response.get("candidates")
        if not isinstance(candidate_data, list):
            raise CatalogError("Napiprojekt browser returned an invalid candidate list")

        selected_catalog_url = response.get("catalog_url", catalog_url)
        if isinstance(selected_catalog_url, str):
            validate_catalog_url(selected_catalog_url)
            log.log(
                PROGRESS_LEVEL,
                "%s | Using Napiprojekt catalog page: %s",
                os.path.basename(movie_path),
                selected_catalog_url,
            )
        selected_catalog_title = response.get("catalog_title")
        if isinstance(selected_catalog_title, str):
            log.log(
                PROGRESS_LEVEL,
                "%s | Napiprojekt selected title: %s",
                os.path.basename(movie_path),
                selected_catalog_title,
            )
        filmweb_link_url = response.get("filmweb_link_url")
        if isinstance(filmweb_link_url, str):
            log.log(
                PROGRESS_LEVEL,
                "%s | Napiprojekt result Filmweb link: %s",
                os.path.basename(movie_path),
                filmweb_link_url,
            )
        elif isinstance(selected_catalog_title, str):
            log.log(
                PROGRESS_LEVEL,
                "%s | Napiprojekt result has no linked Filmweb page",
                os.path.basename(movie_path),
            )
        if not any(
            isinstance(value, str) and value
            for value in (selected_catalog_url, selected_catalog_title, filmweb_link_url)
        ):
            log.log(
                PROGRESS_LEVEL,
                "%s | Napiprojekt search did not select a catalog title or Filmweb link",
                os.path.basename(movie_path),
            )
        if filmweb_match and filmweb_match.filmweb_url:
            log.log(
                PROGRESS_LEVEL,
                "%s | Filmweb reference: %s",
                os.path.basename(movie_path),
                filmweb_match.filmweb_url,
            )
        if filmweb_titles and response.get("catalog_title_matcher") != "filmweb-link-v2":
            log.warning("Browser extension is outdated; reload it to apply Filmweb title and link matching")
        elif filmweb_match and response.get("filmweb_id_match") is True:
            log.log(
                PROGRESS_LEVEL,
                "%s | Napiprojekt result matches the Filmweb movie ID %s",
                os.path.basename(movie_path),
                filmweb_match.filmweb_id,
            )
        elif filmweb_match and filmweb_match.filmweb_id is not None and response.get("filmweb_id_match") is False:
            log.warning(
                "Napiprojekt result does not link to the Filmweb movie ID %s",
                filmweb_match.filmweb_id,
            )
        elif filmweb_titles and response.get("filmweb_title_match") is False:
            log.warning(
                "Napiprojekt selected title %r does not match the Filmweb titles %r",
                selected_catalog_title,
                filmweb_titles,
            )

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
