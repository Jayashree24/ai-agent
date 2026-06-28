from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from src.clients.github_client import GitHubClient
from src.clients.jira_client import JiraClient
from src.stages.base import BaseStage, StageContext, StageResult
from src.tracing.logger import get_logger

if TYPE_CHECKING:
    from src.clients.llm_client import LLMClient

log = get_logger(component="pr_creation_stage")


def _build_jira_link(ticket_id: str) -> str:
    jira_base = os.environ.get("JIRA_BASE_URL", "").rstrip("/")
    if jira_base:
        return f"[{ticket_id}]({jira_base}/browse/{ticket_id})"
    return ticket_id


class PRCreationStage(BaseStage):
    """Commits changes, pushes the branch, creates a GitHub PR, and
    updates the Jira ticket with the PR link."""

    def __init__(
        self, github: GitHubClient, jira: JiraClient, llm: LLMClient | None = None
    ) -> None:
        self._github = github
        self._jira = jira
        self._llm = llm

    @property
    def name(self) -> str:
        return "pr_creation"

    def execute(self, ctx: StageContext) -> StageResult:
        log.info(
            "pr_creation_start",
            ticket=ctx.ticket_id,
            branch=ctx.branch_name,
            correlation_id=ctx.correlation_id,
        )

        try:
            commit_msg = ctx.stage_data.get(
                "commit_message", f"fix: {ctx.ticket_id}"
            )
            analysis = ctx.stage_data.get("analysis", "")
            files_changed = ctx.stage_data.get("files_changed", [])

            self._github.commit_and_push(
                ctx.workspace_path, ctx.branch_name, commit_msg,
                files_changed=files_changed,
                ticket_id=ctx.ticket_id,
            )

            owner, repo = self._parse_repo_url(ctx.repo_url)
            pr_body = self._build_pr_body(ctx, analysis, files_changed)

            ticket_summary = ctx.ticket_data.get("fields", {}).get("summary", "")
            pr_title = self._build_pr_title(ctx.ticket_id, ticket_summary)

            draft = ctx.team_config.get("draft_pr", True)
            pr = self._github.create_pull_request(
                owner=owner,
                repo=repo,
                title=pr_title,
                body=pr_body,
                head=ctx.branch_name,
                base=ctx.default_branch,
                draft=draft,
            )

            pr_url = pr.get("html_url", "")
            self._jira.add_comment(
                ctx.ticket_id,
                f"AI Developer Agent created PR: {pr_url}",
            )

            transition_name = ctx.team_config.get(
                "pr_transition", "PR Pending Review"
            )
            if not self._jira.transition_ticket(ctx.ticket_id, transition_name):
                log.warning(
                    "jira_transition_after_pr_failed",
                    ticket=ctx.ticket_id,
                    transition=transition_name,
                    correlation_id=ctx.correlation_id,
                )

            log.info(
                "pr_creation_complete",
                ticket=ctx.ticket_id,
                pr_url=pr_url,
                pr_number=pr.get("number"),
                draft=draft,
                correlation_id=ctx.correlation_id,
            )

            return StageResult(
                success=True,
                data={
                    "pr_url": pr_url,
                    "pr_number": pr.get("number"),
                },
            )

        except Exception as exc:
            log.error(
                "pr_creation_failed",
                ticket=ctx.ticket_id,
                error=str(exc),
                correlation_id=ctx.correlation_id,
            )
            return StageResult(success=False, error=str(exc), retry=False)

    _SHORTEN_TITLE_SYSTEM = (
        "Shorten a PR title to fit within 120 characters while preserving "
        "the most important technical information. Keep the [TICKET-ID] prefix. "
        "Return ONLY the shortened title, nothing else."
    )

    def _build_pr_title(self, ticket_id: str, ticket_summary: str) -> str:
        """Build a PR title from Jira ticket data, using the LLM to
        shorten intelligently if it exceeds 120 chars."""
        label = ticket_summary if ticket_summary else f"fix: {ticket_id}"
        title = f"[{ticket_id}] {label}"
        if len(title) <= 120:
            return title

        if not self._llm:
            log.info("build_pr_title_path", path="fallback", reason="no_llm_client")
            return title[:117] + "..."

        try:
            result = self._llm.generate(
                system_prompt=self._SHORTEN_TITLE_SYSTEM,
                user_prompt=f"Shorten to ≤120 chars:\n{title}",
                temperature=0.0,
            )
            shortened = result.strip().strip('"')
            if shortened and len(shortened) <= 120:
                log.info("build_pr_title_path", path="llm")
                return shortened
        except Exception as exc:
            log.warning("build_pr_title_path", path="fallback", reason=str(exc))

        return title[:117] + "..."

    @staticmethod
    def _parse_repo_url(url: str) -> tuple[str, str]:
        """Extract owner/repo from a GitHub URL."""
        m = re.search(r"github[^/]*\.com[/:]([^/]+)/([^/.]+)", url)
        if not m:
            raise ValueError(f"Cannot parse owner/repo from URL: {url}")
        return m.group(1), m.group(2)

    def _build_pr_body(
        self,
        ctx: StageContext,
        analysis: str,
        files_changed: list[str],
    ) -> str:
        template = self._fetch_pr_template(ctx)
        if template:
            return self._fill_template(template, ctx, analysis, files_changed)
        return self._default_pr_body(ctx, analysis, files_changed)

    def _fetch_pr_template(self, ctx: StageContext) -> str | None:
        """Try to read the repo's pull_request_template.md from the workspace."""
        from pathlib import Path

        for candidate in [
            "pull_request_template.md",
            ".github/pull_request_template.md",
            "PULL_REQUEST_TEMPLATE.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
        ]:
            fpath = Path(ctx.workspace_path) / candidate
            if fpath.is_file():
                log.info("pr_template_found", path=candidate)
                return fpath.read_text()
        log.info("pr_template_not_found_using_default")
        return None

    _PARSE_SECTIONS_SYSTEM = (
        "Extract the 'Problem' and 'Expected Behavior' sections from a Jira ticket description. "
        "The description may use Jira wiki markup (h3. headings, {{code}}, {noformat}) or "
        "markdown (### headings, `code`). Section names may vary (e.g. 'Root Cause', "
        "'Issue', 'What We Expected', 'Desired Outcome').\n\n"
        "Return ONLY a JSON object with two keys:\n"
        '  {"problem": "...", "expected": "..."}\n\n'
        "Rules:\n"
        "- Keep the content concise but complete (max ~500 chars each).\n"
        "- Convert Jira wiki markup to clean GitHub markdown.\n"
        "- Preserve numbered lists and bullet points.\n"
        "- If a section is not found, use an empty string.\n"
        "- Do NOT add any text outside the JSON object."
    )

    def _parse_ticket_sections(self, description: str) -> tuple[str, str]:
        """Extract Problem and Expected Behavior from a Jira ticket description.

        Uses the LLM when available; falls back to regex for robustness.
        """
        if not description or not description.strip():
            return "", ""

        if self._llm:
            try:
                import json as _json

                trimmed = description[:3000]
                raw = self._llm.generate(
                    system_prompt=self._PARSE_SECTIONS_SYSTEM,
                    user_prompt=trimmed,
                    temperature=0.0,
                )
                text = raw.strip()
                if text.startswith("```"):
                    text = re.sub(r"^```(?:json)?\s*\n?", "", text)
                    text = re.sub(r"\n?```\s*$", "", text)
                data = _json.loads(text)
                problem = (data.get("problem") or "").strip()
                expected = (data.get("expected") or "").strip()
                if problem or expected:
                    log.info("parse_ticket_sections_path", path="llm")
                    return problem, expected
            except Exception as exc:
                log.warning("parse_ticket_sections_path", path="fallback", reason=str(exc))
        else:
            log.info("parse_ticket_sections_path", path="fallback", reason="no_llm_client")

        return self._parse_ticket_sections_fallback(description)

    @staticmethod
    def _parse_ticket_sections_fallback(description: str) -> tuple[str, str]:
        """Regex-based extraction when the LLM is unavailable."""
        section_re = re.compile(
            r"(?:^h3\.\s*|^###\s*)(Problem|Expected\s*Behavior)",
            re.IGNORECASE | re.MULTILINE,
        )
        next_section_re = re.compile(
            r"(?:^h3\.\s|^###\s|^h[1-4]\.\s)", re.MULTILINE,
        )
        jira_macro_re = re.compile(
            r"\{(?:noformat|code)[^}]*\}.*?\{(?:noformat|code)\}", re.DOTALL,
        )

        def _extract(heading: str) -> str:
            for m in section_re.finditer(description):
                if m.group(1).lower().startswith(heading):
                    body_start = m.end()
                    nxt = next_section_re.search(description, body_start)
                    body = description[body_start: nxt.start() if nxt else len(description)]
                    body = jira_macro_re.sub("", body)
                    body = re.sub(r"\{\{([^}]+)\}\}", r"`\1`", body)
                    body = body.replace("\\{", "{").replace("\\}", "}")
                    body = body.replace("\\`", "`")
                    lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip()]
                    if not lines:
                        return ""
                    formatted: list[str] = []
                    for ln in lines:
                        if re.match(r"^\d+\.\s", ln) or ln.startswith("- "):
                            formatted.append(ln)
                        elif ln.startswith("* "):
                            formatted.append("- " + ln[2:])
                        else:
                            formatted.append(ln)
                    text = "\n".join(formatted)
                    if len(text) > 600:
                        text = text[:597] + "..."
                    return text
            return ""

        return _extract("problem"), _extract("expected")

    _CLEAN_ANALYSIS_SYSTEM = (
        "You rewrite a developer's raw code-change analysis into a clean PR description section. "
        "Rules:\n"
        "- REMOVE all meta-commentary: 'All tests pass', 'Here is a summary', 'I have fixed', "
        "'All done', 'The fix is complete', 'Let me explain', or similar chatter.\n"
        "- KEEP only substantive technical content: what was changed, why, and how.\n"
        "- Format as clean GitHub-flavored markdown. Use **bold** for file paths (not headings).\n"
        "- Preserve code snippets, tables, and bullet lists.\n"
        "- Do NOT add any new content, opinions, or commentary of your own.\n"
        "- Do NOT wrap the output in a code fence or add a preamble.\n"
        "- If the input is empty or entirely chatter, return a single line: '(No analysis provided)'"
    )

    def _clean_analysis(self, raw: str) -> str:
        """Use the LLM to clean Claude Code's raw analysis for the PR body.

        Falls back to basic stripping if no LLM client is available.
        """
        text = raw.strip()
        if not text:
            return ""

        if not self._llm:
            log.info("clean_analysis_path", path="fallback", reason="no_llm_client")
            return self._clean_analysis_fallback(text)

        try:
            trimmed = text[:4000] if len(text) > 4000 else text
            result = self._llm.generate(
                system_prompt=self._CLEAN_ANALYSIS_SYSTEM,
                user_prompt=trimmed,
                temperature=0.0,
            )
            cleaned = result.strip()
            if not cleaned or cleaned == "(No analysis provided)":
                log.info("clean_analysis_path", path="fallback", reason="llm_returned_empty")
                return self._clean_analysis_fallback(text)
            log.info("clean_analysis_path", path="llm")
            return cleaned
        except Exception as exc:
            log.warning("clean_analysis_path", path="fallback", reason=str(exc))
            return self._clean_analysis_fallback(text)

    @staticmethod
    def _clean_analysis_fallback(raw: str) -> str:
        """Basic regex cleanup when the LLM is unavailable."""
        text = raw.strip()
        while text.startswith("---"):
            text = text[3:].strip()
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text

    _FILL_TEMPLATE_SYSTEM = (
        "You fill in a Pull Request template using the provided context.\n"
        "Rules:\n"
        "- Replace ALL placeholder text and HTML comments (<!-- ... -->) with real content.\n"
        "- Keep the template's exact heading structure and formatting.\n"
        "- For summary/description sections: describe what changed and why, using the analysis.\n"
        "- For Jira ticket sections: insert the provided Jira link.\n"
        "- For checklist items: check items that the AI agent completed (tests passed), "
        "leave others unchecked.\n"
        "- For QA/testing sections: mention running the test suite.\n"
        "- For screenshot sections: write 'N/A - code-only change'.\n"
        "- Append a footer: '---\\n*Created by Raptor AI Agent (correlation: {correlation_id})*'\n"
        "- Return ONLY the filled template, no preamble or explanation."
    )

    def _fill_template(
        self,
        template: str,
        ctx: StageContext,
        analysis: str,
        files_changed: list[str],
    ) -> str:
        files_list = "\n".join(f"- `{f}`" for f in files_changed[:30]) or "- (none)"
        if len(files_changed) > 30:
            files_list += f"\n- ... and {len(files_changed) - 30} more files"
        tests_passed = ctx.stage_data.get("tests_passed", "N/A")
        jira_link = _build_jira_link(ctx.ticket_id)
        clean_analysis = self._clean_analysis(analysis)

        ticket_summary = ctx.ticket_data.get("fields", {}).get("summary", "")

        context = (
            f"Ticket: {ctx.ticket_id}\n"
            f"Summary: {ticket_summary}\n"
            f"Jira link: {jira_link}\n"
            f"Tests passed: {tests_passed}\n"
            f"Files changed ({len(files_changed)}):\n{files_list}\n\n"
            f"Analysis:\n{clean_analysis[:2000]}\n\n"
            f"--- TEMPLATE TO FILL ---\n{template}"
        )

        if self._llm:
            try:
                system = self._FILL_TEMPLATE_SYSTEM.replace(
                    "{correlation_id}", ctx.correlation_id
                )
                result = self._llm.generate(
                    system_prompt=system,
                    user_prompt=context,
                    temperature=0.0,
                )
                filled = result.strip()
                if filled and len(filled) > 50:
                    log.info("fill_template_path", path="llm")
                    return filled
            except Exception as exc:
                log.warning("fill_template_path", path="fallback", reason=str(exc))

        log.info("fill_template_path", path="fallback")
        return self._default_pr_body(ctx, analysis, files_changed)

    @staticmethod
    def _default_pr_body(
        ctx: StageContext,
        analysis: str,
        files_changed: list[str],
    ) -> str:
        files_list = "\n".join(f"- `{f}`" for f in files_changed) or "- (none)"
        return (
            f"## Description\n{analysis}\n\n"
            f"## Jira Link\n{_build_jira_link(ctx.ticket_id)}\n\n"
            f"## Files Changed\n{files_list}\n\n"
            f"## Test Results\n"
            f"Tests passed: {ctx.stage_data.get('tests_passed', 'N/A')}\n\n"
            f"---\n*Created by Raptor AI Agent (correlation: {ctx.correlation_id})*"
        )
