# Raptor AI Agent — Team Runbook

## What is it?

An autonomous AI developer agent that picks up Jira tickets, writes code fixes, creates PRs, and runs AI-powered code reviews. It runs on Jenkins every 5 minutes.

---

## How to use it

### Step 1: Create a Jira ticket

Follow the template in `config/jira_ticket_template.md`. The key sections:

- **Problem** — include the exact error message or log line
- **Current Behavior** — what happens now (function names, file paths)
- **Expected Behavior** — what should happen instead
- **Acceptance Criteria** — at least 3, including test requirements
- **Scope and Constraints** (recommended) — what the agent must NOT change

### Step 2: Add labels

- `AI_ELIGIBLE` — tells the agent to pick up the ticket
- `repo:<name>` — tells the agent which repo to work on (e.g., `repo:go-raptor`)

### Step 3: Wait

The Jenkins develop job polls every 5 minutes. When it picks up your ticket:

1. Jira status moves to **In Progress**
2. Agent explores the repo, plans, and implements the fix
3. Agent runs tests
4. Agent creates a **draft PR** and posts the URL as a Jira comment
5. Jira status moves to **PR Pending Review**

The Jenkins review job then picks up the PR:

1. AI reviewer analyzes the diff against the ticket's acceptance criteria
2. Posts inline comments and a summary on the PR
3. If approved (LGTM), Jira comment confirms approval
4. If changes requested, agent automatically reworks and pushes updates

### Step 4: Review the PR

As a human reviewer, you review the PR like any other:

- **Approve** → merge it
- **Request changes** → add comments (see "How to give feedback" below)
- **Close** → if the approach is fundamentally wrong

---

## How to give feedback on agent PRs

The agent reads your PR comments and reworks the code. To get the best results:

### Do

- **Post inline comments on specific lines** — the agent sees the file and line context
- **Reply in existing threads** — threaded replies are picked up
- **Be specific** — "Rename TURS_CAPTCHA to TURS_CAPTCHA_URL" works better than "fix the naming"
- **Paste code examples as text** — the agent can read and use them
- **Move the Jira ticket back to Open** after commenting — this triggers the dev agent to rework

### Don't

- **Don't post screenshots** — the agent cannot read images
- **Don't attach PDFs** — the agent cannot read attachments
- **Don't write vague feedback** — "this doesn't look right" gives the agent nothing to work with

### What happens after your comment

1. Dev agent picks up the ticket (next poll cycle, ~5 minutes)
2. Reads your comment(s) as highest-priority feedback
3. Makes changes and pushes to the same PR
4. Posts a reply to your comment explaining what it did
5. Moves ticket back to PR Pending Review

---

## Jira status flow

```
Open/To Do → In Progress → PR Pending Review → (review cycles) → Done
                                    ↓
                              Dev Rework (if changes requested)
                                    ↓
                              PR Pending Review (again)
```

If something goes wrong:

| Jira Status | What happened | Your action |
|---|---|---|
| **In Progress** | Agent is working | Wait |
| **PR Pending Review** | PR created, waiting for review | Review the PR |
| **Blocked** | Agent failed after retries | Check the Jira comment for details, investigate manually |

---

## Understanding Jira comments from the agent

| Comment | Meaning |
|---|---|
| "AI Developer Agent: created PR ..." | Fresh PR created, ready for review |
| "AI Developer Agent: addressed review feedback..." | Rework pushed to existing PR |
| "AI Review Agent timed out (attempt 1/3)..." | Review took too long, will retry automatically |
| "AI Review Agent timed out 3 times..." | All retries exhausted, needs human review |
| "AI Developer Agent: stage 'X' failed..." | Something broke, ticket moved to Blocked |

---

## Known limitations

1. **No image/screenshot support** — the agent cannot read images in PR comments or Jira attachments
2. **No PDF/attachment support** — paste relevant content as text in the ticket description
3. **Single repo per ticket** — if a fix spans multiple repos, create separate tickets
4. **No interactive debugging** — the agent cannot run a debugger or inspect live systems
5. **Review timeouts** — complex diffs may cause the review agent to time out (default: 10 minutes)
6. **No multi-file refactors** — the agent works best on focused, 1-5 file changes

---

## Onboarding a new team

To add a new team (e.g., "raven"):

### 1. Create team config — `config/teams/raven.yaml`

```yaml
team: "raven"
language: "python"
test_command: "pytest"
build_command: "python -m py_compile"
lint_command: "ruff check"

claude_code_model: "us.anthropic.claude-sonnet-4-5-20250929-v1:0"

repos:
  - name: "raven-service"
    url: "https://wwwin-github.cisco.com/raven/raven-service"
    default_branch: "main"

sdk:
  review_timeout_seconds: 600

workflow:
  - "development"
  - "testing"
  - "pr_creation"

draft_pr: true
```

### 2. (Optional) Create agent definitions

- `config/agents/raven-develop.md` — team-specific dev prompt (coding patterns, repo architecture)
- `config/agents/raven-review.md` — team-specific review criteria

If you skip these, the agent uses the shared `dev.md` skill which works for most cases.

### 3. Jira setup

- Ensure the Jira project is included in the agent's JQL query
- Add `AI_ELIGIBLE` and `repo:<name>` labels to tickets

### 4. GitHub access

- The agent's GitHub token needs read/write access to the team's repos
- Or configure a separate token in Jenkins credentials

---

## Troubleshooting

### Agent didn't pick up my ticket

- Is the ticket status `Open`, `To Do`, or `Backlog`?
- Does it have the `AI_ELIGIBLE` label?
- Does it have a `repo:<name>` label matching a repo in the team yaml?
- Is the Jenkins develop job enabled and running?

### Agent created a PR but it's wrong

- Add specific inline comments on the PR
- Move the Jira ticket back to `Open`
- Wait for the next dev agent cycle (~5 minutes)

### Review agent keeps timing out

- Check `sdk.review_timeout_seconds` in your team yaml (default: 600s)
- Large diffs may need a higher timeout
- Consider splitting the ticket into smaller pieces

### Agent is stuck in a rework loop

- After 3 consecutive review failures, the ticket moves to Blocked
- Review the PR manually, merge or close as appropriate
- Move the Jira ticket to the appropriate status
