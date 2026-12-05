"""Shared test setup: tests never see real secrets and never depend on the current folder."""

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import requests
from requests.structures import CaseInsensitiveDict

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SECRET_VARIABLES = ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "MAX_COST_USD")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove secrets from the environment before every test."""
    for name in SECRET_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any real HTTP request fail loudly (every requests call goes through this method)."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("tests must not use the network")

    monkeypatch.setattr(requests.Session, "request", refuse)


class FakeResponse:
    """The parts of requests.Response that the GitHub client reads."""

    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        text = (
            body if isinstance(body, str) else json.dumps({} if body is None else body)
        )
        self.status_code = status
        self.content = text.encode("utf-8")
        self.headers = CaseInsensitiveDict(headers or {})


class FakeSession:
    """Plays scripted responses per URL; an unexpected URL fails the test."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._queues: dict[str, list[FakeResponse | Exception]] = {}

    def add(self, url: str, *responses: FakeResponse | Exception) -> None:
        """Queue responses (or exceptions to raise) for url, used one per request."""
        self._queues.setdefault(url, []).extend(responses)

    def get(
        self, url: str, *, headers: Mapping[str, str], timeout: float
    ) -> FakeResponse:
        self.calls.append({"url": url, "headers": dict(headers), "timeout": timeout})
        queue = self._queues.get(url)
        if not queue:
            raise AssertionError(f"unexpected request: {url}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        """Nothing to close; here so FakeSession can replace a requests.Session."""


@pytest.fixture
def fake_session() -> FakeSession:
    return FakeSession()


@pytest.fixture
def root() -> Path:
    """The repository root."""
    return ROOT


@pytest.fixture
def github_fixture() -> Callable[[str], Any]:
    """Load a recorded GitHub response from tests/fixtures/github/<name>.json."""

    def load(name: str) -> Any:
        path = FIXTURES / "github" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    return load
