"""Raptor AI Agent -- entry point.

Usage:
    python -m src.main                        # develop mode, continuous
    python -m src.main --once                 # develop mode, single cycle
    python -m src.main --mode review          # review mode, continuous
    python -m src.main --mode review --once   # review mode, single cycle
"""
from __future__ import annotations

import argparse
import os

from src.clients.github_client import GitHubClient
from src.clients.jira_client import JiraClient
from src.clients.llm_client import LLMClient
from src.config.loader import ConfigLoader
from src.orchestrator.engine import Orchestrator
from src.stages.development import DevelopmentStage
from src.stages.pr_creation import PRCreationStage
from src.stages.pr_review import PRReviewStage
from src.stages.registry import StageRegistry
from src.stages.testing import TestingStage
from src.tracing.logger import get_logger, setup_logging


def build_app() -> Orchestrator:
    config = ConfigLoader()
    log_level = config.default.get("logging", {}).get("level", "INFO")
    setup_logging(log_level)

    log = get_logger(component="bootstrap")
    log.info("loading_configuration")

    jira = JiraClient(
        base_url=config.require_env("JIRA_BASE_URL"),
        email=config.require_env("JIRA_EMAIL"),
        api_token=config.require_env("JIRA_API_TOKEN"),
    )

    github = GitHubClient(
        base_url=config.require_env("GITHUB_BASE_URL"),
        token=config.require_env("GITHUB_TOKEN"),
    )

    llm_cfg = config.default.get("llm", {})
    aws_profile = config.get_env("AWS_PROFILE") or None
    aws_region = config.get_env("AWS_REGION", "us-east-1")

    # If AWS_PROFILE is empty/unset, remove it from the environment entirely
    # so boto3 (used by both LLMClient and the Claude Agent SDK subprocess)
    # doesn't try to resolve an empty profile name.
    if not aws_profile and "AWS_PROFILE" in os.environ:
        del os.environ["AWS_PROFILE"]

    llm = LLMClient(
        aws_profile=aws_profile,
        aws_region=aws_region,
        model=llm_cfg.get("model", "us.anthropic.claude-sonnet-4-6"),
        max_tokens=llm_cfg.get("max_tokens", 8192),
    )

    utility_model = llm_cfg.get("utility_model", "")
    if utility_model:
        utility_llm = LLMClient(
            aws_profile=aws_profile,
            aws_region=aws_region,
            model=utility_model,
            max_tokens=llm_cfg.get("utility_max_tokens", 2048),
        )
        log.info("utility_llm_enabled", model=utility_model)
    else:
        utility_llm = llm
        log.info("utility_llm_disabled_using_primary")

    registry = StageRegistry()
    registry.register(DevelopmentStage(llm=llm, utility_llm=utility_llm))
    registry.register(TestingStage())
    registry.register(PRCreationStage(github=github, jira=jira, llm=utility_llm))
    review_signature = config.default.get("agent", {}).get(
        "review_signature", "Raptor AI Review Agent"
    )
    registry.register(PRReviewStage(
        github=github, llm=llm, utility_llm=utility_llm,
        review_signature=review_signature,
    ))

    log.info(
        "stages_registered",
        stages=registry.list_stages(),
        teams=config.list_teams(),
    )

    return Orchestrator(
        config=config,
        registry=registry,
        jira=jira,
        github=github,
        llm=utility_llm,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Raptor AI Agent -- autonomous developer and reviewer",
    )
    parser.add_argument(
        "--mode",
        choices=["develop", "review"],
        default="develop",
        help="Agent mode: 'develop' picks up Jira tickets and creates PRs; "
        "'review' reviews AI-created PRs (default: develop)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle then exit (useful for testing)",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    app = build_app()

    if args.mode == "review":
        app.run_review_once() if args.once else app.run_review()
    else:
        app.run_once() if args.once else app.run()


if __name__ == "__main__":
    main()
