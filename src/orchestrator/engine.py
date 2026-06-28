from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from src.clients.github_client import GitHubClient
from src.clients.jira_client import JiraClient
from src.config.loader import ConfigLoader
from src.orchestrator.queue import PriorityQueue
from src.orchestrator.state import TicketState, TicketStatus
from src.stages.base import StageContext, StageResult
from src.stages.registry import StageRegistry
from src.tracing.logger import get_logger, new_correlation_id

log = get_logger(component="orchestrator")

_PR_URL_RE = re.compile(r"https?://[^\s]+/([^/]+)/([^/]+)/pull/(\d+)")

PRIORITY_MAP = {
    "Highest": 1, "1-Highest": 1,
    "High": 2, "2-High": 2,
    "Medium": 3, "3-Medium": 3,
    "Low": 4, "4-Low": 4,
    "Lowest": 5, "5-Lowest": 5,
    "6-Undefined": 3,
}


class Orchestrator:
    """Core workflow engine.  Polls Jira, queues tickets, and drives each
    ticket through the configured stage pipeline."""

    def __init__(
        self,
        config: ConfigLoader,
        registry: StageRegistry,
        jira: JiraClient,
        github: GitHubClient,
        llm: "LLMClient | None" = None,
    ) -> None:
        self._config = config
        self._registry = registry
        self._jira = jira
        self._github = github
        self._llm = llm
        self._queue = PriorityQueue()
        self._workspace_base = config.get_env(
            "WORKSPACE_BASE_PATH", "/tmp/raptor-ai-agent/workspaces"
        )
        self._poll_interval = int(
            config.get_env("POLL_INTERVAL_SECONDS", "30")
        )
        self._max_retries = config.default.get("agent", {}).get(
            "max_retries_per_stage", 2
        )
        self._review_signature = config.default.get("agent", {}).get(
            "review_signature", "Raptor AI Review Agent"
        )

    def run(self) -> None:
        """Main loop: poll -> queue -> process.  Runs until interrupted."""
        log.info("orchestrator_starting", poll_interval=self._poll_interval)
        while True:
            try:
                self._poll_jira()
                self._process_next()
            except KeyboardInterrupt:
                log.info("orchestrator_shutdown_requested")
                break
            except Exception as exc:
                log.error("orchestrator_loop_error", error=str(exc))

            time.sleep(self._poll_interval)

    def run_once(self) -> None:
        """Single cycle: poll + process one ticket.  Useful for testing."""
        self._poll_jira()
        self._process_next()

    # ------------------------------------------------------------------
    # Review mode
    # ------------------------------------------------------------------

    def run_review(self) -> None:
        """Review loop: poll for PRs pending review, review them."""
        log.info("review_mode_starting", poll_interval=self._poll_interval)
        while True:
            try:
                self._poll_jira_for_review()
                self._process_next_review()
            except KeyboardInterrupt:
                log.info("review_mode_shutdown_requested")
                break
            except Exception as exc:
                log.error("review_loop_error", error=str(exc))

            time.sleep(self._poll_interval)

    def run_review_once(self) -> None:
        """Single review cycle: poll + review one PR."""
        self._poll_jira_for_review()
        self._process_next_review()

    def _poll_jira_for_review(self) -> None:
        """Find Jira tickets in 'PR Pending Review' that are AI_ELIGIBLE."""
        defaults = self._config.default
        review_cfg = defaults.get("review", {})
        jira_cfg = defaults.get("jira", {})
        label = jira_cfg.get("label_filter", "AI_ELIGIBLE")
        project = jira_cfg.get("project_filter", "O365")
        jql_template = review_cfg.get(
            "jql_query",
            "project = '{project}' AND labels = '{label}' "
            "AND status = 'PR Pending Review' ORDER BY priority ASC",
        )
        jql = jql_template.format(label=label, project=project)

        team_field = jira_cfg.get("team_field", "customfield_17300")
        base_fields = (
            "summary,description,priority,status,labels,assignee,components,issuetype"
        )
        try:
            issues = self._jira.search_tickets(
                jql, fields=f"{base_fields},{team_field}"
            )
        except Exception as exc:
            log.error("review_poll_failed", error=str(exc))
            return

        if not issues:
            log.info("no_review_tickets_found", mode="review")
            return

        for issue in issues:
            self._enqueue_issue(issue)

    def _extract_pr_info(self, ticket_key: str) -> tuple[str, str, int] | None:
        """Read Jira comments to find the most recent PR URL.

        Returns (owner, repo, pr_number) or None.
        Scans all comments and returns the LAST PR URL found, since a ticket
        may have multiple PRs created across rework cycles.
        """
        try:
            comments = self._jira.get_comments(ticket_key)
        except Exception as exc:
            log.error("review_comments_fetch_failed", ticket=ticket_key, error=str(exc))
            return None

        latest_match = None
        for comment in comments:
            body = comment.get("body", "")
            match = _PR_URL_RE.search(body)
            if match:
                latest_match = match

        if latest_match:
            owner = latest_match.group(1)
            repo = latest_match.group(2)
            pr_num = int(latest_match.group(3))
            log.info(
                "pr_url_extracted",
                ticket=ticket_key,
                owner=owner,
                repo=repo,
                pr_number=pr_num,
            )
            return owner, repo, pr_num

        log.warning("no_pr_url_in_comments", ticket=ticket_key)
        return None

    def _process_next_review(self) -> None:
        """Pop a ticket, run a single review, and transition based on result.

        The review agent does NOT call the dev agent directly.  If changes
        are needed, it moves the Jira ticket back to Open so the dev agent
        picks it up in its own poll cycle (decoupled design).
        """
        ticket = self._queue.pop()
        if not ticket:
            log.info("review_queue_empty", mode="review")
            return

        correlation_id = new_correlation_id()
        ticket.correlation_id = correlation_id
        ticket.status = TicketStatus.IN_PROGRESS
        ticket.touch()

        log.info(
            "review_processing_ticket",
            ticket=ticket.ticket_key,
            correlation_id=correlation_id,
            repo=ticket.repo_name,
            team=ticket.team,
        )

        team_cfg = self._config.get_team_config(ticket.team)
        team_review_cfg = team_cfg.get("review", {})
        skip_transitions = team_review_cfg.get("skip_transitions", False)

        pr_info = self._extract_pr_info(ticket.ticket_key)
        if not pr_info:
            log.error(
                "review_skipped_no_pr",
                ticket=ticket.ticket_key,
                correlation_id=correlation_id,
            )
            self._jira.add_comment(
                ticket.ticket_key,
                "AI Review Agent: Could not find a PR URL in ticket comments. Skipping review.",
            )
            return

        pr_owner, pr_repo, pr_number = pr_info

        review_cfg = self._config.default.get("review", {})
        max_review_cycles = review_cfg.get("max_review_cycles", 3)
        approved_transition = review_cfg.get("transitions", {}).get("approved", "QA")
        needs_human_transition = review_cfg.get("transitions", {}).get(
            "needs_human", "Blocked"
        )
        rework_transition = review_cfg.get("transitions", {}).get("rework", "Open")

        cycle_count = self._get_review_cycle_count(pr_owner, pr_repo, pr_number)

        log.info(
            "review_cycle_info",
            ticket=ticket.ticket_key,
            cycle=cycle_count + 1,
            max_cycles=max_review_cycles,
            correlation_id=correlation_id,
        )

        if cycle_count >= max_review_cycles:
            log.warning(
                "review_max_cycles_reached",
                ticket=ticket.ticket_key,
                max_cycles=max_review_cycles,
                correlation_id=correlation_id,
            )
            self._jira.add_comment(
                ticket.ticket_key,
                f"AI Review Agent: max review cycles ({max_review_cycles}) "
                f"reached. Moving to human review.",
            )
            if not skip_transitions:
                self._jira.transition_ticket(ticket.ticket_key, needs_human_transition)
            ticket.status = TicketStatus.FAILED
            ticket.touch()
            return

        branch_prefix = self._config.default.get("agent", {}).get(
            "branch_prefix", "ai-agent"
        )
        branch_name = f"{branch_prefix}/{ticket.ticket_key}".replace(" ", "-")
        workspace = str(
            Path(self._workspace_base) / f"review-{correlation_id}" / ticket.repo_name
        )

        try:
            self._github.clone_repo(
                ticket.repo_url, workspace, ticket.default_branch
            )
            self._github._run_git(
                ["git", "fetch", "origin", branch_name], cwd=workspace
            )
            self._github._run_git(
                ["git", "checkout", branch_name], cwd=workspace
            )
            log.info(
                "review_workspace_ready",
                workspace=workspace,
                branch=branch_name,
                correlation_id=correlation_id,
            )
        except Exception as exc:
            log.warning(
                "review_workspace_clone_failed",
                error=str(exc),
                correlation_id=correlation_id,
            )
            workspace = ""

        # Determine workspace path based on team configuration
        workspace_path_source = team_cfg.get("workspace_path_source", "cloned_repo")
        if workspace_path_source == "claude_project":
            workspace_path = team_cfg.get("claude_project_path", workspace)
        else:
            workspace_path = workspace

        ctx = StageContext(
            ticket_id=ticket.ticket_key,
            ticket_data=ticket.ticket_data,
            workspace_path=workspace_path,
            team_config=team_cfg,
            repo_url=ticket.repo_url,
            repo_name=ticket.repo_name,
            default_branch=ticket.default_branch,
            branch_name=branch_name,
            correlation_id=correlation_id,
            stage_data={
                "pr_number": pr_number,
                "pr_owner": pr_owner,
                "pr_repo": pr_repo,
                "review_config": {
                    "min_confidence": review_cfg.get("min_confidence", 80),
                },
            },
        )

        review_result = self._run_stage_with_retry("pr_review", ctx, ticket)
        if not review_result.success:
            log.error(
                "review_stage_failed",
                ticket=ticket.ticket_key,
                error=review_result.error,
                correlation_id=correlation_id,
            )
            self._jira.add_comment(
                ticket.ticket_key,
                f"AI Review Agent failed: {review_result.error}\n"
                "Moving to Blocked to prevent repeated processing.",
            )
            blocked_transition = review_cfg.get(
                "transitions", {}
            ).get("needs_human", "Blocked")
            self._jira.transition_ticket(ticket.ticket_key, blocked_transition)
            ticket.status = TicketStatus.FAILED
            return

        # Timeout is a transient failure — leave ticket in "PR Pending Review"
        # so the review agent retries on the next poll cycle. Do NOT send
        # back to dev rework (the PR is still open and unchanged).
        # Cap consecutive timeouts to prevent infinite retry loops.
        if review_result.data.get("timed_out"):
            max_timeout_retries = review_cfg.get("max_timeout_retries", 3)
            timeout_count = self._count_timeout_retries(ticket.ticket_key)
            if timeout_count >= max_timeout_retries:
                log.error(
                    "review_agent_timeout_limit_reached",
                    ticket=ticket.ticket_key,
                    timeout_count=timeout_count,
                    max_timeout_retries=max_timeout_retries,
                    correlation_id=correlation_id,
                )
                self._jira.add_comment(
                    ticket.ticket_key,
                    f"AI Review Agent timed out {timeout_count + 1} times consecutively "
                    f"(limit: {max_timeout_retries}). Moving to Blocked — requires human "
                    "investigation. Consider increasing sdk.review_timeout_seconds in team config.",
                )
                self._jira.transition_ticket(ticket.ticket_key, needs_human_transition)
                ticket.status = TicketStatus.FAILED
                return

            log.warning(
                "review_agent_timed_out_will_retry",
                ticket=ticket.ticket_key,
                timeout_count=timeout_count + 1,
                max_timeout_retries=max_timeout_retries,
                correlation_id=correlation_id,
            )
            self._jira.add_comment(
                ticket.ticket_key,
                f"AI Review Agent timed out (attempt {timeout_count + 1}/{max_timeout_retries}). "
                "Will retry automatically on the next poll cycle. "
                "No action needed — the ticket remains in PR Pending Review.",
            )
            ticket.status = TicketStatus.COMPLETED
            ticket.touch()
            return

        approved = review_result.data.get("approved", False)

        if approved:
            log.info(
                "review_approved",
                ticket=ticket.ticket_key,
                cycle=cycle_count + 1,
                correlation_id=correlation_id,
            )
            self._jira.add_comment(
                ticket.ticket_key,
                f"AI Review Agent approved the PR after {cycle_count + 1} review cycle(s).",
            )
            if not skip_transitions:
                self._jira.transition_ticket(ticket.ticket_key, approved_transition)
            ticket.status = TicketStatus.COMPLETED
            ticket.touch()
            return

        summary = review_result.data.get("review_summary", "N/A")
        log.info(
            "review_needs_rework",
            ticket=ticket.ticket_key,
            cycle=cycle_count + 1,
            summary=summary[:200],
            correlation_id=correlation_id,
        )
        rework_msg = "" if skip_transitions else " Moving ticket back for dev rework."
        self._jira.add_comment(
            ticket.ticket_key,
            f"AI Review Agent (cycle {cycle_count + 1}/{max_review_cycles}): "
            f"Changes requested.{rework_msg}\n\n"
            f"Summary: {summary}",
        )
        if not skip_transitions:
            self._jira.transition_ticket(ticket.ticket_key, rework_transition)
        ticket.status = TicketStatus.COMPLETED
        ticket.touch()

    def _get_review_cycle_count(
        self, owner: str, repo: str, pr_number: int
    ) -> int:
        """Count review cycles by unique commit SHAs reviewed.

        Each real review cycle reviews a different commit.  Multiple reviews
        on the same commit (e.g. from retries or duplicates) count as one.
        """
        try:
            reviews = self._github.get_pull_request_reviews(
                owner, repo, pr_number
            )
            reviewed_commits = {
                r.get("commit_id")
                for r in reviews
                if self._review_signature in (r.get("body") or "")
                and r.get("commit_id")
            }
            return len(reviewed_commits)
        except Exception:
            return 0

    _STAGE_EXECUTION_MARKER = "raptor-ai-agent:stage_execution"

    def _build_stage_execution_comment(self, stage: str, team: str, correlation_id: str) -> str:
        body = json.dumps({"stage": stage, "team": team, "correlation_id": correlation_id})
        return f"{self._STAGE_EXECUTION_MARKER}\n{body}"

    def _count_dev_executions(self, ticket_key: str, team: str) -> int:
        """Count how many times the development stage has been executed on this ticket.

        Counts dedicated tracking comments posted by the orchestrator each time
        the development stage is about to run.
        """
        comments = self._jira.get_comments(ticket_key)
        count = 0
        for c in comments:
            body = c.get("body") or ""
            if not body.startswith(self._STAGE_EXECUTION_MARKER):
                continue
            try:
                data = json.loads(body.split("\n")[1])
                if data.get("stage") == "development" and data.get("team") == team:
                    count += 1
            except (ValueError, IndexError):
                log.warning('malformed execution marker', comment=c)
                pass
        return count

    def _count_timeout_retries(self, ticket_key: str) -> int:
        """Count consecutive timeout retry comments posted by the AI reviewer.

        get_comments returns newest-first. We walk from newest backwards and
        count contiguous 'timed out' comments, stopping at the first non-timeout
        AI comment so we only count the current streak (not historical ones).
        """
        try:
            comments = self._jira.get_comments(ticket_key)
            count = 0
            for c in comments:  # newest first
                body = (c.get("body") or "").lower()
                if "ai review agent timed out" in body:
                    count += 1
                elif "raptor ai" in body or "ai review agent" in body:
                    # First non-timeout AI comment breaks the streak.
                    break
            return count
        except Exception:
            return 0

    # ------------------------------------------------------------------
    # Jira polling (develop mode)
    # ------------------------------------------------------------------

    def _poll_jira(self) -> None:
        defaults = self._config.default

        # Get issues using the global query
        jira_cfg = defaults.get("jira", {})
        self.__poll_jira(jira_cfg)

        # Get team specific queries
        for team in self._config.teams:
            jira_cfg = team.get("jira", {})
            self.__poll_jira(jira_cfg, team=team["team"])

    def __poll_jira(self, jira_cfg: dict, team: str | None = None) -> None:
        label = jira_cfg.get("label_filter", "AI_ELIGIBLE")
        project = jira_cfg.get("project_filter", "O365")
        jql_template = jira_cfg.get("jql_query", "")
        team_field = jira_cfg.get("team_field", "customfield_17300")

        if not jql_template:
            return

        jql = jql_template.format(label=label, project=project)
        base_fields = (
            "summary,description,priority,status,labels,assignee,components,issuetype"
        )
        try:
            issues = self._jira.search_tickets(
                jql, fields=f"{base_fields},{team_field}"
            )
        except Exception as exc:
            log.error("jira_poll_failed", error=str(exc))
            return

        if not issues:
            log.info("no_develop_tickets_found", mode="develop")
            return

        for issue in issues:
            self._enqueue_issue(issue, team=team)

    def _enqueue_issue(self, issue: dict[str, Any], team: str | None = None) -> None:
        ticket_key = issue["key"]
        fields = issue.get("fields", {})

        priority_name = "Medium"
        if fields.get("priority"):
            priority_name = fields["priority"].get("name", "Medium")
        priority = PRIORITY_MAP.get(priority_name, 3)

        repo_info = self._resolve_repo(fields)
        if repo_info:
            log.info(
                "found_repo_label",
                ticket=ticket_key,
                repoName=repo_info["name"],
            )

        # If no team provided, try to auto-resolve
        if team is None:
            team = self._resolve_team(issue, repo_info)

        if team is None:
            log.warning(
                "ticket_skipped_no_team",
                ticket=ticket_key,
                hint="Add 'repo:<name>' label or set Team(s) field",
            )
            return

        ticket = TicketState(
            ticket_id=ticket_key,
            ticket_key=ticket_key,
            priority=priority,
            team=team,
            ticket_data=issue,
            repo_name=repo_info["name"] if repo_info else None,
            repo_url=repo_info["url"] if repo_info else None,
            default_branch=repo_info.get("default_branch", "main") if repo_info else None,
        )

        if self._queue.push(ticket):
            log.info(
                "ticket_queued",
                ticket=ticket_key,
                priority=priority_name,
                repo=repo_info["name"] if repo_info else None,
                team=repo_info["team"] if repo_info else None,
            )

    # ------------------------------------------------------------------
    # Team resolution
    # ------------------------------------------------------------------
    def _resolve_team(self, issue: dict, repo_info: dict | None) -> str | None:
        # To maintain backwards compat, use the repo: jira label
        # and orchestrator config first
        if repo_info is not None and repo_info.get("team"):
            return repo_info["team"]

        # Look up from Jira Team(s) custom field (case-insensitive)
        fields = issue.get("fields", {})
        jira_cfg = self._config.default.get("jira", {})
        team_field = jira_cfg.get("team_field", "customfield_17300")
        raw_teams = fields.get(team_field) or []
        configured_teams = {t.lower(): t for t in self._config.list_teams()}
        for entry in raw_teams:
            name = entry.get("value", "") if isinstance(entry, dict) else str(entry)
            matched = configured_teams.get(name.lower())
            if matched:
                log.info("team_resolved_via_custom_field", team=matched, field=team_field)
                return matched

        log.warning(
            "team_not_resolved",
            hint="Set the Team(s) field on the Jira ticket",
        )
        return None


    # ------------------------------------------------------------------
    # Repo resolution (label-based)
    # ------------------------------------------------------------------

    def _resolve_repo(self, fields: dict[str, Any]) -> dict[str, Any] | None:
        """Determine which repo a ticket belongs to.

        Resolution order:
        1. Jira label ``repo:<name>`` matching a configured repo
        2. Jira component matching a configured repo name
        3. None (skip ticket -- never guess)
        """
        labels = fields.get("labels", [])
        components = [c.get("name", "") for c in fields.get("components", [])]

        repo_label = None
        for lbl in labels:
            if isinstance(lbl, str) and lbl.startswith("repo:"):
                repo_label = lbl.split(":", 1)[1]
                break

        for team_name in self._config.list_teams():
            team_cfg = self._config.get_team_config(team_name)
            for repo in team_cfg.get("repos", []):
                if repo_label and repo["name"] == repo_label:
                    log.info("repo_resolved_via_label", repo=repo["name"], team=team_name)
                    return {**repo, "team": team_name}
                if repo["name"] in components:
                    log.info("repo_resolved_via_component", repo=repo["name"], team=team_name)
                    return {**repo, "team": team_name}

        log.warning(
            "repo_not_resolved",
            labels=labels,
            components=components,
            hint="Add a label like 'repo:go-raptor' to the Jira ticket",
        )
        return None

    def _build_feedback_from_pr(
        self, owner: str, repo: str, pr_number: int
    ) -> tuple[str, list[dict[str, Any]]]:
        """Read the latest AI review comments from the PR and format them
        as feedback for the developer agent.

        Returns (feedback_text, human_comments) so callers can reply to
        the human comments after the rework push.
        """
        log.info(
            "build_feedback_from_pr_start",
            owner=owner,
            repo=repo,
            pr_number=pr_number,
        )
        try:
            reviews = self._github.get_pull_request_reviews(
                owner, repo, pr_number
            )
            ai_reviews = [
                r
                for r in reviews
                if self._review_signature in (r.get("body") or "")
            ]

            latest_ai_review = ai_reviews[-1] if ai_reviews else None
            latest_ai_ts = latest_ai_review.get("submitted_at", "") if latest_ai_review else ""

            parts: list[str] = []

            if latest_ai_review:
                review_id = latest_ai_review.get("id")
                summary = latest_ai_review.get("body", "")

                inline_comments = self._github.get_review_comments(
                    owner, repo, pr_number, review_id
                )

                parts.append(
                    "## CODE REVIEW FEEDBACK -- ACTION REQUIRED\n"
                    "A code reviewer has found issues in your previous changes. "
                    "You MUST address every issue listed below.\n"
                )
                parts.append(f"REVIEWER SUMMARY:\n{summary}\n")

                if inline_comments:
                    parts.append("INLINE ISSUES (file:line -- issue):")
                    for c in inline_comments:
                        path = c.get("path", "unknown")
                        line = c.get("original_line") or c.get("line") or "?"
                        body = c.get("body", "")
                        parts.append(f"- {path}:{line} -- {body}")

            human_comments = self._get_human_pr_comments(
                owner, repo, pr_number, latest_ai_ts
            )
            if human_comments:
                parts.append(
                    "\n## HUMAN REVIEWER FEEDBACK -- HIGHEST PRIORITY\n"
                    "A human reviewer has left comments AFTER the AI review. "
                    "You MUST address these comments with the highest priority. "
                    "Human feedback overrides AI review feedback when they conflict.\n"
                )
                for hc in human_comments:
                    user = hc.get("user", {}).get("login", "unknown")
                    body = hc.get("body", "")
                    location = hc.get("_location")
                    if location:
                        parts.append(f"- @{user} on {location}: {body}")
                    else:
                        parts.append(f"- @{user}: {body}")

            if not parts:
                log.info(
                    "build_feedback_from_pr_empty",
                    pr_number=pr_number,
                    ai_reviews_count=len(ai_reviews),
                    human_comments_count=len(human_comments),
                )
                return "", human_comments

            parts.append(
                "\nYou MUST fix ALL the issues above -- both from the "
                "REVIEWER SUMMARY, INLINE ISSUES, and HUMAN REVIEWER FEEDBACK. "
                "This includes non-code tasks such as removing accidentally "
                "committed files (use `git rm <file>`), cleaning build artifacts, "
                "or updating .gitignore. Do not introduce new problems. "
                "Keep changes minimal."
            )
            feedback = "\n".join(parts)
            log.info(
                "build_feedback_from_pr_complete",
                pr_number=pr_number,
                ai_reviews_count=len(ai_reviews),
                human_comments_count=len(human_comments),
                feedback_chars=len(feedback),
            )
            return feedback, human_comments
        except Exception as exc:
            log.warning("build_feedback_from_pr_failed", error=str(exc))
            return "", []

    def _get_human_pr_comments(
        self, owner: str, repo: str, pr_number: int, after_timestamp: str,
    ) -> list[dict[str, Any]]:
        """Fetch human comments from conversation, inline reviews, and review bodies.

        Checks three GitHub sources:
        - Issue comments (conversation thread at the bottom of the PR)
        - Pull request review comments (inline comments on file diffs)
        - Review bodies (text submitted with Approve/Request Changes/Comment)

        Filters out comments that contain the AI review signature.
        """
        human_comments: list[dict[str, Any]] = []
        try:
            issue_comments = self._github.get_issue_comments(
                owner, repo, pr_number
            )
            for c in issue_comments:
                body = c.get("body", "")
                if self._review_signature in body:
                    continue
                created = c.get("created_at", "")
                if after_timestamp and created <= after_timestamp:
                    continue
                human_comments.append(c)
        except Exception as exc:
            log.warning("get_human_issue_comments_failed", error=str(exc))

        try:
            review_comments = self._github.get_all_review_comments(
                owner, repo, pr_number
            )
            for c in review_comments:
                body = c.get("body", "")
                if self._review_signature in body:
                    continue
                created = c.get("created_at", "")
                if after_timestamp and created <= after_timestamp:
                    continue
                c["_source"] = "inline"
                c["_location"] = f"{c.get('path', '?')}:{c.get('original_line') or c.get('line') or '?'}"
                human_comments.append(c)
        except Exception as exc:
            log.warning("get_human_review_comments_failed", error=str(exc))

        try:
            reviews = self._github.get_pull_request_reviews(
                owner, repo, pr_number
            )
            for r in reviews:
                body = (r.get("body") or "").strip()
                if not body or self._review_signature in body:
                    continue
                submitted = r.get("submitted_at", "")
                if after_timestamp and submitted <= after_timestamp:
                    continue
                human_comments.append({
                    "body": body,
                    "user": r.get("user", {}),
                    "created_at": submitted,
                    "_source": "review",
                })
        except Exception as exc:
            log.warning("get_human_review_bodies_failed", error=str(exc))

        if human_comments:
            log.info(
                "human_pr_comments_found",
                pr_number=pr_number,
                count=len(human_comments),
            )
        return human_comments

    def _post_dev_replies(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        analysis: str,
    ) -> None:
        """Reply to each inline comment from the latest AI review.

        Posts a short, context-aware reply so the PR conversation reads
        like a normal developer responding to review feedback.
        """
        try:
            reviews = self._github.get_pull_request_reviews(
                owner, repo, pr_number
            )
            ai_reviews = [
                r
                for r in reviews
                if self._review_signature in (r.get("body") or "")
            ]
            if not ai_reviews:
                return

            latest = ai_reviews[-1]
            review_id = latest.get("id")
            inline_comments = self._github.get_review_comments(
                owner, repo, pr_number, review_id
            )
            if not inline_comments:
                return

            for comment in inline_comments:
                comment_id = comment.get("id")
                if not comment_id:
                    continue

                reviewer_body = (comment.get("body") or "").strip()
                if not reviewer_body:
                    continue

                reply = self._generate_reply(reviewer_body, analysis)

                try:
                    self._github.reply_to_review_comment(
                        owner, repo, pr_number, comment_id, reply,
                    )
                except Exception as exc:
                    log.warning(
                        "dev_reply_failed",
                        comment_id=comment_id,
                        error=str(exc),
                    )

            log.info(
                "dev_replies_posted",
                pr_number=pr_number,
                review_id=review_id,
                count=len(inline_comments),
            )
        except Exception as exc:
            log.warning("post_dev_replies_failed", error=str(exc))

    _REPLY_SYSTEM_PROMPT = (
        "You are a developer replying to a code review comment on a pull request. "
        "Write a concise reply (1-3 sentences) explaining what you fixed or why "
        "no change was needed. Reference specific code or logic, not generic statements. "
        "Do NOT include greetings, apologies, or filler. Just state the fix."
    )

    def _generate_reply(self, reviewer_comment: str, analysis: str) -> str:
        """Use the LLM to produce a concise, context-aware reply."""
        if not self._llm:
            log.info("generate_reply_path", path="fallback", reason="no_llm_client")
            return "Fixed in the latest commit."

        analysis_trimmed = analysis[:2000] if analysis else "(no analysis)"
        user_prompt = (
            f"Reviewer comment:\n{reviewer_comment}\n\n"
            f"What I changed:\n{analysis_trimmed}\n\n"
            f"Write a 1-3 sentence reply as the developer."
        )
        try:
            reply = self._llm.generate(
                system_prompt=self._REPLY_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                temperature=0.0,
            )
            cleaned = reply.strip().strip('"')
            if len(cleaned) > 500:
                cleaned = cleaned[:497] + "..."
            log.info("generate_reply_path", path="llm")
            return cleaned
        except Exception as exc:
            log.warning("generate_reply_path", path="fallback", reason=str(exc))
            return "Fixed in the latest commit."

    def _reply_to_human_comments(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        human_comments: list[dict[str, Any]],
        analysis: str,
    ) -> None:
        """Reply to each human comment found during feedback collection.

        Inline review comments get threaded replies via reply_to_review_comment.
        Issue (conversation) comments get a quoted reply posted as a new comment.
        """
        replied = 0
        for comment in human_comments:
            comment_body = (comment.get("body") or "").strip()
            if not comment_body:
                continue

            reply_text = self._generate_reply(comment_body, analysis)

            try:
                if comment.get("_source") == "inline":
                    comment_id = comment.get("id")
                    if comment_id:
                        self._github.reply_to_review_comment(
                            owner, repo, pr_number, comment_id, reply_text,
                        )
                        replied += 1
                else:
                    user_login = comment.get("user", {}).get("login", "reviewer")
                    quoted = "\n".join(f"> {line}" for line in comment_body.splitlines())
                    body = f"{quoted}\n\n@{user_login} {reply_text}"
                    self._github.create_issue_comment(
                        owner, repo, pr_number, body,
                    )
                    replied += 1
            except Exception as exc:
                log.warning(
                    "human_comment_reply_failed",
                    comment_id=comment.get("id"),
                    source=comment.get("_source", "issue"),
                    error=str(exc),
                )

        if replied:
            log.info(
                "human_comment_replies_posted",
                pr_number=pr_number,
                count=replied,
            )

    # ------------------------------------------------------------------
    # Ticket processing
    # ------------------------------------------------------------------

    def _process_next(self) -> None:
        ticket = self._queue.pop()
        if not ticket:
            log.info("develop_queue_empty", mode="develop")
            return

        correlation_id = new_correlation_id()
        ticket.correlation_id = correlation_id
        ticket.status = TicketStatus.IN_PROGRESS
        ticket.touch()

        log.info(
            "processing_ticket",
            ticket=ticket.ticket_key,
            correlation_id=correlation_id,
            repo=ticket.repo_name,
            team=ticket.team,
        )

        max_dev_executions = self._config.default.get("agent", {}).get(
            "max_dev_stage_executions", 10
        )
        dev_exec_count = self._count_dev_executions(ticket.ticket_key, ticket.team)
        if dev_exec_count >= max_dev_executions:
            log.warning(
                "dev_stage_execution_limit_reached",
                ticket=ticket.ticket_key,
                count=dev_exec_count,
                max=max_dev_executions,
                correlation_id=correlation_id,
            )
            self._jira.add_comment(
                ticket.ticket_key,
                f"AI Developer Agent: development stage has been executed "
                f"{dev_exec_count} time(s) (limit: {max_dev_executions}). "
                f"Blocking ticket — requires human investigation.",
            )
            self._jira.transition_ticket(ticket.ticket_key, "Blocked")
            ticket.status = TicketStatus.FAILED
            ticket.touch()
            return

        team_cfg = self._config.get_team_config(ticket.team)

        in_progress_transition = team_cfg.get("jira", {}).get("transitions", {}).get("in_progress", "In Progress")
        if in_progress_transition:
            self._jira.transition_ticket(ticket.ticket_key, in_progress_transition)
        self._jira.add_comment(
            ticket.ticket_key,
            self._build_stage_execution_comment("development", ticket.team, correlation_id),
        )

        branch_prefix = self._config.default.get("agent", {}).get(
            "branch_prefix", "ai-agent"
        )
        branch_name = f"{branch_prefix}/{ticket.ticket_key}".replace(" ", "-")
        ticket.branch_name = branch_name

        # Check For existing pull request
        is_rework = False
        pr_info = self._extract_pr_info(ticket.ticket_key)

        if pr_info:
            pr_owner, pr_repo, pr_number = pr_info
            try:
                pr_data = self._github.get_pull_request(pr_owner, pr_repo, pr_number)
                if pr_data.get("state") != "open":
                    log.info(
                        "pr_closed_treating_as_fresh",
                        ticket=ticket.ticket_key,
                        pr_number=pr_number,
                        pr_state=pr_data.get("state"),
                        correlation_id=correlation_id,
                    )
                    pr_info = None
            except Exception as exc:
                log.warning(
                    "pr_state_check_failed",
                    ticket=ticket.ticket_key,
                    pr_number=pr_number,
                    error=str(exc),
                    correlation_id=correlation_id,
                )
                pr_info = None

        if pr_info:
            is_rework = True
            log.info(
                "rework_detected",
                ticket=ticket.ticket_key,
                pr_number=pr_info[2],
                branch=branch_name,
                correlation_id=correlation_id,
            )

        # Workspace setup
        # If workspace_path_source is cloned repo, 
        # - Clone the repo
        # - If PR exists, switch to branch
        # - If PR does not exist, create branch
        workspace_path_source = team_cfg.get("workspace_path_source", "cloned_repo")
        if workspace_path_source == "claude_project":
            workspace = team_cfg["claude_project_path"]
        else:
            workspace = str(
                Path(self._workspace_base) / correlation_id / ticket.repo_name
            )
            ticket.workspace_path = workspace

            try:
                self._github.clone_repo(
                    ticket.repo_url, workspace, ticket.default_branch
                )
                if pr_info:
                    self._github._run_git(
                        ["git", "fetch", "origin", branch_name], cwd=workspace
                    )
                    self._github._run_git(
                        ["git", "checkout", branch_name], cwd=workspace
                    )

                else:
                    self._github.create_branch(workspace, branch_name)
            except Exception as exc:
                log.error(
                    "workspace_setup_failed",
                    ticket=ticket.ticket_key,
                    error=str(exc),
                    correlation_id=correlation_id,
                )
                ticket.status = TicketStatus.FAILED
                ticket.record_error(f"Workspace setup failed: {exc}")
                return

        stage_data: dict[str, Any] = {}
        if is_rework and pr_info:
            pr_owner, pr_repo, pr_number = pr_info
            review_feedback, human_comments = self._build_feedback_from_pr(
                pr_owner, pr_repo, pr_number
            )
            if review_feedback:
                stage_data["review_feedback"] = review_feedback
                stage_data["pr_number"] = pr_number
                stage_data["pr_owner"] = pr_owner
                stage_data["pr_repo"] = pr_repo
            if human_comments:
                stage_data["human_comments"] = human_comments

        if not is_rework:
            epic_cfg = self._config.default.get("epic", {})
            epic_ctx = self._jira.get_epic_context(ticket.ticket_key, epic_config=epic_cfg)
            if epic_ctx:
                stage_data["epic_context"] = epic_ctx

        workspace_path_source = team_cfg.get("workspace_path_source", "cloned_repo")
        default_workflow = (
            ["development"] if workspace_path_source == "claude_project"
            else ["development", "testing", "pr_creation"]
        )
        workflow = team_cfg.get("workflow", default_workflow)
        if is_rework and workspace_path_source != "claude_project":
            workflow = ["development", "testing"]
        if workspace_path_source == "claude_project":
            workspace_path = team_cfg.get("claude_project_path", workspace)
        else:
            workspace_path = workspace

        ctx = StageContext(
            ticket_id=ticket.ticket_key,
            ticket_data=ticket.ticket_data,
            workspace_path=workspace_path,
            team_config=team_cfg,
            repo_url=ticket.repo_url,
            repo_name=ticket.repo_name,
            default_branch=ticket.default_branch,
            branch_name=branch_name,
            correlation_id=correlation_id,
            stage_data=stage_data,
        )

        max_dev_test_cycles = self._config.default.get("agent", {}).get(
            "max_dev_test_cycles", 5
        )
        dev_test_cycle = 0

        idx = 0
        while idx < len(workflow):
            stage_name = workflow[idx]
            ticket.current_stage = stage_name
            ticket.current_stage_index = idx
            ticket.status = TicketStatus.STAGE_RUNNING
            ticket.touch()

            log.info(
                "stage_start",
                ticket=ticket.ticket_key,
                stage=stage_name,
                index=idx,
                correlation_id=correlation_id,
            )

            result = self._run_stage_with_retry(stage_name, ctx, ticket)

            if not result.success:
                if (
                    stage_name == "testing"
                    and dev_test_cycle < max_dev_test_cycles
                    and "development" in workflow
                ):
                    dev_test_cycle += 1
                    test_output = result.data.get("test_output", result.error)
                    log.info(
                        "dev_test_feedback_loop",
                        ticket=ticket.ticket_key,
                        cycle=dev_test_cycle,
                        max_cycles=max_dev_test_cycles,
                        correlation_id=correlation_id,
                    )
                    ctx.stage_data["test_failure_feedback"] = (
                        f"Your previous code changes caused test failures "
                        f"(attempt {dev_test_cycle}/{max_dev_test_cycles}).\n\n"
                        f"TEST OUTPUT:\n{test_output}\n\n"
                        f"IMPORTANT: Do NOT revert your fix just to make tests pass. "
                        f"Your job is to fix the BUG described in the Jira ticket. "
                        f"If the existing tests assert OLD (buggy) behavior, you MUST "
                        f"update the test expectations to match the NEW correct behavior. "
                        f"For example, if a test expects an error but your fix correctly "
                        f"returns nil, change the test to expect nil -- do not revert "
                        f"your fix to return an error again.\n\n"
                        f"Steps:\n"
                        f"1. Read the failing test file\n"
                        f"2. Understand what the test asserts vs what your fix does\n"
                        f"3. Update the test expectations to match the correct behavior\n"
                        f"4. If your original fix was wrong, fix the code AND the tests"
                    )
                    idx = workflow.index("development")
                    continue

                ticket.status = TicketStatus.FAILED
                ticket.record_error(
                    f"Stage '{stage_name}' failed: {result.error}"
                )
                log.error(
                    "workflow_aborted",
                    ticket=ticket.ticket_key,
                    failed_stage=stage_name,
                    error=result.error,
                    correlation_id=correlation_id,
                )
                error_summary = (result.error or "")[:300]
                self._jira.add_comment(
                    ticket.ticket_key,
                    f"AI Developer Agent: stage '{stage_name}' failed after retries.\n\n"
                    f"{{noformat}}{error_summary}{{noformat}}\n\n"
                    f"Moving to Blocked -- requires human investigation.",
                )
                self._jira.transition_ticket(ticket.ticket_key, "Blocked")
                return

            if stage_name == "development" and "analysis" not in ctx.stage_data:
                ctx.stage_data.update(result.data)
            elif stage_name == "development":
                prev_files = set(ctx.stage_data.get("files_changed", []))
                new_files = set(result.data.get("files_changed", []))
                ctx.stage_data["files_changed"] = sorted(prev_files | new_files)
            else:
                ctx.stage_data.update(result.data)
            ticket.stage_outputs[stage_name] = result.data
            ticket.touch()

            log.info(
                "stage_complete",
                ticket=ticket.ticket_key,
                stage=stage_name,
                correlation_id=correlation_id,
            )
            idx += 1

        if is_rework:
            commit_msg = ctx.stage_data.get(
                "commit_message", f"fix: address review feedback for {ticket.ticket_key}"
            )
            rework_pushed = False
            try:
                self._github.commit_and_push(
                    workspace, branch_name, commit_msg,
                    files_changed=ctx.stage_data.get("files_changed"),
                    ticket_id=ticket.ticket_key,
                )
                rework_pushed = True
            except Exception as exc:
                log.error(
                    "rework_push_failed",
                    ticket=ticket.ticket_key,
                    error=str(exc),
                    correlation_id=correlation_id,
                )

            if rework_pushed and pr_info:
                pr_owner, pr_repo, pr_number = pr_info
                dev_analysis = ctx.stage_data.get("analysis", "")
                self._post_dev_replies(
                    pr_owner, pr_repo, pr_number, dev_analysis,
                )
                human_comments = ctx.stage_data.get("human_comments", [])
                if human_comments:
                    self._reply_to_human_comments(
                        pr_owner, pr_repo, pr_number,
                        human_comments, dev_analysis,
                    )

            if rework_pushed:
                pr_review_transition = self._config.default.get(
                    "jira", {}
                ).get("transitions", {}).get("pr_pending_review", "PR Pending Review")
                self._jira.add_comment(
                    ticket.ticket_key,
                    "AI Developer Agent: addressed review feedback and pushed changes. "
                    "Moving back to PR Pending Review.",
                )
                self._jira.transition_ticket(ticket.ticket_key, pr_review_transition)
            else:
                blocked_transition = self._config.default.get(
                    "jira", {}
                ).get("transitions", {}).get("blocked", "Blocked")
                self._jira.add_comment(
                    ticket.ticket_key,
                    "AI Developer Agent: rework completed but push to remote failed. "
                    "Blocking ticket for manual intervention.",
                )
                self._jira.transition_ticket(ticket.ticket_key, blocked_transition)
                ticket.status = TicketStatus.FAILED

        ticket.status = TicketStatus.COMPLETED
        ticket.touch()
        log.info(
            "ticket_completed",
            ticket=ticket.ticket_key,
            correlation_id=correlation_id,
            pr_url=ctx.stage_data.get("pr_url"),
            is_rework=is_rework,
        )

    def _run_stage_with_retry(
        self,
        stage_name: str,
        ctx: StageContext,
        ticket: TicketState,
    ) -> StageResult:
        stage = self._registry.get(stage_name)
        attempts = 0

        while True:
            result = stage.execute(ctx)
            if result.success:
                return result

            attempts += 1
            ticket.retry_count += 1
            ticket.record_error(
                f"Stage '{stage_name}' attempt {attempts} failed: {result.error}"
            )

            if not result.retry or attempts >= self._max_retries:
                return result

            log.info(
                "stage_retry",
                ticket=ticket.ticket_key,
                stage=stage_name,
                attempt=attempts + 1,
                correlation_id=ticket.correlation_id,
            )
