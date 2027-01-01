"""Semantic formatting, session lineage clustering, and day-level telemetry for `/audit`."""

from __future__ import annotations

import contextlib
import json
import math
import re
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

_REDACTED_CMD_RE = re.compile(r"^<\d+\s+words>$")
_PROGRESS_BAR_RE = re.compile(r"[█░▒▓]{4,}")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_FM_NAME_RE = re.compile(r"^name:\s*['\"]?([^\n'\"]+)['\"]?\s*$", re.MULTILINE)

_PARAM_HINT_RULES = frozenset({"hub_node:ambiguous_target"})

_POLL_TOOLS = frozenset(
    {
        "device.info",
        "gui.get_window_state",
        "gui.list_windows",
        "gui.get_desktop_state",
        "gui.list_apps",
        "job.status",
        "job.output",
        "job.list",
        "workflow.status",
        "skill.list",
        "skills.list",
    }
)

_CATEGORY_LABELS: dict[str, tuple[str, str]] = {
    "gui": ("GUI", "GUI"),
    "shell": ("Shell", "Shell"),
    "fs": ("文件", "Files"),
    "orch": ("编排", "Orch"),
    "device": ("设备", "Device"),
    "other": ("其他", "Other"),
}

_ACTION_LABELS: dict[str, tuple[str, str]] = {
    "device.info": ("设备状态", "Device Info"),
    "shell.exec": ("执行命令", "Run Shell"),
    "fs.read": ("读取文件", "Read File"),
    "fs.write": ("写入文件", "Write File"),
    "fs.edit": ("编辑文件", "Edit File"),
    "fs.undo": ("还原快照", "Undo File"),
    "fs.list": ("列出目录", "List Dir"),
    "fs.search": ("搜索文件", "Search Files"),
    "mount.tools": ("查询挂载工具", "Mount Tools"),
    "mount.call": ("调用挂载工具", "Mount Call"),
    "console.path_rule_set": ("设置目录权限", "Set Path Rule"),
    "console.path_rule_delete": ("删除目录权限", "Delete Path Rule"),
    "console.safety_mode_set": ("切换安全档位", "Set Safety Mode"),
    "job.start": ("启动作业", "Start Job"),
    "job.status": ("查询作业", "Job Status"),
    "job.output": ("读取输出", "Job Output"),
    "job.wait": ("等待作业", "Wait Jobs"),
    "job.cancel": ("取消作业", "Cancel Job"),
    "job.list": ("作业列表", "List Jobs"),
    "workflow.run": ("运行工作流", "Run Workflow"),
    "workflow.status": ("工作流状态", "Workflow Status"),
    "workflow.cancel": ("取消工作流", "Cancel Workflow"),
    "skill.list": ("技能列表", "List Skills"),
    "skills.list": ("技能列表", "List Skills"),
    "skill.run": ("运行技能", "Run Skill"),
    "rules.list": ("规则文件列表", "List Host Rules"),
    "rules.read": ("读取节点规则", "Read Host Rules"),
    "gui.js": ("GUI 脚本", "GUI Script"),
    "gui.js_reset": ("重置 GUI 会话", "Reset GUI"),
    "gui.launch_app": ("启动应用", "Launch App"),
    "gui.kill_app": ("结束应用", "Kill App"),
    "gui.list_apps": ("应用列表", "List Apps"),
    "gui.list_windows": ("窗口列表", "List Windows"),
    "gui.get_desktop_state": ("桌面快照", "Desktop State"),
    "gui.get_window_state": ("读取窗口", "Window State"),
    "gui.run_steps": ("批量操作", "Run Steps"),
    "gui.click": ("点击", "Click"),
    "gui.double_click": ("双击", "Double Click"),
    "gui.right_click": ("右键", "Right Click"),
    "gui.type_text": ("输入文本", "Type Text"),
    "gui.press_key": ("按键", "Press Key"),
    "gui.hotkey": ("快捷键", "Hotkey"),
    "gui.set_value": ("设置值", "Set Value"),
    "gui.scroll": ("滚动", "Scroll"),
    "gui.drag": ("拖拽", "Drag"),
    "gui.bring_to_front": ("前置窗口", "Bring To Front"),
    "gui.invoke_menu": ("调用菜单", "Invoke Menu"),
}

_META_KEYS = frozenset({"session", "pid", "window_id", "job_id"})


def _clip(text: str, max_len: int = 120) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max(1, max_len - 1)] + "…"


def categorize_tool(tool: str) -> str:
    low = tool.lower()
    if low.startswith("gui."):
        return "gui"
    if low.startswith(("job.", "workflow.", "skill.", "skills.")):
        return "orch"
    if low.startswith(("fs.", "console.path_rule")):
        return "fs"
    if low.startswith("shell."):
        return "shell"
    if low.startswith(("device.", "console.safety_mode", "rules.")):
        return "device"
    return "other"


def category_label(category: str, lang: str = "zh") -> str:
    zh, en = _CATEGORY_LABELS.get(category, _CATEGORY_LABELS["other"])
    return en if lang == "en" else zh


def format_duration_ms(ms: Any) -> tuple[str, str, float]:
    if ms is None or isinstance(ms, bool):
        return "-", "", 0.0
    try:
        val = float(ms)
    except (TypeError, ValueError):
        return "-", "", 0.0
    if not math.isfinite(val) or val < 0:
        return "-", "", 0.0
    if val < 1000:
        return f"{round(val)}ms", "", val
    tone = "bad" if val >= 3000 else "warn"
    return f"{val / 1000:.1f}s", tone, val


def _action_label(tool: str, lang: str) -> str:
    if tool in _ACTION_LABELS:
        zh, en = _ACTION_LABELS[tool]
        return en if lang == "en" else zh
    tail = tool.split(".", 1)[-1] if "." in tool else tool
    return tail.replace("_", " ").strip().title() or tool


def _parse_ts(raw: Any) -> tuple[str, int | None, float | None]:
    s = str(raw or "").strip()
    if not s:
        return "-", None, None
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(s).astimezone()
        return dt.strftime("%H:%M:%S"), dt.hour, dt.timestamp()
    return (s[11:19] or "-"), None, None


def _describe_target_dict(obj: dict[str, Any]) -> str:
    name = obj.get("name") or obj.get("title") or obj.get("label")
    role = obj.get("role")
    tok = obj.get("element_token")
    if name:
        role_s = f"({role})" if role else ""
        return f"「{name}」{role_s}"
    if tok:
        return f"({tok})"
    if "x" in obj and "y" in obj:
        return f"({obj['x']}, {obj['y']})"
    return ""


def _summarize_step(step: Any) -> str:
    if not isinstance(step, dict):
        return str(step)
    if isinstance(step.get("tool"), str):
        kind = step["tool"]
        sargs = step.get("args") if isinstance(step.get("args"), dict) else {}
        if kind in ("click", "double_click", "right_click"):
            return f"{kind}{_describe_target_dict(sargs)}"
        if kind in ("press_key", "hotkey"):
            val = sargs.get("key") or sargs.get("keys") or ""
            return f"{kind}({val})" if val else kind
        if kind in ("type_text", "set_value"):
            txt = sargs.get("text") if "text" in sargs else sargs.get("value")
            return f'{kind}("{_clip(str(txt or ""), 24)}")'
        if kind == "scroll":
            return f"scroll({sargs.get('direction', '')})"
        return kind
    for key, val in step.items():
        if isinstance(val, dict):
            if key in ("click", "double_click", "right_click"):
                return f"{key}{_describe_target_dict(val)}"
            if key in ("press_key", "hotkey"):
                kval = val.get("key") or val.get("keys") or ""
                return f"{key}({kval})" if kval else key
            if key in ("type_text", "set_value"):
                txt = val.get("text") if "text" in val else val.get("value")
                return f'{key}("{_clip(str(txt or ""), 24)}")'
            return key
        return f"{key}({val})"
    return "step"


def _summarize_gui(tool: str, args: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    if tool == "gui.js":
        title = str(args.get("title") or "").strip()
        if title:
            return _clip(title, 80)
        code = str(args.get("code") or "")
        for raw_line in code.splitlines():
            line = raw_line.strip()
            if line and not line.startswith("//"):
                return _clip(line, 80)
        return "执行脚本" if zh else "run JS"

    if tool == "gui.js_reset":
        return "清空 REPL 会话" if zh else "reset REPL session"

    if tool in ("gui.launch_app", "gui.kill_app"):
        target = args.get("bundle_id") or args.get("app") or args.get("name") or ""
        urls = args.get("urls")
        url_part = ""
        if isinstance(urls, list) and urls:
            first_name = Path(str(urls[0])).name or str(urls[0])
            url_part = f" · {first_name}" + (f" (+{len(urls) - 1})" if len(urls) > 1 else "")
        return f"{target}{url_part}".strip() or (f"pid {args['pid']}" if args.get("pid") else "-")

    if tool == "gui.get_window_state":
        wid = args.get("window_id")
        base = f"窗口 #{wid}" if (zh and wid is not None) else (f"Window #{wid}" if wid else "-")
        flags: list[str] = []
        if args.get("include_screenshot"):
            flags.append("含截图" if zh else "screenshot")
        if args.get("since"):
            flags.append(f"since:{args['since']}")
        return f"{base} ({', '.join(flags)})" if flags else base

    if tool == "gui.run_steps":
        steps = args.get("steps")
        if isinstance(steps, list) and steps:
            preview = ", ".join(_summarize_step(s) for s in steps[:3])
            more = f" +{len(steps) - 3}" if len(steps) > 3 else ""
            unit = "步" if zh else ("step" if len(steps) == 1 else "steps")
            return f"{len(steps)} {unit}: {preview}{more}"
        return "0 steps"

    if tool in ("gui.click", "gui.double_click", "gui.right_click"):
        return _describe_target_dict(args) or "-"

    if tool in ("gui.type_text", "gui.set_value"):
        val = args.get("text") if "text" in args else args.get("value", "")
        tok = f" -> {args['element_token']}" if args.get("element_token") else ""
        return f'"{_clip(str(val or ""), 55)}"{tok}'

    if tool in ("gui.press_key", "gui.hotkey"):
        keys = args.get("keys") or args.get("key") or ""
        if isinstance(keys, list):
            keys = "+".join(str(k) for k in keys)
        mods = args.get("modifiers")
        if isinstance(mods, list) and mods:
            return f"{'+'.join(str(m) for m in mods)}+{keys}"
        return str(keys or "-")

    if tool == "gui.scroll":
        direction = args.get("direction", "")
        amount = args.get("amount")
        return f"{direction} ×{amount}" if amount is not None else str(direction or "-")

    if tool == "gui.list_windows":
        if args.get("on_screen_only"):
            return "仅屏幕可见窗口" if zh else "on-screen only"
        if args.get("pid") is not None:
            return f"pid {args['pid']}"
        return "全部窗口" if zh else "all windows"

    if tool == "gui.invoke_menu":
        path = args.get("path") or args.get("menu_path")
        if isinstance(path, list):
            return " -> ".join(str(p) for p in path)
        return str(path or "-")

    if tool in ("gui.get_desktop_state", "gui.list_apps"):
        return "全量" if zh else "snapshot"

    return _generic_summary(args)


def _summarize_fs(tool: str, args: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    path = str(args.get("path") or "")
    if tool == "fs.search":
        q = str(args.get("query") or "")
        return f'"{_clip(q, 40)}" in {path}' if path else f'"{_clip(q, 50)}"'
    if tool == "fs.read":
        batch = args.get("paths")
        if isinstance(batch, list) and batch:
            first = Path(str(batch[0])).name or str(batch[0])
            unit = "个文件" if zh else ("file" if len(batch) == 1 else "files")
            return f"{len(batch)} {unit} ({first}{'…' if len(batch) > 1 else ''})"
        extra: list[str] = []
        if args.get("ocr"):
            extra.append("OCR")
        s_ln, e_ln = args.get("start_line"), args.get("end_line")
        if s_ln is not None or e_ln is not None:
            extra.append(f"L{s_ln or 1}-{e_ln or 'EOF'}")
        if args.get("offset") is not None:
            extra.append(f"offset={args['offset']}")
        if args.get("limit") is not None:
            extra.append(f"limit={args['limit']}")
        return f"{path} ({', '.join(extra)})" if extra else (path or "-")
    if tool == "fs.list":
        depth = args.get("depth")
        if isinstance(depth, int) and depth > 1:
            return f"{path} (depth={depth})" if path else f"depth={depth}"
        return path or "-"
    if tool == "fs.edit":
        suffix = (" (全部替换)" if zh else " (replace_all)") if args.get("replace_all") else ""
        return f"{path}{suffix}" if path else "-"
    if tool == "fs.write":
        content = args.get("content")
        size_hint = f" ({len(str(content))} chars)" if isinstance(content, str) else ""
        return f"{path}{size_hint}" if path else "-"
    return path or _generic_summary(args)


def _summarize_orch(tool: str, args: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    if tool == "job.start":
        agent = str(args.get("profile") or args.get("agent") or "-")
        mode = f" [{args['mode']}]" if args.get("mode") else ""
        prompt = clean_prompt_preview(str(args.get("prompt") or ""), 75)
        return f"{agent}{mode}: {prompt}" if prompt else f"{agent}{mode}"
    if tool in ("job.status", "job.output", "job.cancel"):
        jid = args.get("job_id") or ""
        cur = f" (cursor={args['cursor']})" if args.get("cursor") is not None else ""
        return f"#{jid}{cur}" if jid else "-"
    if tool == "job.wait":
        jids = args.get("job_ids")
        if isinstance(jids, list) and jids:
            joined = ", ".join(f"#{j}" for j in jids[:3])
            more = f" +{len(jids) - 3}" if len(jids) > 3 else ""
            return f"{joined}{more}"
        return "-"
    if tool == "job.list":
        st = args.get("state")
        lim = args.get("limit")
        parts: list[str] = []
        if st:
            parts.append(f"state={st}")
        if lim is not None:
            parts.append(f"limit={lim}")
        return ", ".join(parts) or ("近期列表" if zh else "recent")
    if tool == "workflow.run":
        fallback_name = "内联脚本" if zh else "inline"
        name = args.get("name") or (
            f"resume:{args['resume_id']}" if args.get("resume_id") else fallback_name
        )
        mode = f" [{args['mode']}]" if args.get("mode") else ""
        return f"{name}{mode}"
    if tool in ("workflow.status", "workflow.cancel"):
        wid = args.get("workflow_id") or ""
        return f"#{wid}" if wid else "-"
    if tool == "skill.run":
        name = str(args.get("name") or "-")
        prompt = clean_prompt_preview(str(args.get("prompt") or ""), 65)
        return f"{name}: {prompt}" if prompt else name
    if tool in ("skill.list", "skills.list"):
        return "全部技能" if zh else "all skills"
    return _generic_summary(args)


def _generic_summary(args: dict[str, Any]) -> str:
    parts: list[str] = []
    for k, v in args.items():
        if k in _META_KEYS:
            continue
        val_s = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        parts.append(f"{k}={_clip(val_s, 40)}")
        if len(parts) >= 3:
            break
    return " · ".join(parts) if parts else "-"


def format_audit_entry(entry: dict[str, Any], lang: str = "zh") -> dict[str, Any]:
    zh = lang != "en"
    tool = str(entry.get("tool") or "?")
    args = entry.get("args") if isinstance(entry.get("args"), dict) else {}
    ok = entry.get("ok") is True
    cat = categorize_tool(tool)

    masked = False
    secret_masked = False
    display_args = args
    if tool == "shell.exec":
        cmd = str(args.get("cmd") or "")
        cmd_local = str(entry.get("cmd_local") or "").strip()
        if _REDACTED_CMD_RE.match(cmd.strip()):
            if cmd_local:
                secret_masked = True
                cwd = f" @ {args['cwd']}" if args.get("cwd") else ""
                summary = f"{_clip(cmd_local, 105)}{cwd}"
                display_args = {**args, "cmd": cmd_local}
            else:
                masked = True
                summary = (
                    f"已脱敏命令 ({cmd.strip('<>')})"
                    if zh
                    else f"Redacted command ({cmd.strip('<>')})"
                )
        else:
            cwd = f" @ {args['cwd']}" if args.get("cwd") else ""
            summary = f"{_clip(cmd, 95)}{cwd}" if cmd else "-"
    elif cat == "gui":
        summary = _summarize_gui(tool, args, lang)
    elif cat == "fs":
        summary = _summarize_fs(tool, args, lang)
    elif cat == "orch":
        summary = _summarize_orch(tool, args, lang)
    elif tool == "device.info":
        summary = "采集本机状态与挂载" if zh else "host metrics & mounts"
    else:
        summary = _generic_summary(args)

    chips: list[tuple[str, str, str]] = []
    rule = str(entry.get("rule") or "")
    is_hint = (not ok) and (rule in _PARAM_HINT_RULES)
    is_hard_fail = (not ok) and (not is_hint)
    is_console = tool.startswith("console.") or entry.get("actor") == "console"
    actor = "console" if is_console else "agent"
    raw_client = str(entry.get("client") or "").strip()
    client = ("控制台" if zh else "Console") if is_console else raw_client
    node_name = str(
        entry.get("node") or (args.get("node") if isinstance(args, dict) else "") or ""
    ).strip()
    if client:
        chips.append(("client_console" if is_console else "client", client, client))
    if node_name:
        chips.append(("node", node_name, node_name))
    elif is_hint:
        chips.append(("node_unset", "未指定节点" if zh else "node unset", ""))
    session = str(args.get("session") or "").strip()
    if session:
        chips.append(("session", f"session:{session}", session))
    if args.get("window_id") is not None:
        chips.append(("win", f"win #{args['window_id']}", ""))
    if args.get("pid") is not None:
        chips.append(("pid", f"pid {args['pid']}", ""))
    if args.get("job_id"):
        jid = str(args["job_id"])
        chips.append(("job", f"#{jid}", jid))
    snapshot_id = str(entry.get("snapshot_id") or "").strip()
    if snapshot_id:
        chips.append(("snapshot", snapshot_id, snapshot_id))
    if masked:
        chips.append(("masked", "已脱敏" if zh else "masked", ""))
    elif secret_masked:
        chips.append(("secret_masked", "本地·密钥脱敏" if zh else "local·redacted", ""))

    time_str, hour, ts_epoch = _parse_ts(entry.get("ts"))
    dur_label, dur_tone, dur_ms = format_duration_ms(entry.get("duration_ms"))

    error_full = str(entry.get("error") or "")
    first_line = error_full.splitlines()[0] if error_full else ""
    error_headline = _clip(first_line, 160) if first_line else ""

    raw_args_json = (
        json.dumps(display_args, ensure_ascii=False, indent=2) if display_args else ""
    )

    collapse_key = ""
    if ok and tool in _POLL_TOOLS:
        ck_parts = [
            tool,
            session,
            str(args.get("window_id") or ""),
            str(args.get("job_id") or ""),
            str(args.get("workflow_id") or ""),
        ]
        collapse_key = "|".join(ck_parts)

    return {
        "tool": tool,
        "ok": ok,
        "category": cat,
        "category_label": category_label(cat, lang),
        "action_label": _action_label(tool, lang),
        "summary": _clip(summary, 130),
        "actor": actor,
        "client": client,
        "node": node_name,
        "is_hint": is_hint,
        "is_hard_fail": is_hard_fail,
        "chips": chips,
        "session": session,
        "snapshot_id": snapshot_id,
        "job_id": str(args.get("job_id") or ""),
        "workflow_id": str(args.get("workflow_id") or ""),
        "bundle_id": str(args.get("bundle_id") or args.get("app") or ""),
        "window_id": str(args["window_id"]) if args.get("window_id") is not None else "",
        "pid": str(args["pid"]) if args.get("pid") is not None else "",
        "rule": str(entry.get("rule") or ""),
        "error_headline": error_headline,
        "error_full": error_full,
        "raw_args_json": raw_args_json,
        "time_str": time_str,
        "hour": hour,
        "ts_epoch": ts_epoch,
        "duration_label": dur_label,
        "duration_tone": dur_tone,
        "duration_ms": dur_ms,
        "collapse_key": collapse_key,
    }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * pct
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def summarize_audit_day(
    entries: list[dict[str, Any]],
    lang: str = "zh",
    formatted: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    items = formatted if formatted is not None else [format_audit_entry(e, lang) for e in entries]
    total = len(items)
    failed = sum(1 for it in items if it.get("is_hard_fail", not it["ok"]))
    hints = sum(1 for it in items if it.get("is_hint"))
    ok_rate = round((total - failed) / total * 100) if total else 100

    hours = [{"hour": h, "total": 0, "ok": 0, "fail": 0} for h in range(24)]
    cat_counts: Counter[str] = Counter()
    tool_totals: Counter[str] = Counter()
    tool_fails: Counter[str] = Counter()
    session_counts: Counter[str] = Counter()
    durations: list[float] = []
    failure_samples: list[dict[str, str]] = []

    for it in items:
        hard_fail = bool(it.get("is_hard_fail", not it["ok"]))
        h = it["hour"]
        if isinstance(h, int) and 0 <= h < 24:
            hours[h]["total"] += 1
            if hard_fail:
                hours[h]["fail"] += 1
            else:
                hours[h]["ok"] += 1

        cat_counts[it["category"]] += 1
        tool_totals[it["tool"]] += 1
        if hard_fail:
            tool_fails[it["tool"]] += 1
            if len(failure_samples) < 3:
                failure_samples.append(
                    {
                        "time": it["time_str"],
                        "tool": it["tool"],
                        "rule": it["rule"],
                        "headline": it["error_headline"] or it["summary"],
                    }
                )
        if it["session"]:
            session_counts[it["session"]] += 1
        if it["duration_ms"] > 0:
            durations.append(float(it["duration_ms"]))

    durations.sort()
    max_hour_total = max(1, max(h["total"] for h in hours))
    top_tools = [
        (name, cnt, tool_fails[name])
        for name, cnt in sorted(tool_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    ]
    sessions = sorted(session_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]

    categories = {
        "gui": cat_counts["gui"],
        "shell": cat_counts["shell"],
        "fs": cat_counts["fs"],
        "fs_shell": cat_counts["fs"] + cat_counts["shell"],
        "orch": cat_counts["orch"],
        "device": cat_counts["device"],
        "other": cat_counts["other"],
    }

    return {
        "total": total,
        "failed": failed,
        "hints": hints,
        "ok_rate": ok_rate,
        "hours": hours,
        "max_hour_total": max_hour_total,
        "categories": categories,
        "top_tools": top_tools,
        "sessions": sessions,
        "p50_ms": _percentile(durations, 0.50),
        "p95_ms": _percentile(durations, 0.95),
        "max_ms": durations[-1] if durations else 0.0,
        "failure_samples": failure_samples,
    }


def clean_prompt_preview(prompt: str, max_chars: int = 160) -> str:
    text = prompt.strip()
    if not text:
        return ""
    prefix = ""
    match = _FRONTMATTER_RE.match(text)
    if match:
        fm_body = match.group(1)
        name_m = _FM_NAME_RE.search(fm_body)
        if name_m:
            prefix = f"[skill:{name_m.group(1).strip()}] "
        rest = text[match.end() :].strip()
        text = rest or fm_body
    text = _PROGRESS_BAR_RE.sub("…", text)
    return _clip(f"{prefix}{text}", max_chars)


def _domain_counts(dom_tools: list[dict[str, Any]]) -> tuple[int, int]:
    ro = sum(1 for item in dom_tools if item.get("read_only"))
    return ro, len(dom_tools) - ro


def _shell_highlight(proto: dict[str, Any], snapshot: dict[str, Any], zh: bool) -> str:
    shell_logged = proto.get(
        "shell_commands_logged", snapshot.get("shell_commands_logged", False)
    )
    viewer_local = bool(proto.get("viewer_local", snapshot.get("viewer_local", True)))
    if shell_logged:
        return "命令明文记录" if zh else "cmds logged"
    if viewer_local:
        return "本地仅密钥脱敏" if zh else "local: secrets redacted"
    return "远端隐藏命令" if zh else "remote: cmds hidden"


def _build_single_profile_domains(
    *,
    tools: list[dict[str, Any]],
    mount_list: list[dict[str, Any]],
    installed_adapters: list[str],
    profiles_count: int,
    skills_count: int,
    jobs_max: int,
    roots: list[str],
    path_rules: list[dict[str, Any]],
    proto: dict[str, Any],
    snapshot: dict[str, Any],
    lang: str,
    host_backend: str,
    fs_title: str | None = None,
) -> list[dict[str, Any]]:
    zh = lang != "en"
    mount_names = [str(m.get("name") or "") for m in mount_list if m.get("name")]
    mount_prefixes = tuple(f"{n}." for n in mount_names)

    sys_tools = [t for t in tools if str(t.get("name", "")).startswith(("device.", "shell."))]
    fs_tools = [t for t in tools if str(t.get("name", "")).startswith("fs.")]
    orch_tools = [
        t
        for t in tools
        if str(t.get("name", "")).startswith(("job.", "workflow.", "skill.", "skills."))
    ]

    domains: list[dict[str, Any]] = []

    sys_highlights: list[str] = []
    if proto.get("rm_to_trash", True):
        sys_highlights.append("rm → ~/.Trash")
    deny_n = int(proto.get("deny_rules_count") or 0)
    if deny_n:
        sys_highlights.append(f"{deny_n} 条拒绝规则" if zh else f"{deny_n} deny rules")
    sys_highlights.append(_shell_highlight(proto, snapshot, zh))
    ro, rw = _domain_counts(sys_tools)
    domains.append(
        {
            "id": "sys",
            "title": "系统与终端" if zh else "System & Shell",
            "protocol": "Native MCP",
            "backend": host_backend,
            "status": "ready",
            "tools": sys_tools,
            "read_only_count": ro,
            "write_count": rw,
            "highlights": sys_highlights,
        }
    )

    fs_highlights: list[str] = []
    if path_rules:
        rw_n = sum(1 for r in path_rules if r.get("access") == "read_write")
        ro_n = sum(1 for r in path_rules if r.get("access") == "read")
        no_n = sum(1 for r in path_rules if r.get("access") == "none")
        fs_highlights.append(
            f"{len(path_rules)} 条目录规则 ({rw_n} 读写 · {ro_n} 只读 · {no_n} 禁止)"
            if zh
            else f"{len(path_rules)} path rules ({rw_n} rw · {ro_n} ro · {no_n} none)"
        )
    if roots:
        preview = ", ".join(roots[:2]) + (f" (+{len(roots) - 2})" if len(roots) > 2 else "")
        fs_highlights.append(
            f"{len(roots)} 个白名单根目录: {preview}"
            if zh
            else f"{len(roots)} roots: {preview}"
        )
    else:
        fs_highlights.append(
            "四区安全基线 · 密钥目录锁定" if zh else "4-Zone Baseline · secrets locked"
        )
    ro, rw = _domain_counts(fs_tools)
    domains.append(
        {
            "id": "fs",
            "title": fs_title or ("本地文件系统" if zh else "Local Filesystem"),
            "protocol": "Native MCP",
            "backend": (
                ("ACL + Roots Guard" if path_rules else "Roots Guard")
                if roots
                else ("ACL + 4-Zone Guard" if path_rules else "4-Zone Guard")
            ),
            "status": "ready",
            "tools": fs_tools,
            "read_only_count": ro,
            "write_count": rw,
            "highlights": fs_highlights,
        }
    )

    for m in mount_list:
        name = str(m.get("name") or "")
        if not name:
            continue
        dom_tools = [t for t in tools if str(t.get("name", "")).startswith(f"{name}.")]
        ro, rw = _domain_counts(dom_tools)
        title = (
            ("GUI 桌面操控 (gui)" if zh else "GUI Desktop Control (gui)")
            if name == "gui"
            else (f"挂载能力 ({name})" if zh else f"Mounted ({name})")
        )
        highlights: list[str] = []
        if m.get("enabled") is False:
            highlights.append("已禁用" if zh else "disabled")
        if m.get("toolCount") is not None:
            cnt = int(m["toolCount"])
            total = int(m.get("totalToolCount") or cnt)
            if total > cnt:
                highlights.append(
                    f"{total} 个挂载工具 ({cnt} 置顶)"
                    if zh
                    else f"{total} mounted tools ({cnt} pinned)"
                )
            else:
                highlights.append(f"{cnt} 个挂载工具" if zh else f"{cnt} mounted tools")
        domains.append(
            {
                "id": f"mount:{name}",
                "title": title,
                "protocol": str(m.get("transport") or "MCP stdio"),
                "backend": str(m.get("command") or name),
                "status": str(m.get("status") or "restarting"),
                "tools": dom_tools,
                "read_only_count": ro,
                "write_count": rw,
                "highlights": highlights,
            }
        )

    orch_highlights = [
        f"{profiles_count} Profile",
        f"{skills_count} Skill",
        f"maxConcurrent={jobs_max}",
    ]
    ro, rw = _domain_counts(orch_tools)
    domains.append(
        {
            "id": "orch",
            "title": "异步 Agent 与编排" if zh else "Agents & Workflows",
            "protocol": "Native MCP → CLI / SQLite",
            "backend": (
                " · ".join(installed_adapters)
                if installed_adapters
                else ("无可用 CLI" if zh else "no CLI")
            ),
            "status": "ready" if installed_adapters else "limited",
            "tools": orch_tools,
            "read_only_count": ro,
            "write_count": rw,
            "highlights": orch_highlights,
        }
    )

    known_prefixes = ("device.", "shell.", "fs.", "job.", "workflow.", "skill.", "skills.")
    extra_tools = [
        t
        for t in tools
        if not str(t.get("name", "")).startswith(known_prefixes)
        and not str(t.get("name", "")).startswith(mount_prefixes)
    ]
    if extra_tools:
        ro, rw = _domain_counts(extra_tools)
        domains.append(
            {
                "id": "extra",
                "title": "其他工具" if zh else "Other Tools",
                "protocol": "Native MCP",
                "backend": "Gateway",
                "status": "ready",
                "tools": extra_tools,
                "read_only_count": ro,
                "write_count": rw,
                "highlights": [],
            }
        )

    return domains


def build_capability_domains(
    snapshot: dict[str, Any], lang: str = "zh", *, node_filter: str | None = None
) -> list[dict[str, Any]]:
    zh = lang != "en"
    proto = snapshot.get("protocol") if isinstance(snapshot.get("protocol"), dict) else {}
    path_rules = list(snapshot.get("path_rules") or [])
    cap_profiles = [
        p for p in (snapshot.get("capability_profiles") or []) if isinstance(p, dict)
    ]
    fleet_nodes = list(snapshot.get("fleet_nodes") or [])

    if cap_profiles and node_filter:
        target_p = next((p for p in cap_profiles if p.get("name") == node_filter), None)
        if target_p is not None:
            node_rules = [
                r for r in path_rules if str(r.get("scope") or "*") in ("*", node_filter)
            ]
            return _build_single_profile_domains(
                tools=list(target_p.get("tools") or []),
                mount_list=list(target_p.get("mount_details") or []),
                installed_adapters=list(target_p.get("installed_adapters") or []),
                profiles_count=int(target_p.get("profiles_count") or 0),
                skills_count=int(target_p.get("skills_count") or 0),
                jobs_max=int(target_p.get("jobs_max") or 2),
                roots=[str(r) for r in (target_p.get("roots") or [])],
                path_rules=node_rules,
                proto=proto,
                snapshot=snapshot,
                lang=lang,
                host_backend=str(target_p.get("name") or node_filter),
                fs_title="文件系统" if zh else "Filesystem",
            )

    if cap_profiles and len(cap_profiles) >= 2 and not node_filter:
        tools = list(snapshot.get("tools") or [])
        all_names = [str(p["name"]) for p in cap_profiles]
        online_n = sum(1 for p in cap_profiles if p.get("online"))
        host_backend = (
            " · ".join(all_names)
            if len(all_names) <= 3
            else (
                f"{len(all_names)} 台接入设备" if zh else f"{len(all_names)} devices"
            )
        )
        mount_names: list[str] = []
        for p in cap_profiles:
            for m in p.get("mount_details") or []:
                mname = str(m.get("name") or "")
                if mname and mname not in mount_names:
                    mount_names.append(mname)
        mount_prefixes = tuple(f"{n}." for n in mount_names)

        sys_tools = [t for t in tools if str(t.get("name", "")).startswith(("device.", "shell."))]
        fs_tools = [t for t in tools if str(t.get("name", "")).startswith("fs.")]
        orch_tools = [
            t
            for t in tools
            if str(t.get("name", "")).startswith(("job.", "workflow.", "skill.", "skills."))
        ]

        domains: list[dict[str, Any]] = []

        sys_hl = [
            f"{online_n}/{len(all_names)} {'台设备在线' if zh else 'online'}",
        ]
        if proto.get("rm_to_trash", True):
            sys_hl.append("rm → ~/.Trash")
        sys_hl.append(_shell_highlight(proto, snapshot, zh))
        ro, rw = _domain_counts(sys_tools)
        domains.append(
            {
                "id": "sys",
                "title": "系统与终端" if zh else "System & Shell",
                "protocol": "Native MCP",
                "backend": host_backend,
                "status": "ready",
                "tools": sys_tools,
                "read_only_count": ro,
                "write_count": rw,
                "highlights": sys_hl,
            }
        )

        scoped_roots = snapshot.get("scoped_roots_by_node") or {}
        fs_hl: list[str] = []
        if path_rules:
            rw_n = sum(1 for r in path_rules if r.get("access") == "read_write")
            ro_n = sum(1 for r in path_rules if r.get("access") == "read")
            no_n = sum(1 for r in path_rules if r.get("access") == "none")
            fs_hl.append(
                f"{len(path_rules)} 条目录规则 ({rw_n} 读写 · {ro_n} 只读 · {no_n} 禁止)"
                if zh
                else f"{len(path_rules)} rules ({rw_n} rw · {ro_n} ro · {no_n} none)"
            )
        if scoped_roots:
            restricted_nodes = ", ".join(str(k) for k in scoped_roots)
            fs_hl.append(
                f"单机 roots 限制: {restricted_nodes}"
                if zh
                else f"Local roots on: {restricted_nodes}"
            )
        else:
            fs_hl.append(
                "全舰队四区安全基线 · 密钥目录锁定"
                if zh
                else "Fleet 4-Zone Baseline · secrets locked"
            )
        ro, rw = _domain_counts(fs_tools)
        domains.append(
            {
                "id": "fs",
                "title": "多机文件系统" if zh else "Fleet Filesystem",
                "protocol": "Native MCP",
                "backend": (
                    "Fleet ACL + 4-Zone Guard" if path_rules else "4-Zone Fleet Guard"
                ),
                "status": "ready",
                "tools": fs_tools,
                "read_only_count": ro,
                "write_count": rw,
                "highlights": fs_hl,
            }
        )

        for mname in mount_names:
            dom_tools = [t for t in tools if str(t.get("name", "")).startswith(f"{mname}.")]
            ro, rw = _domain_counts(dom_tools)
            title = (
                ("GUI 桌面操控 (gui)" if zh else "GUI Desktop Control (gui)")
                if mname == "gui"
                else (f"挂载能力 ({mname})" if zh else f"Mounted ({mname})")
            )
            connected_nodes: list[str] = []
            restarting_nodes: list[str] = []
            disabled_nodes: list[str] = []
            best_cmd = ""
            best_transport = "MCP stdio"
            for p in cap_profiles:
                pname = str(p["name"])
                m_entry = next(
                    (x for x in (p.get("mount_details") or []) if x.get("name") == mname),
                    None,
                )
                if m_entry is None:
                    disabled_nodes.append(pname)
                    continue
                st = str(m_entry.get("status") or "disabled")
                if not best_cmd and m_entry.get("command"):
                    best_cmd = str(m_entry["command"])
                if m_entry.get("transport"):
                    best_transport = str(m_entry["transport"])
                if st == "connected":
                    connected_nodes.append(pname)
                    if m_entry.get("command"):
                        best_cmd = str(m_entry["command"])
                elif st == "restarting" or (m_entry.get("enabled") is True and not p.get("online")):
                    restarting_nodes.append(pname)
                else:
                    disabled_nodes.append(pname)
            if connected_nodes:
                agg_status = "connected"
            elif restarting_nodes:
                agg_status = "restarting"
            else:
                agg_status = "disabled"
            m_hl: list[str] = []
            if connected_nodes:
                m_hl.append(
                    f"{'已连接' if zh else 'Connected'}: {', '.join(connected_nodes)}"
                )
            if restarting_nodes:
                m_hl.append(
                    f"{'重连/离线' if zh else 'Pending'}: {', '.join(restarting_nodes)}"
                )
            if disabled_nodes:
                m_hl.append(
                    f"{'未启用' if zh else 'Disabled'}: {', '.join(disabled_nodes)}"
                )
            m_hl.append(
                f"{len(dom_tools)} {'个挂载工具' if zh else 'mounted tools'}"
            )
            domains.append(
                {
                    "id": f"mount:{mname}",
                    "title": title,
                    "protocol": best_transport,
                    "backend": best_cmd or mname,
                    "status": agg_status,
                    "tools": dom_tools,
                    "read_only_count": ro,
                    "write_count": rw,
                    "highlights": m_hl,
                }
            )

        all_adapters = list(
            dict.fromkeys(
                a
                for p in cap_profiles
                for a in (p.get("installed_adapters") or [])
                if isinstance(a, str) and a
            )
        )
        total_profiles = sum(int(p.get("profiles_count") or 0) for p in cap_profiles)
        max_skills = max((int(p.get("skills_count") or 0) for p in cap_profiles), default=0)
        orch_hl = [
            f"{total_profiles} Profile",
            f"{max_skills} Skill",
            f"{len(all_names)} {'台设备可调度' if zh else 'devices'}",
        ]
        ro, rw = _domain_counts(orch_tools)
        domains.append(
            {
                "id": "orch",
                "title": "异步 Agent 与编排" if zh else "Agents & Workflows",
                "protocol": "Native MCP → CLI / SQLite",
                "backend": (
                    " · ".join(all_adapters)
                    if all_adapters
                    else ("无可用 CLI" if zh else "no CLI")
                ),
                "status": "ready" if all_adapters else "limited",
                "tools": orch_tools,
                "read_only_count": ro,
                "write_count": rw,
                "highlights": orch_hl,
            }
        )

        known_prefixes = ("device.", "shell.", "fs.", "job.", "workflow.", "skill.", "skills.")
        extra_tools = [
            t
            for t in tools
            if not str(t.get("name", "")).startswith(known_prefixes)
            and not str(t.get("name", "")).startswith(mount_prefixes)
        ]
        if extra_tools:
            ro, rw = _domain_counts(extra_tools)
            domains.append(
                {
                    "id": "extra",
                    "title": "其他工具" if zh else "Other Tools",
                    "protocol": "Native MCP",
                    "backend": "Fleet Gateway",
                    "status": "ready",
                    "tools": extra_tools,
                    "read_only_count": ro,
                    "write_count": rw,
                    "highlights": [],
                }
            )
        return domains

    # Standalone single-node fallback (or synthetic fleet unit test without capability_profiles)
    hub_self = str(snapshot.get("hub_self_name") or "").strip()
    if fleet_nodes and hub_self:
        names = [hub_self, *[str(n.get("name") or "") for n in fleet_nodes if n.get("name")]]
        backend_lbl = " · ".join(names[:3])
    else:
        backend_lbl = "本机 Host" if zh else "Local Host"
    installed = [
        str(a["name"]) for a in (snapshot.get("adapters") or []) if a.get("installed")
    ]
    return _build_single_profile_domains(
        tools=list(snapshot.get("tools") or []),
        mount_list=list(snapshot.get("mount_details") or snapshot.get("mounts") or []),
        installed_adapters=installed,
        profiles_count=len(snapshot.get("profiles") or []),
        skills_count=len(snapshot.get("skills") or []),
        jobs_max=int(snapshot.get("jobs_max") or 2),
        roots=[str(r) for r in (proto.get("roots") or [])],
        path_rules=path_rules,
        proto=proto,
        snapshot=snapshot,
        lang=lang,
        host_backend=backend_lbl,
    )


def _format_time_range(
    start_epoch: float | None, last_epoch: float | None, day: str
) -> tuple[str, bool]:
    if not start_epoch and not last_epoch:
        return "-", True
    s_ep = start_epoch or last_epoch or 0.0
    l_ep = last_epoch or start_epoch or 0.0
    s_dt = datetime.fromtimestamp(s_ep).astimezone()
    l_dt = datetime.fromtimestamp(l_ep).astimezone()
    same_day = l_dt.strftime("%Y-%m-%d") == day
    s_hm = s_dt.strftime("%H:%M")
    l_hm = l_dt.strftime("%H:%M")
    if same_day:
        return (s_hm if s_hm == l_hm else f"{s_hm}–{l_hm}"), True
    return f"{l_dt.strftime('%m-%d')} {l_hm}", False


def _short_app_name(raw: str) -> str:
    if not raw:
        return ""
    if "." in raw and "/" not in raw:
        return raw.rsplit(".", 1)[-1]
    return Path(raw).stem or raw


def _summarize_audit_steps(
    steps: list[dict[str, Any]], lang: str, *, include_app: bool = True
) -> str:
    apps: list[str] = []
    seen_apps: set[str] = set()
    actions: Counter[str] = Counter()
    for st in steps:
        actions[st["action_label"]] += 1
        if include_app and st.get("bundle_id"):
            app_name = _short_app_name(st["bundle_id"])
            if app_name and app_name not in seen_apps:
                seen_apps.add(app_name)
                apps.append(app_name)
    parts: list[str] = []
    if apps:
        parts.append(", ".join(apps[:2]))
    for act, cnt in actions.most_common(3):
        parts.append(f"{act}×{cnt}" if cnt > 1 else act)
    return " · ".join(parts) if parts else ("-" if lang == "en" else "无操作")


def _collect_unique(steps: list[dict[str, Any]], key: str) -> list[str]:
    return [v for v in dict.fromkeys(str(st.get(key) or "").strip() for st in steps) if v]


def _extract_context_chips(steps: list[dict[str, Any]]) -> list[str]:
    chips: list[str] = []
    seen: set[str] = set()
    for st in steps:
        if st.get("node"):
            lbl = str(st["node"])
            if lbl and lbl not in seen:
                seen.add(lbl)
                chips.append(lbl)
        if st.get("bundle_id"):
            lbl = _short_app_name(st["bundle_id"])
            if lbl and lbl not in seen:
                seen.add(lbl)
                chips.append(lbl)
        if st.get("window_id"):
            lbl = f"win #{st['window_id']}"
            if lbl not in seen:
                seen.add(lbl)
                chips.append(lbl)
        if st.get("pid"):
            lbl = f"pid {st['pid']}"
            if lbl not in seen:
                seen.add(lbl)
                chips.append(lbl)
        if len(chips) >= 4:
            break
    return chips


def build_sessions(
    entries: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    workflows: list[dict[str, Any]],
    *,
    day: str,
    lang: str = "zh",
    now_epoch: float | None = None,
) -> list[dict[str, Any]]:
    zh = lang != "en"
    now = time.time() if now_epoch is None else now_epoch
    formatted = [format_audit_entry(e, lang) for e in entries]

    wf_ids = {str(w["id"]) for w in workflows}
    job_map = {str(j["id"]): j for j in jobs}

    def _root_job_id(jid: str) -> str:
        cur = jid
        visited: set[str] = set()
        while cur in job_map and cur not in visited:
            visited.add(cur)
            pid = str(job_map[cur].get("parent_job_id") or "")
            if not pid or pid not in job_map:
                break
            cur = pid
        return cur

    job_chains: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for j in jobs:
        job_chains[_root_job_id(str(j["id"]))].append(j)
    for chain in job_chains.values():
        chain.sort(key=lambda item: float(item.get("created_at") or 0.0))

    wf_audits: dict[str, list[dict[str, Any]]] = defaultdict(list)
    job_audits: dict[str, list[dict[str, Any]]] = defaultdict(list)
    gui_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    direct_entries: list[dict[str, Any]] = []

    for item in formatted:
        wid = item["workflow_id"]
        jid = item["job_id"]
        if wid and wid in wf_ids:
            wf_audits[wid].append(item)
        elif jid and jid in job_map:
            job_audits[_root_job_id(jid)].append(item)
        elif item["session"]:
            gui_groups[item["session"]].append(item)
        else:
            direct_entries.append(item)

    sessions: list[dict[str, Any]] = []

    for w in workflows:
        wid = str(w["id"])
        state = str(w.get("state") or "")
        steps = w.get("steps") or []
        non_ws = [s for s in steps if s.get("kind") != "workspace"]
        done_n = sum(1 for s in non_ws if s.get("status") == "completed")
        fail_n = sum(1 for s in non_ws if s.get("status") in ("failed", "cancelled"))
        if state in ("failed", "cancelled") and fail_n == 0:
            fail_n = 1
        status = (
            "active"
            if state == "running"
            else ("error" if state in ("failed", "cancelled") else "done")
        )
        created = float(w.get("created_at") or 0.0) or None
        finished = float(w.get("finished_at") or 0.0) or None
        last_ep = finished or created
        audit_steps = sorted(wf_audits.get(wid, []), key=lambda x: x["ts_epoch"] or 0.0)
        tr, same_day = _format_time_range(created, last_ep, day)
        dur_ms = (
            (finished - created) * 1000.0
            if (created and finished and finished >= created)
            else 0.0
        )

        last_st = non_ws[-1] if non_ws else None
        spotlight_title = (
            str(last_st.get("step_key") or "")
            if last_st
            else (w.get("name") or f"Workflow #{wid}")
        )
        spotlight_detail = str(
            (last_st.get("error") or last_st.get("output_json") if last_st else None)
            or w.get("error")
            or w.get("result_json")
            or ""
        )
        wf_ok_rate = (
            round((len(non_ws) - fail_n) / len(non_ws) * 100)
            if non_ws
            else (0 if fail_n else 100)
        )
        sessions.append(
            {
                "id": f"wf:{wid}",
                "raw_id": wid,
                "kind": "workflow",
                "kind_label": "工作流" if zh else "Workflow",
                "title": str(w.get("name") or f"Workflow #{wid[:8]}"),
                "status": status,
                "status_raw": state,
                "is_live": state == "running",
                "summary": (
                    f"{done_n}/{len(non_ws)} 步 · {w.get('mode', '')}"
                    if zh
                    else f"{done_n}/{len(non_ws)} steps · {w.get('mode', '')}"
                ),
                "step_count": len(non_ws),
                "failed_count": fail_n,
                "hint_count": sum(1 for st in audit_steps if st.get("is_hint")),
                "ok_rate": wf_ok_rate,
                "nodes": _collect_unique(audit_steps, "node"),
                "clients": _collect_unique(audit_steps, "client"),
                "start_epoch": created,
                "last_epoch": last_ep,
                "time_range": tr,
                "same_day": same_day,
                "total_duration_ms": dur_ms,
                "context_chips": [str(w.get("mode") or "")],
                "latest_step": {
                    "time_str": _format_time_range(last_ep, last_ep, day)[0],
                    "action_label": "工作流状态" if zh else "Workflow Step",
                    "tool": "workflow.run",
                    "summary": spotlight_title,
                    "ok": status != "error",
                    "error_headline": _clip(spotlight_detail, 140) if status == "error" else "",
                    "result_snippet": _clip(spotlight_detail, 140) if status != "error" else "",
                },
                "workflow_data": w,
                "audit_steps": audit_steps,
                "steps": [],
                "job_turns": [],
            }
        )

    for root_id, chain in job_chains.items():
        latest = chain[-1]
        state = str(latest.get("state") or "")
        status = (
            "active"
            if state in ("running", "queued")
            else ("error" if state in ("failed", "cancelled") else "done")
        )
        agent_lbl = (
            f"profile:{latest['profile']}" if latest.get("profile") else str(latest["agent"])
        )
        title = f"{agent_lbl} · #{str(latest['id'])[:8]}"
        audit_steps = sorted(job_audits.get(root_id, []), key=lambda x: x["ts_epoch"] or 0.0)
        fail_n = sum(1 for t in chain if t.get("state") in ("failed", "cancelled")) + sum(
            1 for a in audit_steps if a.get("is_hard_fail", not a["ok"])
        )
        total_steps = len(chain) + len(audit_steps)
        start_ep = float(chain[0].get("created_at") or 0.0) or None
        last_ep = (
            float(
                latest.get("finished_at")
                or latest.get("started_at")
                or latest.get("created_at")
                or 0.0
            )
            or None
        )
        tr, same_day = _format_time_range(start_ep, last_ep, day)
        dur_ms = 0.0
        for turn in chain:
            t0 = float(turn.get("started_at") or turn.get("created_at") or 0.0)
            t1 = float(turn.get("finished_at") or 0.0)
            if t0 and t1 >= t0:
                dur_ms += (t1 - t0) * 1000.0

        ctx: list[str] = [str(latest.get("mode") or "workspace_write")]
        if latest.get("model"):
            ctx.append(f"model:{latest['model']}")
        if latest.get("branch"):
            ctx.append(f"branch:{latest['branch']}")
        if latest.get("session_id"):
            ctx.append(f"sid:{latest['session_id']}")

        latest_prompt = clean_prompt_preview(str(latest.get("prompt") or ""), 110)
        latest_res = clean_prompt_preview(str(latest.get("result") or ""), 130)
        latest_err = _clip(str(latest.get("error") or ""), 140)
        job_ok_rate = (
            round((total_steps - fail_n) / total_steps * 100) if total_steps else 100
        )
        sessions.append(
            {
                "id": f"job:{latest['id']}",
                "raw_id": str(latest["id"]),
                "all_job_ids": [str(t["id"]) for t in chain],
                "kind": "job",
                "kind_label": "Agent 会话" if zh else "Agent Job",
                "title": title,
                "status": status,
                "status_raw": state,
                "is_live": state in ("running", "queued"),
                "summary": latest_prompt or "-",
                "step_count": total_steps,
                "failed_count": fail_n,
                "hint_count": sum(1 for a in audit_steps if a.get("is_hint")),
                "ok_rate": job_ok_rate,
                "nodes": _collect_unique(audit_steps, "node"),
                "clients": _collect_unique(audit_steps, "client"),
                "start_epoch": start_ep,
                "last_epoch": last_ep,
                "time_range": tr,
                "same_day": same_day,
                "total_duration_ms": dur_ms,
                "context_chips": ctx[:4],
                "latest_step": {
                    "time_str": _format_time_range(last_ep, last_ep, day)[0],
                    "action_label": f"{agent_lbl} ({state})",
                    "tool": f"job.{latest['agent']}",
                    "summary": latest_prompt,
                    "ok": status != "error",
                    "error_headline": latest_err,
                    "result_snippet": latest_res,
                },
                "job_turns": chain,
                "audit_steps": audit_steps,
                "steps": [],
                "workflow_data": None,
            }
        )

    for sname, raw_steps in gui_groups.items():
        steps = sorted(raw_steps, key=lambda x: x["ts_epoch"] or 0.0)
        fail_n = sum(1 for st in steps if st.get("is_hard_fail", not st["ok"]))
        hint_n = sum(1 for st in steps if st.get("is_hint"))
        start_ep = steps[0]["ts_epoch"]
        last_ep = steps[-1]["ts_epoch"]
        is_live = last_ep is not None and (now - last_ep) <= 180
        status = "active" if is_live else ("error" if fail_n > 0 else "done")
        tr, same_day = _format_time_range(start_ep, last_ep, day)
        dur_ms = sum(float(st["duration_ms"] or 0.0) for st in steps)
        latest = steps[-1]
        sessions.append(
            {
                "id": f"gui:{sname}",
                "raw_id": sname,
                "kind": "gui_session",
                "kind_label": "GUI 会话" if zh else "GUI Session",
                "title": sname,
                "status": status,
                "status_raw": "live" if is_live else ("error" if fail_n else "idle"),
                "is_live": is_live,
                "summary": _summarize_audit_steps(steps, lang, include_app=True),
                "step_count": len(steps),
                "failed_count": fail_n,
                "hint_count": hint_n,
                "ok_rate": round((len(steps) - fail_n) / len(steps) * 100) if steps else 100,
                "nodes": _collect_unique(steps, "node"),
                "clients": _collect_unique(steps, "client"),
                "start_epoch": start_ep,
                "last_epoch": last_ep,
                "time_range": tr,
                "same_day": same_day,
                "total_duration_ms": dur_ms,
                "context_chips": _extract_context_chips(steps),
                "latest_step": {
                    "time_str": latest["time_str"],
                    "action_label": latest["action_label"],
                    "tool": latest["tool"],
                    "summary": latest["summary"],
                    "ok": latest["ok"],
                    "is_hint": bool(latest.get("is_hint")),
                    "error_headline": latest["error_headline"],
                    "result_snippet": "",
                },
                "steps": steps,
                "job_turns": [],
                "audit_steps": [],
                "workflow_data": None,
            }
        )

    if direct_entries:
        chrono = sorted(direct_entries, key=lambda x: x["ts_epoch"] or 0.0)
        bursts: list[list[dict[str, Any]]] = [[chrono[0]]]
        for item in chrono[1:]:
            prev_item = bursts[-1][-1]
            prev_ep = prev_item["ts_epoch"]
            cur_ep = item["ts_epoch"]
            same_actor = (item.get("actor"), item.get("client")) == (
                prev_item.get("actor"),
                prev_item.get("client"),
            )
            if not same_actor or (
                prev_ep is not None and cur_ep is not None and (cur_ep - prev_ep) >= 300
            ):
                bursts.append([item])
            else:
                bursts[-1].append(item)

        for idx, b_steps in enumerate(bursts, start=1):
            fail_n = sum(1 for st in b_steps if st.get("is_hard_fail", not st["ok"]))
            hint_n = sum(1 for st in b_steps if st.get("is_hint"))
            start_ep = b_steps[0]["ts_epoch"]
            last_ep = b_steps[-1]["ts_epoch"]
            is_live = last_ep is not None and (now - last_ep) <= 180
            status = "active" if is_live else ("error" if fail_n > 0 else "done")
            tr, same_day = _format_time_range(start_ep, last_ep, day)
            start_hm = b_steps[0]["time_str"][:5] if b_steps[0]["time_str"] != "-" else f"#{idx}"
            dur_ms = sum(float(st["duration_ms"] or 0.0) for st in b_steps)
            latest = b_steps[-1]
            b_nodes = _collect_unique(b_steps, "node")
            b_clients = _collect_unique(b_steps, "client")
            is_console_burst = b_steps[0].get("actor") == "console"
            if is_console_burst:
                s_kind = "console_admin"
                kind_lbl = "控制台" if zh else "Console"
                title = f"控制台操作 · {start_hm}" if zh else f"Console Actions · {start_hm}"
            else:
                s_kind = "direct_burst"
                caller = b_clients[0] if b_clients else ""
                sep = "、" if zh else ", "
                nodes_lbl = sep.join(b_nodes[:3]) + (
                    f" +{len(b_nodes) - 3}" if len(b_nodes) > 3 else ""
                )
                if caller and nodes_lbl:
                    kind_lbl = "MCP 会话" if zh else "MCP Session"
                    title = f"{caller} → {nodes_lbl}"
                elif caller:
                    kind_lbl = "MCP 会话" if zh else "MCP Session"
                    title = f"{caller} · {start_hm}"
                elif nodes_lbl:
                    kind_lbl = "MCP 会话" if zh else "MCP Session"
                    title = f"{'AI 调用' if zh else 'MCP Calls'} → {nodes_lbl}"
                else:
                    kind_lbl = "直连批次" if zh else "Direct Burst"
                    title = f"直连操作 · {start_hm}" if zh else f"Direct Calls · {start_hm}"
            sessions.append(
                {
                    "id": f"burst:{idx}",
                    "raw_id": f"burst-{idx}",
                    "kind": s_kind,
                    "kind_label": kind_lbl,
                    "title": title,
                    "status": status,
                    "status_raw": "live" if is_live else ("error" if fail_n else "idle"),
                    "is_live": is_live,
                    "summary": _summarize_audit_steps(b_steps, lang, include_app=False),
                    "step_count": len(b_steps),
                    "failed_count": fail_n,
                    "hint_count": hint_n,
                    "ok_rate": round((len(b_steps) - fail_n) / len(b_steps) * 100),
                    "nodes": b_nodes,
                    "clients": b_clients,
                    "start_epoch": start_ep,
                    "last_epoch": last_ep,
                    "time_range": tr,
                    "same_day": same_day,
                    "total_duration_ms": dur_ms,
                    "context_chips": _extract_context_chips(b_steps),
                    "latest_step": {
                        "time_str": latest["time_str"],
                        "action_label": latest["action_label"],
                        "tool": latest["tool"],
                        "summary": latest["summary"],
                        "ok": latest["ok"],
                        "is_hint": bool(latest.get("is_hint")),
                        "error_headline": latest["error_headline"],
                        "result_snippet": "",
                    },
                    "steps": b_steps,
                    "job_turns": [],
                    "audit_steps": [],
                    "workflow_data": None,
                }
            )

    sessions.sort(
        key=lambda s: (1 if s["status"] == "active" else 0, s["last_epoch"] or 0.0),
        reverse=True,
    )
    return sessions
