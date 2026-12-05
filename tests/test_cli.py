"""Tests for review_miner.cli (no network, no real environment)."""

import os
import sys
from pathlib import Path

import pytest

from review_miner.cli import main, run

FAKE_TOKEN = "fake-token-value-123"


def run_check(root: Path) -> int:
    return main(["--config", str(root / "config.yaml"), "check-config"])


def test_help_exits_with_zero() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])
    assert exit_info.value.code == 0


def test_missing_subcommand_exits_with_two() -> None:
    with pytest.raises(SystemExit) as exit_info:
        main([])
    assert exit_info.value.code == 2


def test_check_config_reports_missing_token(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_check(root) == 0
    out = capsys.readouterr().out
    assert "config.yaml: OK" in out
    assert "GITHUB_TOKEN: missing" in out
    assert "MAX_COST_USD: 2.00" in out


def test_check_config_shows_repos_and_window(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_check(root)
    out = capsys.readouterr().out
    assert "repos: 3 | window 2026-08-01..2026-11-05 | max 100 AI PRs/repo" in out


def test_check_config_never_prints_secret_values(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_TOKEN)
    assert run_check(root) == 0
    captured = capsys.readouterr()
    assert "GITHUB_TOKEN: set" in captured.out
    assert "ANTHROPIC_API_KEY: set" in captured.out
    assert FAKE_TOKEN not in captured.out + captured.err


def test_check_config_warns_while_prices_are_not_verified(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_check(root)
    assert "verified by a human: NO" in capsys.readouterr().out


def test_broken_config_exits_with_one_and_message_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("llm: {}\n", encoding="utf-8")
    assert main(["--config", str(bad), "check-config"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error:")


def test_missing_config_file_exits_with_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--config", str(tmp_path / "nope.yaml"), "check-config"]) == 1
    assert "not found" in capsys.readouterr().err


def test_invalid_max_cost_exits_with_one(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MAX_COST_USD", "abc")
    assert run_check(root) == 1
    assert "MAX_COST_USD" in capsys.readouterr().err


def test_run_loads_dotenv_but_shell_variables_win(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text(
        "GITHUB_TOKEN=from-dotenv\nANTHROPIC_API_KEY=from-dotenv\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    # load_dotenv writes to os.environ directly: setenv + delenv makes monkeypatch
    # remember GITHUB_TOKEN as absent and remove whatever run() adds when the test ends.
    monkeypatch.setenv("GITHUB_TOKEN", "placeholder")
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-shell")
    monkeypatch.setattr(
        sys,
        "argv",
        ["review-miner", "--config", str(root / "config.yaml"), "check-config"],
    )

    assert run() == 0
    assert os.environ["GITHUB_TOKEN"] == "from-dotenv"
    assert os.environ["ANTHROPIC_API_KEY"] == "from-shell"
