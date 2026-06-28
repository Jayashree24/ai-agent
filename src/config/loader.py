from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


class ConfigLoader:
    """Loads and merges default config with team-specific overrides."""

    def __init__(self, config_dir: str | None = None):
        load_dotenv(override=True)
        self._config_dir = Path(config_dir or self._find_config_dir())
        self._default: dict[str, Any] = {}
        self._teams: dict[str, dict[str, Any]] = {}
        self._load_default()
        self._load_teams()

    @staticmethod
    def _find_config_dir() -> str:
        candidate = Path(__file__).resolve().parent.parent.parent / "config"
        if candidate.is_dir():
            return str(candidate)
        raise FileNotFoundError("Cannot locate config/ directory")

    def _load_default(self) -> None:
        # Check for alternate config file via environment variable
        config_file = os.environ.get("RAPTOR_CONFIG_FILE", "default.yaml")
        default_path = self._config_dir / config_file
        if default_path.exists():
            with open(default_path) as f:
                self._default = yaml.safe_load(f) or {}

    def _load_teams(self) -> None:
        teams_dir = self._config_dir / "teams"
        if not teams_dir.is_dir():
            return
        enabled = self._default.get("teams", {}).get("enabled") or []
        for team_file in teams_dir.glob("*.yaml"):
            with open(team_file) as f:
                data = yaml.safe_load(f) or {}
            team_name = data.get("team", team_file.stem)
            if enabled and team_name not in enabled:
                continue
            self._teams[team_name] = data

    @property
    def default(self) -> dict[str, Any]:
        return self._default

    @property
    def teams(self) -> list[dict[str, Any]]:
        return self._teams.values()

    def get_team_config(self, team_name: str) -> dict[str, Any]:
        if team_name not in self._teams:
            raise ValueError(f"No config found for team '{team_name}'")
        return self._teams[team_name]

    def list_teams(self) -> list[str]:
        return list(self._teams.keys())

    def get_env(self, key: str, default: str | None = None) -> str | None:
        return os.environ.get(key, default)

    def require_env(self, key: str) -> str:
        val = os.environ.get(key)
        if not val:
            raise EnvironmentError(f"Required environment variable '{key}' is not set")
        return val
