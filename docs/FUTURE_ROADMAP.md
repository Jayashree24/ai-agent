# Raptor AI Agent — Future Roadmap

Items discussed during POC development. Prioritized roughly by impact.

---

## Phase 2 — Next After POC

### 1. PR Review Agent (New Stage)
- A new `pr_review` stage that reads the PR diff, checks for coding standards,
  edge cases, security issues, and posts review comments on GitHub.
- Runs after `pr_creation` or as a separate workflow.
- Could use the same LLM (claude-code) to review the diff.

### 2. Sandbox Deploy + Integration Validation (New Stages)
- **`sandbox_deploy` stage**: Runs `make deploy <lambda>` to deploy the branch
  to sandbox after unit tests pass.
- **`sandbox_validation` stage**: The LLM generates validation commands
  (curl, AWS CLI, log checks) based on its understanding of the fix, runs them
  against the sandbox, and interprets pass/fail.
- Requires: sandbox AWS credentials in team config, command allow-lists,
  timeouts, and guardrails to prevent destructive operations.
- **Key challenge discussed**: Each ticket has different validation steps, so
  static test scripts per lambda are not feasible. The LLM must generate the
  test steps dynamically per ticket.
- Jenkins integration needed for infra changes (Terraform pipeline).
- Rollback strategy: redeploy `main` to sandbox after testing, or leave as-is.

### 3. Multi-Repo Infrastructure Changes
- When a code fix requires infra changes (new SQS queues, env vars, IAM roles),
  the agent should also create a PR in the infra repo (e.g., `terraform`,
  `policy-enforcement-infra`).
- Currently: agent flags infra dependencies in the PR description.
- Future: agent clones the infra repo, makes Terraform changes, creates a
  linked PR, and references both PRs in the Jira ticket.
- Team config already has `infra_repo` field per repo — ready to extend.

### 4. Multi-Agent Review (Enhanced Review Quality)

#### 4.0 Option A: Enriched Prompt with Full Context — DONE (superseded by SDK)
- **Originally shipped**: Manual context gathering (full files, static analysis)
  injected into the review LLM prompt.
- **Now replaced by Agent SDK**: The review agent uses Claude Agent SDK with
  Read/Grep/Glob/Bash tools to autonomously explore the workspace, read files,
  run linters, and produce reviews. Manual context gathering code was removed.
- **Confidence scoring**: LLM returns `confidence` (0-100) per comment.
  Comments below `review.min_confidence` (default 80) are filtered out.
- **Repo-specific rules**: Coding standards, build/lint commands, and test
  patterns live in each repo's `CLAUDE.md` (loaded automatically by the SDK).

#### 4.1 Option B: Claude Code CLI for Review — SKIPPED
- Superseded by Agent SDK migration (Option C).

#### 4.2 Option C: Agent SDK for Review — DONE
- Both dev and review agents now use the Claude Agent SDK for autonomous
  exploration. CLI subprocess calls removed.

#### 4.3 Multi-pass review (future)
- Evaluate replacing or augmenting the single-prompt review in `pr_review.py`
  with a multi-agent approach (e.g., Claude Code Review Plugin uses 5 parallel
  agents: compliance, bug detection, git history, previous comments, code quality).
- Could also be done in-house: run multiple focused review prompts in parallel
  (security review, test coverage review, correctness review) and merge results
  with confidence scoring.
- Keep Jira-aware context and dev-review feedback loop regardless of approach.

#### 4a. Claude Code `code-review` Plugin Evaluation
- **Plugin**: `code-review` from `claude-plugins-official` (117K+ installs).
  Install via `claude plugins add code-review@claude-plugins-official`.
- **How it works**: Multi-agent system — 5 specialized reviewers run in parallel
  (CLAUDE.md compliance, bug detection, git history context, PR comment review,
  code comment verification). Each finding scored 0-100 confidence; only issues
  above threshold (default 80) are posted. Recently optimized to 2 agents.
- **Commands**: `/code-review` (full PR review), `/review` (staged changes),
  `/review-file` (single file deep review).
- **Integration approach**: Could run as a "second opinion" alongside the
  current Agent SDK-based review.
- **Blockers to test first**:
  1. **GHE compatibility** — Plugin posts to GitHub directly. Must verify it
     works with `wwwin-github.cisco.com` (GHE), not just `github.com`.
  2. **Structured output** — Plugin posts free-form GitHub comments, not JSON.
  3. **Prior review memory** — Plugin has no "verify prior issues are fixed"
     prompt like the current implementation.
- **Recommendation**: Test GHE compatibility first. If it works, trial it on
  a few PRs as a second opinion. Keep all Jira orchestration as-is.

### 5. Opus Escalation for Complex Tickets
- Default model: Sonnet 4.6 (fast, cost-effective).
- If the agent fails after N attempts or detects high complexity, automatically
  escalate to Opus 4.6 for a more capable analysis.
- Could be configured per-team or per-priority level.

---

## Phase 3 — Production Hardening

### 5. Alternative Engine Exploration
- **Codex CLI**: Add OpenAI Codex CLI as an alternative development engine.
  Allows comparison and fallback between providers.
- **Agent SDK**: ✅ DONE — Both dev and review agents now use the Claude Agent SDK.

### 6. QA Validation Agent (New Stage)
- A dedicated QA stage that goes beyond unit tests:
  - Runs regression test suites
  - Checks for performance regressions
  - Validates API contracts
- Could run after sandbox validation.

### 7. Security Scan Agent (New Stage)
- Run SAST/SCA scans on the changed code before PR creation.
- Flag security issues and either fix them or add warnings to the PR.
- Could integrate with existing tools (golangci-lint security rules,
  Snyk, etc.).

### 8. ~~Draft PRs to Reduce Email Spam~~ ✅ DONE
- Implemented: `draft_pr: true` in team config. All agent PRs open as drafts.

### 9. Multiple AI Workers (Horizontal Scaling)
- Run multiple agent workers pulling from the same priority queue.
- Requires: distributed queue (Redis/SQS instead of in-memory heapq),
  locking to prevent two workers picking the same ticket,
  and workspace isolation.
- Architecture already supports this — orchestrator is stateless except
  for the queue.

### 10. LLM-Generated Integration Test Scripts
- Instead of requiring developers to write integration test scripts,
  have the LLM generate them based on the fix and the Jira ticket.
- The LLM would need context about sandbox endpoints, queue URLs,
  log group names (from team config).
- Requires strong guardrails: command allow-lists, read-only sandbox
  access, timeout enforcement.

---

## Phase 2.5 — LLM & Performance Optimization

### 11. ~~Dual-Model Setup (Utility vs Brain)~~ ✅ DONE
- Implemented: Haiku 4.5 for 10 utility calls, Sonnet for brain tasks (coding + review).
- Configured via `llm.utility_model` and `llm.utility_max_tokens` in `default.yaml`.
- Fallback: remove `utility_model` to use primary model for everything.

### 12. Per-Comment Review Verification
- Instead of bulk "check the diff" for prior comments, verify each previous
  review comment individually against the current code.
- For each prior comment: fetch the current file content around the commented lines,
  ask the LLM "Is this issue fixed? Yes/No + explanation."
- More accurate than relying on the diff alone (catches cases where commented
  lines didn't change, or where the fix is semantically wrong).
- Pairs well with GraphQL "resolve conversation" (item 13): verify first,
  then resolve confirmed-fixed threads.
- Use Haiku for these checks to keep cost/latency low.

### 13. GraphQL Resolve Conversation Threads
- After the review agent confirms issues are fixed, automatically resolve
  the corresponding GitHub conversation threads via GraphQL `resolveReviewThread`.
- Requires: GraphQL support on GHE, thread ID mapping from REST comment IDs.
- UX improvement: keeps PR conversation clean, clearly shows what's addressed.

### 14. Parallelize Independent LLM Calls
- During PR creation, `_clean_analysis` and `_parse_ticket_sections` are independent
  and could run concurrently (asyncio or threading).
- During rework, `_generate_reply` calls (one per inline comment) could run in parallel.
- Estimated saving: 6-10 seconds on PR creation, 10-15 seconds on rework with 3+ comments.

### 15. Smart LLM Skip (Pre-check Heuristic)
- Before calling the LLM for `_clean_analysis`, do a quick regex pre-check: if the
  text has no chatter patterns and is already well-formatted, skip the LLM call entirely.
- Reduces unnecessary API calls and latency for already-clean output.

### 16. LLM-Powered Test Command Construction
- Replace the hardcoded Go-only test command builder in `testing.py` with an LLM call
  that infers the right test framework and command for any language.
- Needs a validation layer: verify packages/modules exist, run with `--list` first to
  confirm tests are found, prevent vacuous passes.
- Lower priority while the agent only handles Go repos.

### 17. LLM-Powered Test Failure Feedback
- Before sending raw test output to the dev agent for retry, summarize failures with
  an LLM call: identify which tests failed, likely root cause, and targeted fix guidance.
- Pure prompt improvement with zero pipeline risk.
- Reduces token waste on the dev agent parsing large raw output.

### 18. LLM-Powered Branch Names
- Generate descriptive branch names (e.g. `ai-agent/fix-s3-404-enricher-O365-12345`)
  instead of generic `ai-agent/{ticket_key}`.
- Needs sanitization: strip special chars, limit length, ensure git compatibility.

### 19. Contextual Jira Comments
- Replace hardcoded Jira comment strings ("AI Review Agent approved the PR...") with
  LLM-generated contextual comments (e.g. "PR approved after fixing DLQ error handling
  and adding nil-guard for dlqSQS").
- Low risk, improves stakeholder communication.

---

## Discussed and Decided Against (for now)

- **Jira comments as context**: Removed from the agent's context to reduce
  noise. Can be re-enabled if developer comments prove useful for specific
  ticket types.
- **LLM-based repo detection**: Replaced with explicit `repo:<name>` label
  approach for reliability. Could revisit with better LLM prompting.

---

## Configuration Improvements (Low Effort)

- [ ] Jira ticket template — created at `config/jira_ticket_template.md`,
      needs to be shared with the team as a Jira project template.
- [ ] Default engine is now `agent-sdk` (Claude Agent SDK) in `ok.yaml`.
- [ ] Acceptance test steps in PRs — automatically generated from LLM analysis.
