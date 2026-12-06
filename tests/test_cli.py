"""Tests for review_miner.cli (no network, no real environment)."""

import io
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import FakeResponse, FakeSession

from review_miner import cli as cli_module
from review_miner.cli import main, make_output_safe, run
from review_miner.collect import RepoSummary
from review_miner.db import connect, upsert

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


# ---- collect / detect / status ------------------------------------------------------


@pytest.fixture
def local_config(root: Path, tmp_path: Path) -> Path:
    """The real config.yaml with storage inside tmp_path, one repo and a fake API host."""
    config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    config["storage"] = {
        "db_path": str(tmp_path / "db.sqlite"),
        "http_cache_path": str(tmp_path / "cache.sqlite"),
    }
    config["github"]["api_url"] = "https://api.example.com"
    config["repos"] = ["dotnet/runtime"]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def cli(config: Path, *args: str) -> int:
    return main(["--config", str(config), *args])


def test_collect_without_a_token_exits_with_one_and_names_the_variable(
    local_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(local_config, "collect") == 1
    captured = capsys.readouterr()
    assert "GITHUB_TOKEN" in captured.err
    assert ".env" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    "args",
    [
        ["collect", "--since", "08/01/2026"],
        ["collect", "--until", "2026-13-40"],
        ["collect", "--repo", "no-slash"],
        ["collect", "--repo", "../etc/passwd"],
        ["collect", "--limit", "0"],
        ["collect", "--limit", "many"],
        ["status", "--sample", "-1"],
    ],
)
def test_invalid_arguments_exit_with_two(local_config: Path, args: list[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli(local_config, *args)
    assert exit_info.value.code == 2


def test_since_after_until_exits_with_two(
    local_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    with pytest.raises(SystemExit) as exit_info:
        cli(local_config, "collect", "--since", "2026-10-01", "--until", "2026-09-01")
    assert exit_info.value.code == 2


def test_status_without_a_database_says_there_is_no_data_and_creates_nothing(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(local_config, "status") == 0
    assert "no data yet" in capsys.readouterr().out
    assert not (tmp_path / "db.sqlite").exists()


def test_detect_and_status_without_a_database_create_nothing(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(local_config, "detect") == 0
    assert cli(local_config, "status", "--sample", "3") == 0
    assert capsys.readouterr().out.count("no data yet") == 2
    assert not (tmp_path / "db.sqlite").exists()


def test_export_sample_without_a_database_creates_nothing(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "labels" / "s.csv"
    assert cli(local_config, "export-sample", "--out", str(out)) == 0
    assert "no data yet" in capsys.readouterr().out
    assert not out.exists() and not (tmp_path / "db.sqlite").exists()


def test_export_sample_writes_the_csv_and_refuses_to_overwrite_it(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = connect(tmp_path / "db.sqlite")
    upsert(db, "repos", {"id": 1, "full_name": "o/r"})
    db.commit()
    db.close()
    out = tmp_path / "labels" / "s.csv"
    assert cli(local_config, "export-sample", "--out", str(out)) == 0
    assert out.exists() and (tmp_path / "labels" / "GUIDE.md").exists()
    assert "0 comments written" in capsys.readouterr().out
    assert cli(local_config, "export-sample", "--out", str(out)) == 1
    assert "--force" in capsys.readouterr().err


def test_classify_needs_a_method_and_creates_no_database(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli(local_config, "classify")
    assert exit_info.value.code == 2
    assert cli(local_config, "classify", "--rules") == 0
    assert "no data yet" in capsys.readouterr().out
    assert not (tmp_path / "db.sqlite").exists()


def test_classify_rules_prints_the_summary(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = connect(tmp_path / "db.sqlite")
    upsert(db, "repos", {"id": 1, "full_name": "o/r"})
    db.commit()
    db.close()
    assert cli(local_config, "classify", "--rules") == 0
    assert "0 comments, 0 matched by a rule (0%)" in capsys.readouterr().out


def test_import_labels_and_evaluate_without_a_database_create_nothing(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(local_config, "import-labels", str(tmp_path / "x.csv")) == 0
    assert cli(local_config, "evaluate") == 0
    assert capsys.readouterr().out.count("no data yet") == 2
    assert not (tmp_path / "db.sqlite").exists()


def test_import_and_evaluate_report_problems_with_exit_one(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = connect(tmp_path / "db.sqlite")
    upsert(db, "repos", {"id": 1, "full_name": "o/r"})
    db.commit()
    db.close()
    assert cli(local_config, "import-labels", str(tmp_path / "missing.csv")) == 1
    assert "not found" in capsys.readouterr().err
    assert cli(local_config, "evaluate") == 1
    assert "classify --rules" in capsys.readouterr().err


def test_import_labels_and_evaluate_end_to_end(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = connect(tmp_path / "db.sqlite")
    upsert(db, "repos", {"id": 1, "full_name": "o/r"})
    pr = {"id": 10, "repo_id": 1, "number": 1, "title": "t", "state": "closed"}
    pr |= {"created_at": "t", "updated_at": "t", "html_url": "u", "is_ai": 1}
    upsert(db, "pull_requests", {**pr, "author_login": "Copilot"})
    for comment_id, body in ((1, "Please add a unit test."), (2, "Thanks!!")):
        comment = {"id": comment_id, "pr_id": 10, "author_login": "bob"}
        comment |= {
            "author_is_bot": 0,
            "body": body,
            "created_at": "t",
            "html_url": "u",
        }
        upsert(db, "issue_comments", comment)
    db.commit()
    db.close()
    labels = tmp_path / "labels.csv"
    labels.write_text(
        "source,source_id,label,note\n"
        "issue_comment,1,missing_tests,\n"
        "issue_comment,2,noise,changed by me\n",
        encoding="utf-8",
    )
    assert cli(local_config, "classify", "--rules") == 0
    assert cli(local_config, "import-labels", str(labels)) == 0
    assert cli(local_config, "evaluate") == 0
    out = capsys.readouterr().out
    assert "2 labels imported (of them 1 noise), 0 skipped (empty); 1 marked" in out
    assert "accuracy (no match = other): 1/1 (100%)" in out
    report = tmp_path / "out" / "report.md"
    assert cli(local_config, "report", "--out", str(report)) == 0
    assert f"report written to {report}" in capsys.readouterr().out
    assert "## 3. Top 1 problems" in report.read_text(encoding="utf-8")


def test_report_without_a_database_creates_nothing(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "r.md"
    assert cli(local_config, "report", "--out", str(out)) == 0
    assert "no data yet" in capsys.readouterr().out
    assert not out.exists() and not (tmp_path / "db.sqlite").exists()


def test_report_without_labels_exits_with_one(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = connect(tmp_path / "db.sqlite")
    upsert(db, "repos", {"id": 1, "full_name": "o/r"})
    db.commit()
    db.close()
    assert cli(local_config, "report", "--out", str(tmp_path / "r.md")) == 1
    assert "classify --rules" in capsys.readouterr().err


def test_export_sample_rejects_a_bad_per_repo(local_config: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli(local_config, "export-sample", "--per-repo", "0")
    assert exit_info.value.code == 2


def test_commands_report_a_broken_config_with_exit_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("llm: {}\n", encoding="utf-8")
    for command in ("collect", "detect", "status"):
        assert main(["--config", str(bad), command]) == 1
    assert capsys.readouterr().err.count("error:") == 3


def test_collect_detect_and_status_end_to_end_with_a_fake_github(
    local_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_session: FakeSession,
    github_fixture: Callable[[str], Any],
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    real_client = cli_module.GitHubClient
    monkeypatch.setattr(
        cli_module,
        "GitHubClient",
        lambda *args, **kwargs: real_client(*args, session=fake_session, **kwargs),
    )
    base = "https://api.example.com/repos/dotnet/runtime"
    fake_session.add(
        base, FakeResponse(body=github_fixture("pull_detail_copilot")["base"]["repo"])
    )
    fake_session.add(
        f"{base}/pulls?direction=desc&per_page=100&sort=created&state=all",
        FakeResponse(body=github_fixture("pulls_list")),
    )

    assert cli(local_config, "collect", "--list-only") == 0
    out = capsys.readouterr().out
    assert (
        "dotnet/runtime: 2 PRs listed, 1 AI PRs in the sample, 0 fetched, 0 failed"
        in out
    )
    assert FAKE_TOKEN not in out
    assert fake_session.calls[0]["headers"]["Authorization"] == f"Bearer {FAKE_TOKEN}"

    assert cli(local_config, "detect") == 0
    assert "2 pull requests checked, 1 AI-written" in capsys.readouterr().out

    assert cli(local_config, "status") == 0
    status = capsys.readouterr().out
    assert "dotnet/runtime" in status
    assert "AI-written: 1 (copilot 1)" in status


def test_github_errors_become_an_exit_code_and_a_message_not_a_traceback(
    local_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_session: FakeSession,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    real_client = cli_module.GitHubClient
    monkeypatch.setattr(
        cli_module,
        "GitHubClient",
        lambda *args, **kwargs: real_client(*args, session=fake_session, **kwargs),
    )
    fake_session.add("https://api.example.com/repos/dotnet/runtime", FakeResponse(401))
    assert cli(local_config, "collect") == 1
    captured = capsys.readouterr()
    assert "rejected the token" in captured.err
    assert FAKE_TOKEN not in captured.out + captured.err


def test_a_usage_error_beats_a_missing_token(
    local_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:  # no GITHUB_TOKEN is set here
        cli(local_config, "collect", "--since", "2026-10-01", "--until", "2026-09-01")
    assert exit_info.value.code == 2
    assert "--since 2026-10-01 is after --until 2026-09-01" in capsys.readouterr().err


@pytest.fixture
def captured_collect(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace collect_repo with a recorder, so no GitHub call is made."""
    calls: list[dict[str, Any]] = []

    def record(conn: Any, client: Any, rules: Any, repo: str, **kwargs: Any) -> Any:
        calls.append({"repo": repo, **kwargs})
        return RepoSummary(repo, 0, 0, 0, 0, 0)

    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    monkeypatch.setattr(cli_module, "collect_repo", record)
    return calls


def test_collect_uses_the_config_defaults(
    local_config: Path, captured_collect: list[dict[str, Any]]
) -> None:
    assert cli(local_config, "collect") == 0
    (call,) = captured_collect
    assert call["repo"] == "dotnet/runtime"
    assert (call["since"], call["until"]) == ("2026-08-01", "2026-11-05")
    assert call["max_ai_prs"] == 100
    assert call["list_only"] is False


def test_collect_options_override_the_config(
    local_config: Path, captured_collect: list[dict[str, Any]]
) -> None:
    args = [
        "collect",
        "--repo",
        "dotnet/fsharp",
        "--since",
        "2026-09-01",
        "--until",
        "2026-10-01",
    ]
    assert cli(local_config, *args, "--limit", "10", "--list-only") == 0
    (call,) = captured_collect
    assert call["repo"] == "dotnet/fsharp"  # only that repo, not the configured one
    assert (call["since"], call["until"]) == ("2026-09-01", "2026-10-01")
    assert call["max_ai_prs"] == 10
    assert call["list_only"] is True


def test_collect_goes_through_all_configured_repos(
    root: Path, tmp_path: Path, captured_collect: list[dict[str, Any]]
) -> None:
    config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    config["storage"] = {
        "db_path": str(tmp_path / "d.sqlite"),
        "http_cache_path": str(tmp_path / "c.sqlite"),
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    assert cli(path, "collect") == 0
    assert [c["repo"] for c in captured_collect] == config["repos"]


def test_unusable_database_path_exits_with_one(
    local_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = yaml.safe_load(local_config.read_text(encoding="utf-8"))
    config["storage"]["db_path"] = str(tmp_path)  # a folder, not a database file
    local_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    assert cli(local_config, "status") == 1
    assert "cannot open database" in capsys.readouterr().err


def test_make_output_safe_replaces_characters_the_console_cannot_show(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = io.BytesIO()
    console = io.TextIOWrapper(
        raw, encoding="cp1252", errors="strict"
    )  # like a Windows console
    monkeypatch.setattr(sys, "stdout", console)
    with pytest.raises(UnicodeEncodeError):
        console.write("🤖")
        console.flush()
    raw.seek(0)
    raw.truncate()
    make_output_safe()
    print("hello 🤖 world")
    console.flush()
    assert raw.getvalue().strip() == b"hello ? world"
