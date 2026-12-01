"""skill.* tools (M2): scan SKILL.md dirs and run a skill as an agent job.

skill.list scans cfg.skillsDirs (default: ~/.agents/skills), parsing each
<dir>/SKILL.md frontmatter for name/description (falling back to the first
line when there is no frontmatter). skill.run is sugar over job.start: the
prompt is the skill's full SKILL.md text followed by "## User request" + args,
handed to the default agent CLI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from ..config import Config
from .jobs import DEFAULT_AGENT_TEMPLATES, JobManager, template_binary

DEFAULT_SKILLS_DIRS = ["~/.agents/skills"]

_LIST_DESC = (
    "List the agent skills installed on this Mac: scans the configured skillsDirs "
    "(default ~/.agents/skills) and parses each SKILL.md frontmatter (name + "
    "description; falls back to the first line when there is no frontmatter). Takes "
    "no arguments. Returns {ok, skills: [{name, description, dir}], dirs: "
    "[scanned paths]}. Run a skill with skill.run. Read-only."
)
_RUN_DESC = (
    "Run an installed skill as an async agent job (sugar over job.start): the prompt "
    "is the skill's full SKILL.md text followed by a '## User request' section "
    "containing `args`, handed to the default agent CLI (first available of "
    "opencode/codex/claude, or any configured `agents` template). Returns the same "
    "payload as job.start: {ok, job_id, log_path, state: running|queued, "
    "queued_behind?}; poll with job.status. Unknown skill returns {ok:false, error, "
    "available: [names]}. `cwd` must be an existing directory."
)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_KEY_RE = re.compile(r"^([A-Za-z_][\w-]*):\s*(.*)$")


def _frontmatter_value(block: str, key: str) -> str | None:
    """Extract a scalar or folded (>- / >) value for `key` from a YAML frontmatter block."""
    lines = block.splitlines()
    for i, line in enumerate(lines):
        m = _KEY_RE.match(line)
        if not m or m.group(1) != key:
            continue
        value = m.group(2).strip()
        if value in (">-", ">", "|", "|-", ""):
            collected: list[str] = []
            for cont in lines[i + 1 :]:
                if cont.strip() and not cont.startswith((" ", "\t")):
                    break  # next top-level key
                if cont.strip():
                    collected.append(cont.strip())
            value = " ".join(collected)
        return value.strip().strip("\"'") or None
    return None


def _parse_skill_md(md_path: Path) -> tuple[str, str]:
    """Return (name, description) for one SKILL.md; name falls back to the dir name."""
    text = md_path.read_text(encoding="utf-8", errors="replace")
    name = description = None
    fm = _FRONTMATTER_RE.match(text)
    if fm:
        name = _frontmatter_value(fm.group(1), "name")
        description = _frontmatter_value(fm.group(1), "description")
    if not description:  # no frontmatter (or no description): first non-empty line
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("---"):
                description = stripped[:200]
                break
    return name or md_path.parent.name, description or ""


def scan_skills(cfg: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """Scan all configured skill dirs. First dir wins on duplicate names."""
    dirs = [os.path.expanduser(d) for d in (cfg.skillsDirs or DEFAULT_SKILLS_DIRS)]
    skills: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in dirs:
        base_path = Path(base)
        if not base_path.is_dir():
            continue
        for entry in sorted(base_path.iterdir()):
            md = entry / "SKILL.md"
            if not entry.is_dir() or not md.is_file() or entry.name.startswith("."):
                continue
            try:
                name, description = _parse_skill_md(md)
            except OSError:
                continue
            if name in seen:
                continue
            seen.add(name)
            skills.append({"name": name, "description": description, "dir": str(entry.resolve())})
    return skills, dirs


def _default_agent(templates: dict[str, str]) -> str | None:
    """First usable agent: preferred CLIs first, then any configured template."""
    for candidate in ("opencode", "codex", "claude"):
        if candidate in templates and shutil.which(template_binary(templates[candidate])):
            return candidate
    for name in sorted(templates):
        if shutil.which(template_binary(templates[name])):
            return name
    return None


def run_skill(
    cfg: Config, manager: JobManager, name: str, args: str | None = None, cwd: str | None = None
) -> dict[str, Any]:
    skills, _ = scan_skills(cfg)
    match = next(
        (s for s in skills if s["name"] == name or Path(s["dir"]).name == name), None
    )
    if match is None:
        return {
            "ok": False,
            "error": f"skill not found: {name}",
            "available": [s["name"] for s in skills],
            "hint": "pick one of `available` (see skill.list) and retry.",
        }
    md_text = (Path(match["dir"]) / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    prompt = md_text + "\n\n## User request\n" + (args or "")
    templates = {**DEFAULT_AGENT_TEMPLATES, **cfg.agents}
    agent = _default_agent(templates)
    if agent is None:
        return {
            "ok": False,
            "error": "no agent CLI is available on this machine",
            "hint": "install opencode/codex/claude or add a working template to config `agents`.",
        }
    payload = manager.start(agent, prompt, cwd=cwd, skill=match["name"])
    if payload.get("ok"):
        payload["skill"] = match["name"]
        payload["agent"] = agent
    return payload


def register(server: MCPServer, cfg: Config, manager: JobManager) -> None:
    @server.tool(
        name="skill.list",
        title="List skills",
        description=_LIST_DESC,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    def skill_list() -> str:
        try:
            skills, dirs = scan_skills(cfg)
            payload: dict[str, Any] = {"ok": True, "skills": skills, "dirs": dirs}
        except Exception as exc:  # structured error, never a bare exception (convention 2)
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="skill.run",
        title="Run skill",
        description=_RUN_DESC,
        annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False),
    )
    def skill_run(name: str, args: str | None = None, cwd: str | None = None) -> str:
        try:
            payload = run_skill(cfg, manager, name, args=args, cwd=cwd)
        except Exception as exc:
            payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return json.dumps(payload, ensure_ascii=False)
