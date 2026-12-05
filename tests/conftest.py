"""Shared test setup: tests never see real secrets and never depend on the current folder."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SECRET_VARIABLES = ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "MAX_COST_USD")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove secrets from the environment before every test."""
    for name in SECRET_VARIABLES:
        monkeypatch.delenv(name, raising=False)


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
