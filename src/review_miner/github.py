"""GitHub REST client: pagination, ETag caching, rate limits and retries.

Requests are strictly sequential (this also avoids GitHub's secondary rate limits).
The token is only ever sent in the Authorization header: it never goes into a URL,
the cache, a log line or an error message.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlencode

import requests

from review_miner import __version__
from review_miner.http_cache import CachedResponse, HttpCache

log = logging.getLogger(__name__)

NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')
MAX_WAIT_S = 3700  # a rate limit window is one hour; anything longer is not believable
RATE_LIMIT_STATUSES = (403, 429)


class GitHubError(Exception):
    """A GitHub request failed for good. The message says why and what to check."""


@dataclass(frozen=True)
class Page:
    """One response: the parsed JSON and the URL of the next page (None = last page)."""

    data: Any
    next_url: str | None


class Session(Protocol):
    """The part of requests.Session used here (tests pass a fake)."""

    def get(self, url: str, *, headers: Mapping[str, str], timeout: float) -> Any: ...

    def close(self) -> None: ...


def next_url(link_header: str | None) -> str | None:
    """The rel="next" URL of a Link header, or None."""
    match = NEXT_LINK.search(link_header or "")
    return match.group(1) if match else None


def _int_header(response: Any, name: str) -> int | None:
    """An integer response header, or None if missing or not a number."""
    try:
        return int(response.headers[name])
    except (KeyError, ValueError):
        return None


class GitHubClient:
    """Reads the GitHub REST API with an ETag cache (a 304 costs no rate limit)."""

    def __init__(
        self,
        token: str,
        cache: HttpCache,
        *,
        api_url: str,
        api_version: str,
        timeout_s: float,
        max_retries: int,
        session: Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not token:
            raise GitHubError("a GitHub token is required: set GITHUB_TOKEN in .env")
        if not api_url.startswith("https://"):
            raise GitHubError(
                "api_url must start with https:// (the token is sent to it)"
            )
        self._token = token
        self._cache = cache
        self._api_url = api_url.rstrip("/")
        self._api_version = api_version
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        self._session: Session = session if session is not None else requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._remaining: int | None = None  # last x-ratelimit-remaining
        self._reset: int | None = None  # last x-ratelimit-reset (epoch seconds)

    def close(self) -> None:
        """Close the HTTP session."""
        self._session.close()

    def get_all(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> Iterator[Any]:
        """Yield every item of a list endpoint, following the pages lazily.

        Breaking out of the caller's loop stops the generator, so later pages are not requested.
        """
        page = self.get(path, params)
        while True:
            if not isinstance(page.data, list):
                raise GitHubError(
                    f"expected a JSON list from {path}, got {type(page.data).__name__}"
                )
            yield from page.data
            if page.next_url is None:
                return
            page = self.get(page.next_url)

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Page:
        """GET one URL (a path like /repos/o/r, or a full next-page URL) and return the page."""
        url = self._build_url(path, params)
        reason = "no request made"
        for attempt in range(self._max_retries + 1):
            self._wait_for_rate_limit()
            cached = self._cache.get(url)  # read once: for If-None-Match and for a 304
            try:
                response = self._session.get(
                    url, headers=self._headers(cached), timeout=self._timeout_s
                )
            except (
                requests.Timeout,
                requests.ConnectionError,
                requests.exceptions.ChunkedEncodingError,  # connection cut while the body is read
            ) as error:
                result: Page | float = 2.0**attempt
                reason = type(error).__name__
            except requests.RequestException as error:
                # Not worth retrying. `from None`: the exception holds the request (and its headers).
                raise GitHubError(
                    f"request to {url} failed: {type(error).__name__}"
                ) from None
            else:
                self._remember_limit(response)
                result = self._handle(response, url, attempt, cached)
                reason = f"HTTP {response.status_code}"
            if isinstance(result, Page):
                return result
            if attempt < self._max_retries:
                log.warning("%s for %s: retrying in %.0f s", reason, url, result)
                self._sleep(result)
        raise GitHubError(
            f"GitHub request failed after {self._max_retries} retries "
            f"(last problem: {reason}): {url}"
        )

    def _build_url(self, path: str, params: Mapping[str, Any] | None) -> str:
        """Full URL with a sorted query string (a stable cache key)."""
        if path.startswith(("http://", "https://")):
            if not path.startswith(self._api_url + "/"):
                raise GitHubError(
                    f"refusing to follow a link outside {self._api_url}: {path}"
                )
            url = path
        else:
            url = f"{self._api_url}/{path.lstrip('/')}"
        if params:
            url += "?" + urlencode(sorted(params.items()))
        return url

    def _headers(self, cached: CachedResponse | None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self._api_version,
            "Authorization": f"Bearer {self._token}",
            "User-Agent": f"review-miner/{__version__}",
        }
        if cached is not None:
            headers["If-None-Match"] = cached.etag
        return headers

    @staticmethod
    def _check_wait(seconds: float) -> None:
        """Refuse waits that are not believable (the header values come from the network)."""
        if seconds > MAX_WAIT_S:
            raise GitHubError(f"GitHub asks to wait {seconds:.0f} s, which is too long")

    def _wait_for_rate_limit(self) -> None:
        """Sleep until the limit resets if the last response said nothing is left."""
        if self._remaining == 0 and self._reset is not None:
            wait = self._reset - self._clock() + 1
            self._check_wait(wait)
            if wait > 0:
                until = datetime.fromtimestamp(self._reset, UTC).strftime("%H:%M UTC")
                log.info("rate limit reached, waiting until %s", until)
                self._sleep(wait)
            self._remaining = None

    def _remember_limit(self, response: Any) -> None:
        remaining = _int_header(response, "x-ratelimit-remaining")
        if remaining is not None:
            self._remaining = remaining
            self._reset = _int_header(response, "x-ratelimit-reset")

    def _handle(
        self, response: Any, url: str, attempt: int, cached: CachedResponse | None
    ) -> Page | float:
        """A Page when done, or the seconds to wait before retrying. Raises on fatal errors."""
        status = response.status_code
        if status == 200:
            return self._from_response(response, url)
        if status == 304:
            return self._from_cache(url, cached)
        if status == 401:
            raise GitHubError(
                "GitHub rejected the token (401): check GITHUB_TOKEN in .env"
            )
        if status in RATE_LIMIT_STATUSES:
            wait = self._limit_wait(response, status, attempt)
            if wait is None:  # a plain "forbidden": retrying will not help
                raise GitHubError(self._describe(response, url))
            self._remaining = None  # the caller sleeps now, so the old reading is stale
            return wait
        if status >= 500:
            return 2.0**attempt
        raise GitHubError(self._describe(response, url))

    def _limit_wait(self, response: Any, status: int, attempt: int) -> float | None:
        """Seconds to wait after a 403/429, or None if it is not a rate limit."""
        wait: float | None = None
        retry_after = _int_header(response, "retry-after")
        remaining = _int_header(response, "x-ratelimit-remaining")
        reset = _int_header(response, "x-ratelimit-reset")
        if retry_after is not None:
            wait = max(retry_after, 0)
        elif remaining == 0 and reset is not None:
            wait = max(reset - self._clock(), 0) + 1
        elif status == 429 or "rate limit" in self._message(response).lower():
            # Secondary rate limit without headers: GitHub says wait 60 s, then back off.
            wait = 60.0 * 2**attempt
        if wait is not None:
            self._check_wait(wait)
        return wait

    def _from_response(self, response: Any, url: str) -> Page:
        try:
            body = response.content.decode("utf-8")
            data = json.loads(body)
        except ValueError:  # includes UnicodeDecodeError and JSONDecodeError
            raise GitHubError(
                f"GitHub returned something that is not JSON for {url}"
            ) from None
        link = response.headers.get("Link")
        etag = response.headers.get("ETag")
        if etag:
            self._cache.put(url, etag, link, body)
        return Page(data, next_url(link))

    @staticmethod
    def _from_cache(url: str, cached: CachedResponse | None) -> Page:
        if cached is None:
            raise GitHubError(
                f"GitHub sent 304 Not Modified but nothing is cached for {url}"
            )
        try:
            data = json.loads(cached.body)
        except ValueError:
            raise GitHubError(
                f"the cached response for {url} is damaged: delete the HTTP cache file"
            ) from None
        return Page(data, next_url(cached.link))

    @staticmethod
    def _message(response: Any) -> str:
        """GitHub's own "message" from an error body ('' if there is none)."""
        try:
            return str(json.loads(response.content.decode("utf-8")).get("message", ""))
        except (ValueError, AttributeError):
            return ""

    @classmethod
    def _describe(cls, response: Any, url: str) -> str:
        """Error text: status, URL and GitHub's message."""
        return f"GitHub returned {response.status_code} for {url}: {cls._message(response)[:200]}"
