"""Command line interface: review-miner <command>."""

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from dotenv import load_dotenv

from review_miner import __version__
from review_miner.config import ConfigError, load_config, load_env_settings

DEFAULT_CONFIG = Path("config.yaml")


def build_parser() -> argparse.ArgumentParser:
    """Define the options and subcommands."""
    parser = argparse.ArgumentParser(
        prog="review-miner",
        description="Mine review feedback on AI-agent pull requests.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="path to the settings file (default: config.yaml in the current folder)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check-config", help="validate config.yaml and show what is set"
    )
    return parser


def _state(value: str | None, needed_from: str) -> str:
    """'set' or 'missing' (never the value itself: it may be a secret)."""
    return "set" if value else f"missing (needed from {needed_from})"


def check_config(config_path: Path) -> int:
    """Validate the config and print a summary without any secret values."""
    config = load_config(config_path)
    env = load_env_settings(os.environ, config["budget"]["default_max_cost_usd"])
    pricing = config["pricing"]
    verified = (
        "yes" if pricing["verified_by_human"] else "NO  -> verify before any paid run"
    )
    print(f"{config_path}: OK")
    print(
        f"classifier: {config['llm']['classifier_model']} (prompt {config['llm']['prompt_version']})"
    )
    print(
        f"prices: checked {pricing.get('checked_on', 'unknown')}, verified by a human: {verified}"
    )
    collection = config["collection"]
    print(
        f"repos: {len(config['repos'])} | "
        f"window {collection['since']}..{collection['until']} | "
        f"max {collection['max_ai_prs_per_repo']} AI PRs/repo"
    )
    print(
        f"GITHUB_TOKEN: {_state(env.github_token, 'M1')} | "
        f"ANTHROPIC_API_KEY: {_state(env.anthropic_api_key, 'M2')} | "
        f"MAX_COST_USD: {env.max_cost_usd:.2f}"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command and return the exit code: 0 ok, 1 configuration error (2 is argparse's)."""
    args = build_parser().parse_args(argv)
    try:
        if args.command == "check-config":
            return check_config(args.config)
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def run() -> int:
    """Entry point of the installed command: load .env, then run main()."""
    load_dotenv(Path.cwd() / ".env")  # variables already set in the shell win over .env
    return main()
