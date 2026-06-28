# Raptor AI Agent -- Architecture

## Current Architecture -- Jira as Source of Truth

Both agents poll Jira independently. Jira serves as both the **data store** (ticket info)
and the **coordination mechanism** (agent handoff via status changes).

```mermaid
graph LR
    subgraph "Dev Agent Process"
        DA["Dev Agent<br/>polls every 30s"]
    end

    subgraph "Review Agent Process"
        RA["Review Agent<br/>polls every 30s"]
    end

    JIRA["Jira Server<br/>(source of truth)"]

    DA -->|"JQL: status IN<br/>(Open, To Do, Backlog)"| JIRA
    DA -->|"Transition →<br/>PR Pending Review"| JIRA
    RA -->|"JQL: status =<br/>PR Pending Review"| JIRA
    RA -->|"Transition →<br/>Open / QA / Blocked"| JIRA

    style JIRA fill:#f9a825,color:#000
```

## High-Level Overview

```mermaid
graph TB
    subgraph "Entry Point"
        MAIN["main.py<br/>--mode develop | review<br/>--once"]
    end

    subgraph "Configuration"
        CFG["ConfigLoader"]
        DYAML["config/default.yaml<br/>agent, jira, review, llm<br/>(utility model config)"]
        TYAML["config/teams/ok.yaml<br/>repos, workflow, SDK model,<br/>draft_pr"]
        CFG --> DYAML
        CFG --> TYAML
    end

    subgraph "Orchestrator"
        ORCH["Orchestrator<br/>(engine.py)"]
        PQ["PriorityQueue<br/>(in-memory, thread-safe)"]
        STATE["TicketState<br/>status, retries, outputs"]
    end

    subgraph "Stage Pipeline"
        REG["StageRegistry"]
        DEV["DevelopmentStage<br/>Claude Agent SDK"]
        TEST["TestingStage<br/>targeted go test ./pkg/..."]
        PRC["PRCreationStage<br/>commit, push, create PR"]
        PRR["PRReviewStage<br/>Claude Agent SDK review"]
    end

    subgraph "External Clients"
        JIRA["JiraClient<br/>search, comment, transition"]
        GH["GitHubClient<br/>clone, branch, PR, review"]
        SDK["Claude Agent SDK<br/>Bedrock · Sonnet 4.6<br/>coding + PR review"]
        ULLM["LLMClient (utility)<br/>Bedrock · Haiku 4.5<br/>text processing"]
    end

    subgraph "External Systems"
        JIRA_SRV["Jira Server"]
        GH_SRV["GitHub Enterprise"]
        BEDROCK["AWS Bedrock"]
    end

    MAIN --> CFG
    MAIN --> ORCH
    ORCH --> PQ
    ORCH --> STATE
    ORCH --> REG
    REG --> DEV
    REG --> TEST
    REG --> PRC
    REG --> PRR
    DEV --> SDK
    DEV --> ULLM
    PRC --> ULLM
    PRR --> SDK
    PRR --> ULLM
    ORCH --> ULLM
    PRC --> GH
    PRC --> JIRA
    PRR --> GH
    ORCH --> JIRA
    ORCH --> GH
    JIRA --> JIRA_SRV
    GH --> GH_SRV
    SDK --> BEDROCK
    ULLM --> BEDROCK
```

## Mode: Develop -- Full Workflow

```mermaid
sequenceDiagram
    participant J as Jira Server
    participant O as Orchestrator
    participant D as DevelopmentStage
    participant T as TestingStage
    participant P as PRCreationStage
    participant G as GitHub Enterprise
    participant B as AWS Bedrock

    loop Every 30s poll
        O->>J: JQL: status IN (To Do, Open, Backlog)<br/>AND labels = AI_ELIGIBLE
        J-->>O: Tickets found
    end

    O->>J: Transition ticket → In Progress
    O->>G: Clone repo, create branch

    Note over O: Fresh ticket → full workflow<br/>Rework ticket → [development, testing] only

    O->>D: Execute development stage
    D->>B: Claude Agent SDK<br/>(Read, Edit, Bash tools)
    B-->>D: Code changes + analysis
    D-->>O: files_changed, analysis, commit_message

    O->>T: Execute testing stage
    T->>T: Targeted go test based on files_changed
    alt Tests fail
        T-->>O: Failure + test output
        O->>D: Re-execute with test feedback
        Note over O,D: Dev↔Test loop<br/>up to 5 cycles
    else Tests pass
        T-->>O: Success
    end

    alt Fresh ticket
        O->>P: Execute PR creation stage
        P->>G: commit_and_push()
        P->>G: create_pull_request()
        G-->>P: PR URL
        P->>J: Comment: "AI Developer Agent created PR: <url>"
        P->>J: Transition → PR Pending Review
    else Rework ticket
        O->>G: commit_and_push()
        O->>G: Reply to inline review comments
        O->>J: Comment: "Addressed review feedback"
        O->>J: Transition → PR Pending Review
    end
```

## Mode: Review -- Decoupled Review Agent

```mermaid
sequenceDiagram
    participant J as Jira Server
    participant O as Orchestrator
    participant R as PRReviewStage
    participant G as GitHub Enterprise
    participant SDK as Claude Agent SDK
    participant LLM as Utility LLM (Haiku)

    loop Every 30s poll
        O->>J: JQL: status = PR Pending Review<br/>AND labels = AI_ELIGIBLE
        J-->>O: Tickets found
    end

    O->>J: Get comments → extract PR URL
    O->>G: Get PR reviews → count unique commit SHAs
    Note over O: cycle = unique reviewed commits

    alt cycle >= max_review_cycles (5)
        O->>J: Comment: "Max review cycles reached"
        O->>J: Transition → Blocked
    else cycle < max
        O->>R: Execute PR review stage

        R->>G: get_pull_request() → check HEAD SHA
        alt Already reviewed this commit
            R-->>O: Skip (approved=true)
        else Review needed
            R->>G: get_pull_request_diff()
            R->>G: get_pull_request_files()
            R->>G: get_all_review_comments()<br/>gather prior review context
            R->>SDK: Agentic review session<br/>(Read, Grep, Glob, Bash tools)
            Note over SDK: Explores workspace autonomously,<br/>reads full files, runs linters,<br/>verifies prior issues, flags new
            SDK-->>R: JSON: {approved, summary, comments[]}

            alt JSON parse fails
                R->>LLM: Repair malformed JSON (utility call)
                LLM-->>R: JSON response
            end

            R->>G: create_pull_request_review(COMMENT)
            R-->>O: {approved, summary, review_id}
        end

        alt Approved
            O->>J: Comment: "AI Review Agent approved"
            O->>J: Transition → QA
        else Needs rework
            O->>J: Comment: "Review cycle X/5: needs rework"
            O->>J: Transition → Open
            Note over O: Dev agent picks up on<br/>next poll cycle
        end
    end
```

## Decoupled Dev ↔ Review Feedback Loop

Both agents run as **independent processes**, polling Jira in parallel.
They communicate **only through Jira status changes** -- there is no direct connection between them.

```mermaid
graph LR
    subgraph "Developer Agent"
        DA_POLL["Poll Jira<br/>To Do / Open / Backlog"]
        DA_REWORK{"PR exists<br/>& open?"}
        DA_FRESH["Fresh: create branch<br/>→ dev → test → PR"]
        DA_FIX["Rework: checkout branch<br/>read GitHub review comments<br/>→ dev → test → push"]
        DA_REPLY["Reply to inline comments"]
        DA_TRANSITION["Transition →<br/>PR Pending Review"]
    end

    subgraph "Review Agent"
        RA_POLL["Poll Jira<br/>PR Pending Review"]
        RA_CLONE["Clone repo +<br/>checkout PR branch"]
        RA_CTX["Agent SDK explores workspace<br/>(Read, Grep, Glob, Bash)"]
        RA_REVIEW["Agent SDK reviews with<br/>AC verification + prior feedback check"]
        RA_FILTER["Filter by confidence<br/>threshold"]
        RA_APPROVE{"Approved?"}
        RA_QA["Transition → QA"]
        RA_REWORK["Transition → Open"]
        RA_BLOCKED["Transition → Blocked"]
    end

    DA_POLL --> DA_REWORK
    DA_REWORK -->|No| DA_FRESH
    DA_REWORK -->|Yes| DA_FIX
    DA_FIX --> DA_REPLY
    DA_REPLY --> DA_TRANSITION
    DA_FRESH --> DA_TRANSITION

    RA_POLL --> RA_CLONE
    RA_CLONE --> RA_CTX
    RA_CTX --> RA_REVIEW
    RA_REVIEW --> RA_FILTER
    RA_FILTER --> RA_APPROVE
    RA_APPROVE -->|Yes| RA_QA
    RA_APPROVE -->|No, cycles remaining| RA_REWORK
    RA_APPROVE -->|No, max cycles reached| RA_BLOCKED

    style DA_POLL fill:#4CAF50,color:#fff
    style RA_POLL fill:#2196F3,color:#fff
    style RA_CTX fill:#FF9800,color:#fff
    style RA_QA fill:#4CAF50,color:#fff
    style RA_BLOCKED fill:#f44336,color:#fff
```

## Jira Status Flow

```mermaid
stateDiagram-v2
    [*] --> ToDo: Ticket created with<br/>AI_ELIGIBLE label

    ToDo --> InProgress: Dev agent picks up
    Open --> InProgress: Dev agent picks up<br/>(rework)
    Backlog --> InProgress: Dev agent picks up

    InProgress --> PRPendingReview: PR created or<br/>rework pushed

    PRPendingReview --> QA: Review agent approves
    PRPendingReview --> Open: Review agent requests<br/>rework (cycles left)
    PRPendingReview --> Blocked: Max review cycles<br/>reached OR stage failure

    Blocked --> [*]: Human intervention needed

    note right of QA
        Future flow:
        QA → AI Review Complete
        → Pending Human Review
        → Code Merge
    end note
```

## Robust Jira Transitions

```mermaid
graph TD
    A["transition_ticket(ticket, target)"] --> B{"Attempt 1..3"}
    B -->|Success| C["Verify status changed"]
    C -->|Verified| D["Return True"]
    C -->|Not changed| B
    B -->|All retries failed| E["Write dead letter<br/>/tmp/raptor-ai-agent/dead_letters/"]
    E --> F["Best-effort Jira comment:<br/>Manual intervention needed"]
    F --> G["Return False<br/>Ticket stays in original status"]
```

## LLM-Powered Text Processing

All text processing uses the **LLM-first with fallback** pattern. Each method logs
`{"event": "<method>_path", "path": "llm"|"fallback", "reason": "..."}` for observability.

```mermaid
graph LR
    subgraph "Orchestrator (engine.py)"
        O1["_generate_reply<br/>Reply to review comments"]
    end

    subgraph "PRCreationStage (pr_creation.py)"
        P1["_clean_analysis<br/>Strip chatter from PR body"]
        P2["_parse_ticket_sections<br/>Extract Problem / Expected"]
        P3["_build_pr_title<br/>Shorten long titles"]
    end

    subgraph "DevelopmentStage (development.py)"
        D1["_clean_claude_code_analysis<br/>Clean raw Claude Code output"]
        D2["_generate_commit_message<br/>Descriptive commit messages"]
    end

    subgraph "PRReviewStage (pr_review.py)"
        R1["_parse_llm_response<br/>JSON repair on parse failure"]
        R2["Agent SDK<br/>Autonomous code review"]
    end

    ULLM["Haiku 4.5<br/>(utility)"]
    LLM["Sonnet 4.6<br/>(brain)"]

    O1 --> ULLM
    P1 --> ULLM
    P2 --> ULLM
    P3 --> ULLM
    D1 --> ULLM
    D2 --> ULLM
    R1 --> ULLM
    R2 --> LLM
```

| Method | LLM does | Fallback |
|--------|----------|----------|
| `_generate_reply` | Context-aware reply to each review comment | "Fixed in the latest commit." |
| `_clean_analysis` | Remove chatter, format markdown | Strip `---` and collapse newlines |
| `_parse_ticket_sections` | Extract Problem/Expected from any Jira format | Regex for `h3.`/`###` headings |
| `_build_pr_title` | Intelligently shorten to ≤120 chars | Truncate at 117 + `...` |
| `_clean_claude_code_analysis` | Remove meta-commentary, JSON noise | Strip leading `---` |
| `_generate_commit_message` | Imperative-mood commit msg from analysis | `fix: {ticket_id}` |
| `_parse_llm_response` | Repair malformed JSON from review LLM (Haiku) | Generic "could not be parsed" result |
| Agent SDK (review) | Autonomous deep code review via Read/Grep/Glob/Bash | N/A (stage fails on error) |

## Key Design Decisions

| Decision | Choice | Why |
|----------|--------|-----|
| Agent communication | Jira status as message bus | Simple, auditable, no extra infra for POC |
| Review trigger | Jira polling (not GitHub webhooks) | Consistent with dev agent; future multi-agent ready |
| Dev↔Review coupling | Decoupled via Jira status | Independent agents; easy migration to event-driven |
| Review event type | COMMENT (not APPROVE) | Same GitHub token for dev+review; can't self-approve |
| Cycle counting | Unique commit SHAs with AI reviews | Robust against historical review artifacts |
| Text processing | LLM-first with graceful fallback | Semantic understanding beats regex; fallback prevents pipeline failures |
| Observability | `path: llm\|fallback` log on every LLM method | Grep for `path.*fallback` to find degraded behavior |
| Dual-model LLM | Sonnet (brain) for coding + review; Haiku (utility) for text processing | Lower latency and cost for 10 utility calls per ticket |
| LLM for review | Claude Agent SDK with workspace access | Autonomous exploration; structured JSON output via prompt |
| Review LLM memory | Prior comments + replies fed to review prompt; LLM verifies fixes | Avoids re-raising genuinely fixed issues; catches partial fixes |
| LLM for development | Claude Agent SDK | Programmatic async access to Read/Edit/Bash tools; no subprocess |
| Draft PR handling | Review normally | Draft status prevents accidental human merge; agent still reviews |
| Closed PR handling | Treat as fresh ticket | Prevent false rework detection |
| Transition failures | Retry + dead letter + Jira comment | No silent failures; human can recover |

## Directory Structure

```
raptor-ai-agent/
├── config/
│   ├── default.yaml              # Global config: agent, jira, review, llm
│   ├── jira_ticket_template.md   # Template for AI-readable tickets
│   ├── agents/                   # Agent definitions and skills (markdown)
│   │   ├── dev.md                # Shared skill: workflow, constraints, verification
│   │   ├── ok-develop.md         # OK team dev agent (Go-specific, refs dev skill)
│   │   └── ok-review.md          # OK team review agent
│   └── teams/
│       └── ok.yaml               # Team config: repos, workflow, SDK model
├── src/
│   ├── __main__.py               # Allows `python -m src`
│   ├── main.py                   # Entry point: --mode develop|review --once
│   ├── agents/
│   │   ├── __init__.py
│   │   └── loader.py             # Agent definition loader (frontmatter + skills composition)
│   ├── clients/
│   │   ├── github_client.py      # GitHub Enterprise REST API (selective staging)
│   │   ├── jira_client.py        # Jira REST API (with retry/dead-letter, epic context)
│   │   └── llm_client.py         # Anthropic Bedrock (Haiku utility for text processing)
│   ├── config/
│   │   └── loader.py             # YAML config loader
│   ├── orchestrator/
│   │   ├── engine.py             # Core workflow engine (epic context injection)
│   │   ├── queue.py              # In-memory priority queue
│   │   └── state.py              # Ticket state tracking
│   ├── stages/
│   │   ├── base.py               # StageContext, StageResult, BaseStage
│   │   ├── registry.py           # Stage name → implementation mapping
│   │   ├── development.py        # Code fix via Claude Agent SDK
│   │   ├── testing.py            # Targeted test execution
│   │   ├── pr_creation.py        # PR creation with template
│   │   └── pr_review.py          # Code review via Claude Agent SDK
│   └── tracing/
│       └── logger.py             # Structured JSON logging
├── docs/
│   ├── architecture.md           # This file
│   └── FUTURE_ROADMAP.md         # Planned enhancements and roadmap
└── requirements.txt
```
