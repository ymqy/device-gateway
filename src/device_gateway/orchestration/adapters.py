"""Structured agent CLI adapters (codex, opencode, claude) + JSON Schema checks."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..core import paths
from ..core.config import DEFAULT_AGENT_TEMPLATES, Config
from ..core.markdown import atomic_write
from ..guard import shell_policy

MAX_RESULT_CHARS = 16384
_EFFORT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
#: Common reasoning effort / variant tokens surfaced as UI datalist hints (not a closed enum).
EFFORT_SUGGESTIONS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
    "thinking",
)
_DISALLOWED_PROFILE_EXACT = frozenset(
    {
        "--",
        "-s",
        "-o",
        "--output-last-message",
        "--output-schema",
        "danger-full-access",
        "bypassPermissions",
        "--auto",
        "--json",
    }
)
_DISALLOWED_PROFILE_PREFIXES = (
    "--dangerously-",
    "--sandbox",
    "--permission-mode",
    "--agent",
    "--output-format",
    "--format",
)
_DISALLOWED_PROFILE_SUBSTRS = ("sandbox_mode", "approval_policy", "sandbox_permissions")


def is_valid_effort(value: Any) -> bool:
    """Accept any safe model-native effort/variant/budget token (no whitespace/quotes/#)."""
    return isinstance(value, str) and bool(_EFFORT_RE.fullmatch(value))


def parse_profile_args(raw: str | None) -> tuple[tuple[str, ...], str | None]:
    """Parse Profile CLI `args` with shlex and reject sandbox/protocol overrides."""
    if not raw or not raw.strip():
        return (), None
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        return (), f"invalid shell quoting in args: {exc}"
    for tok in tokens:
        if (
            tok in _DISALLOWED_PROFILE_EXACT
            or tok.startswith(_DISALLOWED_PROFILE_PREFIXES)
            or any(sub in tok for sub in _DISALLOWED_PROFILE_SUBSTRS)
        ):
            return (), f"disallowed sandbox/protocol flag in profile args: {tok!r}"
    return tuple(tokens), None


def decode_extra_args(raw: Any) -> list[str]:
    """Decode `extra_args` from DB JSON string or Python sequence into a list of CLI tokens."""
    if not raw:
        return []
    if isinstance(raw, str):
        with contextlib.suppress(ValueError):
            raw = json.loads(raw)
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x)]
    return []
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


def is_builtin_shell(cfg: Config, agent: str) -> bool:
    """Built-in policy-gated shell agent (`agent='shell'`, no config override)."""
    return agent == "shell" and "shell" not in cfg.agents


def check_agent_spec(cfg: Config, agent: str) -> tuple[str | None, dict[str, Any] | None]:
    templates = cfg.resolved_agents()
    if is_builtin_shell(cfg, agent):
        return None, None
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
    effort = row.get("effort") or None
    extra_args = decode_extra_args(row.get("extra_args"))
    job_id = str(row["id"])
    schema_raw = row.get("output_schema")

    if is_builtin_shell(cfg, agent):
        decision = shell_policy.evaluate(prompt, cfg.policy)
        if decision.action == "deny":
            return ("echo denied by policy >&2; exit 126", {})
        env = shell_policy.shell_env(cfg.policy)
        return (decision.cmd, {"PATH": env["PATH"]} if "PATH" in env else {})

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
            if effort:
                argv.extend(["-c", f'model_reasoning_effort="{effort}"'])
            if schema_raw:
                schema_path = paths.job_schema_path(job_id)
                atomic_write(schema_path, str(schema_raw))
                argv.extend(["--output-schema", str(schema_path)])
            if extra_args:
                argv.extend(extra_args)
            argv.append("--")
            if session_id:
                argv.append(session_id)
            argv.append(prompt)
            return shlex.join(argv), {}

        if agent == "opencode":
            argv = ["opencode", "run", "--format", "json"]
            if session_id:
                argv.extend(["-s", session_id])
            eff_model = str(model) if model else None
            if effort and eff_model and "#" not in eff_model:
                eff_model = f"{eff_model}#{effort}"
            if eff_model:
                argv.extend(["-m", eff_model])
            if mode == "read_only":
                argv.extend(["--agent", "plan"])
            if extra_args:
                argv.extend(extra_args)
            argv.extend(["--", prompt])
            env = {"DG_EFFORT": str(effort)} if effort else {}
            return shlex.join(argv), env

        if agent == "claude":
            perm = "plan" if mode == "read_only" else "acceptEdits"
            argv = ["claude", "-p", "--output-format", "json", "--permission-mode", perm]
            if session_id:
                argv.extend(["--resume", session_id])
            if model:
                argv.extend(["--model", str(model)])
            if effort:
                argv.extend(["--effort", str(effort)])
            if extra_args:
                argv.extend(extra_args)
            argv.extend(["--", prompt])
            return shlex.join(argv), {}

    tmpl = cfg.resolved_agents()[agent]
    args_str = shlex.join(extra_args) if extra_args else ""
    templated = tmpl.replace("{args}", args_str) if "{args}" in tmpl else tmpl
    inner = templated.replace("{prompt}", shlex.quote(prompt))
    if args_str and "{args}" not in tmpl:
        inner = f"{inner} {args_str}"
    extra = {"DG_JOB_MODE": mode}
    if session_id:
        extra["DG_RESUME_SESSION_ID"] = session_id
    if model:
        extra["DG_MODEL"] = str(model)
    if effort:
        extra["DG_EFFORT"] = str(effort)
    if args_str:
        extra["DG_EXTRA_ARGS"] = args_str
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

    if is_builtin_shell(cfg, agent):
        return None, raw_tail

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


# --- live progress & failure classification ------------------------------------------

_PROGRESS_TAIL_BYTES = 32 * 1024
_FAILURE_TAIL_BYTES = 4 * 1024
_MILESTONE_LIMIT = 80
_AUTH_INDICATORS = (
    "not logged in",
    "login required",
    "authentication failed",
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "token expired",
    "please login",
)
_QUOTA_INDICATORS = (
    "rate limit",
    "rate_limit",
    "insufficient_quota",
    "quota exceeded",
    "usage limit",
)
# Numeric HTTP status codes only in explicit context (not bare "401"/"429" substrings).
_HTTP_401_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?|error(?:\s+code)?|code)"
    r"\s*[:=]?\s*401\b|\b401\s+unauthorized\b",
    re.IGNORECASE,
)
_HTTP_429_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?|error(?:\s+code)?|code)"
    r"\s*[:=]?\s*429\b|\b429\s+(?:too\s+many\s+requests|rate)",
    re.IGNORECASE,
)


def _read_tail(path_str: str, max_bytes: int) -> str:
    """Read up to `max_bytes` from end; drop severed leading partial line if truncated."""
    try:
        with open(path_str, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    if size > max_bytes and "\n" in text:
        text = text.split("\n", 1)[1]
    return text


def _clip(text: str, limit: int = _MILESTONE_LIMIT) -> str:
    s = " ".join(str(text).split())
    return s if len(s) <= limit else s[:limit].rstrip()


def _event_text(src: dict[str, Any]) -> str:
    for key in ("text", "result", "message", "output", "detail"):
        val = src.get(key)
        if isinstance(val, str) and val.strip():
            return val
    content = src.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = [
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type", "text") == "text"
        ]
        if joined := " ".join(p for p in parts if p.strip()):
            return joined
    return ""


def _tool_name(*sources: dict[str, Any]) -> str:
    for src in sources:
        for key in ("name", "tool", "tool_name", "function", "server", "command"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, dict) and isinstance(val.get("name"), str):
                return val["name"]
    return "tool"


def _kind_milestones(src: dict[str, Any], kind: str) -> list[str]:
    """Map one normalized event/sub-event to `<=80`-char milestone(s)."""
    kind = kind.strip()
    if kind == "command_execution":
        return [_clip("cmd: " + str(src.get("command") or src.get("cmd") or ""))]
    if kind == "file_change":
        return ["file_change"]
    if kind in ("mcp_tool_call", "tool_call", "tool_use", "tool"):
        return [_clip("tool: " + _tool_name(src))]
    if kind == "reasoning":
        return ["reasoning"]
    if kind in ("agent_message", "text", "assistant", "result", "message"):
        txt = _event_text(src)
        return [_clip("msg: " + txt)] if txt.strip() else []
    if kind in ("step_start", "step"):
        return ["step"]
    return []


def _event_milestones(agent: str, ev: dict[str, Any]) -> list[str]:
    """Map one raw JSON event to ordered `<=80`-char progress milestones.

    Sequential inspection: codex `item`, opencode `part`, Claude `message.content`
    blocks in exact order; top-level `ev` only when no sub-container matched.
    """
    _ = agent
    out: list[str] = []
    consumed = False
    etype = str(ev.get("type") or "")
    item = ev.get("item") if isinstance(ev.get("item"), dict) else None
    if item is not None:
        consumed = True
        out.extend(_kind_milestones(item, str(item.get("type") or etype)))
    part = ev.get("part") if isinstance(ev.get("part"), dict) else None
    if part is not None:
        consumed = True
        kind = str(part.get("type") or part.get("kind") or etype)
        out.extend(_kind_milestones(part, kind))
    msg = ev.get("message") if isinstance(ev.get("message"), dict) else None
    if msg is not None:
        consumed = True
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        blocks = [b for b in content if isinstance(b, dict)]
        if blocks:
            for block in blocks:
                out.extend(_kind_milestones(block, str(block.get("type") or "")))
        else:
            out.extend(_kind_milestones(msg, str(msg.get("type") or etype)))
    if not consumed:
        out.extend(_kind_milestones(ev, etype))
    return out


def extract_job_progress(
    cfg: Config, row: dict[str, Any], max_items: int = 5
) -> list[str]:
    """Distill a sanitized live-progress trail from the tail of a job log.

    Returns up to `max_items` concise `<=80`-char milestones; consecutive duplicates
    are collapsed. JSONL events (codex/opencode/claude/...) map to `cmd:`/`tool:`/
    `msg:`/`step`/`reasoning`/`file_change` milestones; otherwise stripped non-empty
    text lines are used. `cfg` is accepted for caller symmetry/agent resolution.
    """
    _ = cfg
    log_path = str(row.get("log_path") or "")
    tail = _read_tail(log_path, _PROGRESS_TAIL_BYTES)
    if not tail:
        return []
    agent = str(row.get("agent") or "")
    events = _parse_json_lines(tail)
    items: list[str] = []
    if events:
        for ev in events:
            items.extend(_event_milestones(agent, ev))
    else:
        for line in tail.splitlines():
            stripped = line.strip()
            if stripped:
                items.append(stripped[:_MILESTONE_LIMIT])
    deduped: list[str] = []
    for item in items:
        if not deduped or deduped[-1] != item:
            deduped.append(item)
    return deduped[-max_items:] if max_items > 0 else []


def _json_error_strings(events: list[dict[str, Any]]) -> list[str]:
    """Collect error/message strings from JSON error events."""
    out: list[str] = []
    for ev in events:
        etype = str(ev.get("type") or "").lower()
        is_err = "error" in etype or "failed" in etype or etype == "result"
        for key in ("error", "message", "msg", "detail"):
            val = ev.get(key)
            if not (is_err or key == "error"):
                continue
            if isinstance(val, str) and val.strip():
                out.append(val)
            elif isinstance(val, dict):
                msg = val.get("message") or val.get("type")
                if isinstance(msg, str) and msg.strip():
                    out.append(msg)
    return out


_AVAILABLE_CLAUSE_RE = re.compile(
    r"((?:available:|expected one of\b|choose from\b)[^\r\n]+)",
    re.IGNORECASE,
)


def _extract_available_efforts(lines: list[str]) -> str:
    for raw in lines:
        if m := _AVAILABLE_CLAUSE_RE.search(raw):
            return _clip(m.group(1).rstrip('"} '), 120)
    return ""


def _is_unsupported_effort_error(haystack: str) -> bool:
    if (
        "has no variants" in haystack
        or "cannot select a variant before selecting a model" in haystack
        or ("variant " in haystack and "is not available for" in haystack)
    ):
        return True
    effort_kw = ("model_reasoning_effort", "reasoning_effort")
    bad_kw = (
        "unknown variant",
        "expected one of",
        "unsupported",
        "not supported",
        "unrecognized request argument",
        "invalid value",
    )
    if any(k in haystack for k in effort_kw) and any(b in haystack for b in bad_kw):
        return True
    cli_kw = ("--effort", "effort level")
    cli_bad = ("invalid", "unsupported", "not supported", "choose from")
    return any(k in haystack for k in cli_kw) and any(b in haystack for b in cli_bad)


def classify_job_failure(
    cfg: Config, row: dict[str, Any], exit_code: int
) -> tuple[str, str, str]:
    """Classify a failed job -> `(error_kind, error, hint)`.

    `error_kind` is `auth_required`, `quota_exceeded`, `invalid_request`, or
    `runtime_error`. Inspects JSON error events plus the trailing 4 KB of the job log.
    """
    _ = cfg
    agent = str(row.get("agent") or "agent")
    log_path = str(row.get("log_path") or "")
    tail = _read_tail(log_path, _FAILURE_TAIL_BYTES)
    events = _parse_json_lines(tail)
    json_errs = _json_error_strings(events)
    raw_lines = [*json_errs, *tail.splitlines()]
    haystack = "\n".join(raw_lines).lower()
    snippet = _concise_snippet("\n".join(json_errs) or tail)

    auth_hit = any(ind in haystack for ind in _AUTH_INDICATORS) or _HTTP_401_RE.search(haystack)
    if auth_hit:
        return (
            "auth_required",
            snippet or f"{agent} authentication required",
            f"{agent} authentication required on this Mac; re-login or try another agent.",
        )
    quota_hit = any(ind in haystack for ind in _QUOTA_INDICATORS) or _HTTP_429_RE.search(haystack)
    if quota_hit:
        return (
            "quota_exceeded",
            snippet or f"{agent} hit rate/quota limit",
            f"{agent} hit rate/quota limit; retry later or switch agent.",
        )
    if _is_unsupported_effort_error(haystack):
        if "has no variants" in haystack:
            hint = "this model does not support reasoning variants; omit `effort`."
        elif avail := _extract_available_efforts(raw_lines):
            hint = (
                f"unsupported reasoning effort for this model ({avail}); "
                "retry with a supported value or omit `effort`."
            )
        else:
            hint = (
                "model/CLI rejected the requested reasoning `effort`; "
                "retry with a model-supported value or omit `effort`."
            )
        return ("invalid_request", snippet or "unsupported reasoning effort", hint)
    msg = f"exit {exit_code}"
    if snippet:
        msg += f": {snippet}"
    return ("runtime_error", msg, "inspect job.output for full logs.")


def _concise_snippet(text: str, limit: int = _MILESTONE_LIMIT) -> str:
    lines = [ln.strip() for ln in str(text).splitlines() if ln.strip()]
    if not lines:
        return ""
    return _clip(lines[-1], limit)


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
