"""Structured agent CLI adapters (codex, opencode, claude) + JSON Schema checks."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..core import paths
from ..core.config import DEFAULT_AGENT_TEMPLATES, Config
from ..core.markdown import atomic_write

MAX_RESULT_CHARS = 16384
_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_JSON_TYPES: dict[str, type[Any] | tuple[type[Any], ...]] = {
    "object": dict,
    "array": list,
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


def template_binary(template: str) -> str:
    try:
        return shlex.split(template.replace("{prompt}", "x"))[0]
    except ValueError:
        return template.split()[0] if template.split() else ""


def is_native_agent(cfg: Config, agent: str) -> bool:
    """Use native structured CLI mode only when `agent` still uses its built-in template."""
    return (
        agent in DEFAULT_AGENT_TEMPLATES
        and cfg.resolved_agents().get(agent) == DEFAULT_AGENT_TEMPLATES[agent]
    )


def check_agent_spec(cfg: Config, agent: str) -> tuple[str | None, dict[str, Any] | None]:
    templates = cfg.resolved_agents()
    if agent not in templates:
        return None, {
            "ok": False,
            "error": f"unknown agent: {agent!r}",
            "available_agents": sorted(templates),
            "hint": "pick an available agent or add a `{prompt}` template to config `agents`.",
        }
    tmpl = templates[agent]
    if "{prompt}" not in tmpl:
        return None, {"ok": False, "error": f"agents.{agent} template must contain {{prompt}}"}
    binary = agent if is_native_agent(cfg, agent) else template_binary(tmpl)
    if not binary:
        return None, {"ok": False, "error": f"agents.{agent} template is not a valid shell command"}
    if shutil.which(binary) is None:
        return None, {
            "ok": False,
            "error": f"agent CLI not found: {binary}",
            "hint": f"install it or override config `agents.{agent}`.",
        }
    return tmpl, None


def build_agent_command(
    cfg: Config,
    row: dict[str, Any],
    *,
    session_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Return `(shell_command, env_extra)` for executing one queued agent job."""
    agent = str(row["agent"])
    prompt = str(row["prompt"])
    mode = str(row.get("mode") or "workspace_write")
    model = row.get("model") or None
    job_id = str(row["id"])
    schema_raw = row.get("output_schema")

    if is_native_agent(cfg, agent):
        if agent == "codex":
            sandbox = "read-only" if mode == "read_only" else "workspace-write"
            last_path = paths.job_last_path(job_id)
            argv = ["codex", "exec"]
            if session_id:
                argv.append("resume")
            argv.extend(["--skip-git-repo-check", "--json", "-o", str(last_path)])
            if session_id:
                argv.extend(["-c", f'sandbox_mode="{sandbox}"'])
            else:
                argv.extend(["-s", sandbox])
            if model:
                argv.extend(["-m", str(model)])
            if schema_raw:
                schema_path = paths.job_schema_path(job_id)
                atomic_write(schema_path, str(schema_raw))
                argv.extend(["--output-schema", str(schema_path)])
            if session_id:
                argv.append(session_id)
            argv.append(prompt)
            return shlex.join(argv), {}

        if agent == "opencode":
            argv = ["opencode", "run", "--format", "json"]
            if session_id:
                argv.extend(["-s", session_id])
            if model:
                argv.extend(["-m", str(model)])
            if mode == "read_only":
                argv.extend(["--agent", "plan"])
            argv.append(prompt)
            return shlex.join(argv), {}

        if agent == "claude":
            perm = "plan" if mode == "read_only" else "acceptEdits"
            argv = ["claude", "-p", "--output-format", "json", "--permission-mode", perm]
            if session_id:
                argv.extend(["--resume", session_id])
            if model:
                argv.extend(["--model", str(model)])
            argv.append(prompt)
            return shlex.join(argv), {}

    tmpl = cfg.resolved_agents()[agent]
    inner = tmpl.replace("{prompt}", shlex.quote(prompt))
    extra = {"DG_JOB_MODE": mode}
    if session_id:
        extra["DG_RESUME_SESSION_ID"] = session_id
    if model:
        extra["DG_MODEL"] = str(model)
    return inner, extra


def _parse_json_lines(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        with contextlib.suppress(ValueError):
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
    return events


def parse_job_output(cfg: Config, row: dict[str, Any]) -> tuple[str | None, str]:
    """Extract `(session_id, clean_result_text)` from a completed job's log/sidecars."""
    job_id = str(row["id"])
    agent = str(row["agent"])
    try:
        raw = Path(row["log_path"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw = ""
    raw_tail = raw.strip()[-MAX_RESULT_CHARS:]
    events = _parse_json_lines(raw)

    session_id: str | None = None
    for ev in events:
        for key in ("thread_id", "session_id", "sessionID"):
            if isinstance(ev.get(key), str) and ev[key]:
                session_id = ev[key]
                break
        if session_id:
            break

    if is_native_agent(cfg, agent):
        if agent == "codex":
            last_path = paths.job_last_path(job_id)
            if last_path.is_file():
                last = last_path.read_text(encoding="utf-8", errors="replace").strip()
                if last:
                    return session_id, last[:MAX_RESULT_CHARS]
            msgs = [
                str(ev["item"].get("text", ""))
                for ev in events
                if isinstance(ev.get("item"), dict) and ev["item"].get("type") == "agent_message"
            ]
            joined = "\n".join(m for m in msgs if m).strip()
            return session_id, (joined or raw_tail)[:MAX_RESULT_CHARS]

        if agent == "opencode":
            parts = [
                str(ev["part"].get("text", ""))
                for ev in events
                if ev.get("type") == "text" and isinstance(ev.get("part"), dict)
            ]
            joined = "".join(parts).strip()
            if not joined:
                joined = "\n".join(
                    str(ev["text"]) for ev in events if isinstance(ev.get("text"), str)
                ).strip()
            return session_id, (joined or raw_tail)[:MAX_RESULT_CHARS]

        if agent == "claude":
            for ev in reversed(events):
                if isinstance(ev.get("result"), str):
                    return session_id, ev["result"][:MAX_RESULT_CHARS]
            return session_id, raw_tail

    for ev in reversed(events):
        if "dg_result" in ev:
            sid = ev.get("session_id")
            return (sid if isinstance(sid, str) and sid else None), str(ev["dg_result"])[
                :MAX_RESULT_CHARS
            ]
    return session_id, raw_tail


def extract_json_value(text: str) -> tuple[bool, Any, str]:
    """Parse JSON from raw response text or a fenced JSON code block."""
    s = text.strip()
    if not s:
        return False, None, "empty response"
    with contextlib.suppress(ValueError):
        return True, json.loads(s), ""
    if m := _FENCE_RE.search(s):
        with contextlib.suppress(ValueError):
            return True, json.loads(m.group(1)), ""
    dec = json.JSONDecoder()
    for idx, ch in enumerate(s):
        if ch in "{[":
            with contextlib.suppress(ValueError):
                val, _ = dec.raw_decode(s[idx:])
                return True, val, ""
    return False, None, "response is not valid JSON"


def validate_json_schema(value: Any, schema: Mapping[str, Any], path: str = "$") -> str | None:
    """Validate common JSON Schema structural keywords; return error string or None."""
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: expected one of {schema['enum']!r}, got {value!r}"
    if "type" in schema:
        types_spec = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        matched = False
        for tname in types_spec:
            py_t = _JSON_TYPES.get(str(tname))
            if py_t is None:
                matched = True
                break
            if tname in ("number", "integer") and isinstance(value, bool):
                continue
            if isinstance(value, py_t):
                matched = True
                break
        if not matched:
            return f"{path}: expected {schema['type']!r}, got {type(value).__name__}"
    if isinstance(value, dict):
        for req in schema.get("required") or ():
            if req not in value:
                return f"{path}: missing required key {req!r}"
        props = schema.get("properties") or {}
        for k, sub in props.items():
            if (
                k in value
                and isinstance(sub, Mapping)
                and (err := validate_json_schema(value[k], sub, f"{path}.{k}"))
            ):
                return err
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                return f"{path}: unexpected keys {sorted(extra)}"
    elif isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        for i, item in enumerate(value):
            if err := validate_json_schema(item, schema["items"], f"{path}[{i}]"):
                return err
    return None
