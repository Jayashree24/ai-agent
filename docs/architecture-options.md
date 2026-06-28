# Agent Communication Architecture -- Options

Comparison of production architecture options for agent-to-agent coordination.
This file is for internal reference only -- not committed to the repo.

---

## Option 1: Jira as Source of Truth (Current POC)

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

**Status**: Implemented (current POC).
Jira is both the data store and the coordination mechanism.
Risk: if Jira transition fails, agents lose coordination.
Mitigated with retry/verify/dead-letter.

---

## Option 2: Local State DB (Post-POC, minimal infra)

```mermaid
graph TB
    subgraph "Dev Agent Process"
        DA["Dev Agent"]
        DA_WRITE["Write state:<br/>awaiting_review"]
    end

    subgraph "Review Agent Process"
        RA["Review Agent"]
        RA_READ["Read state:<br/>awaiting_review"]
    end

    DB["SQLite / JSON File<br/>(local source of truth)"]
    JIRA["Jira Server<br/>(display only)"]

    DA --> DA_WRITE --> DB
    DA_WRITE -.->|"Best-effort update"| JIRA
    RA --> RA_READ --> DB
    RA_READ -.->|"Best-effort update"| JIRA

    style DB fill:#4CAF50,color:#fff
    style JIRA fill:#ccc,color:#333
```

**Status**: Not started. Recommend skipping -- doesn't scale to multi-machine.

---

## Option 3: SQS Message Queue (Production-grade) -- Recommended

```mermaid
graph TB
    subgraph "Dev Agent"
        DA["Dev Agent<br/>(producer + consumer)"]
    end

    subgraph "Review Agent"
        RA["Review Agent<br/>(producer + consumer)"]
    end

    subgraph "AWS SQS Queues"
        RQ["review-requests<br/>(Dev → Review)"]
        DQ["dev-rework-requests<br/>(Review → Dev)"]
        DLQ_R["review-requests-dlq<br/>(dead letter)"]
        DLQ_D["dev-rework-dlq<br/>(dead letter)"]
    end

    JIRA["Jira Server<br/>(visibility only)"]
    GH["GitHub Enterprise"]

    DA -->|"Send: review_requested"| RQ
    RQ -->|"Receive"| RA
    RQ -->|"Failed 3x"| DLQ_R

    RA -->|"Send: rework_requested"| DQ
    DQ -->|"Receive"| DA
    DQ -->|"Failed 3x"| DLQ_D

    DA -.->|"Best-effort"| JIRA
    RA -.->|"Best-effort"| JIRA
    DA --> GH
    RA --> GH

    style RQ fill:#FF9800,color:#fff
    style DQ fill:#2196F3,color:#fff
    style DLQ_R fill:#f44336,color:#fff
    style DLQ_D fill:#f44336,color:#fff
    style JIRA fill:#ccc,color:#333
```

**Status**: Not started. Recommended for production.
- New ticket discovery: still polls Jira (unchanged)
- Agent-to-agent handoff: SQS push (<1s)
- Jira: best-effort, display only
- Migration: ~130 lines, swap PriorityQueue for SQSQueue

---

## Option 4: Full Event-Driven (Webhooks + SQS)

```mermaid
graph TB
    subgraph "Event Sources"
        JIRA_WH["Jira Webhook<br/>ticket status changed"]
        GH_WH["GitHub Webhook<br/>PR created/updated"]
    end

    subgraph "API Gateway / Router"
        GW["FastAPI / API Gateway<br/>routes events to agents"]
    end

    subgraph "Agent Workers"
        DA["Dev Agent<br/>(HTTP handler)"]
        RA["Review Agent<br/>(HTTP handler)"]
    end

    SQS["SQS<br/>(buffer)"]

    JIRA_WH -->|POST /webhook/jira| GW
    GH_WH -->|POST /webhook/github| GW
    GW --> SQS
    SQS --> DA
    SQS --> RA

    style GW fill:#9C27B0,color:#fff
    style SQS fill:#FF9800,color:#fff
```

**Status**: Not started. Add on top of Option 3 if needed for scale.
- No polling at all -- fully event-driven
- Agents become stateless HTTP handlers (Lambda / Kubernetes)
- Requires: API Gateway, webhook config on Jira + GitHub, auth
- Option 3 infra is reused (SQS as buffer)

---

## Comparison

| | Option 1 (Now) | Option 2 (Local DB) | Option 3 (SQS) | Option 4 (Webhooks) |
|--|--|--|--|--|
| **Infra needed** | None | None | SQS queues | SQS + API Gateway + webhooks |
| **Handoff latency** | 0-30s | 0-5s | <1s | <1s |
| **Jira dependency** | Critical | Display only | Display only | Event source only |
| **Multi-machine** | No | No | Yes | Yes |
| **Message guarantee** | Retry + dead letter | DB file | SQS guaranteed | SQS guaranteed |
| **Code change** | Done | ~100 lines | ~130 lines + AWS | ~300 lines + infra |
| **Local testing** | Yes | Yes | Yes (ElasticMQ) | Hard |

## Recommended Path

```
POC (now)    → Option 1 ✅ DONE
Post-POC     → Option 3 (skip Option 2)
Production   → Option 3 + selective Option 4 (webhooks on top)
```
