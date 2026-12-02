"""Agent profiles (<cwd>/.agents/*.md, DG_HOME/agents/*.md) and SKILL.md skills."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from ..core import paths
from ..core.config import DEFAULT_AGENT_TEMPLATES, Config
from ..core.markdown import parse_frontmatter
from .adapters import is_valid_effort, parse_profile_args, template_binary


@dataclass(frozen=True)
class AgentProfile:
    name: str
    agent: str
    description: str
    model: str | None
    mode: str | None
    instructions: str
    path: str
    effort: str | None = None
    args: tuple[str, ...] = ()
    args_error: str | None = None


def scan_profiles(cfg: Config, cwd: str | None = None) -> list[AgentProfile]:
    """Scan `<cwd>/.agents/*.md` then `DG_HOME/agents/*.md`; project-local wins on collision."""
    dirs: list[Path] = []
    if cwd:
        dirs.append(Path(cwd) / ".agents")
    dirs.append(paths.agents_dir())
    profiles: list[AgentProfile] = []
    seen: set[str] = set()
    for base in dirs:
        if not base.is_dir():
            continue
        for md in sorted(base.glob("*.md")):
            if md.name.startswith(".") or not md.is_file():
                continue
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = parse_frontmatter(text)
            underlying = meta.get("agent") or meta.get("provider")
            if not underlying:
                continue
            name = meta.get("name") or md.stem
            if name in seen:
                continue
            seen.add(name)
            raw_mode = meta.get("mode")
            mode = raw_mode if raw_mode in ("read_only", "workspace_write") else None
            raw_effort = meta.get("effort")
            effort = raw_effort if is_valid_effort(raw_effort) else None
            parsed_args, args_err = parse_profile_args(meta.get("args"))
            profiles.append(
                AgentProfile(
                    name=name,
                    agent=underlying,
                    description=meta.get("description", ""),
                    model=meta.get("model"),
                    mode=mode,
                    instructions=body.strip(),
                    path=str(md.resolve()),
                    effort=effort,
                    args=parsed_args,
                    args_error=args_err,
                )
            )
    return profiles


def _parse_skill_md(md_path: Path) -> tuple[str, str]:
    text = md_path.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_frontmatter(text)
    description = meta.get("description")
    if not description:
        for line in body.splitlines():
            s = line.strip()
            if s and not s.startswith("---"):
                description = s[:200]
                break
    return meta.get("name") or md_path.parent.name, description or ""


def scan_skills(cfg: Config) -> tuple[list[dict[str, Any]], list[str]]:
    dirs = cfg.resolved_skills_dirs()
    skills: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in dirs:
        bp = Path(base)
        if not bp.is_dir():
            continue
        for entry in sorted(bp.iterdir()):
            md = entry / "SKILL.md"
            if not entry.is_dir() or not md.is_file() or entry.name.startswith("."):
                continue
            try:
                name, desc = _parse_skill_md(md)
            except OSError:
                continue
            if name not in seen:
                seen.add(name)
                skills.append({"name": name, "description": desc, "dir": str(entry.resolve())})
    return skills, dirs


def _default_agent(templates: dict[str, str]) -> str | None:
    preferred = list(DEFAULT_AGENT_TEMPLATES)
    ordered = preferred + sorted(set(templates) - set(preferred))
    return next(
        (n for n in ordered if n in templates and shutil.which(template_binary(templates[n]))),
        None,
    )


def list_skills(cfg: Config) -> dict[str, Any]:
    skills, dirs = scan_skills(cfg)
    profiles = [
        {
            "name": p.name,
            "agent": p.agent,
            "model": p.model,
            "mode": p.mode,
            "description": p.description,
            "effort": p.effort,
            "args": list(p.args),
        }
        for p in scan_profiles(cfg)
    ]
    return {"ok": True, "skills": skills, "dirs": dirs, "profiles": profiles}


def run_skill(
    cfg: Config, manager: Any, name: str, args: str | None = None, cwd: str | None = None
) -> dict[str, Any]:
    skills, _ = scan_skills(cfg)
    match = next((s for s in skills if s["name"] == name or Path(s["dir"]).name == name), None)
    if match is None:
        return {
            "ok": False,
            "error": f"skill not found: {name}",
            "available": [s["name"] for s in skills],
            "hint": "pick one of `available` (see skill.list) and retry.",
        }
    prompt = (Path(match["dir"]) / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    prompt += "\n\n## User request\n" + (args or "")
    agent = _default_agent(cfg.resolved_agents())
    if agent is None:
        return {
            "ok": False,
            "error": "no agent CLI is available on this machine",
            "hint": "install opencode/codex/claude.",
        }
    payload = manager.start(agent, prompt, cwd=cwd, skill=match["name"])
    if payload.get("ok"):
        payload.update(skill=match["name"], agent=agent)
    return payload


def register(server: Any, cfg: Config, manager: Any) -> None:
    server.register_tool(
        list_skills,
        cfg,
        name="skill.list",
        title="List skills",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        description=(
            "List installed SKILL.md skills & agent profiles: "
            "{ok, skills: [{name, description, dir}], dirs, profiles}."
        ),
    )
    server.register_tool(
        run_skill,
        cfg,
        manager,
        name="skill.run",
        title="Run skill",
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
        description=(
            "Run a skill as an async agent job (injects SKILL.md + args). "
            "Returns job.start payload."
        ),
    )
