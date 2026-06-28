from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class StageContext:
    """Immutable context passed between stages. Each stage can read all
    prior stage outputs from ``stage_data``."""

    ticket_id: str
    ticket_data: dict[str, Any]
    workspace_path: str
    team_config: dict[str, Any]
    repo_url: str
    repo_name: str
    default_branch: str
    branch_name: str
    correlation_id: str
    stage_data: dict[str, Any] = field(default_factory=dict)


@dataclass
class StageResult:
    """Returned by every stage to signal success/failure and carry output
    data forward."""

    success: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    retry: bool = False


class BaseStage(ABC):
    """Contract every stage must fulfil.  The orchestrator only knows this
    interface, making stages interchangeable and independently deployable."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique identifier used in workflow configs (e.g. 'development')."""

    @abstractmethod
    def execute(self, ctx: StageContext) -> StageResult:
        """Run the stage logic. Must be idempotent for safe retries."""
