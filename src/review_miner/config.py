"""Load and validate config.yaml and the secret settings from the environment."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REQUIRED_SECTIONS = ("llm", "pricing", "budget")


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
