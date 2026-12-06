"""Reusable on-demand Project & Global Skills for Chege Agent.

Discovers markdown skill playbooks under:
  1. `<workspace>/.chege/skills/<name>/SKILL.md` or `<workspace>/.chege/skills/<name>.md`
  2. `<data_dir>/skills/<name>/SKILL.md` or `<data_dir>/skills/<name>.md` (optional global)

Only a compact 1-line index (name + description) is injected into the system
prompt; the agent loads the full instructions on demand via `read_skill`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from pydantic import BaseModel, Field

from chege_agent.core.config import get_settings
from chege_agent.security.scrubber import scrub_secrets
from chege_agent.tools.base import BaseTool, RiskLevel, ToolContext, ToolResult

MAX_SKILL_BYTES = 50 * 1024  # 50 KB safety cap


@dataclass
class SkillMeta:
    name: str
    description: str
    path: Path
    scope: str  # "project" | "global"


def _parse_frontmatter(text: str, fallback_name: str) -> tuple[str, str]:
    """Parse lightweight YAML frontmatter (`name`, `description`) without PyYAML."""
    name = fallback_name
    description = ""

    lines = text.splitlines()
    body_start = 0
    if lines and lines[0].strip() == "---":
        for idx in range(1, min(len(lines), 40)):
            if lines[idx].strip() == "---":
                body_start = idx + 1
                for fm_line in lines[1:idx]:
                    if ":" not in fm_line:
                        continue
                    key, val = fm_line.split(":", 1)
                    k = key.strip().lower()
                    v = val.strip().strip('"').strip("'")
                    if k == "name" and v:
                        name = v
                    elif k == "description" and v:
                        description = v
                break

    if not description:
        for line in lines[body_start:]:
            clean = line.strip().lstrip("#").strip()
            if clean:
                description = clean[:160]
                break
    return name, description or "Reusable workflow instructions."


def _scan_skills_dir(base_dir: Path, scope: str) -> list[SkillMeta]:
    try:
        if not base_dir.exists() or not base_dir.is_dir():
            return []
        resolved_base = base_dir.resolve()
    except OSError:
        return []
    found: list[SkillMeta] = []

    candidates: list[tuple[str, Path]] = []
    try:
        entries = sorted(base_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    for entry in entries:
        try:
            resolved = entry.resolve()
            if not resolved.is_relative_to(resolved_base):
                continue
        except OSError:
            continue
        if entry.is_dir():
            skill_md = entry / "SKILL.md"
            if skill_md.is_file():
                candidates.append((entry.name, skill_md))
        elif entry.is_file() and entry.suffix.lower() == ".md":
            candidates.append((entry.stem, entry))

    for fallback_name, path in candidates:
        try:
            # Resolve the target file itself so symlinked SKILL.md files cannot escape base_dir.
            resolved_file = path.resolve()
            if not resolved_file.is_relative_to(resolved_base):
                continue
            if resolved_file.stat().st_size > MAX_SKILL_BYTES:
                continue
            text = resolved_file.read_text(encoding="utf-8", errors="replace")
            name, desc = _parse_frontmatter(text, fallback_name)
            name = re.sub(r"[^a-zA-Z0-9._-]", "-", name).strip("-") or fallback_name
            found.append(SkillMeta(name=name, description=desc, path=resolved_file, scope=scope))
        except OSError:
            continue
    return found


def discover_skills(workspace_root: Path, global_skills_dir: Path | None = None) -> dict[str, SkillMeta]:
    """Return discovered skills keyed by name (project skills override global skills)."""
    skills: dict[str, SkillMeta] = {}
    g_dir = global_skills_dir if global_skills_dir is not None else (get_settings().data_dir / "skills")
    for meta in _scan_skills_dir(g_dir, "global"):
        skills[meta.name] = meta
    for meta in _scan_skills_dir(workspace_root / ".chege" / "skills", "project"):
        skills[meta.name] = meta
    return skills


class ReadSkillInput(BaseModel):
    name: str = Field(description="Name of the skill to load from the Available Skills list.")


class ReadSkillTool(BaseTool):
    name = "read_skill"
    description = "Load the full instructions of a project or global skill playbook on demand."
    risk = RiskLevel.READ
    args_model = ReadSkillInput

    async def run(self, ctx: ToolContext, args: ReadSkillInput) -> ToolResult:
        skills = discover_skills(ctx.workspace_root)
        target = (args.name or "").strip()
        meta = skills.get(target)
        if not meta:
            available = ", ".join(sorted(skills.keys())) or "(none)"
            return ToolResult(
                content=f"ERROR: Skill '{target}' not found. Available skills: {available}",
                is_error=True,
            )
        try:
            content = meta.path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return ToolResult(content=f"ERROR reading skill '{target}': {exc}", is_error=True)

        clean = scrub_secrets(content[:MAX_SKILL_BYTES])
        return ToolResult(content=f"# Skill: {meta.name} ({meta.scope})\n\n{clean}")
