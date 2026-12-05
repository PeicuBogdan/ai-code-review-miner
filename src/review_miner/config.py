"""Load and validate config.yaml and the secret settings from the environment."""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from review_miner.taxonomy import CATEGORIES

REQUIRED_SECTIONS = (
    "llm",
    "pricing",
    "budget",
    "github",
    "storage",
    "collection",
    "detection",
    "feedback",
    "classification",
)
AGENT_RULE_KEYS = ("author_logins", "branch_prefixes", "body_markers")
REPO_NAME = re.compile(r"[\w.-]+/[\w.-]+")
# Flags for feedback.ignore_patterns: validated here and used by detect.py.
PATTERN_FLAGS = re.IGNORECASE


class ConfigError(Exception):
    """The configuration is missing or invalid. The message says what to fix."""


@dataclass(frozen=True)
class EnvSettings:
    """Settings that come from environment variables (None = not set)."""

    github_token: str | None
    anthropic_api_key: str | None
    max_cost_usd: float


def _is_number(value: Any) -> bool:
    """True for int/float, but not bool (True would otherwise count as 1)."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _require_section(
    parent: Mapping[str, Any], key: str, where: str
) -> Mapping[str, Any]:
    """Return parent[key], which must be a mapping."""
    section = parent.get(key)
    if not isinstance(section, Mapping):
        raise ConfigError(f"{where}: missing or invalid section '{key}'")
    return section


def _check_number(value: Any, name: str, *, minimum: float, allow_equal: bool) -> None:
    """Require a finite number above (or equal to) minimum. inf/nan would disable limits."""
    if not _is_number(value) or not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number, got {value!r}")
    too_small = value < minimum if allow_equal else value <= minimum
    if too_small:
        raise ConfigError(f"{name} is out of range, got {value!r}")


def _check_int(
    value: Any, name: str, *, minimum: int, maximum: int | None = None
) -> None:
    """Require an integer (not bool) in [minimum, maximum]."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{name} must be an integer, got {value!r}")
    if value < minimum or (maximum is not None and value > maximum):
        raise ConfigError(f"{name} is out of range, got {value!r}")


def _check_text(value: Any, name: str) -> None:
    """Require a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")


def _check_text_list(value: Any, name: str) -> None:
    """Require a list of non-empty strings (the list itself may be empty)."""
    if not isinstance(value, list):
        raise ConfigError(f"{name} must be a list, got {value!r}")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{name} items must be non-empty strings, got {item!r}")


def _validate_github(github: Mapping[str, Any]) -> None:
    _check_text(github.get("api_url"), "github.api_url")
    url = urlparse(github["api_url"])
    if url.scheme != "https" or not url.netloc:
        raise ConfigError("github.api_url must be an https:// URL with a host")
    if github["api_url"].endswith("/"):
        raise ConfigError("github.api_url must not end with '/'")
    _check_text(github.get("api_version"), "github.api_version")
    _check_int(github.get("per_page"), "github.per_page", minimum=1, maximum=100)
    _check_number(
        github.get("timeout_s"), "github.timeout_s", minimum=0, allow_equal=False
    )
    _check_int(github.get("max_retries"), "github.max_retries", minimum=0)


def _validate_storage(storage: Mapping[str, Any]) -> None:
    _check_text(storage.get("db_path"), "storage.db_path")
    _check_text(storage.get("http_cache_path"), "storage.http_cache_path")


def _parse_date(value: Any, name: str) -> date:
    """Parse an ISO date (YYYY-MM-DD) given as a quoted string."""
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ConfigError(
            f'{name} must be a quoted ISO date like "2026-08-01", got {value!r}'
        ) from None


def _validate_collection(collection: Mapping[str, Any]) -> None:
    since = _parse_date(collection.get("since"), "collection.since")
    until = _parse_date(collection.get("until"), "collection.until")
    if since > until:
        raise ConfigError("collection.since must not be after collection.until")
    _check_int(
        collection.get("max_ai_prs_per_repo"),
        "collection.max_ai_prs_per_repo",
        minimum=1,
    )


def _validate_repos(repos: Any) -> None:
    if not isinstance(repos, list) or not repos:
        raise ConfigError("repos must be a non-empty list of 'owner/name'")
    for repo in repos:
        if not isinstance(repo, str) or not REPO_NAME.fullmatch(repo):
            raise ConfigError(f"repos: '{repo}' is not in the form owner/name")
    if len({repo.lower() for repo in repos}) != len(repos):
        raise ConfigError("repos contains a duplicate entry")


def _check_no_shared_rules(agents: Mapping[str, Mapping[str, Any]]) -> None:
    """Two agents must not claim the same value: ai_signals could not tell them apart."""
    for key in AGENT_RULE_KEYS:
        owner: dict[str, str] = {}
        for name, rules in agents.items():
            for value in rules[key]:
                first = owner.setdefault(value.lower(), name)
                if first != name:
                    raise ConfigError(
                        f"detection.agents: '{value}' is listed in {key} of both "
                        f"'{first}' and '{name}'"
                    )


def _validate_detection(detection: Mapping[str, Any]) -> None:
    agents = _require_section(detection, "agents", "detection")
    if not agents:
        raise ConfigError("detection.agents must define at least one agent")
    for name, rules in agents.items():
        where = f"detection.agents.{name}"
        if not isinstance(rules, Mapping):
            raise ConfigError(f"{where} must be a mapping")
        for key in AGENT_RULE_KEYS:
            _check_text_list(rules.get(key), f"{where}.{key}")
        if not any(rules[key] for key in AGENT_RULE_KEYS):
            raise ConfigError(f"{where} needs at least one non-empty rule list")
    _check_no_shared_rules(agents)
    _check_text_list(detection.get("extra_bot_logins"), "detection.extra_bot_logins")


def _validate_feedback(feedback: Mapping[str, Any]) -> None:
    patterns = feedback.get("ignore_patterns")
    _check_text_list(patterns, "feedback.ignore_patterns")
    for pattern in patterns:
        try:
            re.compile(pattern, PATTERN_FLAGS)
        except re.error as error:
            raise ConfigError(
                f"feedback.ignore_patterns: invalid regex '{pattern}': {error}"
            ) from error


def _validate_classification(classification: Mapping[str, Any]) -> None:
    """Rules are per category; 'other' is the fallback and has none."""
    rules = _require_section(classification, "rules", "classification")
    for category, patterns in rules.items():
        where = f"classification.rules.{category}"
        if category not in CATEGORIES or category == "other":
            raise ConfigError(
                f"{where}: not a category with rules (allowed: "
                f"{', '.join(c for c in CATEGORIES if c != 'other')})"
            )
        _check_text_list(patterns, where)
        if not patterns:
            raise ConfigError(f"{where} needs at least one pattern")
        for pattern in patterns:
            try:
                re.compile(pattern, PATTERN_FLAGS)
            except re.error as error:
                raise ConfigError(
                    f"{where}: invalid regex '{pattern}': {error}"
                ) from error


def validate_config(config: Any) -> None:
    """Raise ConfigError if the parsed config.yaml is not usable."""
    if not isinstance(config, Mapping):
        raise ConfigError("config: the file must contain a mapping at the top level")
    for section in REQUIRED_SECTIONS:
        _require_section(config, section, "config")

    llm = config["llm"]
    model = llm.get("classifier_model")
    if not isinstance(model, str) or not model:
        raise ConfigError("llm.classifier_model must be a non-empty string")
    threshold = llm.get("confidence_threshold")
    _check_number(threshold, "llm.confidence_threshold", minimum=0, allow_equal=True)
    if threshold > 1:
        raise ConfigError(
            f"llm.confidence_threshold must be at most 1, got {threshold!r}"
        )

    pricing = config["pricing"]
    if not isinstance(pricing.get("verified_by_human"), bool):
        raise ConfigError("pricing.verified_by_human must be true or false")
    models = _require_section(pricing, "models", "pricing")
    if model not in models:
        raise ConfigError(
            f"pricing.models has no entry for llm.classifier_model '{model}'"
        )
    for name, prices in models.items():
        if not isinstance(prices, Mapping):
            raise ConfigError(f"pricing.models.{name} must have 'input' and 'output'")
        for kind in ("input", "output"):
            _check_number(
                prices.get(kind),
                f"pricing.models.{name}.{kind}",
                minimum=0,
                allow_equal=True,
            )

    budget = config["budget"]
    _check_number(
        budget.get("default_max_cost_usd"),
        "budget.default_max_cost_usd",
        minimum=0,
        allow_equal=False,
    )

    _validate_github(config["github"])
    _validate_storage(config["storage"])
    _validate_collection(config["collection"])
    _validate_repos(config.get("repos"))  # a list, so not part of REQUIRED_SECTIONS
    _validate_detection(config["detection"])
    _validate_feedback(config["feedback"])
    _validate_classification(config["classification"])


def load_config(path: Path) -> dict[str, Any]:
    """Read and validate a YAML config file."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as error:
        raise ConfigError(f"cannot read config file {path}: {error}") from error
    try:
        config = yaml.safe_load(text)  # safe_load cannot build arbitrary Python objects
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    validate_config(config)
    return config


def _clean(value: str | None) -> str | None:
    """Strip whitespace; an empty value counts as not set."""
    value = (value or "").strip()
    return value or None


def load_env_settings(env: Mapping[str, str], default_max_cost: float) -> EnvSettings:
    """Read secrets and the cost cap from an environment mapping (e.g. os.environ)."""
    raw_cost = _clean(env.get("MAX_COST_USD"))
    if raw_cost is None:
        max_cost = default_max_cost
    else:
        try:
            max_cost = float(raw_cost)
        except ValueError:
            raise ConfigError(
                f"MAX_COST_USD must be a number, got {raw_cost!r}"
            ) from None
        _check_number(max_cost, "MAX_COST_USD", minimum=0, allow_equal=False)
    return EnvSettings(
        github_token=_clean(env.get("GITHUB_TOKEN")),
        anthropic_api_key=_clean(env.get("ANTHROPIC_API_KEY")),
        max_cost_usd=max_cost,
    )
