# Dashboard Status Labels

Status badges shown in the **Historical Runs** table of the Raptor AI Agent dashboard.

## Summary Badges (per ticket)

| # | Label | Color | Condition |
|---|-------|-------|-----------|
| 1 | **In Progress** | Blue (pulse) | Agent is actively working on this ticket (live only) |
| 2 | **BLOCKED** | Red | Last phase failed; ticket escalated to human review |
| 3 | **PR #X ✓ Approved** | Green | AI review approved the PR |
| 4 | **PR #X ↻ Changes Requested** | Amber | AI review requested changes; rework not yet completed |
| 5 | **PR #X ⏳ Awaiting Review** | Blue | PR created; no review has occurred yet |
| 6 | **PR #X ⏳ Awaiting Re-Review** | Blue | Rework completed and pushed; waiting for re-review |
| 7 | **DONE** | Green | Phase succeeded without a PR (rare fallback) |

## Ticket Lifecycle

```
 ┌─────────────────┐
 │   In Progress    │  Agent picks up ticket
 └────────┬────────┘
          ▼
 ┌─────────────────┐
 │ Awaiting Review  │  Dev creates PR
 └────────┬────────┘
          ▼
    ┌───────────┐       ┌─────────────────┐
    │  Review   │──────▶│    Approved      │  Done ✓
    └─────┬─────┘       └─────────────────┘
          │ changes
          ▼
 ┌────────────────────┐
 │ Changes Requested   │  Review found issues
 └────────┬───────────┘
          │ dev reworks
          ▼
 ┌─────────────────────┐
 │ Awaiting Re-Review   │  Rework pushed, waiting for re-review
 └─────────┬───────────┘
           │ re-review
           ▼
     (back to Review)

 At any failure point ──▶  BLOCKED
```

## Per-Phase Badges (expanded view)

| Badge | Color | Meaning |
|-------|-------|---------|
| **PR #X** (link) | Green | Dev phase created this PR |
| **Approved** | Green | Review phase approved |
| **Changes Requested** | Amber | Review phase requested changes |
| **DONE** | Green | Phase completed successfully |
| **BLOCKED** | Red | Phase failed |

## Human vs AI Rework

When a human reopens a ticket after AI approval, the orchestrator emits a
synthetic `changes_requested` review entry (with `triggered_by: "human"`)
so the dashboard correctly shows the rework cycle. The summary badge
follows the same lifecycle above regardless of who triggered the rework.
