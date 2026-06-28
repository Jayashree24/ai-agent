from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import requests

from src.tracing.logger import get_logger

log = get_logger(component="github_client")


class GitHubClient:
    """GitHub Enterprise REST API client for repo operations and PRs."""

    def __init__(self, base_url: str, token: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github.v3+json",
            }
        )

    def clone_repo(
        self, repo_url: str, dest_path: str, branch: str = "main"
    ) -> str:
        clone_url = self._inject_token(repo_url)
        dest = Path(dest_path)
        if dest.exists():
            log.info("repo_already_cloned", path=dest_path)
            self._run_git(["git", "fetch", "--all"], cwd=dest_path)
            self._run_git(["git", "checkout", branch], cwd=dest_path)
            self._run_git(["git", "pull", "origin", branch], cwd=dest_path)
            return dest_path

        self._run_git(
            ["git", "clone", "--branch", branch, clone_url, dest_path]
        )
        log.info("repo_cloned", url=repo_url, path=dest_path)
        return dest_path

    def create_branch(self, repo_path: str, branch_name: str) -> None:
        self._run_git(
            ["git", "checkout", "-b", branch_name], cwd=repo_path
        )
        log.info("branch_created", branch=branch_name)

    def commit_and_push(
        self,
        repo_path: str,
        branch_name: str,
        commit_msg: str,
        files_changed: list[str] | None = None,
        ticket_id: str | None = None,
    ) -> None:
        if files_changed:
            for fpath in files_changed:
                self._run_git(["git", "add", "--", fpath], cwd=repo_path)
            log.info("selective_staging", files_staged=len(files_changed))
        else:
            log.warning(
                "staging_all_files",
                reason="no files_changed list provided, falling back to git add -A",
            )
            self._run_git(["git", "add", "-A"], cwd=repo_path)

        status = self._run_git(
            ["git", "status", "--porcelain"], cwd=repo_path
        )
        if not status.strip():
            try:
                unpushed = self._run_git(
                    ["git", "log", "--oneline", f"origin/{branch_name}..HEAD"],
                    cwd=repo_path,
                )
            except Exception:
                unpushed = "new-branch"
            if unpushed.strip():
                log.info(
                    "agent_committed_directly",
                    path=repo_path,
                    unpushed_commits=len(unpushed.strip().splitlines()),
                )
            else:
                log.info("nothing_to_commit_or_push", path=repo_path)
                return
        else:
            self._run_git(
                ["git", "commit", "-m", commit_msg], cwd=repo_path
            )

        rewrote_history = False
        if ticket_id:
            rewrote_history = self._squash_with_ticket_id(
                repo_path, ticket_id, branch_name,
            )

        push_cmd = ["git", "push", "-u", "origin", branch_name]
        if rewrote_history:
            push_cmd.insert(2, "--force-with-lease")
        self._run_git(push_cmd, cwd=repo_path)
        log.info(
            "changes_pushed",
            branch=branch_name,
            history_rewritten=rewrote_history,
            force_with_lease=rewrote_history,
        )

    def create_pull_request(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str,
        head: str,
        base: str = "main",
        draft: bool = False,
    ) -> dict[str, Any]:
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls"
        payload = {"title": title, "body": body, "head": head, "base": base, "draft": draft}
        resp = self._session.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        pr = resp.json()
        log.info(
            "pr_created",
            pr_number=pr["number"],
            pr_url=pr["html_url"],
            draft=draft,
        )
        return pr

    # ------------------------------------------------------------------
    # PR read operations (used by review mode)
    # ------------------------------------------------------------------

    def get_pull_request(
        self, owner: str, repo: str, pr_number: int
    ) -> dict[str, Any]:
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls/{pr_number}"
        resp = self._session.get(url, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_pull_request_diff(
        self, owner: str, repo: str, pr_number: int
    ) -> str:
        """Fetch the raw unified diff for a PR."""
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls/{pr_number}"
        resp = self._session.get(
            url,
            headers={"Accept": "application/vnd.github.v3.diff"},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.text

    def get_pull_request_files(
        self, owner: str, repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        """List files changed in a PR with patch and stats."""
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls/{pr_number}/files"
        resp = self._session.get(url, params={"per_page": 100}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def create_pull_request_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
        event: str = "COMMENT",
        comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Post a review on a PR.

        ``event`` should be COMMENT (no approve/reject).
        ``comments`` is a list of {path, position, body} for inline comments.
        ``position`` is the line offset within the diff hunk (not the file line).
        """
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
        payload: dict[str, Any] = {"body": body, "event": event}
        if comments:
            payload["comments"] = comments
        resp = self._session.post(url, json=payload, timeout=30)
        if resp.status_code >= 400:
            log.error(
                "pr_review_api_error",
                pr_number=pr_number,
                status=resp.status_code,
                response_body=resp.text[:500],
                payload_comments_count=len(comments) if comments else 0,
            )
            resp.raise_for_status()
        review = resp.json()
        log.info(
            "pr_review_posted",
            pr_number=pr_number,
            review_id=review.get("id"),
            review_event=event,
            inline_comments=len(comments) if comments else 0,
        )
        return review

    def get_pull_request_reviews(
        self, owner: str, repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
        resp = self._session.get(url, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def reply_to_review_comment(
        self, owner: str, repo: str, pr_number: int,
        comment_id: int, body: str,
    ) -> dict[str, Any]:
        """Post a reply to an existing pull request review comment."""
        url = (
            f"{self._base_url}/repos/{owner}/{repo}"
            f"/pulls/{pr_number}/comments/{comment_id}/replies"
        )
        resp = self._session.post(url, json={"body": body}, timeout=15)
        resp.raise_for_status()
        reply = resp.json()
        log.info(
            "pr_comment_reply_posted",
            pr_number=pr_number,
            parent_comment_id=comment_id,
            reply_id=reply.get("id"),
        )
        return reply

    def get_review_comments(
        self, owner: str, repo: str, pr_number: int, review_id: int,
    ) -> list[dict[str, Any]]:
        """Fetch inline comments belonging to a specific review."""
        url = (
            f"{self._base_url}/repos/{owner}/{repo}"
            f"/pulls/{pr_number}/reviews/{review_id}/comments"
        )
        resp = self._session.get(url, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_all_review_comments(
        self, owner: str, repo: str, pr_number: int,
    ) -> list[dict[str, Any]]:
        """Fetch all inline review comments on a PR (across all reviews)."""
        url = f"{self._base_url}/repos/{owner}/{repo}/pulls/{pr_number}/comments"
        resp = self._session.get(url, params={"per_page": 100}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def create_issue_comment(
        self, owner: str, repo: str, pr_number: int, body: str,
    ) -> dict[str, Any]:
        """Post a conversation-style comment on a PR."""
        url = f"{self._base_url}/repos/{owner}/{repo}/issues/{pr_number}/comments"
        resp = self._session.post(url, json={"body": body}, timeout=15)
        resp.raise_for_status()
        comment = resp.json()
        log.info(
            "issue_comment_posted",
            pr_number=pr_number,
            comment_id=comment.get("id"),
        )
        return comment

    def get_issue_comments(
        self, owner: str, repo: str, pr_number: int,
    ) -> list[dict[str, Any]]:
        """Fetch regular (non-review) comments on a PR.

        These are conversation-style comments, not inline review comments.
        GitHub treats PRs as issues, so the endpoint is /issues/{number}/comments.
        """
        url = f"{self._base_url}/repos/{owner}/{repo}/issues/{pr_number}/comments"
        resp = self._session.get(url, params={"per_page": 100}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _squash_with_ticket_id(
        self, repo_path: str, ticket_id: str, branch_name: str,
    ) -> bool:
        """Ensure new commits on this branch carry the ticket ID, preserving
        previously-pushed history.

        The GitHub pre-receive hook (jira-mandatory-block) validates every
        commit in the push range, so each pushed commit must include the
        ticket ID. The Agent SDK may create multiple commits during a
        development run.

        Scope is bounded to commits made in this run:
          - If the branch already exists on origin, scope is
            ``origin/<branch>..HEAD``. Previously-pushed commits are NEVER
            touched, so rework rounds appear as separate commits on the PR.
          - Otherwise (first push), scope falls back to
            ``merge-base(main)..HEAD`` (POC behaviour for new branches).

        Behaviour within scope:
          - 0 new commits: nothing to do.
          - 1 new commit already containing the ticket ID: nothing to do.
          - 1 new commit missing the prefix: amend just that commit.
          - >1 new commits: squash them into one prefixed with the ticket ID.

        Returns:
            True if any local history was rewritten (caller should push with
            --force-with-lease as a defensive guard).
        """
        is_first_push = False
        since_ref: str | None = None
        try:
            self._run_git(
                ["git", "rev-parse", "--verify", f"origin/{branch_name}"],
                cwd=repo_path,
            )
            since_ref = f"origin/{branch_name}"
        except RuntimeError:
            is_first_push = True
            for base_ref in ("origin/main", "origin/master"):
                try:
                    since_ref = self._run_git(
                        ["git", "merge-base", base_ref, "HEAD"], cwd=repo_path,
                    ).strip()
                    break
                except RuntimeError:
                    continue
            if not since_ref:
                log.warning(
                    "squash_skip_no_base",
                    reason="could not determine merge-base with origin/main or origin/master",
                )
                return False

        new_commits = self._run_git(
            ["git", "log", "--oneline", f"{since_ref}..HEAD"], cwd=repo_path,
        ).strip()
        if not new_commits:
            return False
        new_commit_count = len(new_commits.splitlines())

        last_subject = self._run_git(
            ["git", "log", "-1", "--format=%s"], cwd=repo_path,
        ).strip()
        has_prefix = ticket_id.upper() in last_subject.upper()

        if new_commit_count == 1:
            if has_prefix:
                return False
            self._run_git(
                ["git", "commit", "--amend", "-m", f"[{ticket_id}]: {last_subject}"],
                cwd=repo_path,
            )
            log.info(
                "commit_prefixed_with_ticket_id",
                ticket=ticket_id,
                mode="amend",
                first_push=is_first_push,
            )
            return True

        squash_msg = (
            last_subject if has_prefix else f"[{ticket_id}]: {last_subject}"
        )
        self._run_git(["git", "reset", "--soft", since_ref], cwd=repo_path)
        self._run_git(["git", "commit", "-m", squash_msg], cwd=repo_path)
        log.info(
            "commits_squashed_with_ticket_id",
            ticket=ticket_id,
            original_commit_count=new_commit_count,
            first_push=is_first_push,
        )
        return True

    def _inject_token(self, repo_url: str) -> str:
        """Insert token into HTTPS URL for authenticated clone."""
        if repo_url.startswith("https://"):
            return repo_url.replace("https://", f"https://{self._token}@", 1)
        return repo_url

    @staticmethod
    def _run_git(cmd: list[str], cwd: str | None = None) -> str:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            log.error(
                "git_command_failed",
                cmd=" ".join(cmd),
                stderr=result.stderr.strip(),
            )
            raise RuntimeError(
                f"Git command failed: {' '.join(cmd)}\n{result.stderr}"
            )
        return result.stdout
