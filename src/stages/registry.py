from __future__ import annotations

from src.stages.base import BaseStage


class StageRegistry:
    """Central lookup for available stages.  Stages self-register by name
    so the orchestrator can resolve workflow configs at runtime."""

    def __init__(self) -> None:
        self._stages: dict[str, BaseStage] = {}

    def register(self, stage: BaseStage) -> None:
        if stage.name in self._stages:
            raise ValueError(f"Stage '{stage.name}' is already registered")
        self._stages[stage.name] = stage

    def get(self, name: str) -> BaseStage:
        if name not in self._stages:
            available = ", ".join(self._stages.keys()) or "(none)"
            raise KeyError(
                f"Stage '{name}' not found. Available: {available}"
            )
        return self._stages[name]

    def list_stages(self) -> list[str]:
        return list(self._stages.keys())
