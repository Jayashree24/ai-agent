"""Load team-specific agent definitions and reusable skills.

Agent definitions live in ``config/agents/definitions/{team}-{role}.md``.
Skills (reusable prompt modules) live in ``config/agents/skills/{skill}.md``.

Definitions have YAML frontmatter (name, description, model, skills) and
a body that becomes the SDK system prompt.  Skills referenced in frontmatter
are prepended to the body in order, producing a composed system prompt.

File naming convention:
  - ``definitions/ok-develop.md``  → OK team's development agent
  - ``definitions/ok-review.md``   → OK team's review agent
  - ``skills/dev.md``              → shared development workflow skill
  - ``skills/ui.md``               → React/JS conventions skill
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from src.tracing.logger import get_logger

log = get_logger(component="agent_loader")

_CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config" / "agents"
_DEFINITIONS_DIR = _CONFIG_DIR / "definitions"
_SKILLS_DIR = _CONFIG_DIR / "skills"


@dataclass(frozen=True)
class AgentDefinition:
    name: str
    description: str
    system_prompt: str
    skills: tuple[str, ...]


def _parse_md(path: Path) -> tuple[dict[str, str], str]:
    """Parse a markdown file into (frontmatter_dict, body_text).

    Handles simple ``key: value`` pairs and YAML-style list values::

        skills:
          - dev
          - go

    List items are joined into a comma-separated string so downstream
    code can parse them uniformly.
    """
    text = path.read_text(encoding="utf-8")
    frontmatter: dict[str, str] = {}
    body = text

    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if fm_match:
        current_key: str | None = None
        list_items: list[str] = []

        for line in fm_match.group(1).split("\n"):
            stripped = line.strip()
            if stripped.startswith("- "):
                if current_key is not None:
                    list_items.append(stripped[2:].strip())
                continue

            if current_key is not None and list_items:
                frontmatter[current_key] = ", ".join(list_items)
                list_items = []
                current_key = None

            if ":" in line:
                key, value = line.split(":", 1)
                key = key.strip()
                value = value.strip()
                if value:
                    frontmatter[key] = value
                    current_key = None
                else:
                    current_key = key

        if current_key is not None and list_items:
            frontmatter[current_key] = ", ".join(list_items)

        body = fm_match.group(2).strip()

    return frontmatter, body


def _parse_skills_list(raw: str) -> list[str]:
    """Parse a YAML-style inline list from frontmatter value.

    Handles both ``[dev, go]`` and multi-line ``- dev`` forms that
    were already joined into a single string by the simple parser.
    """
    raw = raw.strip()
    if not raw:
        return []
    raw = raw.strip("[]")
    return [s.strip().lstrip("- ") for s in raw.split(",") if s.strip()]


def _load_skill(skill_name: str) -> str:
    """Load a skill file and return its body (prompt text only)."""
    path = _SKILLS_DIR / f"{skill_name}.md"
    if not path.exists():
        log.warning("skill_not_found", skill=skill_name, path=str(path))
        return ""
    _, body = _parse_md(path)
    log.info("skill_loaded", skill=skill_name, prompt_chars=len(body))
    return body


def load_agent_definition(team: str, role: str) -> AgentDefinition | None:
    """Load ``config/agents/definitions/{team}-{role}.md`` and compose prompt.

    Skill files referenced in frontmatter are loaded from
    ``config/agents/skills/`` and prepended to the agent body.

    Returns ``None`` if the definition file does not exist, allowing the
    caller to fall back to a built-in default prompt.
    """
    path = _DEFINITIONS_DIR / f"{team}-{role}.md"
    if not path.exists():
        log.info("agent_definition_not_found", team=team, role=role, path=str(path))
        return None

    frontmatter, body = _parse_md(path)

    skill_names = _parse_skills_list(frontmatter.get("skills", ""))
    skill_prompts = [_load_skill(s) for s in skill_names]
    skill_prompts = [p for p in skill_prompts if p]

    composed_prompt = "\n\n".join([*skill_prompts, body]) if skill_prompts else body

    definition = AgentDefinition(
        name=frontmatter.get("name", f"{team}-{role}"),
        description=frontmatter.get("description", ""),
        system_prompt=composed_prompt,
        skills=tuple(skill_names),
    )

    log.info(
        "agent_definition_loaded",
        team=team,
        role=role,
        name=definition.name,
        skills=skill_names,
        prompt_chars=len(definition.system_prompt),
    )
    return definition
