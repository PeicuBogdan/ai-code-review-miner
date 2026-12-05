"""Tests for review_miner.github (a fake session: no network, no real sleeping)."""

import logging
from pathlib import Path

import pytest
import requests
from conftest import FakeResponse, FakeSession

from review_miner.github import GitHubClient, GitHubError, next_url
from review_miner.http_cache import HttpCache

API = "https://api.example.com"
TOKEN = "fake-token-value-123"
NOW = 1_000_000.0
PAGE1 = f"{API}/repos/o/r/pulls?page=1&per_page=2"
PAGE2 = f"{API}/repos/o/r/pulls?page=2&per_page=2"
LINK_TO_PAGE2 = f'<{PAGE2}>; rel="next", <{API}/last>; rel="last"'


class Setup:
    """A client wired to a fake session, a recorded sleep list and a fixed clock."""

    def __init__(
        self, tmp_path: Path, session: FakeSession, max_retries: int = 3
    ) -> None:
        self.sleeps: list[float] = []
        self.cache = HttpCache(tmp_path / "cache.sqlite")
        self.session = session
        self.client = GitHubClient(
            TOKEN,
            self.cache,
            api_url=API,
            api_version="2022-11-28",
            timeout_s=30,
            max_retries=max_retries,
            session=session,
            sleep=self.sleeps.append,
            clock=lambda: NOW,
        )


@pytest.fixture
def setup(tmp_path: Path, fake_session: FakeSession) -> Setup:
    return Setup(tmp_path, fake_session)


def test_sends_the_expected_headers(setup: Setup) -> None:
    setup.session.add(f"{API}/repos/o/r", FakeResponse(body={"id": 1}))
    page = setup.client.get("/repos/o/r")
    assert page.data == {"id": 1}
    call = setup.session.calls[0]
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert call["headers"]["Accept"] == "application/vnd.github+json"
    assert call["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert call["headers"]["User-Agent"].startswith("review-miner/")
    assert "If-None-Match" not in call["headers"]
    assert call["timeout"] == 30


def test_query_string_is_sorted_so_the_cache_key_is_stable(setup: Setup) -> None:
    setup.session.add(PAGE1, FakeResponse(body=[]))
    setup.client.get("/repos/o/r/pulls", {"per_page": 2, "page": 1})
    assert setup.session.calls[0]["url"] == PAGE1


def test_get_all_follows_the_link_header_across_pages(setup: Setup) -> None:
    setup.session.add(PAGE1, FakeResponse(body=[1, 2], headers={"Link": LINK_TO_PAGE2}))
    setup.session.add(PAGE2, FakeResponse(body=[3]))
    items = list(setup.client.get_all("/repos/o/r/pulls", {"per_page": 2, "page": 1}))
    assert items == [1, 2, 3]


def test_breaking_out_of_get_all_does_not_request_more_pages(setup: Setup) -> None:
    setup.session.add(PAGE1, FakeResponse(body=[1, 2], headers={"Link": LINK_TO_PAGE2}))
    for item in setup.client.get_all("/repos/o/r/pulls", {"per_page": 2, "page": 1}):
        if item == 1:
            break
    assert [c["url"] for c in setup.session.calls] == [
        PAGE1
    ]  # page 2 was never asked for


def test_get_all_rejects_a_non_list_response(setup: Setup) -> None:
    setup.session.add(f"{API}/repos/o/r", FakeResponse(body={"id": 1}))
    with pytest.raises(GitHubError, match="expected a JSON list"):
        list(setup.client.get_all("/repos/o/r"))


def test_second_run_sends_if_none_match_and_pages_come_from_the_cache(
    setup: Setup,
) -> None:
    """The point of the cache: a 304 still gives every page, including the Link to page 2."""
    setup.session.add(
        PAGE1,
        FakeResponse(body=[1, 2], headers={"ETag": '"e1"', "Link": LINK_TO_PAGE2}),
    )
    setup.session.add(PAGE2, FakeResponse(body=[3], headers={"ETag": '"e2"'}))
    params = {"per_page": 2, "page": 1}
    assert list(setup.client.get_all("/repos/o/r/pulls", params)) == [1, 2, 3]

    setup.session.add(PAGE1, FakeResponse(304))
    setup.session.add(PAGE2, FakeResponse(304))
    assert list(setup.client.get_all("/repos/o/r/pulls", params)) == [1, 2, 3]

    second_run = setup.session.calls[2:]
    assert [c["headers"]["If-None-Match"] for c in second_run] == ['"e1"', '"e2"']


def test_304_without_a_cache_entry_is_an_error(setup: Setup) -> None:
    setup.session.add(f"{API}/x", FakeResponse(304))
    with pytest.raises(GitHubError, match="nothing is cached"):
        setup.client.get("/x")


def test_responses_without_an_etag_are_not_cached(setup: Setup) -> None:
    setup.session.add(f"{API}/x", FakeResponse(body=[1]))
    setup.client.get("/x")
    assert setup.cache.get(f"{API}/x") is None


def test_429_with_retry_after_sleeps_that_long_then_succeeds(setup: Setup) -> None:
    setup.session.add(
        f"{API}/x",
        FakeResponse(429, headers={"Retry-After": "7"}),
        FakeResponse(body=[1]),
    )
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [7]


def test_remaining_zero_sleeps_until_the_reset_before_the_next_request(
    setup: Setup,
) -> None:
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 30)}
    setup.session.add(f"{API}/a", FakeResponse(body=[1], headers=headers))
    setup.session.add(f"{API}/b", FakeResponse(body=[2]))
    setup.client.get("/a")
    assert setup.sleeps == []
    setup.client.get("/b")
    assert setup.sleeps == [31]  # 30 s until the reset, plus 1 s of margin


def test_403_with_an_exhausted_limit_waits_for_the_reset_and_retries(
    setup: Setup,
) -> None:
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 10)}
    setup.session.add(
        f"{API}/x", FakeResponse(403, headers=headers), FakeResponse(body=[1])
    )
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [11]  # waited once, not twice


def test_403_without_limit_headers_fails_at_once(setup: Setup) -> None:
    setup.session.add(
        f"{API}/x", FakeResponse(403, body={"message": "Resource not accessible"})
    )
    with pytest.raises(GitHubError, match="403.*Resource not accessible"):
        setup.client.get("/x")
    assert len(setup.session.calls) == 1
    assert setup.sleeps == []


def test_429_without_headers_backs_off_from_sixty_seconds(setup: Setup) -> None:
    setup.session.add(
        f"{API}/x", FakeResponse(429), FakeResponse(429), FakeResponse(body=[1])
    )
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [60, 120]


def test_absurd_retry_after_is_refused(setup: Setup) -> None:
    setup.session.add(f"{API}/x", FakeResponse(429, headers={"Retry-After": "999999"}))
    with pytest.raises(GitHubError, match="too long"):
        setup.client.get("/x")
    assert setup.sleeps == []


def test_server_errors_are_retried_with_growing_pauses(setup: Setup) -> None:
    setup.session.add(
        f"{API}/x", FakeResponse(502), FakeResponse(503), FakeResponse(body=[1])
    )
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [1, 2]


def test_server_errors_that_never_stop_end_in_an_error(setup: Setup) -> None:
    setup.session.add(f"{API}/x", *[FakeResponse(500) for _ in range(4)])
    with pytest.raises(GitHubError, match="after 3 retries"):
        setup.client.get("/x")
    assert len(setup.session.calls) == 4  # the first try plus 3 retries
    assert setup.sleeps == [1, 2, 4]  # no pointless sleep after the last failure


@pytest.mark.parametrize(
    "error",
    [
        requests.Timeout("slow"),
        requests.ConnectionError("down"),
        requests.exceptions.ChunkedEncodingError("cut"),
    ],
)
def test_network_errors_are_retried(setup: Setup, error: Exception) -> None:
    setup.session.add(f"{API}/x", error, FakeResponse(body=[1]))
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [1]


def test_401_gives_a_clear_message_and_is_not_retried(setup: Setup) -> None:
    setup.session.add(
        f"{API}/x", FakeResponse(401, body={"message": "Bad credentials"})
    )
    with pytest.raises(GitHubError, match="GITHUB_TOKEN"):
        setup.client.get("/x")
    assert len(setup.session.calls) == 1


def test_404_names_the_status_the_url_and_the_message(setup: Setup) -> None:
    setup.session.add(
        f"{API}/repos/o/gone", FakeResponse(404, body={"message": "Not Found"})
    )
    with pytest.raises(GitHubError, match="404.*repos/o/gone.*Not Found"):
        setup.client.get("/repos/o/gone")


def test_body_that_is_not_json_is_an_error(setup: Setup) -> None:
    setup.session.add(f"{API}/x", FakeResponse(body="<html>oops</html>"))
    with pytest.raises(GitHubError, match="not JSON"):
        setup.client.get("/x")


def test_utf8_bodies_survive_the_cache(setup: Setup) -> None:
    text = "\U0001f916 café"
    setup.session.add(f"{API}/x", FakeResponse(body=[text], headers={"ETag": '"e"'}))
    setup.client.get("/x")
    setup.session.add(f"{API}/x", FakeResponse(304))
    assert setup.client.get("/x").data == [text]


def test_links_to_another_host_are_never_followed(setup: Setup) -> None:
    """A Link header must not be able to make us send the token somewhere else."""
    evil = "https://evil.example.com/steal"
    setup.session.add(
        PAGE1, FakeResponse(body=[1], headers={"Link": f'<{evil}>; rel="next"'})
    )
    with pytest.raises(GitHubError, match="refusing to follow"):
        list(setup.client.get_all("/repos/o/r/pulls", {"per_page": 2, "page": 1}))
    assert [c["url"] for c in setup.session.calls] == [PAGE1]


def test_an_empty_token_is_refused(tmp_path: Path, fake_session: FakeSession) -> None:
    with (
        HttpCache(tmp_path / "c.sqlite") as cache,
        pytest.raises(GitHubError, match="GITHUB_TOKEN"),
    ):
        GitHubClient(
            "", cache, api_url=API, api_version="v", timeout_s=1, max_retries=0
        )


def test_the_token_never_reaches_the_cache_the_logs_or_errors(
    tmp_path: Path, fake_session: FakeSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    setup = Setup(tmp_path, fake_session, max_retries=1)
    fake_session.add(f"{API}/ok", FakeResponse(body=[1], headers={"ETag": '"e"'}))
    fake_session.add(f"{API}/slow", requests.Timeout("slow"), FakeResponse(503))
    fake_session.add(f"{API}/denied", FakeResponse(401))
    setup.client.get("/ok")
    messages = []
    for path in ("/slow", "/denied"):
        with pytest.raises(GitHubError) as error:
            setup.client.get(path)
        messages.append(str(error.value))
    setup.cache.close()

    assert TOKEN not in " ".join(messages)
    assert TOKEN not in caplog.text
    assert TOKEN.encode() not in (tmp_path / "cache.sqlite").read_bytes()
    assert TOKEN not in " ".join(c["url"] for c in fake_session.calls)


def test_real_network_is_blocked_in_tests() -> None:
    with pytest.raises(AssertionError, match="network"):
        requests.get("https://api.github.com/rate_limit", timeout=1)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (f'<{PAGE2}>; rel="next", <{API}/last>; rel="last"', PAGE2),
        (f'<{API}/first>; rel="first", <{PAGE2}>;rel="next"', PAGE2),
        (f'<{API}/prev>; rel="prev"', None),
        ("", None),
        (None, None),
    ],
)
def test_next_url_parsing(header: str | None, expected: str | None) -> None:
    assert next_url(header) == expected


def test_other_request_exceptions_become_a_clear_error_without_retry(
    setup: Setup,
) -> None:
    setup.session.add(f"{API}/x", requests.exceptions.InvalidURL("bad"))
    with pytest.raises(GitHubError, match="InvalidURL"):
        setup.client.get("/x")
    assert setup.sleeps == []


def test_secondary_rate_limit_403_waits_and_backs_off(setup: Setup) -> None:
    secondary = {"message": "You have exceeded a secondary rate limit."}
    setup.session.add(
        f"{API}/x", FakeResponse(403, body=secondary), FakeResponse(403, body=secondary)
    )
    setup.session.add(f"{API}/x", FakeResponse(body=[1]))
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [60, 120]


def test_negative_retry_after_is_treated_as_zero(setup: Setup) -> None:
    setup.session.add(f"{API}/x", FakeResponse(429, headers={"Retry-After": "-5"}))
    setup.session.add(f"{API}/x", FakeResponse(body=[1]))
    assert setup.client.get("/x").data == [1]
    assert setup.sleeps == [0]


def test_a_far_future_reset_is_refused_instead_of_sleeping_for_hours(
    setup: Setup,
) -> None:
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 10**7)}
    setup.session.add(f"{API}/a", FakeResponse(body=[1], headers=headers))
    setup.client.get("/a")
    with pytest.raises(GitHubError, match="too long"):
        setup.client.get("/b")
    assert setup.sleeps == []


def test_the_limit_reading_is_cleared_after_waiting(setup: Setup) -> None:
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 30)}
    setup.session.add(f"{API}/a", FakeResponse(body=[1], headers=headers))
    for name in ("b", "c"):
        setup.session.add(f"{API}/{name}", FakeResponse(body=[2]))
    for name in ("a", "b", "c"):
        setup.client.get(f"/{name}")
    assert setup.sleeps == [31]  # slept before "b" only, not again before "c"


def test_a_server_error_keeps_the_limit_reading(setup: Setup) -> None:
    """A short retry sleep after a 5xx must not make us forget that the limit is used up."""
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 30)}
    setup.session.add(
        f"{API}/a", FakeResponse(503, headers=headers), FakeResponse(body=[1])
    )
    setup.client.get("/a")
    assert setup.sleeps == [1, 31]  # the 5xx pause, then the wait for the reset


def test_a_body_that_is_not_utf8_is_an_error(setup: Setup) -> None:
    response = FakeResponse()
    response.content = bytes([0xFF, 0xFE]) + b"[1]"  # not valid UTF-8
    setup.session.add(f"{API}/x", response)
    with pytest.raises(GitHubError, match="not JSON"):
        setup.client.get("/x")


def test_a_damaged_cache_entry_is_a_clear_error(setup: Setup) -> None:
    setup.cache.put(f"{API}/x", '"e"', None, "{not json")
    setup.session.add(f"{API}/x", FakeResponse(304))
    with pytest.raises(GitHubError, match="damaged"):
        setup.client.get("/x")


def test_final_error_names_the_last_problem(setup: Setup) -> None:
    setup.session.add(f"{API}/x", *[FakeResponse(503) for _ in range(4)])
    with pytest.raises(GitHubError, match="last problem: HTTP 503"):
        setup.client.get("/x")


def test_zero_retries_means_a_single_attempt(
    tmp_path: Path, fake_session: FakeSession
) -> None:
    setup = Setup(tmp_path, fake_session, max_retries=0)
    fake_session.add(f"{API}/x", FakeResponse(503), FakeResponse(body=[1]))
    with pytest.raises(GitHubError, match="after 0 retries"):
        setup.client.get("/x")
    assert len(fake_session.calls) == 1
    assert setup.sleeps == []


def test_a_plain_http_api_url_is_refused(tmp_path: Path) -> None:
    with (
        HttpCache(tmp_path / "c.sqlite") as cache,
        pytest.raises(GitHubError, match="https://"),
    ):
        GitHubClient(
            TOKEN,
            cache,
            api_url="http://api.example.com",
            api_version="v",
            timeout_s=1,
            max_retries=0,
        )
