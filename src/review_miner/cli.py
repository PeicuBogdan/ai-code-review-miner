"""Command line interface: review-miner <command>."""

import argparse
import logging
import os
import sys
from collections.abc import Sequence
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from review_miner import __version__
from review_miner.collect import collect_repo
from review_miner.config import (
    REPO_NAME,
    ConfigError,
    load_config,
    load_env_settings,
)
from review_miner.db import StorageError, connect
from review_miner.detect import build_rules, run_detect
from review_miner.evaluate import evaluate, format_evaluation
from review_miner.github import GitHubClient, GitHubError
from review_miner.http_cache import HttpCache
from review_miner.labels import LabelError, export_sample, import_labels
from review_miner.report import write_report
from review_miner.rules import build_category_rules, run_rules
from review_miner.status import NO_DATA, summarize

DEFAULT_CONFIG = Path("config.yaml")


def _iso_date(text: str) -> str:
    """argparse type: a YYYY-MM-DD date (returned as text, like in config.yaml)."""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"not a date like 2026-08-01: {text!r}"
        ) from None


def _repo_name(text: str) -> str:
    """argparse type: owner/name."""
    if not REPO_NAME.fullmatch(text):
        raise argparse.ArgumentTypeError(f"not in the form owner/name: {text!r}")
    return text


def _positive_int(text: str) -> int:
    """argparse type: an integer of at least 1."""
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(
            f"must be a whole number of at least 1: {text!r}"
        )
    return value


def _non_negative_int(text: str) -> int:
    """argparse type: an integer of at least 0."""
    try:
        value = int(text)
    except ValueError:
        value = -1
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be a whole number, 0 or more: {text!r}")
    return value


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

    collect = commands.add_parser(
        "collect", help="download AI pull requests and their reviews from GitHub"
    )
    collect.add_argument(
        "--repo",
        type=_repo_name,
        help="only this repository (default: all in config.yaml)",
    )
    collect.add_argument(
        "--since", type=_iso_date, help="first PR creation date (YYYY-MM-DD)"
    )
    collect.add_argument(
        "--until", type=_iso_date, help="last PR creation date (YYYY-MM-DD)"
    )
    collect.add_argument(
        "--limit",
        type=_positive_int,
        help="newest AI PRs to fetch per repository (default: collection.max_ai_prs_per_repo)",
    )
    collect.add_argument(
        "--list-only",
        action="store_true",
        help="only list the PRs and detect AI ones (about 1 request per 100 PRs)",
    )

    commands.add_parser(
        "detect", help="recompute AI / bot / noise flags from the stored data (offline)"
    )
    status = commands.add_parser("status", help="show what is stored (offline)")
    status.add_argument(
        "--sample",
        type=_non_negative_int,
        default=0,
        help="also show N random human comments, to tune the noise filters",
    )

    export = commands.add_parser(
        "export-sample",
        help="write distinct comments to a CSV for manual labelling (offline)",
    )
    export.add_argument(
        "--per-repo",
        type=_positive_int,
        default=20,
        help="comments per repository (default: 20)",
    )
    export.add_argument(
        "--seed", type=int, default=42, help="random seed (default: 42)"
    )
    export.add_argument(
        "--out",
        type=Path,
        default=Path("data/labels/sample.csv"),
        help="CSV file to write (default: data/labels/sample.csv)",
    )
    export.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing CSV (and its labels!)",
    )

    classify = commands.add_parser(
        "classify", help="label the stored comments with the regex rules (offline)"
    )
    methods = classify.add_mutually_exclusive_group(required=True)
    methods.add_argument(
        "--rules", action="store_true", help="use the regex rules of config.yaml"
    )
    importer = commands.add_parser(
        "import-labels", help="store the human labels of a filled-in CSV (offline)"
    )
    importer.add_argument(
        "file",
        type=Path,
        nargs="?",
        default=Path("data/labels/sample.csv"),
        help="CSV from export-sample (default: data/labels/sample.csv)",
    )
    commands.add_parser(
        "evaluate", help="compare the rule-based labels with the human labels (offline)"
    )
    report = commands.add_parser(
        "report",
        help="write the Markdown report with metrics and top problems (offline)",
    )
    report.add_argument(
        "--out",
        type=Path,
        default=Path("reports/report.md"),
        help="file to write (default: reports/report.md)",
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


def collect_command(
    config: dict[str, Any], args: argparse.Namespace, parser: argparse.ArgumentParser
) -> int:
    """Download PRs for one or all configured repositories (stops at the first GitHub error)."""
    settings = config["collection"]
    since = args.since or settings["since"]
    until = args.until or settings["until"]
    if since > until:  # a usage error (exit 2) comes before a missing token (exit 1)
        parser.error(f"--since {since} is after --until {until}")
    env = load_env_settings(os.environ, config["budget"]["default_max_cost_usd"])
    if not env.github_token:
        print(
            "error: GITHUB_TOKEN is not set. Put it in .env (see .env.example) "
            "or in the environment.",
            file=sys.stderr,
        )
        return 1
    repos = [args.repo] if args.repo else config["repos"]
    github = config["github"]
    rules = build_rules(config)

    with (
        closing(connect(config["storage"]["db_path"])) as conn,
        HttpCache(config["storage"]["http_cache_path"]) as cache,
    ):
        client = GitHubClient(
            env.github_token,
            cache,
            api_url=github["api_url"],
            api_version=github["api_version"],
            timeout_s=github["timeout_s"],
            max_retries=github["max_retries"],
        )
        with closing(client):
            for repo in repos:
                summary = collect_repo(
                    conn,
                    client,
                    rules,
                    repo,
                    since=since,
                    until=until,
                    max_ai_prs=args.limit or settings["max_ai_prs_per_repo"],
                    per_page=github["per_page"],
                    list_only=args.list_only,
                )
                print(
                    f"{summary.repo}: {summary.listed} PRs listed, "
                    f"{summary.targets} AI PRs in the sample, "
                    f"{summary.fetched} fetched, {summary.failed} failed"
                )
    return 0


def detect_command(config: dict[str, Any]) -> int:
    """Recompute detected columns for everything stored (no database file is created)."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        summary = run_detect(conn, build_rules(config))
    print(f"{summary.prs} pull requests checked, {summary.ai_prs} AI-written")
    return 0


def status_command(config: dict[str, Any], sample: int) -> int:
    """Print the status of the stored data (without creating a database file)."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        print(summarize(conn, sample))
    return 0


def export_sample_command(config: dict[str, Any], args: argparse.Namespace) -> int:
    """Write the labelling CSV and guide (no database file is created)."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        summary = export_sample(
            conn, args.out, per_repo=args.per_repo, seed=args.seed, force=args.force
        )
    counts = ", ".join(f"{repo} {n}" for repo, n in summary.per_repo.items())
    print(
        f"{sum(summary.per_repo.values())} comments written to {summary.path} "
        f"(from {summary.distinct} distinct)" + (f": {counts}" if counts else "")
    )
    print(f"labelling guide: {summary.guide_path}")
    return 0


def classify_command(config: dict[str, Any]) -> int:
    """Rewrite the rule-based labels (no database file is created)."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        summary = run_rules(conn, build_category_rules(config))
    share = 100 * summary.matched / summary.comments if summary.comments else 0
    print(
        f"{summary.comments} comments, {summary.matched} matched by a rule ({share:.0f}%)"
    )
    for category, count in sorted(
        summary.by_category.items(), key=lambda item: (-item[1], item[0])
    ):
        print(f"  {count:5d}  {category}")
    return 0


def import_labels_command(config: dict[str, Any], args: argparse.Namespace) -> int:
    """Store the human labels (no database file is created)."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        summary = import_labels(conn, args.file)
    print(
        f"{summary.imported} labels imported (of them {summary.noise} noise), "
        f"{summary.skipped_empty} skipped (empty); "
        f"{summary.changed} marked as changed by hand"
    )
    return 0


def evaluate_command(config: dict[str, Any]) -> int:
    """Print how well the rules agree with the human labels."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        print(format_evaluation(evaluate(conn)))
    return 0


def report_command(config: dict[str, Any], out: Path) -> int:
    """Write the report (no database file is created)."""
    db_path = Path(config["storage"]["db_path"])
    if not db_path.exists():
        print(NO_DATA)
        return 0
    with closing(connect(db_path)) as conn:
        try:
            path = write_report(conn, config, out)
        except OSError as error:
            print(f"error: cannot write the report to {out}: {error}", file=sys.stderr)
            return 1
    print(f"report written to {path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command and return the exit code.

    0 ok, 1 an error the user can fix (configuration, token, GitHub, storage),
    2 invalid command line (argparse's own code).
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        if args.command == "check-config":
            return check_config(args.config)
        config = load_config(args.config)
        if args.command == "collect":
            return collect_command(config, args, parser)
        if args.command == "detect":
            return detect_command(config)
        if args.command == "status":
            return status_command(config, args.sample)
        if args.command == "export-sample":
            return export_sample_command(config, args)
        if args.command == "classify":
            return classify_command(config)
        if args.command == "import-labels":
            return import_labels_command(config, args)
        if args.command == "evaluate":
            return evaluate_command(config)
        if args.command == "report":
            return report_command(config, args.out)
    except (ConfigError, GitHubError, StorageError, LabelError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def make_output_safe() -> None:
    """Print characters the console cannot show as '?' instead of crashing.

    The Windows console often uses cp1252, and GitHub comments contain emoji.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def run() -> int:
    """Entry point of the installed command: load .env, then run main()."""
    load_dotenv(Path.cwd() / ".env")  # variables already set in the shell win over .env
    make_output_safe()
    return main()
