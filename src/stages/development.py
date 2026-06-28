from __future__ import annotations

import asyncio
import json
import os
import subprocess
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, query

from src.agents.loader import load_agent_definition
from src.clients.llm_client import LLMClient
from src.stages.base import BaseStage, StageContext, StageResult
from src.tracing.logger import get_logger

log = get_logger(component="development_stage")


class DevelopmentStage(BaseStage):
    """Development stage -- uses Claude Agent SDK to autonomously explore
    the codebase, read/edit files, run commands, and produce a fix."""

    def __init__(self, llm: LLMClient, utility_llm: LLMClient | None = None) -> None:
        self._llm = llm
        self._utility_llm = utility_llm or llm

    @property
    def name(self) -> str:
        return "development"

    def execute(self, ctx: StageContext) -> StageResult:
        log.info(
            "development_start",
            ticket=ctx.ticket_id,
            repo=ctx.repo_name,
            engine="agent-sdk",
            correlation_id=ctx.correlation_id,
        )

        try:
            return asyncio.run(self._run_agent_sdk(ctx))
        except Exception as exc:
            log.error(
                "development_failed",
                ticket=ctx.ticket_id,
                error=str(exc),
                correlation_id=ctx.correlation_id,
            )
            return StageResult(success=False, error=str(exc), retry=True)

    # ------------------------------------------------------------------
    # Agent SDK engine
    # ------------------------------------------------------------------

    async def _run_agent_sdk(self, ctx: StageContext) -> StageResult:
        """Use Claude Agent SDK to fix the ticket.

        The SDK gives Claude Read/Edit/Bash tools to autonomously explore
        the repo, understand the codebase, make edits, and verify changes.
        """
        team_name = ctx.team_config.get("team", "default")
        agent_def = load_agent_definition(team_name, "develop")

        prompt = self._build_prompt(ctx, agent_def)
        if agent_def:
            system_prompt = agent_def.system_prompt
            log.info(
                "agent_prompt_source",
                source="team_definition",
                team=team_name,
                role="develop",
                definition_name=agent_def.name,
                prompt_chars=len(system_prompt),
            )
        else:
            system_prompt = self._default_system_prompt(ctx)
            log.warning(
                "agent_prompt_source",
                source="default_fallback",
                team=team_name,
                role="develop",
                reason="no agent definition found",
            )

        sdk_cfg = ctx.team_config.get("sdk", {})
        model = sdk_cfg.get("model") or ctx.team_config.get("claude_code_model", "")
        timeout = sdk_cfg.get("dev_timeout_seconds", 900)
        allowed_tools = sdk_cfg.get("dev_tools", ["Read", "Edit", "Bash", "Grep", "Glob"])

        # Skip LLM-based analysis steps when using a claude_project workspace,
        # since the agent manages commits directly within the project.
        is_claude_project = ctx.team_config.get("workspace_path_source") == "claude_project"
        perform_clean_code_analysis = not is_claude_project
        generate_commit_message = not is_claude_project
        require_file_changes = not is_claude_project

        options = ClaudeAgentOptions(
            cli_path= os.environ.get("CLAUDE_CLI_PATH"),
            system_prompt=system_prompt,
            cwd=ctx.workspace_path,
            allowed_tools=allowed_tools,
            permission_mode="acceptEdits",
            model=model or None,
            setting_sources=["project"],
        )

        os.environ.setdefault("CLAUDE_CODE_USE_BEDROCK", "1")
        os.environ.setdefault("AWS_REGION", "us-east-1")

        log.info(
            "agent_sdk_start",
            ticket=ctx.ticket_id,
            model=model or "(bedrock default)",
            tools=allowed_tools,
            timeout=timeout,
            correlation_id=ctx.correlation_id,
        )

        result_text = ""
        try:
            result_text = await asyncio.wait_for(
                self._collect_result(prompt, options),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            log.error(
                "agent_sdk_timeout",
                ticket=ctx.ticket_id,
                timeout=timeout,
                correlation_id=ctx.correlation_id,
            )
            return StageResult(
                success=False,
                error=f"Agent SDK timed out after {timeout}s",
                retry=False,
            )

        log.info(
            "agent_sdk_complete",
            ticket=ctx.ticket_id,
            result_len=len(result_text),
            correlation_id=ctx.correlation_id,
        )

        # Conditionally clean analysis based on team configuration
        if perform_clean_code_analysis:
            analysis = self._clean_claude_code_analysis(result_text)
        else:
            log.info("perform_clean_code_analysis", ticket=ctx.ticket_id, enabled=False)
            analysis = result_text.strip()

        changed_files = self._detect_changed_files(ctx.workspace_path)

        if not changed_files and require_file_changes:
            log.warning(
                "agent_sdk_no_changes",
                ticket=ctx.ticket_id,
                analysis_preview=analysis[:500],
                correlation_id=ctx.correlation_id,
            )
            return StageResult(
                success=False,
                error=f"Agent SDK did not produce file changes: {analysis[:200]}",
                retry=True,
            )
        elif not changed_files:
            log.info(
                "agent_sdk_no_changes_allowed",
                ticket=ctx.ticket_id,
                require_file_changes=False,
                correlation_id=ctx.correlation_id,
            )

        # Conditionally generate commit message based on team configuration
        if generate_commit_message:
            commit_msg = self._generate_commit_message(
                ctx.ticket_id, analysis, changed_files,
            )
        else:
            log.info("generate_commit_message", ticket=ctx.ticket_id, enabled=False)
            commit_msg = f"[{ctx.ticket_id}]: fix"

        log.info(
            "agent_sdk_changes",
            ticket=ctx.ticket_id,
            files=changed_files,
            commit_message=commit_msg,
            analysis_preview=analysis[:500],
            correlation_id=ctx.correlation_id,
        )

        return StageResult(
            success=True,
            data={
                "analysis": analysis[:3000],
                "commit_message": commit_msg,
                "files_changed": changed_files,
            },
        )

    @staticmethod
    async def _collect_result(prompt: str, options: ClaudeAgentOptions) -> str:
        """Stream SDK messages; return only the final ResultMessage text.

        Intermediate AssistantMessages contain narration and tool-call
        chatter that would pollute the analysis / commit message.  We
        only care about the SDK's final summary.
        """
        final_result = ""
        async for message in query(prompt=prompt, options=options):
            msg_type = type(message).__name__
            log.info("agent_sdk_message", msg_type=msg_type, message=message)

            if hasattr(message, "is_error") and message.is_error:
                error_text = getattr(message, "result", "") or getattr(message, "content", "")
                log.error(
                    "agent_sdk_error_message",
                    msg_type=msg_type,
                    error=str(error_text)[:1000],
                )
                raise RuntimeError(f"Agent SDK error: {str(error_text)[:500]}")

            if hasattr(message, "result"):
                result_text = str(message.result)
                if "API Error" in result_text:
                    log.error("agent_sdk_result_error", error=result_text[:1000])
                    raise RuntimeError(f"Agent SDK error: {result_text[:500]}")
                final_result = result_text

        return final_result

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    @staticmethod
    def _build_prompt(ctx: StageContext, agent_def=None) -> str:
        ticket_desc = DevelopmentStage._format_ticket(ctx.ticket_data)
        review_feedback = ctx.stage_data.get("review_feedback")
        test_feedback = ctx.stage_data.get("test_failure_feedback")
        infra_hint = DevelopmentStage._get_infra_hint(ctx)

        if review_feedback:
            prompt_parts = [
                "## CODE REVIEW FEEDBACK -- ACTION REQUIRED\n"
                "A code reviewer has found issues in your previous changes. "
                "You MUST address every issue listed below by making code "
                "changes. Do NOT just say the code is fine -- the reviewer "
                "disagrees and you must fix it.\n",
                review_feedback,
                f"\n## Original Ticket Context: {ctx.ticket_id}\n{ticket_desc}",
            ]
        else:
            # If a prompt was configured in this team, use that
            # Else fall back to default prompt generation
            prompt_template = ctx.team_config.get("prompts", {}).get("development")
            if prompt_template:
                return DevelopmentStage._render_prompt_template(prompt_template, ctx)

            prompt_parts = [
                f"Fix this Jira ticket: {ctx.ticket_id}\n\n{ticket_desc}",
            ]
            if not agent_def:
                prompt_parts.append(
                    "\n## Your Approach (follow this order):"
                    "\n1. Read the ticket carefully. Identify the root cause described."
                    "\n2. Find the relevant code using Grep/Glob. Read the FULL file context."
                    "\n3. Understand the existing logic — what does each branch/condition do?"
                    "\n4. Propose a minimal fix. Before editing, verify it against ALL "
                    "acceptance criteria in the ticket."
                    "\n5. Write or update tests — at least one test per acceptance criterion."
                    "\n6. Verify your changes compile: run `go build ./...` or equivalent."
                )
        epic_context = ctx.stage_data.get("epic_context")
        if epic_context:
            epic_hint = (
                f"\n## Epic Context\n"
                f"This ticket is part of epic **{epic_context['epic_key']}**: "
                f"{epic_context['epic_summary']}\n"
            )
            siblings = epic_context.get("siblings", [])
            if siblings:
                epic_hint += "\nRelated tickets in this epic (for context — do NOT work on these):\n"
                for s in siblings:
                    epic_hint += f"- **{s['key']}** ({s['status']}): {s['summary']}\n"
                epic_hint += (
                    "\nUse this context to understand the broader feature. "
                    "If sibling tickets have already solved similar problems, "
                    "follow the same patterns.\n"
                )
            prompt_parts.append(epic_hint)

        if infra_hint:
            prompt_parts.append(infra_hint)
        if test_feedback:
            prompt_parts.append(
                f"\n## Previous Attempt Failed Tests\n{test_feedback}\n\n"
                "Read the failing test file, understand what it expects, "
                "then fix your changes so the tests pass. "
                "Do NOT delete existing tests — update expectations if "
                "your fix changes behavior."
            )

        return "\n".join(prompt_parts)

    @staticmethod
    def _render_prompt_template(template: str, ctx: StageContext) -> str:
        """Render a prompt template by replacing placeholders with actual values.

        Available placeholders:
        - {jiraTicketId}: Jira ticket ID (e.g., O365-12345)
        """
        # Build the replacement map
        replacements = {
            "jiraTicketId": ctx.ticket_id,
        }

        # Replace all placeholders
        rendered = template
        for placeholder, value in replacements.items():
            rendered = rendered.replace(f"{{{placeholder}}}", str(value))

        return rendered

    @staticmethod
    def _default_system_prompt(ctx: StageContext) -> str:
        """Fallback system prompt used when no agent definition file exists.

        This must stay functionally equivalent to the original hardcoded
        prompt so that teams without an agent definition file still get
        the same quality of guidance.
        """
        system_parts = [
            "You are fixing a codebase as part of an AI developer agent.",
            "\nCRITICAL -- Minimal Changes Only:"
            "\n- ONLY change what is strictly necessary to fix the ticket."
            "\n- Do NOT refactor, rename, or reorganize existing code."
            "\n- Do NOT change function signatures, variable names, or imports "
            "unless the fix absolutely requires it."
            "\n- Do NOT rewrite files or large sections of code. Make surgical, "
            "targeted edits."
            "\n- If existing code works but looks 'improvable', leave it alone."
            "\n- The diff should be as small as possible -- a reviewer should see "
            "only the lines needed for the fix.",
        ]
        system_parts.append(
            "\nCRITICAL -- Verify Before You Code:"
            "\n- Before writing any code, read the FULL function/block you are modifying."
            "\n- Identify ALL code paths and conditions affected by your change."
            "\n- For conditional logic changes, build a truth table: list every "
            "combination of inputs/flags and verify your fix produces the correct "
            "outcome for EACH row."
            "\n- Read the Acceptance Criteria in the ticket carefully. After proposing "
            "your fix, cross-check it against EVERY AC:"
            "\n  * For each AC, confirm your change satisfies it."
            "\n  * If any AC would be violated, revise your fix before proceeding."
            "\n- If the ticket says 'existing behavior must be preserved' for certain "
            "cases, verify your change does NOT alter those cases."
            "\n- Use Grep to find all callers of any function you modify, and verify "
            "your change does not break them."
        )
        system_parts.append(
            "\nCRITICAL -- File Hygiene:"
            "\n- If review feedback asks you to remove a file, use "
            "`git rm <file>` via Bash to remove it from tracking."
            "\n- Only commit source code, test files, and config files."
        )
        system_parts.append(
            "\nCRITICAL -- Test Rules:"
            "\n- If an existing test asserts old behavior that your fix changes, "
            "update that test's expectations."
            "\n- For conditional logic changes, write at least one test per row "
            "of the truth table. Cover ALL input combinations, not just the "
            "bug scenario and one happy path."
        )
        system_parts.append(
            "\nNote: The repository's CLAUDE.md file (loaded automatically) "
            "contains repo-specific coding standards, build/test commands, "
            "and constraints. Follow those rules."
        )
        return "\n".join(system_parts)

    # ------------------------------------------------------------------
    # Helpers (unchanged)
    # ------------------------------------------------------------------

    @staticmethod
    def _detect_changed_files(workspace: str) -> list[str]:
        """Use git to find all files changed by the agent."""
        try:
            git_cmds = [
                ["git", "diff", "--name-only"],
                ["git", "diff", "--name-only", "--staged"],
                ["git", "ls-files", "--others", "--exclude-standard"],
                ["git", "diff", "--name-only", "origin/main...HEAD"],
            ]
            all_files: set[str] = set()
            for cmd in git_cmds:
                result = subprocess.run(
                    cmd, cwd=workspace, capture_output=True, text=True, timeout=10,
                )
                for f in result.stdout.strip().split("\n"):
                    f = f.strip()
                    if f and os.path.isfile(os.path.join(workspace, f)):
                        all_files.add(f)
            log.info("detect_changed_files", count=len(all_files), files=sorted(all_files))
            return sorted(all_files)
        except Exception as exc:
            log.warning("detect_changed_files_error", error=str(exc))
            return []

    _CLEAN_CLAUDE_ANALYSIS_SYSTEM = (
        "You clean a developer's raw code-change analysis for a PR description. "
        "Rules:\n"
        "- REMOVE meta-commentary: 'All tests pass', 'Here is a summary', "
        "'I have fixed', 'All done', 'The fix is complete', JSON metadata, "
        "session IDs, cost/token counts, and tool noise.\n"
        "- KEEP only substantive technical content: what was changed, why, and how.\n"
        "- Format as clean GitHub-flavored markdown.\n"
        "- Do NOT add new content or commentary.\n"
        "- If the input is empty or entirely noise, return: '(No analysis provided)'"
    )

    def _clean_claude_code_analysis(self, raw: str) -> str:
        """Use the utility LLM to clean raw analysis output."""
        text = raw.strip()
        if not text:
            return ""

        try:
            trimmed = text[:4000] if len(text) > 4000 else text
            result = self._utility_llm.generate(
                system_prompt=self._CLEAN_CLAUDE_ANALYSIS_SYSTEM,
                user_prompt=trimmed,
                temperature=0.0,
            )
            cleaned = result.strip()
            if cleaned and cleaned != "(No analysis provided)":
                log.info("clean_claude_analysis_path", path="llm")
                return cleaned
            log.info("clean_claude_analysis_path", path="fallback", reason="llm_returned_empty")
        except Exception as exc:
            log.warning("clean_claude_analysis_path", path="fallback", reason=str(exc))

        while text.startswith("---"):
            text = text[3:].strip()
        return text

    _COMMIT_MSG_SYSTEM = (
        "Generate a single-line git commit message for a code change. "
        "Rules:\n"
        "- Imperative mood (e.g. 'Fix retry logic when tenant address changes').\n"
        "- 10-120 characters. Concise but descriptive.\n"
        "- Always prefix with the Jira ticket ID in brackets, e.g. '[O365-12345]: Fix retry logic'.\n"
        "- Do NOT include quotes, prefixes like 'fix:', or explanations.\n"
        "- Return ONLY the commit message line, nothing else."
    )

    def _generate_commit_message(
        self, ticket_id: str, analysis: str, changed_files: list[str],
    ) -> str:
        """Use the utility LLM to generate a descriptive commit message."""
        try:
            files_str = ", ".join(changed_files[:10])
            analysis_trimmed = analysis[:1500] if analysis else "(no analysis)"
            result = self._utility_llm.generate(
                system_prompt=self._COMMIT_MSG_SYSTEM,
                user_prompt=(
                    f"Ticket: {ticket_id}\n"
                    f"Files changed: {files_str}\n\n"
                    f"Analysis:\n{analysis_trimmed}"
                ),
                temperature=0.0,
            )
            msg = result.strip().strip('"').strip("'")
            if 10 <= len(msg) <= 200:
                log.info("generate_commit_msg_path", path="llm")
                if ticket_id.upper() not in msg.upper():
                    msg = f"[{ticket_id}]: {msg}"
                return msg
            log.info("generate_commit_msg_path", path="fallback", reason="invalid_length")
        except Exception as exc:
            log.warning("generate_commit_msg_path", path="fallback", reason=str(exc))

        return f"[{ticket_id}]: fix"

    @staticmethod
    def _get_infra_hint(ctx: StageContext) -> str:
        """Build a prompt hint about the infrastructure dependency repo, if configured."""
        repos = ctx.team_config.get("repos", [])
        for repo_cfg in repos:
            if repo_cfg.get("name") == ctx.repo_name:
                infra = repo_cfg.get("infra_repo")
                if infra:
                    return (
                        f"\n## Infrastructure Dependency\n"
                        f"This repo ({ctx.repo_name}) has a related infrastructure repo: "
                        f"**{infra}**. If your fix requires new environment variables, "
                        f"queues, IAM roles, or any cloud resources, note that the "
                        f"Terraform/infrastructure changes must be made in **{infra}**.\n"
                    )
        return ""

    @staticmethod
    def _format_ticket(ticket_data: dict[str, Any]) -> str:
        fields = ticket_data.get("fields", {})
        summary = fields.get("summary", "No summary")
        desc = fields.get("description", "")
        if isinstance(desc, dict):
            desc = json.dumps(desc)
        priority = "Unknown"
        if fields.get("priority"):
            priority = fields["priority"].get("name", "Unknown")
        issue_type = "Unknown"
        if fields.get("issuetype"):
            issue_type = fields["issuetype"].get("name", "Unknown")

        parts = [
            f"**Summary:** {summary}",
            f"**Type:** {issue_type}",
            f"**Priority:** {priority}",
            f"**Description:**\n{desc}",
        ]

        comments = ticket_data.get("comments", [])
        if comments:
            parts.append("\n**Comments (from developers):**")
            for c in comments:
                author = c.get("author", {}).get("displayName", "Unknown")
                body = c.get("body", "")
                if body and not body.startswith("AI Agent"):
                    parts.append(f"- **{author}:** {body[:2000]}")

        return "\n".join(parts)
