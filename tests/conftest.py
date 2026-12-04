"""Shared test setup: tests never see real secrets and never depend on the current folder."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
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
