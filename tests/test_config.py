"""Tests for review_miner.config (no network, no real environment)."""

import copy
import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from review_miner.config import (
    ConfigError,
    EnvSettings,
    load_config,
    load_env_settings,
    validate_config,
)

VALID: dict[str, Any] = {
    "llm": {"classifier_model": "m1", "confidence_threshold": 0.7},
    "pricing": {
        "verified_by_human": False,
        "models": {"m1": {"input": 0.1, "output": 0.5}},
    },
    "budget": {"default_max_cost_usd": 2.0},
    "github": {
        "api_url": "https://api.example.com",
        "api_version": "2022-11-28",
        "per_page": 100,
        "timeout_s": 30,
        "max_retries": 5,
    },
    "storage": {"db_path": "data/a.sqlite", "http_cache_path": "data/b.sqlite"},
    "collection": {
        "since": "2026-08-01",
        "until": "2026-11-05",
        "max_ai_prs_per_repo": 100,
    },
    "repos": ["owner/name", "other/repo"],
    "detection": {
        "agents": {
            "copilot": {
                "author_logins": ["Copilot"],
                "branch_prefixes": [],
                "body_markers": [],
            }
        },
        "extra_bot_logins": ["SomeBot"],
    },
    "feedback": {"ignore_patterns": [r"^lgtm\b"]},
    "classification": {"rules": {"security": [r"\bxss\b"], "question": [r"\?\s*\Z"]}},
}


def make_config(**changes: Any) -> dict[str, Any]:
    """A valid config with dotted-path changes, e.g. {"budget.default_max_cost_usd": 0}."""
    config = copy.deepcopy(VALID)
    for dotted, value in changes.items():
        *parents, last = dotted.split(".")
        target = config
        for key in parents:
            target = target[key]
        target[last] = value
    return config


def write_yaml(path: Path, config: Any) -> Path:
    """Write config as YAML to path and return the path."""
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def test_repo_config_is_valid(root: Path) -> None:
    config = load_config(root / "config.yaml")
    assert config["llm"]["classifier_model"] in config["pricing"]["models"]


def test_load_config_reads_valid_file(tmp_path: Path) -> None:
    config = load_config(write_yaml(tmp_path / "c.yaml", VALID))
    assert config == VALID


def test_missing_file_gives_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_invalid_yaml_gives_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("llm: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(path)


def test_top_level_must_be_a_mapping(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mapping"):
        load_config(write_yaml(tmp_path / "list.yaml", ["a", "b"]))


@pytest.mark.parametrize(
    "section",
    [
        "llm",
        "pricing",
        "budget",
        "github",
        "storage",
        "collection",
        "repos",
        "detection",
        "feedback",
        "classification",
    ],
)
def test_missing_section_names_the_section(section: str) -> None:
    config = make_config()
    del config[section]
    with pytest.raises(ConfigError, match=section):
        validate_config(config)


@pytest.mark.parametrize(
    ("rules", "message"),
    [
        ({"other": ["x"]}, "classification.rules.other"),  # the fallback has no rules
        ({"noise": ["x"]}, "classification.rules.noise"),  # human-only label
        ({"security": []}, "at least one pattern"),
        ({"security": "xss"}, "must be a list"),
        ({"security": ["("]}, "invalid regex '('"),
    ],
)
def test_bad_classification_rules_are_rejected(rules: Any, message: str) -> None:
    config = make_config(**{"classification.rules": rules})
    with pytest.raises(ConfigError, match=re.escape(message)):
        validate_config(config)


def test_classification_needs_a_rules_mapping() -> None:
    config = make_config(**{"classification": {}})
    with pytest.raises(ConfigError, match="rules"):
        validate_config(config)


def test_model_without_price_is_rejected() -> None:
    config = make_config(**{"llm.classifier_model": "unknown-model"})
    with pytest.raises(ConfigError, match="unknown-model"):
        validate_config(config)


@pytest.mark.parametrize("bad", [-1, float("inf"), float("nan"), "0.1", True])
def test_bad_price_is_rejected(bad: Any) -> None:
    config = make_config(**{"pricing.models": {"m1": {"input": bad, "output": 0.5}}})
    with pytest.raises(ConfigError, match="pricing.models.m1.input"):
        validate_config(config)


@pytest.mark.parametrize("bad", [0, -2, float("inf"), float("nan"), "2"])
def test_bad_budget_is_rejected(bad: Any) -> None:
    with pytest.raises(ConfigError, match="budget"):
        validate_config(make_config(**{"budget.default_max_cost_usd": bad}))


@pytest.mark.parametrize("bad", [-0.1, 1.5, "high"])
def test_bad_confidence_threshold_is_rejected(bad: Any) -> None:
    with pytest.raises(ConfigError, match="confidence_threshold"):
        validate_config(make_config(**{"llm.confidence_threshold": bad}))


def test_verified_by_human_must_be_boolean() -> None:
    with pytest.raises(ConfigError, match="verified_by_human"):
        validate_config(make_config(**{"pricing.verified_by_human": "no"}))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"github.api_url": "http://api.example.com"}, "https://"),
        ({"github.api_url": "https://"}, "with a host"),
        ({"github.api_url": "https://api.example.com/"}, "must not end with"),
        ({"github.api_version": ""}, "github.api_version"),
        ({"github.per_page": 0}, "github.per_page"),
        ({"github.per_page": 101}, "github.per_page"),
        ({"github.per_page": True}, "github.per_page"),
        ({"github.timeout_s": 0}, "github.timeout_s"),
        ({"github.max_retries": -1}, "github.max_retries"),
        ({"storage.db_path": ""}, "storage.db_path"),
        ({"storage.http_cache_path": 5}, "storage.http_cache_path"),
        ({"collection.since": "08/01/2026"}, "collection.since"),
        ({"collection.since": 20260801}, "collection.since"),
        ({"collection.until": None}, "collection.until"),
        ({"collection.since": "2026-12-01"}, "must not be after"),
        ({"collection.max_ai_prs_per_repo": 0}, "max_ai_prs_per_repo"),
        ({"repos": []}, "repos"),
        ({"repos": "owner/name"}, "repos"),
        ({"repos": ["no-slash"]}, "owner/name"),
        ({"repos": ["a/b/c"]}, "owner/name"),
        ({"repos": ["a/b", "A/B"]}, "duplicate"),
        ({"detection.agents": {}}, "at least one agent"),
        ({"detection.agents": {"x": "oops"}}, "detection.agents.x"),
        (
            {"detection.agents": {"x": {"author_logins": ["a"]}}},
            "detection.agents.x.branch_prefixes",
        ),
        (
            {
                "detection.agents": {
                    "x": {
                        "author_logins": [],
                        "branch_prefixes": [],
                        "body_markers": [],
                    }
                }
            },
            "at least one non-empty",
        ),
        ({"detection.extra_bot_logins": "bot"}, "extra_bot_logins"),
        ({"feedback.ignore_patterns": ["("]}, "invalid regex '('"),
        ({"feedback.ignore_patterns": [5]}, "ignore_patterns"),
    ],
)
def test_bad_collection_settings_are_rejected(
    change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ConfigError, match=re.escape(message)):
        validate_config(make_config(**change))


def test_two_agents_cannot_claim_the_same_value() -> None:
    def agent(marker: str) -> dict[str, list[str]]:
        return {"author_logins": [], "branch_prefixes": [], "body_markers": [marker]}

    agents = {"a": agent("Made by AI"), "b": agent("made by ai")}  # same, ignoring case
    with pytest.raises(ConfigError, match="both 'a' and 'b'"):
        validate_config(make_config(**{"detection.agents": agents}))


def test_env_settings_are_read_from_the_given_mapping() -> None:
    env = {
        "GITHUB_TOKEN": "gh-fake",
        "ANTHROPIC_API_KEY": "an-fake",
        "MAX_COST_USD": "3.5",
    }
    assert load_env_settings(env, 2.0) == EnvSettings("gh-fake", "an-fake", 3.5)


def test_missing_env_values_use_defaults() -> None:
    assert load_env_settings({}, 2.0) == EnvSettings(None, None, 2.0)


def test_empty_env_values_count_as_missing() -> None:
    env = {"GITHUB_TOKEN": "  ", "ANTHROPIC_API_KEY": "", "MAX_COST_USD": ""}
    assert load_env_settings(env, 2.0) == EnvSettings(None, None, 2.0)


@pytest.mark.parametrize("bad", ["abc", "-1", "0", "nan", "inf", "-inf"])
def test_bad_max_cost_is_rejected(bad: str) -> None:
    with pytest.raises(ConfigError, match="MAX_COST_USD"):
        load_env_settings({"MAX_COST_USD": bad}, 2.0)


def test_real_environment_is_hidden_from_tests() -> None:
    assert "GITHUB_TOKEN" not in os.environ
    assert "ANTHROPIC_API_KEY" not in os.environ


SECRET_PATTERN = re.compile(r"ghp_|gho_|github_pat_|sk-ant-")


@pytest.mark.parametrize("name", ["config.yaml", ".env.example"])
def test_committed_files_contain_no_secret_patterns(root: Path, name: str) -> None:
    text = (root / name).read_text(encoding="utf-8")
    assert not SECRET_PATTERN.search(text)


def test_recorded_fixtures_contain_no_secret_patterns(root: Path) -> None:
    paths = [p for p in sorted((root / "tests" / "fixtures").rglob("*")) if p.is_file()]
    assert paths, "expected recorded fixtures under tests/fixtures"
    for path in paths:
        assert not SECRET_PATTERN.search(path.read_text(encoding="utf-8")), path.name
