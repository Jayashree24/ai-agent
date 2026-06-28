from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


class TicketStatus(str, enum.Enum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    STAGE_RUNNING = "stage_running"
    STAGE_FAILED = "stage_failed"
    PR_CREATED = "pr_created"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class TicketState:
    """Tracks a single ticket through the entire workflow pipeline."""

    ticket_id: str
    ticket_key: str
    priority: int
    team: str
    ticket_data: dict[str, Any]

    repo_name: str | None = None
    repo_url: str | None = None
    default_branch: str | None = None

    status: TicketStatus = TicketStatus.QUEUED
    current_stage: str | None = None
    current_stage_index: int = 0
    retry_count: int = 0
    workspace_path: str | None = None
    branch_name: str | None = None
    correlation_id: str | None = None

    stage_outputs: dict[str, Any] = field(default_factory=dict)
    error_log: list[str] = field(default_factory=list)

    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat()

    def record_error(self, msg: str) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        self.error_log.append(f"[{ts}] {msg}")
        self.touch()
