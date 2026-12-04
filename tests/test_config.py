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


@pytest.mark.parametrize("section", ["llm", "pricing", "budget"])
def test_missing_section_names_the_section(section: str) -> None:
    config = make_config()
    del config[section]
    with pytest.raises(ConfigError, match=section):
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


@pytest.mark.parametrize("name", ["config.yaml", ".env.example"])
def test_committed_files_contain_no_secret_patterns(root: Path, name: str) -> None:
    text = (root / name).read_text(encoding="utf-8")
    assert not re.search(r"ghp_|gho_|github_pat_|sk-ant-", text)
