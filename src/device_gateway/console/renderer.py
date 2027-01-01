"""Server-rendered HTML view builder for the DeviceGateway minimal workspace console."""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

from ..guard.paths import describe_default_baseline_rules
from .presenter import (
    build_capability_domains,
    build_sessions,
    clean_prompt_preview,
    format_audit_entry,
    format_duration_ms,
    summarize_audit_day,
)

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_CSS_BYTES = (_STATIC_DIR / "console.css").read_bytes()
_JS_BYTES = (_STATIC_DIR / "console.js").read_bytes()
CSS_ETAG = hashlib.sha256(_CSS_BYTES).hexdigest()[:12]
JS_ETAG = hashlib.sha256(_JS_BYTES).hexdigest()[:12]

_THEME_HEAD_JS = (
    "(()=>{const s=matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';"
    "document.documentElement.setAttribute('data-theme',localStorage.getItem('dg_theme')||s);})();"
)

_BRAND_MARK_SVG = (
    "<svg width='16' height='16' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
    "stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<rect x='3' y='4' width='18' height='6' rx='2'/>"
    "<rect x='3' y='14' width='18' height='6' rx='2'/>"
    "<circle cx='7' cy='7' r='1' fill='currentColor'/>"
    "<circle cx='7' cy='17' r='1' fill='currentColor'/>"
    "</svg>"
)

_ICON_HUB_SVG = (
    "<svg width='20' height='20' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
    "stroke-width='1.75' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<rect x='2' y='3' width='20' height='7' rx='2'/>"
    "<rect x='2' y='14' width='20' height='7' rx='2'/>"
    "<line x1='6' y1='6.5' x2='6.01' y2='6.5'/>"
    "<line x1='6' y1='17.5' x2='6.01' y2='17.5'/>"
    "<line x1='11' y1='6.5' x2='18' y2='6.5'/>"
    "<line x1='11' y1='17.5' x2='18' y2='17.5'/>"
    "</svg>"
)

_ICON_LAPTOP_SVG = (
    "<svg width='20' height='20' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
    "stroke-width='1.75' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<rect x='3' y='4' width='18' height='12' rx='2'/>"
    "<line x1='2' y1='20' x2='22' y2='20'/>"
    "</svg>"
)

_ICON_CLOUD_SVG = (
    "<svg width='20' height='20' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
    "stroke-width='1.75' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<path d='M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z'/>"
    "</svg>"
)

_STRINGS: dict[str, tuple[str, str]] = {
    "console_title": ("DeviceGateway - 控制台", "DeviceGateway - Console"),
    "uptime": ("运行", "uptime"),
    "disk": ("磁盘", "disk"),
    "free": ("可用", "free"),
    "theme_light": ("浅色", "Light"),
    "auto_off": ("自动刷新", "Auto Refresh"),
    "nav_fleet": ("设备", "Devices"),
    "nav_tools": ("能力", "Tools"),
    "nav_activity": ("审计", "Activity"),
    "nav_access": ("访问", "Access"),
    "lock_btn": ("退出", "Sign out"),
    "kpi_tools_unit": ("个工具", "tools"),
    "mode_normal": ("正常读写", "Normal"),
    "mode_ro": ("全局只读", "Read-Only"),
    "mode_paused": ("紧急暂停", "Paused"),
    "tools_drawer_prefix": ("查看全部", "Inspect all"),
    "tools_drawer_suffix": ("个 MCP 工具签名与只读/可写标注", "MCP tools"),
    "wf_h": ("近期工作流", "Recent Workflows"),
    "jobs_h": ("后台异步作业与工作流", "Background Jobs & Workflows"),
    "no_jobs": ("当前暂无后台异步作业记录。", "No background tasks recorded yet."),
    "cancel": ("取消", "Cancel"),
    "resume_wf": ("从断点续跑", "Resume Checkpoint"),
    "step_payload": ("步骤输出 / 详情", "step payload"),
    "res_err": ("终态结果 / 错误", "Result / Error"),
    "events": ("执行事件流", "Events"),
    "wf_script": ("工作流脚本源码", "Workflow Script"),
    "prompt_out": ("提示词与输出日志", "Prompt & Output"),
    "audit_h": ("审计时间线", "Audit Timeline"),
    "prev": ("上一天", "Prev"),
    "next": ("下一天", "Next"),
    "today": ("今天", "Today"),
    "search_ph": (
        "按动作、路径、会话、规则或错误信息检索...",
        "Filter by action, path, session, rule, error...",
    ),
    "af_all": ("全部", "All"),
    "af_fail": ("失败/拦截", "Failed / Denied"),
    "af_orch": ("编排", "Orchestration"),
    "af_gui": ("GUI", "GUI"),
    "af_fs": ("文件与 Shell", "FS & Shell"),
    "fold_polls": ("折叠连续轮询", "Fold Polls"),
    "th_time": ("时间 / 结果", "Time & Status"),
    "th_action": ("操作详情", "Action & Target"),
    "th_dur": ("耗时", "Duration"),
    "raw_payload": ("查看原始参数", "Raw payload"),
    "no_audit": ("当日暂无 MCP 工具审计记录。", "No audit calls for this day."),
    "ro": ("只读", "read-only"),
    "rw": ("可写/敏感", "destructive"),
    "native_json": ("原生 JSON 流", "native JSON"),
    "tmpl": ("模板", "template"),
    "steps_lbl": ("步", "steps"),
    "cache_hit": ("缓存命中", "cache hit"),
    "resumed_from": ("续聊自", "resumed from"),
    "hourly_act": ("24 小时调用分布（点击柱条按时段筛选）", "24h Activity (click bar to filter)"),
    "cat_top": ("分类分布与高频工具", "Categories & Top Tools"),
    "lat_lbl": ("耗时分布", "Latency"),
    "sess_lbl": ("活跃会话", "Sessions"),
    "fail_alert_only": ("仅查看异常", "Show failures only"),
    "sort_dur": ("按耗时排序", "Sort Slowest"),
    "only_fail_steps": ("仅看异常", "Errors Only"),
    "no_match_audit": (
        "没有符合当前筛选条件的审计记录。",
        "No audit entries match current filters.",
    ),
    "clear_filters": ("重置筛选", "Clear filters"),
    "confirm_undo": (
        "确认将文件还原到此快照？当前文件内容将被覆盖。",
        "Restore file from this snapshot? Current contents will be overwritten.",
    ),
    "confirm_cancel_job": ("确认取消此运行中的作业？", "Cancel this running job?"),
    "confirm_cancel_wf": ("确认取消此运行中的工作流？", "Cancel this running workflow?"),
    "l01_title": ("接入与底层协议详情", "Gateway & Protocol"),
    "l02_title": ("对外能力与工具清单", "Provided Capabilities"),
    "view_sessions": ("会话工作台", "Sessions"),
    "view_audit": ("审计时间线", "Audit Timeline"),
    "view_jobs": ("后台作业", "Background Tasks"),
    "view_permissions": ("目录读写规则", "Directory Rules"),
    "view_security": ("已授权客户端与密码", "Clients & Password"),
    "perm_title": (
        "目录读写权限规则（中枢集中下发 · 最长路径前缀优先）",
        "Fleet Directory Permissions (Hub-Authoritative · Longest-Prefix)",
    ),
    "perm_scope_note": (
        "规则集中保存于中枢主机，支持「全部设备通用（自动展开 ~）」或「单台设备专属」；"
        "保存后实时下发至在线节点，离线节点重连自动同步。"
        "~/.ssh、~/.cloudflared、~/.config/device-gateway 等密钥目录在每台机器本地永久锁定。",
        "Stored centrally on Hub with global (*) or per-device scopes; pushed live over WebSocket "
        "and synced on reconnect. Secret dirs (~/.ssh, ~/.config/device-gateway) stay locked.",
    ),
    "perm_add_btn": ("保存规则", "Save Rule"),
    "perm_path_ph": (
        "输入目录路径，例如 ~/dev/my-project 或 ~/Documents",
        "Directory path, e.g. ~/dev/my-project",
    ),
    "perm_note_ph": ("备注（可选）", "Note (optional)"),
    "perm_none": ("禁止", "Deny"),
    "perm_read": ("只读", "Read-only"),
    "perm_rw": ("读写", "Read & Write"),
    "perm_del": ("删除", "Delete"),
    "perm_empty": (
        "尚未添加自定义目录规则，各设备当前按默认四区安全基线"
        "（~/dev 可写、~/Documents 只读、密钥目录禁止）运行。",
        "No custom directory rules yet. All devices use the default 4-zone policy.",
    ),
    "perm_sim_title": ("路径权限试测", "Path Access Simulator"),
    "perm_sim_ph": (
        "输入任意文件或目录路径测试读/写/删权限，如 ~/Documents/notes.md",
        "Test any path, e.g. ~/Documents/notes.md",
    ),
    "perm_sim_btn": ("检测权限", "Check"),
    "sess_search_ph": (
        "检索会话名、应用、提示词或工具...",
        "Filter sessions, apps, prompts, tools...",
    ),
    "sf_all": ("全部", "All"),
    "sf_active": ("活跃", "Active"),
    "sf_gui": ("GUI", "GUI"),
    "sf_job": ("Agent", "Agent"),
    "sf_wf": ("工作流", "Workflow"),
    "sf_burst": ("直连", "Direct"),
    "sf_err": ("异常", "Errors"),
    "no_sessions": ("当日暂无会话或操作记录。", "No sessions or operations recorded."),
    "spot_live": ("当前正在执行", "Running now"),
    "spot_latest": ("最新一步操作", "Latest operation"),
    "hist_ops": ("历史操作轨迹", "Operation History"),
    "order_asc": ("正序 #1 → #N", "Order: #1 → #N"),
    "order_desc": ("倒序 #N → #1", "Order: #N → #1"),
}

_STATE_ZH: dict[str, str] = {
    "done": "已完成",
    "completed": "已完成",
    "running": "运行中",
    "queued": "排队中",
    "failed": "失败",
    "cancelled": "已取消",
    "connected": "已连接",
    "restarting": "重连中",
    "disabled": "已禁用",
    "READY": "已就绪",
    "MISSING": "未安装",
    "True": "通过",
    "False": "拦截/失败",
}


def get_static_asset(name: str) -> tuple[bytes, str, str] | None:
    if name == "console.css":
        return _CSS_BYTES, "text/css; charset=utf-8", CSS_ETAG
    if name == "console.js":
        return _JS_BYTES, "application/javascript; charset=utf-8", JS_ETAG
    return None


def t(lang: str, key: str) -> str:
    zh, en = _STRINGS[key]
    return en if lang == "en" else zh


def _esc(value: Any) -> str:
    return escape(str(value if value is not None else ""))


def _pill(text: str, tone: str = "") -> str:
    cls = f"pill {tone}".strip()
    return f"<span class='{cls}'>{_esc(text)}</span>"


def _state_pill(state: str, lang: str = "zh") -> str:
    label = state if lang == "en" else _STATE_ZH.get(state, state)
    if state in ("done", "completed", "connected", "True", "READY"):
        return _pill(label, "ok")
    if state in ("failed", "cancelled", "False", "MISSING"):
        return _pill(label, "bad")
    return _pill(label, "warn")


def _human_os_label(os_obj: dict[str, Any] | None) -> str:
    if not isinstance(os_obj, dict):
        return "Remote Host"
    plat = str(os_obj.get("platform") or "").strip()
    ver = str(os_obj.get("productVersion") or "").strip()
    arch = str(os_obj.get("arch") or "").strip()
    low_p = plat.lower()
    if low_p == "darwin" or "mac" in low_p:
        base = f"macOS {ver}".strip() if ver else "macOS"
        return f"{base} ({arch})" if arch else base
    if low_p == "linux":
        return f"Linux ({arch})" if arch else "Linux"
    parts = [x for x in (plat, ver, arch) if x]
    return " ".join(parts) if parts else "Host"


def _device_icon_svg(os_obj: dict[str, Any] | None, *, is_hub: bool = False) -> str:
    if is_hub:
        return _ICON_HUB_SVG
    plat = str((os_obj or {}).get("platform") or "").lower()
    if plat == "darwin" or "mac" in plat:
        return _ICON_LAPTOP_SVG
    return _ICON_CLOUD_SVG


def _local_tz_label() -> str:
    now = datetime.now().astimezone()
    off = now.strftime("%z")
    if len(off) == 5 and off[1:].isdigit():
        hrs = int(off[:3])
        mins = off[3:]
        return f"UTC{hrs:+d}:{mins}" if mins != "00" else f"UTC{hrs:+d}"
    return now.strftime("%Z") or "Local"


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts)).astimezone().strftime("%H:%M:%S")


def _fmt_dur(start: float | None, end: float | None) -> str:
    if not start or not end or float(end) < float(start):
        return "-"
    sec = float(end) - float(start)
    return f"{sec * 1000:.0f}ms" if sec < 1 else f"{sec:.1f}s"


def _fmt_elapsed(start: float | None, end: float | None, state: str, lang: str) -> str:
    if end:
        return _esc(_fmt_dur(start, end))
    if start and state in ("running", "queued"):
        sec = max(0, int(time.time() - float(start)))
        mins, rem = divmod(sec, 60)
        body = f"{mins}m {rem}s" if mins else f"{sec}s"
        lbl = f"已运行 {body}" if lang != "en" else f"running {body}"
        return f"<span class='live-dur' data-since='{float(start):.1f}'>{_esc(lbl)}</span>"
    return "-"


def _fmt_uptime(seconds: int, lang: str) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if lang == "en":
        parts = [f"{hours}h", f"{mins}m"]
        return f"{days}d " + " ".join(parts) if days else " ".join(parts)
    parts = [f"{hours}小时", f"{mins}分"]
    return f"{days}天" + "".join(parts) if days else "".join(parts)


def _adjacent_day(day: str, delta: int) -> str:
    dt = datetime.strptime(day, "%Y-%m-%d") + timedelta(days=delta)
    return dt.strftime("%Y-%m-%d")


def _step_label(step_key: str) -> tuple[str, int]:
    parts = step_key.split("/")
    labels: list[str] = []
    for p in parts:
        if p.startswith("ph:"):
            labels.append(p.split(":", 2)[2] if p.count(":") >= 2 else p)
        elif p.startswith("par:"):
            labels.append(f"parallel #{p.rsplit(':', 1)[-1]}")
        elif p.startswith("ws:"):
            labels.append(f"workspace:{p[3:]}")
        elif ":" in p:
            labels.append(p.split(":", 1)[1])
        else:
            labels.append(p)
    return " -> ".join(labels), min(3, max(0, len(parts) - 1))


def _lang_btn(lang: str) -> str:
    nxt = "en" if lang != "en" else "zh"
    lbl = "EN" if lang != "en" else "中文"
    return (
        f"<button type='button' id='lang-btn' class='btn btn-ghost btn-sm' "
        f"data-next-lang='{nxt}'>{lbl}</button>"
    )


def _render_safety_segmented(safety_mode: str, day: str, lang: str) -> str:
    items = [
        ("normal", t(lang, "mode_normal"), "tone-ok"),
        ("read_only", t(lang, "mode_ro"), "tone-warn"),
        ("paused", t(lang, "mode_paused"), "tone-bad"),
    ]
    track_tone = (
        "tone-ok"
        if safety_mode == "normal"
        else ("tone-warn" if safety_mode == "read_only" else "tone-bad")
    )
    segs: list[str] = []
    for mode_val, label, tone_cls in items:
        if mode_val == safety_mode:
            segs.append(
                f"<span class='seg-btn active {tone_cls}' aria-pressed='true'>{_esc(label)}</span>"
            )
        else:
            segs.append(
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='set_safety_mode'>"
                "<input type='hidden' name='view' value='fleet'>"
                f"<input type='hidden' name='mode' value='{mode_val}'>"
                f"<button type='submit' class='seg-btn {tone_cls}'>{_esc(label)}</button>"
                "</form>"
            )
    return f"<div class='seg-track {track_tone}' role='group'>{''.join(segs)}</div>"


def _render_snapshot_actions(
    snap_id: str,
    day: str,
    lang: str,
    restored_snapshots: set[str] | None,
    *,
    return_view: str = "",
) -> list[str]:
    zh = lang != "en"
    out = [
        f"<button type='button' class='btn btn-sm' data-diff-snap='{_esc(snap_id)}'>Diff</button>"
    ]
    if snap_id in (restored_snapshots or ()):
        out.append(_pill("已还原" if zh else "Restored", "ok"))
    else:
        view_input = (
            f"<input type='hidden' name='view' value='{_esc(return_view)}'>" if return_view else ""
        )
        out.append(
            f"<form method='post' action='?day={_esc(day)}' class='inline-form' "
            f"data-confirm='{_esc(t(lang, 'confirm_undo'))}'>"
            "<input type='hidden' name='action' value='undo_snapshot'>"
            f"{view_input}"
            f"<input type='hidden' name='snapshot_id' value='{_esc(snap_id)}'>"
            "<button type='submit' class='btn btn-sm'>"
            f"{'一键还原' if zh else 'Undo'}</button></form>"
        )
    return out


def _gap_label(gap_sec: float, lang: str) -> str:
    mins = int(gap_sec // 60)
    hrs, rem_m = divmod(mins, 60)
    if lang == "en":
        if hrs:
            return f"{hrs}h {rem_m}m gap" if rem_m else f"{hrs}h gap"
        return f"{mins} min gap"
    if hrs:
        return f"间隔 {hrs} 小时 {rem_m} 分钟" if rem_m else f"间隔 {hrs} 小时"
    return f"间隔 {mins} 分钟"


def _state_dot_tone(state: str) -> str:
    if state in ("done", "completed", "connected", "True", "READY"):
        return "ok"
    if state in ("failed", "cancelled", "False", "MISSING"):
        return "bad"
    return "warn"


def _render_workflows_section(workflows: list[dict[str, Any]], day: str, lang: str) -> str:
    rows: list[str] = []
    for w in workflows:
        events = w.get("events") or []
        steps = w.get("steps") or []
        cache_hits = {e.get("message", "") for e in events if e.get("kind") == "cache_hit"}
        done_steps = sum(
            1 for s in steps if s["status"] == "completed" and s["kind"] != "workspace"
        )
        total_steps = sum(1 for s in steps if s["kind"] != "workspace")
        pct = round(done_steps / total_steps * 100) if total_steps else 0
        st_str = str(w["state"])
        st_tone = _state_dot_tone(st_str)
        st_lbl = st_str if lang == "en" else _STATE_ZH.get(st_str, st_str)

        wf_node = str(w.get("node") or "").strip()
        wf_node_input = (
            f"<input type='hidden' name='node' value='{_esc(wf_node)}'>" if wf_node else ""
        )
        ctrl = ""
        if st_str == "running":
            ctrl = (
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_wf'))}'>"
                "<input type='hidden' name='action' value='cancel_workflow'>"
                "<input type='hidden' name='view' value='jobs'>"
                f"{wf_node_input}"
                f"<input type='hidden' name='workflow_id' value='{_esc(w['id'])}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
        elif st_str in ("failed", "cancelled"):
            ctrl = (
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='resume_workflow'>"
                "<input type='hidden' name='view' value='jobs'>"
                f"{wf_node_input}"
                f"<input type='hidden' name='workflow_id' value='{_esc(w['id'])}'>"
                f"<button type='submit' class='btn btn-primary btn-sm'>"
                f"{_esc(t(lang, 'resume_wf'))}</button></form>"
            )

        step_nodes: list[str] = []
        for st in steps:
            label, depth = _step_label(str(st["step_key"]))
            hit = (
                f"<span class='mono-tag'>{_esc(t(lang, 'cache_hit').upper())}</span>"
                if st["step_key"] in cache_hits
                else ""
            )
            j_link = (
                f"<button type='button' class='pill-btn active' "
                f"data-open-job='{_esc(st['job_id'])}'>#{_esc(st['job_id'])}</button>"
                if st.get("job_id")
                else ""
            )
            detail_txt = st.get("error") or st.get("output_json") or ""
            detail_box = (
                f"<details class='raw-drawer'><summary>{_esc(t(lang, 'step_payload'))}"
                f"</summary><pre class='term'>{_esc(detail_txt[:1800])}</pre></details>"
                if detail_txt
                else ""
            )
            s_tone = _state_dot_tone(str(st["status"]))
            s_lbl = (
                str(st["status"])
                if lang == "en"
                else _STATE_ZH.get(str(st["status"]), str(st["status"]))
            )
            step_nodes.append(
                f"<div class='step-item' style='margin-left:{depth * 14}px'>"
                "<div style='flex:1;min-width:0'>"
                "<div class='row'>"
                f"<span class='mono-tag'>{_esc(str(st['kind']))}</span>"
                f"<code>{_esc(label)}</code> {hit} {j_link}</div>"
                f"{detail_box}</div>"
                f"<span class='status-dot {s_tone}'>"
                f"<span class='dot {s_tone}'></span>{_esc(s_lbl)}</span></div>"
            )

        ev_lines = "\n".join(
            f"[{e.get('seq')}] {e.get('kind')}: {e.get('message')}" for e in events
        )
        out_txt = w.get("error") or w.get("result_json") or ""
        progress_bar = (
            f"<div class='meter'><span style='width:{pct}%'></span></div>" if total_steps else ""
        )
        wf_dur = _fmt_elapsed(w.get("created_at"), w.get("finished_at"), st_str, lang)
        wf_title = str(w.get("name") or f"workflow · {done_steps}/{total_steps}")
        right_tag = (
            ctrl
            if ctrl
            else f"<span class='mono-tag'>{done_steps}/{total_steps} "
            f"{_esc(t(lang, 'steps_lbl'))}</span>"
        )
        rows.append(
            f"<details class='job-row' id='wf-{_esc(w['id'])}'>"
            "<summary class='job-row-summary'>"
            f"<span class='dot {st_tone}' title='{_esc(st_lbl)}'></span>"
            f"<span class='job-id'>{_esc(w['id'])}</span>"
            "<span class='job-agent'>workflow</span>"
            f"<span class='job-node'>{_esc(wf_node or '-')}</span>"
            f"<span class='job-title'>{_esc(wf_title)}</span>"
            f"<span class='job-time'>{wf_dur} · {_fmt_ts(w.get('created_at'))}</span>"
            f"{right_tag}"
            "</summary>"
            "<div class='job-row-body'>"
            "<div class='row' style='justify-content:space-between;flex-wrap:wrap'>"
            "<div class='actions'>"
            f"<span class='status-dot {st_tone}'>"
            f"<span class='dot {st_tone}'></span>{_esc(st_lbl)}</span>"
            f"<span class='mono-tag'>{_esc(str(w['mode']))}</span>"
            f"{progress_bar}</div>{ctrl}</div>"
            + (f"<div class='step-tree'>{''.join(step_nodes)}</div>" if step_nodes else "")
            + (
                f"<details class='raw-drawer'><summary>{_esc(t(lang, 'res_err'))}</summary>"
                f"<pre class='term'>{_esc(out_txt[:3000])}</pre></details>"
                if out_txt
                else ""
            )
            + (
                f"<details class='raw-drawer'><summary>{_esc(t(lang, 'events'))} "
                f"({len(events)})</summary><pre class='term'>{_esc(ev_lines)}</pre></details>"
                if ev_lines
                else ""
            )
            + (
                f"<details class='raw-drawer'><summary>{_esc(t(lang, 'wf_script'))}"
                f"</summary><pre class='term'>{_esc(w.get('script', ''))}</pre></details>"
            )
            + "</div></details>"
        )

    return "".join(rows)


def _err_line(j: dict[str, Any]) -> str:
    failed = j.get("state") == "failed"
    if not j.get("error") and not (failed and j.get("hint")):
        return ""
    inner = _esc(j["error"]) if j.get("error") else ""
    if failed and j.get("hint"):
        inner += f"<div class='sm'>{_esc(j['hint'])}</div>"
    return f"<div class='err-box'>{inner}</div>"


def _render_jobs_section(
    jobs: list[dict[str, Any]],
    day: str,
    lang: str,
    *,
    workflows: list[dict[str, Any]] | None = None,
) -> str:
    rows: list[str] = []
    wf_list = list(workflows or [])
    wf_html = _render_workflows_section(wf_list, day, lang) if wf_list else ""
    for j in jobs:
        st_str = str(j["state"])
        st_tone = _state_dot_tone(st_str)
        st_lbl = st_str if lang == "en" else _STATE_ZH.get(st_str, st_str)
        lineage: list[str] = []
        if j.get("profile"):
            lineage.append(f"<span class='mono-tag'>profile:{_esc(j['profile'])}</span>")
        if j.get("skill"):
            lineage.append(f"<span class='mono-tag'>skill:{_esc(j['skill'])}</span>")
        if j.get("parent_job_id"):
            pid = _esc(j["parent_job_id"])
            lineage.append(
                f"<button type='button' class='pill-btn active' data-open-job='{pid}'>"
                f"{_esc(t(lang, 'resumed_from'))} #{pid}</button>"
            )
        if j.get("session_id"):
            lineage.append(f"<span class='mono-tag'>sid:{_esc(j['session_id'])}</span>")
        if j.get("branch"):
            lineage.append(f"<span class='mono-tag'>branch:{_esc(j['branch'])}</span>")
        if j.get("model"):
            lineage.append(f"<span class='mono-tag'>{_esc(j['model'])}</span>")

        j_node = str(j.get("node") or "").strip()
        j_node_input = f"<input type='hidden' name='node' value='{_esc(j_node)}'>" if j_node else ""
        cancel_btn = ""
        if st_str in ("running", "queued"):
            cancel_btn = (
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_job'))}'>"
                "<input type='hidden' name='action' value='cancel_job'>"
                "<input type='hidden' name='view' value='jobs'>"
                f"{j_node_input}"
                f"<input type='hidden' name='job_id' value='{_esc(j['id'])}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )

        out_preview = str(j.get("result") or j.get("log_tail") or "")
        prompt_preview = clean_prompt_preview(str(j.get("prompt") or ""), 120) or str(j["agent"])
        err_line = _err_line(j)
        j_dur = _fmt_elapsed(
            j.get("started_at") or j.get("created_at"), j.get("finished_at"), st_str, lang
        )
        if cancel_btn:
            right_col = cancel_btn
        elif j.get("exit_code") is not None:
            ec = int(j["exit_code"])
            ec_cls = "badge bad" if ec != 0 else "mono-tag"
            right_col = f"<span class='{ec_cls}'>exit {ec}</span>"
        else:
            right_col = f"<span class='mono-tag'>{_esc(st_lbl)}</span>"

        mode_str = str(j.get("mode") or "workspace_write")
        rows.append(
            f"<details class='job-row' id='job-{_esc(j['id'])}'>"
            "<summary class='job-row-summary'>"
            f"<span class='dot {st_tone}' title='{_esc(st_lbl)}'></span>"
            f"<span class='job-id'>{_esc(j['id'])}</span>"
            f"<span class='job-agent'>{_esc(j['agent'])}</span>"
            f"<span class='job-node'>{_esc(j_node or '-')}</span>"
            f"<span class='job-title'>{_esc(prompt_preview)}</span>"
            f"<span class='job-time'>{j_dur} · {_fmt_ts(j.get('created_at'))}</span>"
            f"{right_col}"
            "</summary>"
            "<div class='job-row-body'>"
            "<div class='row' style='justify-content:space-between;flex-wrap:wrap'>"
            "<div class='actions'>"
            f"<span class='status-dot {st_tone}'>"
            f"<span class='dot {st_tone}'></span>{_esc(st_lbl)}</span>"
            f"<span class='mono-tag'>{_esc(mode_str)}</span>"
            f"{''.join(lineage)}</div>{cancel_btn}</div>"
            f"{err_line}"
            f"<pre class='term'># Prompt\n{_esc(j.get('prompt', ''))}</pre>"
            + (
                f"<pre class='term'># Output / Log\n{_esc(out_preview)}</pre>"
                if out_preview
                else ""
            )
            + "</div></details>"
        )
    all_rows = f"{wf_html}{''.join(rows)}"
    body = (
        f"<div class='job-list'>{all_rows}</div>"
        if all_rows
        else (
            f"<div class='muted sm' style='padding:32px 0;text-align:center'>"
            f"{_esc(t(lang, 'no_jobs'))}</div>"
        )
    )
    return f"<div class='hide' data-sec='jobs' data-view-panel='jobs'>{body}</div>"


def _render_telemetry_strip(summary: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    max_h = summary["max_hour_total"]
    bars: list[str] = []
    for h_info in summary["hours"]:
        hr = h_info["hour"]
        tot = h_info["total"]
        fail_n = h_info["fail"]
        if tot == 0:
            title = f"{hr:02d}:00–{hr:02d}:59 · 0"
            bars.append(
                f"<button type='button' class='hbar' data-ahour='{hr}' title='{_esc(title)}'>"
                "<span class='hbar-empty'></span></button>"
            )
            continue
        tot_h = max(12, round(tot / max_h * 48))
        fail_h = round(fail_n / tot * tot_h) if fail_n else 0
        ok_h = max(0, tot_h - fail_h)
        title = f"{hr:02d}:00–{hr:02d}:59 · {tot} {'次调用' if zh else 'calls'}" + (
            f" ({fail_n} {'异常' if zh else 'failed'})" if fail_n else ""
        )
        segs = (f"<span class='hbar-fail' style='height:{fail_h}px'></span>" if fail_h else "") + (
            f"<span class='hbar-ok' style='height:{ok_h}px'></span>" if ok_h else ""
        )
        bars.append(
            f"<button type='button' class='hbar' data-ahour='{hr}' title='{_esc(title)}'>"
            f"<span class='hbar-col'>{segs}</span></button>"
        )

    cats = summary["categories"]
    total = max(1, summary["total"])
    cat_defs = [
        ("gui", "GUI", "cat-seg-gui", "cat-gui"),
        ("shell", "Shell", "cat-seg-shell", "cat-shell"),
        ("fs", "文件" if zh else "Files", "cat-seg-fs", "cat-fs"),
        ("orch", "编排" if zh else "Orch", "cat-seg-orch", "cat-orch"),
        ("device", "设备" if zh else "Device", "cat-seg-device", "cat-device"),
        ("other", "其他" if zh else "Other", "cat-seg-other", "cat-other"),
    ]
    cat_segs = "".join(
        f"<span class='{seg_cls}' style='width:{cats[key] / total * 100:.2f}%' "
        f"title='{_esc(lbl)}: {cats[key]}'></span>"
        for key, lbl, seg_cls, _ in cat_defs
        if cats[key] > 0
    )
    cat_legend = "".join(
        f"<span class='pill {pill_cls}'>{_esc(lbl)} {cats[key]}</span>"
        for key, lbl, _, pill_cls in cat_defs
        if cats[key] > 0
    )

    top_tool_chips = "".join(
        f"<button type='button' class='pill-btn' data-atool='{_esc(name)}'>"
        f"<code>{_esc(name)}</code> · {cnt}"
        + (f" <span style='color:var(--bad)'>({fails}!)</span>" if fails else "")
        + "</button>"
        for name, cnt, fails in summary["top_tools"]
    )
    session_chips = "".join(
        f"<button type='button' class='pill-btn' data-asession='{_esc(sname)}'>"
        f"session:{_esc(sname)} · {scnt}</button>"
        for sname, scnt in summary["sessions"][:4]
    )

    p50_s, _, _ = format_duration_ms(summary["p50_ms"])
    p95_s, _, _ = format_duration_ms(summary["p95_ms"])
    max_s, _, _ = format_duration_ms(summary["max_ms"])
    lat_text = (
        f"P50 {p50_s} · P95 {p95_s} · {'最慢' if zh else 'Max'} {max_s}"
        if summary["max_ms"] > 0
        else "-"
    )

    return (
        "<div class='telem-grid'>"
        "<div class='telem-card'>"
        f"<div class='telem-head'><strong class='sm'>{_esc(t(lang, 'hourly_act'))}</strong>"
        f"<span class='muted xs'>00:00–23:59</span></div>"
        f"<div class='hour-bars'>{''.join(bars)}</div>"
        "<div class='hour-ticks'><span>00</span><span>06</span><span>12</span>"
        "<span>18</span><span>23</span></div></div>"
        "<div class='telem-card'>"
        f"<div class='telem-head'><strong class='sm'>{_esc(t(lang, 'cat_top'))}</strong>"
        f"<span class='muted xs'>{_esc(t(lang, 'lat_lbl'))}: {_esc(lat_text)}</span></div>"
        f"<div class='cat-bar'>{cat_segs}</div>"
        f"<div class='meta-pills' style='margin-top:0'>{cat_legend}</div>"
        f"<div class='meta-pills' style='margin-top:8px'>{top_tool_chips}</div>"
        + (
            f"<div class='meta-pills' style='margin-top:7px'>"
            f"<span class='muted xs'>{_esc(t(lang, 'sess_lbl'))}:</span>{session_chips}</div>"
            if session_chips
            else ""
        )
        + "</div></div>"
    )


def _render_date_nav(day: str, available_days: list[str], lang: str) -> str:
    zh = lang != "en"
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    prev_day, next_day = _adjacent_day(day, -1), _adjacent_day(day, 1)
    prev_href = "?view=sessions" if prev_day == today else f"?day={_esc(prev_day)}&view=sessions"
    next_href = "?view=sessions" if next_day == today else f"?day={_esc(next_day)}&view=sessions"
    today_btn = (
        f"<a class='btn btn-sm btn-primary' href='?view=sessions'>{_esc(t(lang, 'today'))}</a>"
        if day != today
        else ""
    )
    jump_html = ""
    if available_days:
        days_list = [today, *[d for d in available_days if d != today]]
        if day not in days_list:
            days_list = sorted({*days_list, day}, reverse=True)
        opts: list[str] = []
        for d in days_list:
            val = "?view=sessions" if d == today else f"?day={_esc(d)}&view=sessions"
            lbl = f"{d} ({t(lang, 'today')})" if d == today else d
            sel = " selected" if d == day else ""
            opts.append(f"<option value='{val}'{sel}>{_esc(lbl)}</option>")
        jump_lbl = "有记录日期" if zh else "Recorded days"
        jump_html = (
            f"<select class='select-sm' aria-label='{_esc(jump_lbl)}' "
            "onchange='if(this.value)location.href=this.value'>"
            f"{''.join(opts)}</select>"
        )
    day_short = day[5:] if len(day) == 10 else day
    day_disp = f"{'今天' if zh else 'Today'} · {day_short}" if day == today else day
    return (
        "<div class='actions' style='gap:6px'>"
        f"{jump_html}"
        "<div class='date-stepper'>"
        f"<a href='{prev_href}' title='{_esc(t(lang, 'prev'))}'>&lsaquo;</a>"
        "<label class='date-stepper-label'>"
        f"<span>{_esc(day_disp)}</span>"
        "<form method='get' action=''>"
        "<input type='hidden' name='view' value='sessions'>"
        f"<input type='date' name='day' value='{_esc(day)}' onchange='this.form.submit()'>"
        "</form></label>"
        f"<a href='{next_href}' title='{_esc(t(lang, 'next'))}'>&rsaquo;</a>"
        "</div>"
        f"{today_btn}</div>"
    )


def _render_audit_section(
    entries: list[dict[str, Any]],
    day: str,
    available_days: list[str],
    lang: str,
    *,
    audit_total: int | None = None,
    shell_commands_logged: bool = False,
    viewer_local: bool = True,
    show_date_nav: bool = False,
    restored_snapshots: set[str] | None = None,
    job_sid_map: dict[str, str] | None = None,
    known_nodes: list[str] | None = None,
    known_clients: list[str] | None = None,
) -> str:
    zh = lang != "en"
    tz_lbl = _local_tz_label()

    formatted = [format_audit_entry(e, lang) for e in entries]
    summary = summarize_audit_day(entries, lang, formatted=formatted)
    max_ms = max(1.0, float(summary["max_ms"]))

    total_day = audit_total if audit_total is not None else len(entries)
    trunc_pill = ""
    if total_day > len(entries):
        trunc_pill = _pill(
            f"显示最近 {len(entries)} / {total_day} 条"
            if zh
            else f"Latest {len(entries)} / {total_day}",
            "warn",
        )
        if len(entries) < 2000:
            next_lim = min(2000, total_day)
            trunc_pill += (
                f"<a class='btn btn-sm' href='?day={_esc(day)}&limit={next_lim}&view=audit'>"
                f"{'加载更多' if zh else 'Load more'}</a>"
            )
    if shell_commands_logged:
        redact_pill = _pill("Shell 命令明文" if zh else "Shell cmds logged", "warn")
    elif viewer_local:
        redact_pill = _pill("本地审查 · 密钥脱敏" if zh else "Local view · secrets masked", "ok")
    else:
        redact_pill = _pill(
            "远端视图 · Shell 命令已隐藏" if zh else "Remote view · shell hidden", "warn"
        )

    telem_html = _render_telemetry_strip(summary, lang) if entries else ""

    alert_html = ""
    if summary["failed"] > 0:
        fail_items = "".join(
            "<div class='alert-item'>"
            f"<code>{_esc(fs['time'])}</code>"
            f"<code>{_esc(fs['tool'])}</code>"
            + (_pill(f"rule:{fs['rule']}", "bad") if fs["rule"] else "")
            + f"<span class='sm'>{_esc(fs['headline'])}</span></div>"
            for fs in summary["failure_samples"]
        )
        fail_title = (
            f"{summary['failed']} 条调用失败或被策略拦截"
            if zh
            else f"{summary['failed']} failed or policy-denied calls"
        )
        alert_html = (
            "<div class='alert-strip'>"
            f"<div><strong style='color:var(--bad)'>{_esc(fail_title)}</strong>"
            f"<div class='alert-list'>{fail_items}</div></div>"
            "<button type='button' class='btn btn-danger btn-sm' data-jump-fail='1'>"
            f"{_esc(t(lang, 'fail_alert_only'))}</button></div>"
        )

    rows: list[str] = []
    prev_epoch: float | None = None
    sid_map = job_sid_map or {}
    for item in formatted:
        cur_epoch = item["ts_epoch"]
        if prev_epoch is not None and cur_epoch is not None and abs(prev_epoch - cur_epoch) >= 300:
            gap_txt = _gap_label(abs(prev_epoch - cur_epoch), lang)
            rows.append(f"<tr class='gap-row'><td colspan='3'>── {_esc(gap_txt)} ──</td></tr>")
        prev_epoch = cur_epoch

        ok_flag = item["ok"]
        is_hint = bool(item.get("is_hint"))
        is_hard_fail = bool(item.get("is_hard_fail", not ok_flag))
        cat = item["category"]
        tool = item["tool"]
        rule_html = (
            _pill(f"rule: {item['rule']}", "warn" if is_hint else "bad") if item["rule"] else ""
        )
        chips_html: list[str] = []
        for kind, lbl, fval in item["chips"]:
            if kind == "session":
                chips_html.append(
                    f"<button type='button' class='pill-btn' data-asession='{_esc(fval)}'>"
                    f"{_esc(lbl)}</button>"
                )
            elif kind in ("client", "client_console"):
                chips_html.append(
                    f"<button type='button' class='pill-btn' data-aclient='{_esc(fval)}'>"
                    f"{_esc(lbl)}</button>"
                )
            elif kind == "node":
                chips_html.append(
                    f"<button type='button' class='pill-btn active' data-anode='{_esc(fval)}'>"
                    f"{_esc(lbl)}</button>"
                )
            elif kind == "node_unset":
                chips_html.append(_pill(lbl, "warn"))
            elif kind == "job":
                target_sid = sid_map.get(fval)
                if target_sid:
                    chips_html.append(
                        f"<button type='button' class='pill-btn active' "
                        f"data-open-sid='{_esc(target_sid)}'>{_esc(lbl)}</button>"
                    )
                else:
                    chips_html.append(
                        f"<button type='button' class='pill-btn active' "
                        f"data-open-job='{_esc(fval)}'>{_esc(lbl)}</button>"
                    )
            elif kind == "masked":
                chips_html.append(_pill(lbl, "warn"))
            elif kind == "secret_masked":
                chips_html.append(_pill(lbl, "info"))
            elif kind == "snapshot":
                chips_html.append(_pill(lbl, "pill-muted"))
                chips_html.extend(
                    _render_snapshot_actions(
                        fval, day, lang, restored_snapshots, return_view="audit"
                    )
                )
            else:
                chips_html.append(_pill(lbl, "pill-muted"))

        err_box = ""
        if not ok_flag and (item["error_headline"] or rule_html):
            box_cls = "hint-inline" if is_hint else "err-inline"
            err_box = f"<div class='{box_cls}'>{rule_html} {_esc(item['error_headline'])}</div>"

        drawer_parts: list[str] = []
        if item["raw_args_json"]:
            drawer_parts.append(f"<pre class='term'>{_esc(item['raw_args_json'])}</pre>")
        if item["error_full"] and item["error_full"] != item["error_headline"]:
            drawer_parts.append(f"<pre class='term'># Error\n{_esc(item['error_full'])}</pre>")
        raw_drawer = (
            f"<details class='raw-drawer'><summary>{_esc(t(lang, 'raw_payload'))}</summary>"
            f"{''.join(drawer_parts)}</details>"
            if drawer_parts
            else ""
        )

        dur_tone = item["duration_tone"]
        dur_cls = f" style='color:var(--{dur_tone})'" if dur_tone else ""
        dur_pct = (
            min(100, max(4, round(item["duration_ms"] / max_ms * 100)))
            if item["duration_ms"] > 0
            else 0
        )
        dur_bar = (
            f"<div class='dur-meter {dur_tone}'><span style='width:{dur_pct}%'></span></div>"
            if dur_pct
            else ""
        )

        hr_attr = str(item["hour"]) if item["hour"] is not None else ""
        if ok_flag:
            status_html = ""
        elif is_hint:
            hint_lbl = "参数提示" if zh else "Param Hint"
            status_html = f"<div style='margin-top:4px'>{_pill(hint_lbl, 'warn')}</div>"
        else:
            status_html = f"<div style='margin-top:4px'>{_state_pill('False', lang)}</div>"
        row_cls = " hint" if is_hint else (" fail" if is_hard_fail else "")
        sum_txt = str(item.get("summary") or "").strip()
        sum_html = (
            f"<div class='act-sum'>{_esc(sum_txt)}</div>" if (sum_txt and sum_txt != "-") else ""
        )
        rows.append(
            f"<tr class='audit-row{row_cls}' "
            f"data-tool='{_esc(tool)}' data-ok='{'0' if is_hard_fail else '1'}' "
            f"data-hint='{'1' if is_hint else '0'}' "
            f"data-node='{_esc(item.get('node') or '')}' "
            f"data-client='{_esc(item.get('client') or '')}' "
            f"data-cat='{_esc(cat)}' data-hour='{_esc(hr_attr)}' "
            f"data-dur='{item['duration_ms']:.1f}' "
            f"data-session='{_esc(item['session'])}' data-ckey='{_esc(item['collapse_key'])}'>"
            "<td class='col-time'>"
            f"<div><code class='muted'>{_esc(item['time_str'])}</code> "
            "<span class='pill acc fold-badge hide'></span></div>"
            f"{status_html}</td>"
            "<td class='col-detail'>"
            "<div class='act-head'>"
            f"<span class='cat-{_esc(cat)}'>{_esc(item['category_label'])}</span>"
            f"<strong>{_esc(item['action_label'])}</strong>"
            f"<code class='tool-code'>{_esc(tool)}</code>"
            f"{''.join(chips_html)}</div>"
            f"{sum_html}"
            f"{err_box}{raw_drawer}</td>"
            "<td class='col-dur'>"
            f"<span{dur_cls}><code class='muted'>{_esc(item['duration_label'])}</code></span>"
            f"{dur_bar}</td></tr>"
        )

    empty_filter_row = (
        "<tr id='audit-empty-row' class='hide'><td colspan='3' class='empty-cell'>"
        f"<div>{_esc(t(lang, 'no_match_audit'))}</div>"
        "<button type='button' id='audit-empty-reset' class='btn btn-sm' style='margin-top:8px'>"
        f"{_esc(t(lang, 'clear_filters'))}</button></td></tr>"
    )
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    empty_audit_msg = (
        f"{_esc(day)} · {_esc(t(lang, 'no_audit'))}" if day != today else _esc(t(lang, "no_audit"))
    )
    empty_audit_btn = (
        "<div style='margin-top:10px'>"
        "<a class='btn btn-sm btn-primary' href='?view=sessions'>"
        f"{'回到今天' if lang != 'en' else 'Back to Today'}</a></div>"
        if day != today
        else ""
    )
    empty_audit = (
        f"<tr><td colspan='3' class='empty-cell'><div>{empty_audit_msg}</div>"
        f"{empty_audit_btn}</td></tr>"
    )
    tbody = ("".join(rows) + empty_filter_row) if rows else empty_audit
    cats = summary["categories"]
    nav_html = _render_date_nav(day, available_days, lang) if show_date_nav else ""

    audit_dim_parts: list[str] = []
    if known_nodes and len(known_nodes) >= 2:
        n_btns = "".join(
            f"<button type='button' class='pill-btn' data-anode-filter='{_esc(n)}'>"
            f"{_esc(n)}</button>"
            for n in known_nodes
        )
        audit_dim_parts.append(
            "<div class='actions' style='gap:4px'>"
            f"<span class='muted xs'>{'设备' if zh else 'Device'}:</span>"
            "<button type='button' class='pill-btn active' data-anode-filter='all'>"
            f"{'全部' if zh else 'All'}</button>{n_btns}</div>"
        )
    if known_clients:
        c_btns = "".join(
            f"<button type='button' class='pill-btn' data-aclient-filter='{_esc(c)}'>"
            f"{_esc(c)}</button>"
            for c in known_clients
        )
        audit_dim_parts.append(
            "<div class='actions' style='gap:4px'>"
            f"<span class='muted xs'>{'来源' if zh else 'Caller'}:</span>"
            "<button type='button' class='pill-btn active' data-aclient-filter='all'>"
            f"{'全部' if zh else 'All'}</button>{c_btns}</div>"
        )
    audit_dim_bar = (
        "<div class='actions' style='gap:12px;margin-bottom:10px;flex-wrap:wrap'>"
        f"{''.join(audit_dim_parts)}</div>"
        if audit_dim_parts
        else ""
    )

    return (
        "<div class='panel hide' id='audit-panel' data-view-panel='audit'>"
        "<div class='panel-head'>"
        "<div class='actions'>"
        f"<h2>{_esc(t(lang, 'audit_h'))} ({_esc(day)} {_esc(tz_lbl)})</h2>"
        f"{trunc_pill}{redact_pill}</div>"
        f"{nav_html}</div>"
        f"{telem_html}{alert_html}"
        "<div class='form-row' style='margin-bottom:10px'>"
        f"<input id='audit-q' type='text' placeholder='{_esc(t(lang, 'search_ph'))}' "
        "style='min-width:240px;flex:1'>"
        "<div class='view-tabs'>"
        f"<button type='button' class='tab active' data-af='all'>"
        f"{_esc(t(lang, 'af_all'))} ({summary['total']})</button>"
        f"<button type='button' class='tab' data-af='fail'>"
        f"{_esc(t(lang, 'af_fail'))} ({summary['failed']})</button>"
        f"<button type='button' class='tab' data-af='gui'>"
        f"{_esc(t(lang, 'af_gui'))} ({cats['gui']})</button>"
        f"<button type='button' class='tab' data-af='fs'>"
        f"{_esc(t(lang, 'af_fs'))} ({cats['fs_shell']})</button>"
        f"<button type='button' class='tab' data-af='orch'>"
        f"{_esc(t(lang, 'af_orch'))} ({cats['orch']})</button>"
        "</div>"
        "<button type='button' id='collapse-polls-btn' class='btn'>"
        f"{_esc(t(lang, 'fold_polls'))}</button>"
        "<button type='button' id='sort-dur-btn' class='btn'>"
        f"{_esc(t(lang, 'sort_dur'))}</button>"
        "</div>"
        f"{audit_dim_bar}"
        "<div class='filter-meta'>"
        "<div id='audit-active-filters' class='actions'></div>"
        f"<span id='audit-count' class='muted sm'>{summary['total']}</span>"
        "</div>"
        "<table><thead><tr>"
        f"<th class='col-time'>{_esc(t(lang, 'th_time'))}</th>"
        f"<th>{_esc(t(lang, 'th_action'))}</th>"
        f"<th class='col-dur'>{_esc(t(lang, 'th_dur'))}</th>"
        f"</tr></thead><tbody id='audit-tbody'>{tbody}</tbody></table></div>"
    )


def _render_protocol_layer(snapshot: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    proto = snapshot.get("protocol") if isinstance(snapshot.get("protocol"), dict) else {}
    transport = str(proto.get("transport") or "MCP Streamable HTTP")
    mcp_path = str(proto.get("mcp_path_display") or "/<pathSecret>/mcp")
    public_url = str(proto.get("public_base_url") or "")
    local_listen = str(proto.get("local_listen") or "")
    auth_on = bool(proto.get("auth_enabled", True))
    oauth = proto.get("oauth") if isinstance(proto.get("oauth"), dict) else {}
    access_n = int(oauth.get("active_access") or 0)
    refresh_n = int(oauth.get("active_refresh") or 0)
    clients = [str(c) for c in (oauth.get("clients") or [])]

    roots = [str(r) for r in (proto.get("roots") or [])]
    deny_n = int(proto.get("deny_rules_count") or 0)
    rm_trash = bool(proto.get("rm_to_trash", True))
    shell_logged = bool(
        proto.get("shell_commands_logged", snapshot.get("shell_commands_logged", False))
    )
    viewer_local = bool(proto.get("viewer_local", snapshot.get("viewer_local", True)))
    if shell_logged:
        shell_pill = _pill("Shell 命令明文" if zh else "Cmds logged", "warn")
    elif viewer_local:
        shell_pill = _pill("本地审查 · 密钥脱敏" if zh else "Local view · secrets masked", "ok")
    else:
        shell_pill = _pill(
            "远端视图 · Shell 命令已隐藏" if zh else "Remote view · shell hidden", "warn"
        )

    client_chips = "".join(_pill(c, "acc") for c in clients) or (
        f"<span class='muted xs'>{'暂未注册客户端' if zh else 'No DCR clients yet'}</span>"
    )
    auth_badge = (
        _pill("OAuth 2.1 · PKCE · DCR", "ok")
        if auth_on
        else _pill("DG_AUTH=disable" if not zh else "认证已关闭 (本地模式)", "warn")
    )
    tok_summary = (
        f"{access_n} 访问令牌 · {refresh_n} 刷新令牌"
        if zh
        else f"{access_n} access · {refresh_n} refresh tokens"
    )
    fleet_nodes = list(snapshot.get("fleet_nodes") or [])
    has_fleet = bool(fleet_nodes)
    hub_self = str(snapshot.get("hub_self_name") or snapshot["device"].get("deviceName") or "hub")
    scoped_roots = snapshot.get("scoped_roots_by_node") or {}
    if has_fleet:
        device_total = 1 + len(fleet_nodes)
        online_total = 1 + sum(1 for n in fleet_nodes if n.get("online"))
        head_meta = f"{online_total}/{device_total} {'台设备在线' if zh else 'devices online'}"
        card1_label = "统一入口与多机网格" if zh else "Unified Ingress & Fleet Mesh"
        card1_val = f"{_pill(transport, 'info')}{_pill('Reverse WS Mesh', 'acc')}"
        node_ep = (
            f"{public_url}/<pathSecret>/nodes/<device>/mcp"
            if public_url
            else "/<pathSecret>/nodes/<device>/mcp"
        )
        card1_endpoints = (
            f"<div class='sm'><code>{_esc(public_url + mcp_path if public_url else mcp_path)}"
            "</code></div>"
            f"<div class='xs muted' style='margin-top:2px'><code>{_esc(node_ep)}</code></div>"
        )
        host_meta = (
            f"已纳管 {device_total} 台设备（{online_total} 在线）· 中枢宿主 {hub_self}"
            if zh
            else f"{device_total} devices ({online_total} online) · Hub on {hub_self}"
        )
        if scoped_roots:
            roots_title = " · ".join(f"{k}: {', '.join(v)}" for k, v in scoped_roots.items())
            roots_pill = _pill(
                "存在单机根目录限制" if zh else "Local roots active",
                "warn",
            )
        else:
            roots_title = "全舰队默认四区安全基线" if zh else "Fleet Default 4-Zone Baseline"
            roots_pill = _pill(
                "全舰队四区安全基线" if zh else "Fleet 4-Zone Baseline",
                "ok",
            )
        extra_guard = _pill("三层权限隔离" if zh else "3-Layer Ceiling", "info")
    else:
        dev = snapshot["device"]
        os_info, disk = dev["os"], dev["disk"]
        free_gb = round(disk["freeBytes"] / (1024**3), 1)
        head_meta = local_listen or "localhost"
        card1_label = "入口协议与宿主机" if zh else "Ingress & Host"
        card1_val = _pill(transport, "info")
        card1_endpoints = (
            f"<div class='sm'><code>{_esc(public_url + mcp_path if public_url else mcp_path)}"
            "</code></div>"
        )
        host_meta = (
            f"{_human_os_label(os_info)} · "
            f"{t(lang, 'uptime')} {_fmt_uptime(int(dev['uptimeSeconds']), lang)} · "
            f"{t(lang, 'disk')} {disk['usedPercent']}% ({free_gb} GB {t(lang, 'free')})"
        )
        roots_title = (
            ", ".join(roots) if roots else ("默认四区安全基线" if zh else "Default 4-Zone Baseline")
        )
        roots_pill = (
            _pill(f"{len(roots)} {'个文件根目录' if zh else 'FS roots'}", "ok")
            if roots
            else _pill("四区安全基线" if zh else "4-Zone Baseline", "ok")
        )
        extra_guard = ""

    client_sum = (
        f"{len(clients)} {'客户端' if zh else 'clients'}"
        if clients
        else ("0 客户端" if zh else "0 clients")
    )
    return (
        "<section id='layer-protocol'>"
        "<div class='row' style='justify-content:space-between;margin-bottom:10px'>"
        f"<strong class='sm'>{_esc(t(lang, 'l01_title'))}</strong>"
        f"<span class='muted xs'>{_esc(client_sum)} · {_esc(head_meta)}</span>"
        "</div>"
        "<div class='proto-grid'>"
        "<div class='proto-card'>"
        f"<h4>{_esc(card1_label)}</h4>"
        f"<div class='actions' style='gap:6px'>{card1_val}</div>"
        f"{card1_endpoints}"
        f"<div class='muted xs'>{_esc(host_meta)}</div>"
        "</div>"
        "<div class='proto-card'>"
        f"<h4>{'认证协议与授权客户端' if zh else 'Auth & Clients'}</h4>"
        f"<div class='actions' style='gap:6px'>{auth_badge}{client_chips}</div>"
        f"<div class='muted xs'>{_esc(tok_summary)}</div>"
        "</div>"
        "<div class='proto-card'>"
        f"<h4>{'安全边界与策略护栏' if zh else 'Guardrails & Policy'}</h4>"
        f"<div class='meta-pills' title='{_esc(roots_title)}'>"
        f"{roots_pill}{extra_guard}"
        + ("<span class='mono-tag'>rm → ~/.Trash</span>" if rm_trash else "")
        + (
            f"<span class='mono-tag'>{deny_n} {'条拒绝规则' if zh else 'deny rules'}</span>"
            if deny_n
            else ""
        )
        + shell_pill
        + "<span class='mono-tag'>Egress Scrubber</span>"
        + "</div></div></div></section>"
    )


def _render_capabilities_layer(snapshot: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    cap_profiles = [p for p in (snapshot.get("capability_profiles") or []) if isinstance(p, dict)]
    all_node_names = [str(p["name"]) for p in cap_profiles]

    def _render_pane_parts(
        pane_tools: list[dict[str, Any]],
        pane_domains: list[dict[str, Any]],
        *,
        show_node_scopes: bool,
        prefix_lbl: str = "",
    ) -> tuple[str, str]:
        native_n = sum(1 for item in pane_tools if item.get("native", True))
        mount_n = len(pane_tools) - native_n
        groups: list[str] = []
        for idx, dom in enumerate(pane_domains):
            dom_tools = dom["tools"]
            st = str(dom["status"])
            if st in ("ready", "connected"):
                st_tone = "ok"
                st_lbl = (
                    _STATE_ZH.get("READY" if st == "ready" else "connected", st)
                    if zh
                    else ("Ready" if st == "ready" else "Connected")
                )
            elif st in ("limited", "restarting"):
                st_tone = "warn"
                st_lbl = (
                    ("受限" if zh else "Limited")
                    if st == "limited"
                    else (_STATE_ZH.get(st, st) if zh else st)
                )
            else:
                st_tone = "bad" if st == "failed" else ""
                st_lbl = _STATE_ZH.get(st, st) if zh else st

            hl_txt = " · ".join(str(h) for h in (dom.get("highlights") or []))
            tool_rows: list[str] = []
            for t_item in dom_tools:
                ro_tag = (
                    "<span class='mono-tag'>RO</span>"
                    if t_item.get("read_only")
                    else "<span class='badge warn'>RW</span>"
                )
                scope_s = ""
                if show_node_scopes and len(all_node_names) >= 2:
                    tnodes = [str(n) for n in (t_item.get("nodes") or [])]
                    scope_s = " · ".join(tnodes) if tnodes else ""
                tool_rows.append(
                    "<div class='cap-tool-row'>"
                    f"<span class='cap-tool-name'>{_esc(t_item['name'])}</span>"
                    f"{ro_tag}"
                    f"<span class='cap-tool-desc'>{_esc(t_item['title'])}</span>"
                    f"<span class='cap-tool-scope'>{_esc(scope_s)}</span>"
                    "</div>"
                )
            if not tool_rows:
                empty_t = hl_txt or ("当前无已挂载工具" if zh else "No mounted tools")
                tool_rows.append(
                    "<div class='cap-tool-row'>"
                    f"<span class='cap-tool-desc' style='grid-column:1/-1'>"
                    f"{_esc(empty_t)}</span></div>"
                )
            meta_hl = f"<span class='xs muted'>{_esc(hl_txt)}</span>" if hl_txt else ""
            open_attr = " open" if (idx < 3 or st == "connected") else ""
            groups.append(
                f"<details class='cap-group'{open_attr}>"
                "<summary class='cap-group-head'>"
                f"<span class='cap-group-title'>{_esc(dom['title'])}</span>"
                "<span class='cap-group-meta'>"
                f"<code>{_esc(dom['backend'])}</code>"
                f"{meta_hl}"
                f"<span>{len(dom_tools)} {'个工具' if zh else 'tools'}</span>"
                f"<span class='status-dot {st_tone}'>"
                f"<span class='dot {st_tone}'></span>{_esc(st_lbl)}</span>"
                "</span></summary>"
                "<div class='cap-group-body'>"
                f"<div class='cap-tool-list'>{''.join(tool_rows)}</div>"
                "</div></details>"
            )

        cap_sum = (
            f"共 {len(pane_tools)} 个工具 · {native_n} 原生 + {mount_n} 挂载"
            if zh
            else f"{len(pane_tools)} tools · {native_n} native + {mount_n} mounted"
        )
        ready_n = sum(1 for d in pane_domains if str(d["status"]) in ("ready", "connected"))
        dom_sum = (
            f" · {ready_n}/{len(pane_domains)} {'就绪' if zh else 'ready'}" if pane_domains else ""
        )
        full_sum = f"{prefix_lbl}{cap_sum}{dom_sum}"
        return "".join(groups), full_sum

    all_tools = list(snapshot.get("tools") or [])
    all_domains = build_capability_domains(snapshot, lang)
    all_body, all_sum = _render_pane_parts(
        all_tools, all_domains, show_node_scopes=len(cap_profiles) >= 2
    )

    if len(cap_profiles) >= 2:
        filter_btns = [
            "<button type='button' class='tab active' data-cap-filter='all'>"
            f"{'全部设备汇总' if zh else 'All Devices'} "
            f"<span class='nav-count'>{len(all_tools)}</span></button>"
        ]
        panes = [f"<div data-cap-pane='all' data-cap-sum='{_esc(all_sum)}'>{all_body}</div>"]
        for prof in cap_profiles:
            pname = str(prof["name"])
            p_online = bool(prof.get("online"))
            off_sfx = "" if p_online else (" · 离线" if zh else " (offline)")
            p_tools = list(prof.get("tools") or [])
            filter_btns.append(
                f"<button type='button' class='tab' data-cap-filter='{_esc(pname)}'>"
                f"{_esc(pname)}{_esc(off_sfx)} "
                f"<span class='nav-count'>{len(p_tools)}</span></button>"
            )
            p_domains = build_capability_domains(snapshot, lang, node_filter=pname)
            p_body, p_sum = _render_pane_parts(
                p_tools,
                p_domains,
                show_node_scopes=False,
                prefix_lbl=f"{pname} · ",
            )
            panes.append(
                f"<div class='hide' data-cap-pane='{_esc(pname)}' "
                f"data-cap-sum='{_esc(p_sum)}'>{p_body}</div>"
            )
        filter_bar = (
            "<div class='sub-bar'>"
            f"<div class='view-tabs' role='tablist'>{''.join(filter_btns)}</div>"
            f"<span id='cap-summary-text' class='muted xs'>{_esc(all_sum)}</span>"
            "</div>"
        )
        inner_html = f"{filter_bar}{''.join(panes)}"
    else:
        inner_html = (
            "<div class='row' style='justify-content:space-between;margin-bottom:10px'>"
            f"<strong class='sm'>{_esc(t(lang, 'l02_title'))}</strong>"
            f"<span id='cap-summary-text' class='muted xs'>{_esc(all_sum)}</span></div>"
            f"{all_body}"
        )

    return f"<section id='layer-capabilities'>{inner_html}</section>"


def _render_timeline_item(
    idx: int,
    item: dict[str, Any],
    max_ms: float,
    lang: str,
    *,
    day: str = "",
    job_sid_map: dict[str, str] | None = None,
    restored_snapshots: set[str] | None = None,
) -> str:
    zh = lang != "en"
    ok_flag = item["ok"]
    is_hint = bool(item.get("is_hint"))
    is_hard_fail = bool(item.get("is_hard_fail", not ok_flag))
    cat = item["category"]
    tool = item["tool"]
    sid_map = job_sid_map or {}
    rule_html = _pill(f"rule: {item['rule']}", "warn" if is_hint else "bad") if item["rule"] else ""
    chip_parts: list[str] = []
    for kind, lbl, fval in item["chips"]:
        if kind in ("session", "win", "pid"):
            continue
        if kind == "client":
            chip_parts.append(_pill(lbl, "info"))
        elif kind == "client_console":
            chip_parts.append(_pill(lbl, "pill-muted"))
        elif kind == "node":
            chip_parts.append(_pill(lbl, "acc"))
        elif kind in ("node_unset", "masked"):
            chip_parts.append(_pill(lbl, "warn"))
        elif kind == "secret_masked":
            chip_parts.append(_pill(lbl, "info"))
        elif kind == "job":
            target_sid = sid_map.get(fval)
            if target_sid:
                chip_parts.append(
                    f"<button type='button' class='pill-btn active' "
                    f"data-open-sid='{_esc(target_sid)}'>{_esc(lbl)}</button>"
                )
            else:
                chip_parts.append(
                    f"<button type='button' class='pill-btn active' "
                    f"data-open-job='{_esc(fval)}'>{_esc(lbl)}</button>"
                )
        elif kind == "snapshot" and day:
            chip_parts.extend(
                _render_snapshot_actions(
                    fval, day, lang, restored_snapshots, return_view="sessions"
                )
            )
    chips_html = "".join(chip_parts)
    box_cls = "hint-inline" if is_hint else "err-inline"
    err_box = (
        f"<div class='{box_cls}'>{rule_html} {_esc(item['error_headline'])}</div>"
        if not ok_flag and (item["error_headline"] or rule_html)
        else ""
    )
    drawer_parts: list[str] = []
    if item["raw_args_json"]:
        drawer_parts.append(f"<pre class='term'>{_esc(item['raw_args_json'])}</pre>")
    if item["error_full"] and item["error_full"] != item["error_headline"]:
        drawer_parts.append(f"<pre class='term'># Error\n{_esc(item['error_full'])}</pre>")
    raw_drawer = (
        f"<details class='raw-drawer'><summary>{_esc(t(lang, 'raw_payload'))}</summary>"
        f"{''.join(drawer_parts)}</details>"
        if drawer_parts
        else ""
    )
    dur_tone = item["duration_tone"]
    dur_cls = f" style='color:var(--{dur_tone})'" if dur_tone else ""
    _ = max_ms
    if ok_flag:
        fail_pill = ""
    elif is_hint:
        fail_pill = _pill("参数提示" if zh else "Param Hint", "warn")
    else:
        fail_pill = _state_pill("False", lang)
    item_cls = " hint" if is_hint else (" fail" if is_hard_fail else "")
    tl_sum_txt = str(item.get("summary") or "").strip()
    tl_sum_html = (
        f"<div class='act-sum'>{_esc(tl_sum_txt)}</div>"
        if (tl_sum_txt and tl_sum_txt != "-")
        else ""
    )
    return (
        f"<div class='tl-item{item_cls}' "
        f"data-ckey='{_esc(item['collapse_key'])}'>"
        "<div class='tl-item-top'>"
        "<div class='act-head'>"
        f"<span class='tl-num'>#{idx}</span>"
        f"<code class='muted'>{_esc(item['time_str'])}</code>"
        "<span class='pill acc tl-fold-badge hide'></span>"
        f"{fail_pill}"
        f"<strong>{_esc(item['action_label'])}</strong>"
        f"<span class='cat-{_esc(cat)}'>{_esc(item['category_label'])}</span>"
        f"<code class='tool-code'>{_esc(tool)}</code>"
        f"{chips_html}</div>"
        f"<span{dur_cls}><code class='muted'>{_esc(item['duration_label'])}</code></span>"
        "</div>"
        f"{tl_sum_html}"
        f"{err_box}{raw_drawer}</div>"
    )


def _render_session_detail(
    s: dict[str, Any],
    day: str,
    job_sid_map: dict[str, str],
    lang: str,
    *,
    visible: bool,
    restored_snapshots: set[str] | None = None,
) -> str:
    zh = lang != "en"
    st = s["status"]
    status_label = (
        ("进行中" if zh else "Active")
        if st == "active"
        else (("异常" if zh else "Error") if st == "error" else ("已完成" if zh else "Completed"))
    )
    status_tone = "ok" if st == "active" else ("bad" if st == "error" else "info")
    dur_lbl, _, _ = format_duration_ms(s["total_duration_ms"])
    shown_nodes = set(s.get("nodes") or [])
    ctx_pills = "".join(_pill(c, "pill-muted") for c in s["context_chips"] if c not in shown_nodes)

    ctrl_btns: list[str] = []
    if s["kind"] == "job":
        latest_j = s["job_turns"][-1]
        lj_node = str(latest_j.get("node") or "").strip()
        lj_node_in = f"<input type='hidden' name='node' value='{_esc(lj_node)}'>" if lj_node else ""
        if latest_j["state"] in ("running", "queued"):
            ctrl_btns.append(
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_job'))}'>"
                "<input type='hidden' name='action' value='cancel_job'>"
                "<input type='hidden' name='view' value='sessions'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"{lj_node_in}"
                f"<input type='hidden' name='job_id' value='{_esc(latest_j['id'])}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
    elif s["kind"] == "workflow" and s.get("workflow_data"):
        wf = s["workflow_data"]
        wf_node = str(wf.get("node") or "").strip()
        wf_node_in = f"<input type='hidden' name='node' value='{_esc(wf_node)}'>" if wf_node else ""
        if wf["state"] == "running":
            ctrl_btns.append(
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_wf'))}'>"
                "<input type='hidden' name='action' value='cancel_workflow'>"
                "<input type='hidden' name='view' value='sessions'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"{wf_node_in}"
                f"<input type='hidden' name='workflow_id' value='{_esc(wf['id'])}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
        elif wf["state"] in ("failed", "cancelled"):
            ctrl_btns.append(
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='resume_workflow'>"
                "<input type='hidden' name='view' value='sessions'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"{wf_node_in}"
                f"<input type='hidden' name='workflow_id' value='{_esc(wf['id'])}'>"
                f"<button type='submit' class='btn btn-primary btn-sm'>"
                f"{_esc(t(lang, 'resume_wf'))}</button></form>"
            )

    spot = s["latest_step"]
    spot_is_hint = bool(spot.get("is_hint"))
    spot_cls = " live" if s["is_live"] else ("" if (spot["ok"] or spot_is_hint) else " err")
    spot_lbl = t(lang, "spot_live") if s["is_live"] else t(lang, "spot_latest")
    spot_extra = ""
    if spot.get("error_headline"):
        s_box_cls = "hint-inline" if spot_is_hint else "err-inline"
        spot_extra = f"<div class='{s_box_cls}'>{_esc(spot['error_headline'])}</div>"
    elif spot.get("result_snippet"):
        spot_extra = (
            f"<div class='muted sm' style='margin-top:4px'>{_esc(spot['result_snippet'])}</div>"
        )
    spot_tone = (
        "ok" if s["is_live"] else ("warn" if spot_is_hint else ("bad" if not spot["ok"] else "acc"))
    )
    spot_sum = str(spot.get("summary") or "").strip()
    spot_sum_html = (
        f"<div class='act-sum'>{_esc(spot_sum)}</div>" if (spot_sum and spot_sum != "-") else ""
    )
    spotlight = (
        f"<div class='spotlight-box{spot_cls}'>"
        "<div class='act-head'>"
        f"{_pill(spot_lbl, spot_tone)}"
        f"<code>{_esc(spot['time_str'])}</code>"
        f"<strong>{_esc(spot['action_label'])}</strong>"
        f"<code class='tool-code'>{_esc(spot['tool'])}</code></div>"
        f"{spot_sum_html}"
        f"{spot_extra}</div>"
    )

    history_html = ""
    if s["kind"] in ("gui_session", "direct_burst", "console_admin"):
        steps = s["steps"]
        max_ms = max([1.0, *(float(st["duration_ms"] or 0.0) for st in steps)])
        tl_nodes = "".join(
            _render_timeline_item(
                i,
                item,
                max_ms,
                lang,
                day=day,
                job_sid_map=job_sid_map,
                restored_snapshots=restored_snapshots,
            )
            for i, item in reversed(list(enumerate(steps, start=1)))
        )
        fail_btn = (
            f"<button type='button' class='btn btn-sm' data-tl-fail='1'>"
            f"{_esc(t(lang, 'only_fail_steps'))} ({s['failed_count']})</button>"
            if s["failed_count"] > 0
            else ""
        )
        history_html = (
            "<div class='tl-head'>"
            f"<h3>{_esc(t(lang, 'hist_ops'))} ({len(steps)})</h3>"
            "<div class='actions'>"
            f"{fail_btn}"
            "<button type='button' class='btn btn-sm' data-tl-order='1' data-order='desc'>"
            f"{_esc(t(lang, 'order_desc'))}</button>"
            "<button type='button' class='btn btn-sm' data-tl-fold='1'>"
            f"{_esc(t(lang, 'fold_polls'))}</button>"
            "</div></div>"
            f"<div class='step-timeline'>{tl_nodes}</div>"
        )
    elif s["kind"] == "job":
        turns = s["job_turns"]
        turn_cards: list[str] = []
        for idx, j in enumerate(turns, start=1):
            p_prev = clean_prompt_preview(str(j.get("prompt") or ""), 200)
            r_prev = clean_prompt_preview(str(j.get("result") or ""), 200)
            out_txt = str(j.get("result") or j.get("log_tail") or "")
            j_dur = _fmt_elapsed(
                j.get("started_at") or j.get("created_at"),
                j.get("finished_at"),
                str(j["state"]),
                lang,
            )
            fail_cls = "" if j["state"] not in ("failed", "cancelled") else " fail"
            turn_cards.append(
                f"<div class='tl-item{fail_cls}'>"
                "<div class='tl-item-top'><div class='act-head'>"
                f"<span class='tl-num'>#{idx}</span>"
                f"<code>{_esc(_fmt_ts(j.get('created_at')))}</code>"
                f"<code>{_esc(j['id'])}</code>"
                f"{_state_pill(str(j['state']), lang)}"
                f"{_pill(str(j.get('mode') or 'workspace_write'), 'info')}"
                + (
                    _pill(f"exit {j['exit_code']}", "pill-muted")
                    if j.get("exit_code") is not None
                    else ""
                )
                + f"</div><span class='muted sm'>{j_dur}</span></div>"
                + (
                    f"<div class='act-sum'><strong>{'任务' if zh else 'Task'}:</strong> "
                    f"{_esc(p_prev)}</div>"
                    if p_prev
                    else ""
                )
                + (
                    f"<div class='act-sum muted'><strong>{'结果' if zh else 'Result'}:</strong> "
                    f"{_esc(r_prev)}</div>"
                    if r_prev
                    else ""
                )
                + _err_line(j)
                + f"<details class='raw-drawer'><summary>{_esc(t(lang, 'prompt_out'))}"
                "</summary>"
                f"<pre class='term'># Prompt\n{_esc(j.get('prompt', ''))}</pre>"
                + (f"<pre class='term'># Output / Log\n{_esc(out_txt)}</pre>" if out_txt else "")
                + "</details></div>"
            )
        audit_trace = ""
        if s["audit_steps"]:
            a_steps = s["audit_steps"]
            a_max = max([1.0, *(float(x["duration_ms"] or 0.0) for x in a_steps)])
            a_nodes = "".join(
                _render_timeline_item(
                    i,
                    it,
                    a_max,
                    lang,
                    day=day,
                    job_sid_map=job_sid_map,
                    restored_snapshots=restored_snapshots,
                )
                for i, it in enumerate(a_steps, start=1)
            )
            audit_trace = (
                f"<details style='margin-top:10px'><summary>"
                f"{'关联 MCP 轮询与控制调用' if zh else 'Correlated MCP Calls'} "
                f"({len(a_steps)})</summary>"
                f"<div class='step-timeline' style='margin-top:8px'>{a_nodes}</div></details>"
            )
        history_html = (
            "<div class='tl-head'>"
            f"<h3>{'会话轮次' if zh else 'Conversation Turns'} ({len(turns)})</h3>"
            "</div>"
            f"<div class='step-timeline'>{''.join(turn_cards)}</div>"
            f"{audit_trace}"
        )
    elif s["kind"] == "workflow" and s.get("workflow_data"):
        wf = s["workflow_data"]
        steps = wf.get("steps") or []
        events = wf.get("events") or []
        cache_hits = {e.get("message", "") for e in events if e.get("kind") == "cache_hit"}
        step_nodes: list[str] = []
        for st_item in steps:
            label, depth = _step_label(str(st_item["step_key"]))
            hit = (
                _pill(t(lang, "cache_hit").upper(), "acc")
                if st_item["step_key"] in cache_hits
                else ""
            )
            jid = str(st_item.get("job_id") or "")
            j_btn = ""
            if jid:
                target_sid = job_sid_map.get(jid)
                if target_sid:
                    j_btn = (
                        f"<button type='button' class='pill-btn active' "
                        f"data-open-sid='{_esc(target_sid)}'>#{_esc(jid)}</button>"
                    )
                else:
                    j_btn = f"<code>#{_esc(jid)}</code>"
            detail_txt = st_item.get("error") or st_item.get("output_json") or ""
            detail_box = (
                f"<details style='margin-top:4px'><summary>{_esc(t(lang, 'step_payload'))}"
                f"</summary><pre class='term'>{_esc(detail_txt[:1800])}</pre></details>"
                if detail_txt
                else ""
            )
            step_nodes.append(
                f"<div class='step-item' style='margin-left:{depth * 14}px'>"
                "<div class='step-top'><div>"
                f"{_pill(str(st_item['kind']), 'info')} <code>{_esc(label)}</code> "
                f"{hit} {j_btn}</div><div>{_state_pill(str(st_item['status']), lang)}</div></div>"
                f"{detail_box}</div>"
            )
        out_txt = wf.get("error") or wf.get("result_json") or ""
        ev_lines = "\n".join(
            f"[{e.get('seq')}] {e.get('kind')}: {e.get('message')}" for e in events
        )
        history_html = (
            "<div class='tl-head'>"
            f"<h3>{'工作流步骤树' if zh else 'Workflow Steps'} ({s['step_count']})</h3></div>"
            + (
                f"<div class='step-tree'>{''.join(step_nodes)}</div>"
                if step_nodes
                else f"<div class='muted sm'>{_esc(t(lang, 'no_jobs'))}</div>"
            )
            + (
                f"<details style='margin-top:8px'><summary>{_esc(t(lang, 'res_err'))}</summary>"
                f"<pre class='term'>{_esc(out_txt[:3000])}</pre></details>"
                if out_txt
                else ""
            )
            + (
                f"<details style='margin-top:6px'><summary>{_esc(t(lang, 'events'))} "
                f"({len(events)})</summary><pre class='term'>{_esc(ev_lines)}</pre></details>"
                if ev_lines
                else ""
            )
            + (
                f"<details style='margin-top:6px'><summary>{_esc(t(lang, 'wf_script'))}"
                f"</summary><pre class='term'>{_esc(wf.get('script', ''))}</pre></details>"
            )
        )

    step_meta = (
        f"{s['step_count']} {'步' if zh else 'steps'} · "
        f"{'成功率' if zh else 'ok'} {s['ok_rate']}% · {dur_lbl}"
    )
    prov_pills: list[str] = []
    if s_clients := (s.get("clients") or []):
        c_sep = "、" if zh else ", "
        c_tone = "pill-muted" if s["kind"] == "console_admin" else "info"
        prov_pills.append(_pill(f"{'调用方' if zh else 'Caller'}: {c_sep.join(s_clients)}", c_tone))
    if s_nodes := (s.get("nodes") or []):
        n_sep = "、" if zh else ", "
        prov_pills.append(_pill(f"{'目标设备' if zh else 'Devices'}: {n_sep.join(s_nodes)}", "acc"))
    if hint_n := int(s.get("hint_count") or 0):
        prov_pills.append(_pill(f"{hint_n} {'参数提示' if zh else 'param hints'}", "warn"))
    return (
        f"<div class='sess-detail{'' if visible else ' hide'}' data-sid-panel='{_esc(s['id'])}'>"
        "<div class='sess-detail-head'><div>"
        "<div class='act-head'>"
        f"{_pill(s['kind_label'], 'pill-muted' if s['kind'] == 'console_admin' else 'acc')}"
        f"<h3>{_esc(s['title'])}</h3>"
        f"{_pill(status_label, status_tone)}</div>"
        f"<div class='meta-pills'>{''.join(prov_pills)}"
        f"{_pill(s['time_range'], 'pill-muted')}"
        f"{_pill(step_meta, 'pill-muted')}{ctx_pills}</div></div>"
        f"<div class='actions'>{''.join(ctrl_btns)}</div></div>"
        f"{spotlight}{history_html}</div>"
    )


def _render_session_explorer(
    sessions: list[dict[str, Any]],
    job_sid_map: dict[str, str],
    day: str,
    total_calls: int,
    failed_calls: int,
    lang: str,
    *,
    restored_snapshots: set[str] | None = None,
    known_nodes: list[str] | None = None,
    known_clients: list[str] | None = None,
) -> str:
    zh = lang != "en"
    active_n = sum(1 for s in sessions if s["status"] == "active")
    err_sess_n = sum(1 for s in sessions if s["status"] == "error")

    kpis = (
        "<div class='sess-kpis'>"
        f"<span class='sess-kpi'><strong>{len(sessions)}</strong> "
        f"{'会话' if zh else 'sessions'}</span>"
        + (
            f"<span class='sess-kpi'><strong style='color:var(--ok)'>{active_n}</strong> "
            f"{'进行中' if zh else 'active'}</span>"
            if active_n
            else ""
        )
        + f"<span class='sess-kpi'><strong>{total_calls}</strong> "
        f"{'次调用' if zh else 'calls'}</span>"
        + (
            "<button type='button' class='pill-btn' data-jump-fail-sess='1' "
            "style='background:var(--bad-bg);color:var(--bad)'>"
            f"{err_sess_n} {'异常' if zh else 'errors'} "
            f"({failed_calls} {'失败' if zh else 'fails'})</button>"
            if (err_sess_n or failed_calls)
            else ""
        )
        + "</div>"
    )

    if not sessions:
        today = datetime.now().astimezone().strftime("%Y-%m-%d")
        empty_msg = (
            f"{_esc(day)} · {_esc(t(lang, 'no_sessions'))}"
            if day != today
            else _esc(t(lang, "no_sessions"))
        )
        back_btn = (
            "<div style='margin-top:10px'>"
            "<a class='btn btn-sm btn-primary' href='?view=sessions'>"
            f"{'回到今天' if zh else 'Back to Today'}</a></div>"
            if day != today
            else ""
        )
        return (
            "<div data-view-panel='sessions'>"
            f"{kpis}"
            "<div style='text-align:center;padding:36px 12px'>"
            f"<div class='muted'>{empty_msg}</div>{back_btn}</div></div>"
        )

    cards_html: list[str] = []
    details_html: list[str] = []
    for idx, s in enumerate(sessions):
        dur_lbl, _, _ = format_duration_ms(s["total_duration_ms"])
        tools_used = {
            *(st["tool"] for st in s.get("steps") or []),
            *(st["tool"] for st in s.get("audit_steps") or []),
        }
        s_nodes = list(s.get("nodes") or [])
        s_clients = list(s.get("clients") or [])
        search_blob = " ".join(
            [
                s["title"],
                s["summary"],
                s["kind_label"],
                *s["context_chips"],
                *s_nodes,
                *s_clients,
                *tools_used,
            ]
        )
        fail_badge = _pill(f"{s['failed_count']}!", "bad") if s["failed_count"] > 0 else ""
        snodes_attr = f"|{'|'.join(s_nodes)}|" if s_nodes else ""
        sclients_attr = f"|{'|'.join(s_clients)}|" if s_clients else ""
        cards_html.append(
            f"<button type='button' class='sess-card st-{_esc(s['status'])}"
            f"{' active' if idx == 0 else ''}' "
            f"data-sid='{_esc(s['id'])}' data-skind='{_esc(s['kind'])}' "
            f"data-sstatus='{_esc(s['status'])}' "
            f"data-snodes='{_esc(snodes_attr)}' data-sclients='{_esc(sclients_attr)}' "
            f"data-stext='{_esc(search_blob)}'>"
            "<div class='sess-card-top'>"
            "<div class='sess-card-title'>"
            f"<span class='sess-dot {_esc(s['status'])}'></span>"
            f"<span class='name'>{_esc(s['title'])}</span></div>"
            f"{fail_badge}</div>"
            f"<div class='sess-card-sum'>{_esc(s['summary'])}</div>"
            "<div class='sess-card-meta'>"
            f"<span>{_esc(s['time_range'])}</span>"
            f"<span>{s['step_count']} {'步' if zh else 'steps'} · {_esc(dur_lbl)}</span>"
            "</div></button>"
        )
        details_html.append(
            _render_session_detail(
                s,
                day,
                job_sid_map,
                lang,
                visible=(idx == 0),
                restored_snapshots=restored_snapshots,
            )
        )

    has_console = any(s["kind"] == "console_admin" for s in sessions)
    console_pill = (
        f"<button type='button' class='pill-btn' data-sf='console_admin'>"
        f"{'控制台' if zh else 'Console'}</button>"
        if has_console
        else ""
    )
    filter_pills = (
        "<div class='filter-row'>"
        f"<span class='filter-lbl'>{'类型' if zh else 'Type'}</span>"
        f"<button type='button' class='pill-btn active' data-sf='all'>"
        f"{_esc(t(lang, 'sf_all'))}</button>"
        f"<button type='button' class='pill-btn' data-sf='active'>"
        f"{_esc(t(lang, 'sf_active'))}</button>"
        f"<button type='button' class='pill-btn' data-sf='gui_session'>"
        f"{_esc(t(lang, 'sf_gui'))}</button>"
        f"<button type='button' class='pill-btn' data-sf='job'>"
        f"{_esc(t(lang, 'sf_job'))}</button>"
        f"<button type='button' class='pill-btn' data-sf='workflow'>"
        f"{_esc(t(lang, 'sf_wf'))}</button>"
        f"<button type='button' class='pill-btn' data-sf='direct_burst'>"
        f"{_esc(t(lang, 'sf_burst'))}</button>"
        f"{console_pill}"
        f"<button type='button' class='pill-btn' data-sf='error'>"
        f"{_esc(t(lang, 'sf_err'))}</button>"
        "</div>"
    )
    node_filter_bar = ""
    if known_nodes and (len(known_nodes) >= 2 or any(s.get("nodes") for s in sessions)):
        n_pills = "".join(
            f"<button type='button' class='pill-btn' data-snode-filter='{_esc(n)}'>"
            f"{_esc(n)}</button>"
            for n in known_nodes
        )
        node_filter_bar = (
            "<div class='filter-row'>"
            f"<span class='filter-lbl'>{'设备' if zh else 'Node'}</span>"
            "<button type='button' class='pill-btn active' data-snode-filter='all'>"
            f"{'全部' if zh else 'All'}</button>{n_pills}</div>"
        )
    client_filter_bar = ""
    if known_clients:
        c_pills = "".join(
            f"<button type='button' class='pill-btn' data-sclient-filter='{_esc(c)}'>"
            f"{_esc(c)}</button>"
            for c in known_clients
        )
        client_filter_bar = (
            "<div class='filter-row'>"
            f"<span class='filter-lbl'>{'来源' if zh else 'Caller'}</span>"
            "<button type='button' class='pill-btn active' data-sclient-filter='all'>"
            f"{'全部' if zh else 'All'}</button>{c_pills}</div>"
        )

    return (
        "<div data-view-panel='sessions'>"
        f"{kpis}"
        "<div class='session-workspace'>"
        "<div class='session-list-pane'>"
        "<div class='session-list-head'>"
        f"<input id='sess-q' type='text' placeholder='{_esc(t(lang, 'sess_search_ph'))}'>"
        f"{node_filter_bar}{client_filter_bar}{filter_pills}</div>"
        f"<div class='session-scroll'>{''.join(cards_html)}</div></div>"
        f"<div class='session-detail-pane'>{''.join(details_html)}</div>"
        "</div></div>"
    )


def _render_permissions_section(snapshot: dict[str, Any], day: str, lang: str) -> str:
    zh = lang != "en"
    rules = list(snapshot.get("path_rules") or [])
    suggested = [str(p) for p in (snapshot.get("suggested_paths") or [])]
    proto = snapshot.get("protocol") or {}
    roots = [str(r) for r in (proto.get("roots") or [])]
    hub_self = str(snapshot.get("hub_self_name") or "hub")
    fleet_nodes = list(snapshot.get("fleet_nodes") or [])
    is_worker = isinstance(snapshot.get("hub_link"), dict)
    has_fleet = bool(fleet_nodes)
    baseline_rules = list(snapshot.get("baseline_rules") or describe_default_baseline_rules())

    raw_scoped = snapshot.get("scoped_roots_by_node")
    scoped_roots: dict[str, list[str]] = {}
    if isinstance(raw_scoped, dict):
        for k, v in raw_scoped.items():
            items = [str(x) for x in (v or []) if str(x).strip()]
            if items:
                scoped_roots[str(k)] = items
    elif roots:
        scoped_roots[hub_self] = roots

    datalist_opts = "".join(f"<option value='{_esc(p)}'>" for p in suggested)
    if scoped_roots:
        header_badge_txt = "存在本地根目录限制" if zh else "Local roots active"
        items_txt = " · ".join(f"{n}: {', '.join(rs)}" for n, rs in scoped_roots.items())
        roots_banner = (
            "<div class='flash flash-warn'><div>"
            f"<strong>{'本地 roots 白名单限制生效中' if zh else 'Local roots restriction active'}"
            f"</strong>：{_esc(items_txt)}。"
            + (
                "超出该机器本地 roots 的目录在未添加自定义覆盖规则前不可访问"
                "（如需统一走下方四区基线，可将该机器 config.jsonc 中 roots 设为空 []）。"
                if zh
                else (
                    "Paths outside those roots are denied unless overridden above "
                    "(set roots to [] in config.jsonc to use the 4-zone baseline)."
                )
            )
            + "</div></div>"
        )
    else:
        header_badge_txt = "默认策略: 四区安全基线" if zh else "Default: 4-Zone Baseline"
        roots_banner = ""

    scope_opts: list[str] = [
        f"<option value='*'{' selected' if has_fleet else ''}>"
        f"{'全部设备（通用）' if zh else 'All Devices (*)'}</option>",
        f"<option value='{_esc(hub_self)}'{'' if has_fleet else ' selected'}>"
        f"{'仅 ' if zh else 'Only '}{_esc(hub_self)}"
        f"{'（中枢）' if (zh and has_fleet) else (' (Hub)' if has_fleet else '')}</option>",
    ]
    for n in fleet_nodes:
        nm = str(n["name"])
        st_hint = "" if n.get("online") else (" · 离线" if zh else " (offline)")
        scope_opts.append(
            f"<option value='{_esc(nm)}'>"
            f"{'仅 ' if zh else 'Only '}{_esc(nm)}{_esc(st_hint)}</option>"
        )

    if is_worker:
        add_form = (
            "<div class='flash flash-ok' style='margin-bottom:14px'>"
            + (
                "当前节点已接入中枢：以下为中枢下发并已在本机展开生效的目录规则"
                "（请在 Hub 控制台集中修改）。"
                if zh
                else "Connected to Hub: showing locally synced directory rules managed on Hub."
            )
            + "</div>"
        )
    else:
        add_form = (
            "<form id='perm-rule-form' method='post' action='' class='row' "
            "style='gap:8px;align-items:center;margin-bottom:16px;flex-wrap:wrap'>"
            "<input type='hidden' name='action' value='upsert_path_rule'>"
            "<input type='hidden' name='view' value='permissions'>"
            "<select name='scope' style='min-width:150px'>"
            f"{''.join(scope_opts)}"
            "</select>"
            "<input id='perm-rule-path' type='text' name='path' list='dg-suggested-paths' required "
            f"placeholder='{_esc(t(lang, 'perm_path_ph'))}' "
            "style='flex:2;min-width:220px'>"
            f"<datalist id='dg-suggested-paths'>{datalist_opts}</datalist>"
            "<select id='perm-rule-access' name='access' style='min-width:110px'>"
            f"<option value='read_write'>{_esc(t(lang, 'perm_rw'))}</option>"
            f"<option value='read'>{_esc(t(lang, 'perm_read'))}</option>"
            f"<option value='none'>{_esc(t(lang, 'perm_none'))}</option>"
            "</select>"
            "<input type='text' name='note' maxlength='200' "
            f"placeholder='{_esc(t(lang, 'perm_note_ph'))}' style='flex:1;min-width:130px'>"
            f"<button type='submit' class='btn btn-primary'>"
            f"{_esc(t(lang, 'perm_add_btn'))}</button>"
            "</form>"
        )

    def _access_dot(acc: str) -> str:
        if acc == "read_write":
            return (
                f"<span class='status-dot ok'><span class='dot ok'></span>"
                f"{_esc(t(lang, 'perm_rw'))}</span>"
            )
        if acc == "read":
            return (
                f"<span class='status-dot warn'><span class='dot warn'></span>"
                f"{_esc(t(lang, 'perm_read'))}</span>"
            )
        return (
            f"<span class='status-dot bad'><span class='dot bad'></span>"
            f"{_esc(t(lang, 'perm_none'))}</span>"
        )

    def _scope_cell(scope_val: str, node_online: bool) -> str:
        if scope_val == "*":
            lbl = "全部设备" if zh else "All Devices"
            if not has_fleet:
                return f"<span class='mono-tag'>{_esc(lbl)}</span>"
            dot_c = "ok" if node_online else "warn"
            tip = (
                ("已同步" if node_online else "离线待同步")
                if zh
                else ("Synced" if node_online else "Pending offline")
            )
            return (
                f"<span class='status-dot {dot_c}' title='{_esc(tip)}'>"
                f"<span class='dot {dot_c}'></span>{_esc(lbl)}</span>"
            )
        if scope_val == hub_self:
            return f"<span class='mono-tag'>{_esc(hub_self)}</span>"
        dot_c = "ok" if node_online else "warn"
        return (
            f"<span class='status-dot {dot_c}'>"
            f"<span class='dot {dot_c}'></span><code>{_esc(scope_val)}</code></span>"
        )

    def _switch_btn(
        scope_val: str, path_val: str, target_acc: str, label: str, cur_acc: str
    ) -> str:
        if target_acc == cur_acc:
            return ""
        return (
            "<form method='post' action='' class='inline-form'>"
            "<input type='hidden' name='action' value='upsert_path_rule'>"
            "<input type='hidden' name='view' value='permissions'>"
            f"<input type='hidden' name='scope' value='{_esc(scope_val)}'>"
            f"<input type='hidden' name='path' value='{_esc(path_val)}'>"
            f"<input type='hidden' name='access' value='{_esc(target_acc)}'>"
            f"<button type='submit' class='btn btn-ghost btn-sm'>{_esc(label)}</button></form>"
        )

    rows_html: list[str] = []
    for r in rules:
        scope_val = str(r.get("scope") or "*")
        p = str(r.get("path") or "")
        resolved_local = str(r.get("resolved_local") or "")
        acc = str(r.get("access") or "none")
        note = str(r.get("note") or "")
        node_online = bool(r.get("node_online", True))
        missing_lbl = "不存在" if zh else "missing"
        missing_badge = (
            "" if r.get("exists", True) else f" <span class='badge warn'>{missing_lbl}</span>"
        )
        resolved_hint = (
            f"<div class='muted xs'><code>{_esc(resolved_local)}</code></div>"
            if resolved_local and resolved_local != p
            else ""
        )
        if is_worker:
            lbl = "Hub 托管" if zh else "Hub"
            actions_td = f"<td class='col-right muted xs'>{lbl}</td>"
        else:
            actions = "".join(
                [
                    _switch_btn(scope_val, p, "read_write", t(lang, "perm_rw"), acc),
                    _switch_btn(scope_val, p, "read", t(lang, "perm_read"), acc),
                    _switch_btn(scope_val, p, "none", t(lang, "perm_none"), acc),
                    "<form method='post' action='' class='inline-form'>"
                    "<input type='hidden' name='action' value='delete_path_rule'>"
                    "<input type='hidden' name='view' value='permissions'>"
                    f"<input type='hidden' name='scope' value='{_esc(scope_val)}'>"
                    f"<input type='hidden' name='path' value='{_esc(p)}'>"
                    f"<button type='submit' class='btn btn-danger btn-sm'>"
                    f"{_esc(t(lang, 'perm_del'))}</button></form>",
                ]
            )
            actions_td = (
                f"<td class='col-right'><div class='actions' style='gap:4px'>{actions}</div></td>"
            )
        rows_html.append(
            "<tr>"
            f"<td class='col-nowrap'>{_scope_cell(scope_val, node_online)}</td>"
            f"<td><div class='path-list'><code>{_esc(p)}</code>{missing_badge}</div>"
            f"{resolved_hint}</td>"
            f"<td class='col-nowrap'>{_access_dot(acc)}</td>"
            f"<td class='muted xs'>{_esc(note or '-')}</td>"
            f"{actions_td}"
            "</tr>"
        )

    if not rows_html:
        empty_note = (
            "当前未添加自定义覆盖规则，所有接入设备均按下方「内置默认基线规则」执行。"
            if zh
            else "No custom overrides configured. All machines follow the default baseline below."
        )
        custom_rows_block = (
            "<tr><td colspan='5' class='muted xs' style='padding:14px'>"
            f"{_esc(empty_note)}</td></tr>"
        )
    else:
        custom_rows_block = "".join(rows_html)

    base_rows_html: list[str] = []
    for br in baseline_rules:
        z = str(br.get("zone") or "")
        z_title = str(br.get("title_zh" if zh else "title_en") or z)
        z_note = str(br.get("note_zh" if zh else "note_en") or "")
        b_acc = str(br.get("access") or "none")
        b_paths = [str(p) for p in (br.get("paths") or [])]
        path_chips = (
            "<div class='path-list'>"
            + "".join(f"<code>{_esc(p)}</code>" for p in b_paths)
            + "</div>"
        )
        if br.get("locked"):
            ov_cell = (
                f"<span class='badge bad'>"
                f"{'永久锁定 · 不可覆盖' if zh else 'Permanently Locked'}</span>"
            )
        elif is_worker:
            ov_cell = f"<span class='muted xs'>{'仅中枢可定制' if zh else 'Hub only'}</span>"
        else:
            prefills = [str(p) for p in (br.get("prefill_paths") or [])]
            btns = "".join(
                f"<button type='button' class='btn btn-ghost btn-sm' "
                f"data-prefill-rule='{_esc(p)}'>"
                f"{'定制 ' if zh else 'Override '}{_esc(p)}</button>"
                for p in prefills[:2]
            )
            ov_cell = f"<div class='actions' style='gap:4px'>{btns}</div>"
        base_rows_html.append(
            "<tr>"
            f"<td class='col-nowrap'><strong>{_esc(z_title)}</strong></td>"
            f"<td>{path_chips}</td>"
            f"<td class='col-nowrap'>{_access_dot(b_acc)}</td>"
            f"<td class='muted xs'>{_esc(z_note)}</td>"
            f"<td class='col-right'>{ov_cell}</td>"
            "</tr>"
        )

    sim_node_select = ""
    if has_fleet and not is_worker:
        sim_opts = [
            "<option value='*' selected>"
            f"{'全部设备（对比试测）' if zh else 'All Devices (Compare)'}</option>",
            f"<option value='{_esc(hub_self)}'>"
            f"{_esc(hub_self)}（{'中枢 · 在线' if zh else 'Hub · Online'}）</option>",
        ]
        for n in fleet_nodes:
            nm = str(n["name"])
            st = (
                ("在线" if zh else "Online")
                if n.get("online")
                else ("离线 · 静态估算" if zh else "Offline · Static")
            )
            sim_opts.append(f"<option value='{_esc(nm)}'>{_esc(nm)}（{st}）</option>")
        sim_node_select = f"<select id='perm-check-node'>{''.join(sim_opts)}</select>"

    sim_html = (
        "<section class='path-tester' aria-label='Path Access Simulator'>"
        "<form id='perm-check-form' class='path-tester-bar'>"
        f"{sim_node_select}"
        f"<input type='text' id='perm-check-input' placeholder='{_esc(t(lang, 'perm_sim_ph'))}' "
        "autocomplete='off'>"
        f"<button type='submit' class='btn btn-primary'>{_esc(t(lang, 'perm_sim_btn'))}</button>"
        "</form>"
        "<div id='perm-check-out' class='hide'></div>"
        "</section>"
    )

    if is_worker:
        add_drawer = add_form
    else:
        add_drawer = (
            "<details id='rule-add-drawer' class='rule-add-drawer'>"
            "<summary>"
            f"<span>+ {'新增自定义目录覆盖规则' if zh else 'Add Custom Directory Override'}</span>"
            f"<span class='xs muted'>{_esc(header_badge_txt)}</span>"
            "</summary>"
            "<form id='perm-rule-form' method='post' action='' class='rule-add-body'>"
            "<input type='hidden' name='action' value='upsert_path_rule'>"
            "<input type='hidden' name='view' value='permissions'>"
            "<select name='scope' class='select-sm' style='min-width:140px'>"
            f"{''.join(scope_opts)}</select>"
            "<input id='perm-rule-path' class='input-sm' type='text' name='path' "
            "list='dg-suggested-paths' required "
            f"placeholder='{_esc(t(lang, 'perm_path_ph'))}' "
            "style='flex:2;min-width:220px;font-family:var(--font-mono)'>"
            f"<datalist id='dg-suggested-paths'>{datalist_opts}</datalist>"
            "<select id='perm-rule-access' class='select-sm' name='access'>"
            f"<option value='read_write'>{_esc(t(lang, 'perm_rw'))}</option>"
            f"<option value='read'>{_esc(t(lang, 'perm_read'))}</option>"
            f"<option value='none'>{_esc(t(lang, 'perm_none'))}</option>"
            "</select>"
            "<input class='input-sm' type='text' name='note' maxlength='200' "
            f"placeholder='{_esc(t(lang, 'perm_note_ph'))}' style='flex:1;min-width:120px'>"
            f"<button type='submit' class='btn btn-primary btn-sm'>"
            f"{_esc(t(lang, 'perm_add_btn'))}</button>"
            "</form></details>"
        )

    custom_grp_lbl = (
        f"自定义覆盖规则 ({len(rows_html)}) · 优先级高于默认基线"
        if zh
        else f"Custom Override Rules ({len(rows_html)}) · Overrides baseline"
    )
    base_grp_lbl = (
        "内置默认基线规则（常驻生效）· 未命中覆盖规则时兜底"
        if zh
        else "Built-in Default Baseline Rules · Fallback 4-zone policy"
    )
    rules_table = (
        "<div class='rules-table'><table><thead><tr>"
        f"<th class='col-nowrap'>{'范围 / 分区' if zh else 'Scope / Zone'}</th>"
        f"<th>{'目录路径' if zh else 'Directory Path'}</th>"
        f"<th class='col-nowrap'>{'权限' if zh else 'Access'}</th>"
        f"<th>{'说明' if zh else 'Note'}</th>"
        f"<th class='col-right'>{'操作' if zh else 'Action'}</th>"
        "</tr></thead><tbody>"
        f"<tr class='group-row'><td colspan='5'>{_esc(custom_grp_lbl)}</td></tr>"
        f"{custom_rows_block}"
        f"<tr class='group-row'><td colspan='5'>{_esc(base_grp_lbl)}</td></tr>"
        f"{''.join(base_rows_html)}"
        "</tbody></table></div>"
    )

    return f"<div>{roots_banner}{sim_html}{add_drawer}{rules_table}</div>"


def _render_security_section(snapshot: dict[str, Any], day: str, lang: str) -> str:
    zh = lang != "en"
    grants = snapshot.get("oauth_grants") or []
    fleet_nodes_list = snapshot.get("fleet_nodes") or []
    has_fleet = bool(fleet_nodes_list)
    hub_self = str(snapshot.get("hub_self_name") or "hub")
    fleet_devices: list[str] = [hub_self] if hub_self else []
    for fn in fleet_nodes_list:
        fn_name = str(fn.get("name") or "").strip()
        if fn_name and fn_name not in fleet_devices:
            fleet_devices.append(fn_name)
    revoke_all_btn = ""
    if grants:
        conf_all = (
            "确认吊销全部已授权的 AI 客户端令牌？所有连接器需重新授权。"
            if zh
            else "Revoke ALL active OAuth tokens across every client?"
        )
        revoke_all_btn = (
            "<form method='post' action='' class='inline-form' "
            f"data-confirm='{_esc(conf_all)}'>"
            "<input type='hidden' name='action' value='revoke_all_oauth'>"
            "<input type='hidden' name='view' value='security'>"
            "<button type='submit' class='btn btn-sm btn-danger'>"
            f"{'吊销全部客户端' if zh else 'Revoke All Clients'}</button></form>"
        )

    grant_rows: list[str] = []
    for g in grants:
        cid = str(g.get("client_id") or "")
        cname = str(g.get("client_name") or cid[:12])
        disp_name = str(g.get("display_name") or cname)
        custom_lbl = str(g.get("custom_label") or "")
        raw_hint = (
            f" <span class='muted xs'>({_esc(cname)})</span>"
            if cname and cname != disp_name
            else ""
        )
        ng_list = g.get("node_grants") or []
        if g.get("scoped_to_nodes"):
            pills_list: list[str] = []
            for ng in ng_list:
                mode_zh = "只读" if ng["mode"] == "read_only" else "读写"
                mode_lbl = mode_zh if zh else str(ng["mode"])
                tone = "warn" if ng["mode"] == "read_only" else "ok"
                pills_list.append(_pill(f"{ng['node']} · {mode_lbl}", tone))
            scope_pills = "".join(pills_list) or _pill("无授权设备" if zh else "none", "bad")
        else:
            unscoped_lbl = (
                f"{hub_self} · {'读写' if zh else 'RW'}"
                if has_fleet
                else ("本机读写" if zh else "Local RW")
            )
            scope_pills = _pill(unscoped_lbl, "info")
        tok_meta = (
            f"{int(g.get('access_count') or 0)} access · {int(g.get('refresh_count') or 0)} refresh"
        )
        latest_ts = g.get("latest_issued_at")
        issued_str = (
            datetime.fromtimestamp(float(latest_ts)).astimezone().strftime("%Y-%m-%d %H:%M")
            if latest_ts
            else "-"
        )
        conf_one = (
            f"确认吊销客户端 {disp_name} 的访问权限？"
            if zh
            else f"Revoke OAuth tokens for {disp_name}?"
        )
        rename_form = (
            "<details class='rename-inline'>"
            f"<summary class='btn btn-sm btn-ghost'>{'改名' if zh else 'Rename'}</summary>"
            "<form method='post' action='' class='inline-form' "
            "style='display:inline-flex;gap:5px;align-items:center;margin-top:4px'>"
            "<input type='hidden' name='action' value='rename_oauth_client'>"
            "<input type='hidden' name='view' value='security'>"
            f"<input type='hidden' name='client_id' value='{_esc(cid)}'>"
            f"<input class='input-sm' type='text' name='custom_label' "
            f"value='{_esc(custom_lbl or disp_name)}' "
            f"maxlength='48' placeholder='{'客户端备注' if zh else 'Client alias'}' "
            "style='width:128px'>"
            f"<button type='submit' class='btn btn-sm btn-primary'>"
            f"{'保存' if zh else 'Save'}</button></form></details>"
        )
        current_grants: dict[str, str] = (
            {str(ng["node"]): str(ng["mode"]) for ng in ng_list}
            if g.get("scoped_to_nodes")
            else ({hub_self: "normal"} if hub_self else {})
        )
        row_devices = list(dict.fromkeys([*fleet_devices, *current_grants.keys()]))
        dev_selects: list[str] = []
        for dev in row_devices:
            cur_m = current_grants.get(dev, "none")
            sel_none = " selected" if cur_m not in ("normal", "read_only") else ""
            sel_ro = " selected" if cur_m == "read_only" else ""
            sel_rw = " selected" if cur_m == "normal" else ""
            dev_selects.append(
                "<label class='grants-row'>"
                f"<span class='grants-dev'>{_esc(dev)}</span>"
                f"<select class='input-sm' name='grant_node_{_esc(dev)}'>"
                f"<option value='none'{sel_none}>{'不授权' if zh else 'No access'}</option>"
                f"<option value='read_only'{sel_ro}>{'只读' if zh else 'Read-only'}</option>"
                f"<option value='normal'{sel_rw}>{'读写' if zh else 'Read & Write'}</option>"
                "</select></label>"
            )
        grants_editor = (
            "<details class='grants-editor'>"
            f"<summary class='btn btn-sm btn-ghost'>{'编辑权限' if zh else 'Edit Scopes'}</summary>"
            "<form method='post' action='' class='grants-form'>"
            "<input type='hidden' name='action' value='update_oauth_client_grants'>"
            "<input type='hidden' name='view' value='security'>"
            f"<input type='hidden' name='client_id' value='{_esc(cid)}'>"
            f"<input type='hidden' name='client_name' value='{_esc(disp_name)}'>"
            + "".join(dev_selects)
            + "<div class='grants-foot'>"
            f"<button type='submit' class='btn btn-sm btn-primary'>"
            f"{'保存权限' if zh else 'Save Scopes'}</button>"
            f"<span class='muted xs'>"
            f"{'保存后热生效' if zh else 'Takes effect immediately'}</span></div>"
            "</form></details>"
        )
        grant_rows.append(
            "<tr>"
            f"<td><div class='actions' style='gap:6px'><strong>{_esc(disp_name)}</strong>"
            f"{raw_hint}<code class='muted xs'>{_esc(cid[:12])}</code>{rename_form}</div></td>"
            f"<td><div class='actions'>{scope_pills}</div>{grants_editor}</td>"
            f"<td class='muted xs' style='white-space:nowrap'>"
            f"{_esc(tok_meta)} · {_esc(issued_str)}</td>"
            "<td class='col-right'>"
            "<form method='post' action='' class='inline-form' "
            f"data-confirm='{_esc(conf_one)}'>"
            "<input type='hidden' name='action' value='revoke_oauth_client'>"
            "<input type='hidden' name='view' value='security'>"
            f"<input type='hidden' name='client_id' value='{_esc(cid)}'>"
            f"<input type='hidden' name='client_name' value='{_esc(disp_name)}'>"
            "<button type='submit' class='btn btn-sm btn-danger'>"
            f"{'吊销授权' if zh else 'Revoke'}</button></form></td></tr>"
        )

    grants_table = (
        "<table><thead><tr>"
        f"<th>{'已授权客户端' if zh else 'Authorized Client'}</th>"
        f"<th>{'设备授权范围' if zh else 'Granted Scopes'}</th>"
        f"<th>{'活跃令牌与最近签发' if zh else 'Active Tokens & Issued'}</th>"
        f"<th class='col-right'>{'操作' if zh else 'Action'}</th>"
        f"</tr></thead><tbody>{''.join(grant_rows)}</tbody></table>"
        if grant_rows
        else (
            "<div class='muted sm' style='padding:12px 0'>"
            + (
                "当前暂无活跃的 OAuth 客户端令牌。点击右上角「接入 AI 客户端」复制地址即可添加。"
                if zh
                else "No active OAuth client tokens yet."
            )
            + "</div>"
        )
    )

    pw_head = "管理员控制台密码" if zh else "Owner Console Password"
    pw_sub = (
        "更新 Owner Web 登录密码（加盐 scrypt · 立即热生效），轮换后其余旧会话将失效。"
        if zh
        else "Rotate the Owner login password (scrypt). Other active sessions expire immediately."
    )
    pw_gen_lbl = "随机生成 24 位强密码" if zh else "Generate 24-Char"
    pw_cur_ph = "当前 Owner 密码（或一次性配对码）" if zh else "Current Owner password"
    pw_new_ph = "新 Owner 密码（至少 10 位）" if zh else "New password (>=10 chars)"
    sec_h2 = "已授权 AI 客户端" if zh else "Authorized MCP Clients"
    sec_sub = (
        "通过 OAuth 2.1 PKCE 接入网关的 AI 客户端令牌，可重命名、编辑设备权限或随时吊销。"
        if zh
        else (
            "AI clients authorized via OAuth 2.1 PKCE. "
            "Rename, edit device scopes, or revoke access anytime."
        )
    )

    return (
        "<section class='settings-section'>"
        "<aside class='settings-aside'>"
        f"<h3>{_esc(sec_h2)}</h3>"
        f"<p>{_esc(sec_sub)}</p>"
        + (f"<div style='margin-top:12px'>{revoke_all_btn}</div>" if revoke_all_btn else "")
        + "</aside>"
        f"<div class='settings-card' style='padding:0;overflow:hidden'>{grants_table}</div>"
        "</section>"
        "<section class='settings-section'>"
        "<aside class='settings-aside'>"
        f"<h3>{_esc(pw_head)}</h3>"
        f"<p>{_esc(pw_sub)}</p>"
        "</aside>"
        "<div class='settings-card'>"
        "<form id='pw-change-form' class='field-grid'>"
        "<div class='field'>"
        f"<label>{'当前密码' if zh else 'Current Password'}</label>"
        "<input type='password' name='current_password' required "
        f"placeholder='{_esc(pw_cur_ph)}'></div>"
        "<div class='field'>"
        f"<label>{'新密码' if zh else 'New Password'}</label>"
        "<input id='new-pw-input' type='password' name='new_password' required minlength='10' "
        f"placeholder='{_esc(pw_new_ph)}'></div>"
        "<div class='actions' style='grid-column:1/-1;justify-content:space-between'>"
        "<button type='button' id='gen-pw-btn' class='btn btn-sm'>"
        f"{_esc(pw_gen_lbl)}</button>"
        "<button type='submit' class='btn btn-primary'>"
        f"{'保存新密码' if zh else 'Update Password'}</button>"
        "</div></form>"
        "<div id='pw-change-out' class='hide' style='margin-top:10px'></div>"
        "</div></section>"
    )


def _render_self_service_modals(snapshot: dict[str, Any], lang: str) -> str:
    ss = snapshot.get("self_service")
    if not isinstance(ss, dict):
        return ""
    zh = lang != "en"
    fleet_nodes = snapshot.get("fleet_nodes") or []
    hub_self = str(ss.get("hub_self_name") or snapshot.get("hub_self_name") or "hub")
    hub_mcp = str(ss.get("hub_self_mcp_url") or "")
    root_mcp = str(ss.get("root_mcp_url") or "")
    tailnet_only = bool(ss.get("tailnet_only"))

    add_ph = "如 gcp-tw、aliyun-hk、mbp-air" if zh else "e.g. gcp-tw, mbp-air"
    hm_ro = "仅只读（推荐）" if zh else "Read-Only (Recommended)"
    hm_rw = "正常读写" if zh else "Normal Read & Write"
    hm_lk = "默认锁定（按需临时解锁）" if zh else "Locked by Default"
    mm_rw = "允许读写" if zh else "Allow Read & Write"
    mm_ro = "本机锁死只读" if zh else "Lock to Read-Only"

    add_modal = (
        "<div id='add-node-modal' class='modal-backdrop hide' role='dialog' aria-modal='true'>"
        "<div class='modal-card'>"
        "<div class='modal-head'><div>"
        f"<h3>{'添加新机器节点' if zh else 'Add Machine Node'}</h3>"
        "<p class='modal-sub'>"
        + (
            "新机器无需公网 IP、无需配置子域名或隧道。"
            "生成一次性命令后，在目标机器终端粘贴执行即可反向连入。"
            if zh
            else "No public IP, DNS subdomain, or tunnel required on worker machines."
        )
        + "</p></div>"
        "<button type='button' class='modal-close' data-close-modal='add-node-modal' "
        "aria-label='Close'>&times;</button></div>"
        "<form id='add-node-form'>"
        "<div class='field'>"
        f"<label for='add-node-name'>{'机器标识名称' if zh else 'Machine Identifier'}</label>"
        "<input id='add-node-name' type='text' name='node_name' required "
        "pattern='[A-Za-z0-9][A-Za-z0-9_-]{0,63}' "
        f"placeholder='{_esc(add_ph)}'>"
        "</div>"
        "<div class='field-grid'>"
        "<div class='field'>"
        f"<label>{'中枢默认访问权限' if zh else 'Default Access Mode'}</label>"
        "<select name='hub_mode'>"
        f"<option value='read_only'>{_esc(hm_ro)}</option>"
        f"<option value='normal'>{_esc(hm_rw)}</option>"
        f"<option value='locked'>{_esc(hm_lk)}</option>"
        "</select></div>"
        "<div class='field'>"
        f"<label>{'目标机器权限上限' if zh else 'Node Local Ceiling'}</label>"
        "<select name='max_mode'>"
        f"<option value='normal'>{_esc(mm_rw)}</option>"
        f"<option value='read_only'>{_esc(mm_ro)}</option>"
        "</select></div></div>"
        "<div class='form-row' style='margin-top:16px;justify-content:space-between'>"
        "<select name='ttl_seconds'>"
        f"<option value='600'>{'接入码 10 分钟内有效' if zh else 'Code valid for 10m'}</option>"
        f"<option value='3600'>{'接入码 1 小时内有效' if zh else 'Code valid for 1h'}</option>"
        "</select>"
        "<button id='add-node-submit' type='submit' class='btn btn-primary'>"
        f"{'生成接入命令' if zh else 'Generate Command'}</button>"
        "</div></form>"
        "<div id='add-node-out' class='hide' style='margin-top:16px'></div>"
        "</div></div>"
    )

    ep_items: list[str] = [
        "<div class='endpoint-item'>"
        "<div class='endpoint-meta'>"
        "<div class='endpoint-name'>"
        "<span class='dot'></span>"
        f"<span>{_esc(hub_self)}</span>"
        f"{_pill('中枢主机' if zh else 'Hub', 'acc')}</div>"
        f"<div class='endpoint-url'>{_esc(hub_mcp)}</div></div>"
        f"<button type='button' class='btn btn-sm btn-primary' data-copy='{_esc(hub_mcp)}'>"
        f"{'复制地址' if zh else 'Copy'}</button></div>"
    ]
    for n in fleet_nodes:
        nname = str(n["name"])
        nmcp = str(n.get("mcp_url") or "")
        online = bool(n.get("online"))
        dot_c = "dot" if online else "dot off-dot"
        st_lbl = ("在线" if online else "离线") if zh else ("Online" if online else "Offline")
        ep_items.append(
            "<div class='endpoint-item'>"
            "<div class='endpoint-meta'>"
            "<div class='endpoint-name'>"
            f"<span class='{dot_c}'></span>"
            f"<span>{_esc(nname)}</span>"
            f"{_pill(st_lbl, 'ok' if online else '')}</div>"
            f"<div class='endpoint-url'>{_esc(nmcp)}</div></div>"
            f"<button type='button' class='btn btn-sm btn-primary' data-copy='{_esc(nmcp)}'>"
            f"{'复制地址' if zh else 'Copy'}</button></div>"
        )

    plane_tip = (
        "复制下方 MCP 地址粘贴至 Gemini、Claude 或 Cursor。"
        "当前浏览器已登录内网控制台，跳转授权时将自动免密一键批准。"
        if (zh and tailnet_only)
        else (
            "复制下方任一 MCP 地址添加至 AI 客户端。当前浏览器已登录，跳转授权时将自动免密批准。"
            if zh
            else (
                "Copy an MCP URL into your AI client. "
                "OAuth approval in this browser is passwordless."
            )
        )
    )
    sec1_title = (
        "单机物理隔离地址（推荐 · 仅能访问对应单台设备）"
        if zh
        else "Isolated Per-Device URLs (Recommended)"
    )
    sec2_title = (
        "多机统一总入口（授权时按需勾选多台设备）" if zh else "Unified Multi-Device Root URL"
    )
    pair_prompt = "在手机或其他未登录浏览器上批准授权？" if zh else "Approving on another device?"
    connect_modal = (
        "<div id='connect-ai-modal' class='modal-backdrop hide' role='dialog' aria-modal='true'>"
        "<div class='modal-card'>"
        "<div class='modal-head'><div>"
        f"<h3>{'接入 AI 客户端' if zh else 'Connect AI Client'}</h3>"
        f"<p class='modal-sub'>{_esc(plane_tip)}</p></div>"
        "<button type='button' class='modal-close' data-close-modal='connect-ai-modal' "
        "aria-label='Close'>&times;</button></div>"
        "<div class='modal-section' style='margin-top:0'>"
        f"<div class='modal-sec-title'><span>{_esc(sec1_title)}</span></div>"
        f"<div class='endpoint-list'>{''.join(ep_items)}</div></div>"
        "<div class='modal-section'>"
        f"<div class='modal-sec-title'><span>{_esc(sec2_title)}</span></div>"
        "<div class='endpoint-item'>"
        "<div class='endpoint-meta'>"
        f"<div class='endpoint-name'>{_pill('总入口' if zh else 'Fleet Root', 'info')}</div>"
        f"<div class='endpoint-url'>{_esc(root_mcp)}</div></div>"
        f"<button type='button' class='btn btn-sm btn-primary' data-copy='{_esc(root_mcp)}'>"
        f"{'复制地址' if zh else 'Copy'}</button></div></div>"
        "<div class='modal-divider'>"
        "<div class='row' style='justify-content:space-between;gap:12px;flex-wrap:wrap'>"
        f"<span class='muted sm'>{_esc(pair_prompt)}</span>"
        "<button type='button' id='issue-pair-btn' class='btn btn-sm'>"
        f"{'生成 90 秒配对码' if zh else 'Generate 90s Pairing Code'}</button></div>"
        "<div id='pair-code-out' class='actions hide' style='margin-top:10px'></div>"
        "</div></div></div>"
    )
    return add_modal + connect_modal


def _render_fleet_page(snapshot: dict[str, Any], day: str, lang: str) -> str:
    zh = lang != "en"
    dev = snapshot["device"]
    safety_mode = str(snapshot.get("safety_mode") or dev.get("safetyMode") or "normal")
    fleet_nodes = snapshot.get("fleet_nodes") or []
    hub_link = snapshot.get("hub_link")
    ss = snapshot.get("self_service") if isinstance(snapshot.get("self_service"), dict) else None
    has_ss = ss is not None
    grants = snapshot.get("oauth_grants") or []
    tools = snapshot.get("tools") or []

    online_workers = sum(1 for n in fleet_nodes if n.get("online"))
    device_total = 1 + len(fleet_nodes)
    online_total = 1 + online_workers

    # Header Actions
    if has_ss:
        header_actions = (
            "<div class='actions'>"
            "<button type='button' id='open-connect-ai' class='btn'>"
            f"{'接入 AI 客户端' if zh else 'Connect AI'}</button>"
            "<button type='button' id='open-add-node' class='btn btn-primary'>"
            f"{'+ 添加机器' if zh else '+ Add Machine'}</button>"
            "</div>"
        )
    else:
        header_actions = (
            "<div class='actions'>"
            "<button type='button' class='btn' data-goto-view='permissions'>"
            f"{'目录读写规则' if zh else 'Directory Rules'}</button>"
            "</div>"
        )

    # 52px Global Status & Valve Strip (replaces unbalanced 3-card KPI grid)
    offline_n = device_total - online_total
    strip_dot_tone = "ok" if offline_n == 0 else "warn"
    client_metric = (
        "<span>"
        f"<strong>{len(grants)}</strong> {'个活跃连接器' if zh else 'OAuth clients'} "
        "<button type='button' class='link-btn' data-goto-page='access'>"
        f"{'管理 →' if zh else 'Manage →'}</button></span>"
        if has_ss
        else (
            "<span>"
            "<button type='button' class='link-btn' data-goto-view='permissions'>"
            f"{'目录读写规则 →' if zh else 'Directory Rules →'}</button></span>"
        )
    )
    tunnel_metric = ""
    th = snapshot.get("tunnel_health")
    if isinstance(th, dict) and th.get("enabled"):
        t_state = str(th.get("state") or "unknown")
        t_err = str(th.get("lastError") or "")
        t_checked = str(th.get("checkedAt") or "")
        t_restarts = int(th.get("restarts") or 0)
        if t_state == "healthy":
            t_tone, t_label = "ok", ("公网隧道正常" if zh else "Public tunnel OK")
        elif t_state == "recovering":
            t_tone, t_label = "warn", ("公网隧道自愈中" if zh else "Tunnel recovering")
        elif t_state == "starting":
            t_tone, t_label = "info", ("公网隧道探测中" if zh else "Tunnel probing")
        elif t_state == "failed":
            t_tone, t_label = "bad", ("公网隧道自愈失败" if zh else "Tunnel auto-heal failed")
        else:
            t_tone, t_label = "bad", ("公网隧道不可达" if zh else "Tunnel unreachable")
        t_title_parts = [f"{t_label} ({t_state})"]
        if t_err:
            t_title_parts.append(t_err)
        if t_checked:
            t_title_parts.append(("检查于 " if zh else "checked ") + t_checked)
        if t_restarts:
            t_title_parts.append(
                f"自动重启 {t_restarts} 次" if zh else f"auto-restarts {t_restarts}"
            )
        t_suffix = f" <span class='muted xs'>{_esc(t_state)}</span>" if t_state != "healthy" else ""
        tunnel_metric = (
            f"<span class='status-dot {t_tone}' data-tunnel-state='{_esc(t_state)}' "
            f"title='{_esc(' · '.join(t_title_parts))}'>"
            f"<span class='dot {t_tone} pulse'></span>{_esc(t_label)}{t_suffix}</span>"
            "<span class='sep'>·</span>"
        )
    status_strip = (
        "<section class='status-strip' aria-label='Global Gateway Status'>"
        "<div class='strip-metrics'>"
        f"<span class='status-dot {strip_dot_tone}'>"
        f"<span class='dot {strip_dot_tone} pulse'></span>"
        f"<strong>{online_total} / {device_total}</strong> "
        f"{'节点在线' if zh else 'online'}</span>"
        "<span class='sep'>·</span>"
        f"{tunnel_metric}"
        f"{client_metric}"
        "<span class='sep'>·</span>"
        f"<span>{'已暴露' if zh else 'Tools'} <strong>{len(tools)}</strong> "
        f"{'个工具' if zh else ''} "
        "<button type='button' class='link-btn' data-goto-page='tools'>"
        f"{'清单 →' if zh else 'List →'}</button></span>"
        "</div>"
        "<div class='strip-valve'>"
        f"<span class='strip-valve-label'>{'全局阀门' if zh else 'Global Mode'}</span>"
        f"{_render_safety_segmented(safety_mode, day, lang)}"
        "</div></section>"
    )

    # Optional Worker Uplink Banner (if viewing a worker node's own local console)
    uplink_html = ""
    if isinstance(hub_link, dict):
        conn = bool(hub_link.get("connected"))
        st_tone = "ok" if conn else "warn"
        st_txt = (
            ("已连入中枢" if zh else "Connected to Hub")
            if conn
            else ("正在重连中枢" if zh else "Reconnecting")
        )
        max_m = str(hub_link.get("maxMode") or "normal")
        ceil_lbl = ("只读上限" if max_m == "read_only" else "允许读写") if zh else max_m
        uplink_html = (
            "<div class='uplink-bar'>"
            "<div class='actions'>"
            f"<strong>{'反向接入' if zh else 'Hub Uplink'}</strong>"
            f"<span class='status-dot {st_tone}'>"
            f"<span class='dot {st_tone}'></span>{_esc(st_txt)}</span>"
            f"<span class='mono-tag'>{_esc(str(hub_link.get('nodeName') or ''))}</span>"
            f"<span class='mono-tag'>{_esc(ceil_lbl)}</span></div>"
            f"<code class='muted xs'>{_esc(hub_link.get('hubUrl') or '')}</code>"
            + (
                f"<div class='err-inline'>{_esc(hub_link.get('lastError'))}</div>"
                if hub_link.get("lastError")
                else ""
            )
            + "</div>"
        )

    def _node_valve_html(target_name: str, base_m: str, eff_m: str, lease_active: bool) -> str:
        track_tone = (
            "tone-ok"
            if eff_m == "normal"
            else ("tone-warn" if eff_m == "read_only" else "tone-bad")
        )
        segs: list[str] = []
        for m_val, m_lbl, m_tone in (
            ("locked", "锁定" if zh else "Lock", "tone-bad"),
            ("read_only", "只读" if zh else "RO", "tone-warn"),
            ("normal", "读写" if zh else "RW", "tone-ok"),
        ):
            if base_m == m_val and not lease_active:
                segs.append(
                    f"<span class='seg-btn active {m_tone}' aria-pressed='true'>"
                    f"{_esc(m_lbl)}</span>"
                )
            else:
                segs.append(
                    "<form method='post' action='' class='inline-form'>"
                    "<input type='hidden' name='action' value='set_node_mode'>"
                    "<input type='hidden' name='view' value='fleet'>"
                    f"<input type='hidden' name='node_name' value='{_esc(target_name)}'>"
                    f"<input type='hidden' name='hub_mode' value='{m_val}'>"
                    f"<button type='submit' class='seg-btn {m_tone}'>{_esc(m_lbl)}</button>"
                    "</form>"
                )
        return f"<div class='seg-track seg-sm {track_tone}' role='group'>{''.join(segs)}</div>"

    def _gui_session_html(node_name: str, mount_details: list[dict[str, Any]], online: bool) -> str:
        gui = next((m for m in mount_details if m.get("name") == "gui"), None)
        if gui is None:
            return ""
        state = str(gui.get("sessionState") or "unknown") if online else "unavailable"
        if gui.get("status") != "connected":
            state = "unavailable"
        labels = {
            "released": ("已释放", "Released"),
            "idle": ("空闲待释放", "Idle — pending release"),
            "busy": ("执行中", "Busy"),
            "unavailable": ("不可用", "Unavailable"),
            "unknown": ("状态未知", "Unknown"),
        }
        label = labels.get(state, labels["unknown"])[0 if zh else 1]
        deadline = gui.get("releaseAt")
        seconds = (
            max(0, int(deadline - time.time()))
            if isinstance(deadline, (int, float))
            else gui.get("releaseInSeconds")
        )
        if state == "idle" and isinstance(seconds, (int, float)):
            label += f" · {max(0, int(seconds))}s"
        last = gui.get("lastActivityAt")
        if isinstance(last, (int, float)):
            last_text = datetime.fromtimestamp(last).strftime("%H:%M:%S")
            label += (" · 最近 " if zh else " · Last ") + last_text
        button = ""
        revision = gui.get("sessionRevision")
        if state == "idle" and revision:
            button = (
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='release_gui'>"
                f"<input type='hidden' name='session_revision' value='{_esc(revision)}'>"
                "<input type='hidden' name='view' value='fleet'>"
                f"<input type='hidden' name='node_name' value='{_esc(node_name)}'>"
                "<button type='submit' class='btn btn-sm'>"
                f"{'释放 GUI' if zh else 'Release GUI'}</button>"
                "</form>"
            )
        return (
            "<div class='dev-mid'><span class='dev-mid-label'>GUI</span>"
            f"<span>{_esc(label)}</span>{button}</div>"
        )

    # Device Cards Grid (Slim ~164px 3-band cards)
    cards: list[str] = []

    hub_name = str(
        (ss or {}).get("hub_self_name")
        or snapshot.get("hub_self_name")
        or dev.get("deviceName")
        or "hub"
    )
    dev_os = dev.get("os") if isinstance(dev.get("os"), dict) else {}
    disk = dev.get("disk") if isinstance(dev.get("disk"), dict) else {}
    free_gb = round(int(disk.get("freeBytes") or 0) / (1024**3), 1)
    uptime_s = _fmt_uptime(int(dev.get("uptimeSeconds") or 0), lang)
    hub_role = (
        ("中枢" if (fleet_nodes or has_ss) else "本机")
        if zh
        else ("Hub" if (fleet_nodes or has_ss) else "Local")
    )
    hub_mcp_url = str((ss or {}).get("hub_self_mcp_url") or "")
    hub_tool_cnt = int(snapshot.get("hub_tools_count") or len(tools))
    hub_policy = (
        snapshot.get("hub_self_policy") if isinstance(snapshot.get("hub_self_policy"), dict) else {}
    )
    hub_base_m = str(hub_policy.get("hub_mode") or "normal")
    hub_eff_m = str(hub_policy.get("effective_mode") or hub_base_m)
    hub_lease_active = bool(hub_policy.get("lease_active"))
    hub_meta_line = (
        f"{_human_os_label(dev_os)} · {hub_tool_cnt} {t(lang, 'kpi_tools_unit')} · "
        f"{t(lang, 'uptime')} {uptime_s} · {free_gb} GB {t(lang, 'free')}"
    )

    hub_lease_banner = ""
    if (fleet_nodes or has_ss) and hub_lease_active:
        rem_m = max(1, round(int(hub_policy.get("lease_remaining_seconds") or 0) / 60))
        lease_txt = (
            f"临时读写解锁中 · 剩余 {rem_m} 分钟" if zh else f"Temporary unlock · {rem_m}m left"
        )
        hub_lease_banner = (
            "<div class='lease-banner' style='margin:10px 0 0'>"
            f"<span>{_esc(lease_txt)}</span>"
            "<form method='post' action='' class='inline-form'>"
            "<input type='hidden' name='action' value='clear_node_lease'>"
            "<input type='hidden' name='view' value='fleet'>"
            f"<input type='hidden' name='node_name' value='{_esc(hub_name)}'>"
            "<button type='submit' class='btn btn-sm'>"
            f"{'收回' if zh else 'Revoke'}</button></form></div>"
        )

    if fleet_nodes or has_ss:
        hub_mid_html = (
            "<div class='dev-mid'>"
            f"<span class='dev-mid-label'>{'节点权限' if zh else 'Access'}</span>"
            f"{_node_valve_html(hub_name, hub_base_m, hub_eff_m, hub_lease_active)}"
            "</div>"
        )
    else:
        hub_mode_lbl = t(
            lang,
            "mode_normal"
            if safety_mode == "normal"
            else ("mode_ro" if safety_mode == "read_only" else "mode_paused"),
        )
        hub_mid_html = (
            "<div class='dev-mid'>"
            f"<span class='dev-mid-label'>{'访问状态' if zh else 'Access'}</span>"
            f"<span class='mono-tag'>{_esc(hub_mode_lbl)}</span></div>"
        )

    hub_menu: list[str] = []
    if (fleet_nodes or has_ss) and not hub_lease_active and hub_eff_m in ("locked", "read_only"):
        hub_menu.append(
            "<form method='post' action='' class='inline-form'>"
            "<input type='hidden' name='action' value='unlock_node_lease'>"
            "<input type='hidden' name='view' value='fleet'>"
            f"<input type='hidden' name='node_name' value='{_esc(hub_name)}'>"
            "<input type='hidden' name='lease_mode' value='normal'>"
            "<input type='hidden' name='ttl_seconds' value='900'>"
            "<button type='submit' class='menu-item'>"
            f"{'临时解锁读写 15 分钟' if zh else 'Unlock RW 15m'}</button></form>"
        )
    hub_menu.append(
        "<button type='button' class='menu-item' data-goto-view='permissions'>"
        f"{'目录读写规则' if zh else 'Directory Rules'}</button>"
    )
    hub_ep_disp = f".../nodes/{hub_name}/mcp" if hub_mcp_url else "/<pathSecret>/mcp"
    hub_ep_copy = (
        f"<button type='button' class='btn btn-ghost btn-icon' "
        f"data-copy='{_esc(hub_mcp_url)}' title='{'复制专属 MCP 地址' if zh else 'Copy MCP URL'}'>"
        "⧉</button>"
        if hub_mcp_url
        else ""
    )
    cards.append(
        f"<article class='device-card' data-node='{_esc(hub_name)}'>"
        "<div class='dev-top'>"
        "<div class='dev-ident'>"
        "<div class='dev-name-row'>"
        "<span class='dot ok pulse'></span>"
        f"<h2 class='dev-name'>{_esc(hub_name)}</h2>"
        f"<span class='mono-tag'>{_esc(hub_role)}</span></div>"
        f"<div class='dev-meta'>{_esc(hub_meta_line)}</div>"
        "</div>"
        "<span class='status-dot ok'><span class='dot ok'></span>"
        f"{'在线' if zh else 'Online'}</span>"
        "</div>"
        f"{hub_lease_banner}{hub_mid_html}"
        + _gui_session_html(hub_name, list(snapshot.get("mount_details") or []), True)
        + "<div class='dev-foot'>"
        "<div class='endpoint-inline'>"
        f"<code title='{_esc(hub_mcp_url or hub_ep_disp)}'>{_esc(hub_ep_disp)}</code>"
        f"{hub_ep_copy}</div>"
        "<div class='actions' style='gap:4px'>"
        f"<button type='button' class='btn btn-ghost btn-sm' data-goto-tools='{_esc(hub_name)}'>"
        f"{'工具 →' if zh else 'Tools →'}</button>"
        "<details class='more-menu'>"
        f"<summary class='btn btn-ghost btn-icon' aria-label='{'更多操作' if zh else 'More'}'>"
        "⋯</summary>"
        f"<div class='more-popover'>{''.join(hub_menu)}</div>"
        "</details></div></div>"
        "</article>"
    )

    # Cards 2..N: Connected Worker Nodes
    for n in fleet_nodes:
        nname = str(n["name"])
        online = bool(n.get("online"))
        eff_m = str(n.get("effective_mode") or "read_only")
        base_m = str(n.get("hub_mode") or "read_only")
        max_m = str(n.get("max_mode") or "normal")
        os_obj = n.get("os") if isinstance(n.get("os"), dict) else {}
        tool_cnt = int(n.get("tool_count") or 0)
        n_disk = n.get("disk") if isinstance(n.get("disk"), dict) else {}
        n_up = n.get("uptime_seconds")
        dev_model = str(n.get("device_model") or "").strip()
        software = str(n.get("software") or "").strip()
        meta_parts = [
            *([dev_model] if dev_model else []),
            _human_os_label(os_obj),
            f"{tool_cnt} {t(lang, 'kpi_tools_unit')}",
        ]
        if isinstance(n_up, (int, float)) and n_up >= 0:
            meta_parts.append(f"{t(lang, 'uptime')} {_fmt_uptime(int(n_up), lang)}")
        if isinstance(n_disk.get("freeBytes"), (int, float)) and n_disk["freeBytes"] > 0:
            n_free_gb = round(int(n_disk["freeBytes"]) / (1024**3), 1)
            meta_parts.append(f"{n_free_gb} GB {t(lang, 'free')}")
        if max_m == "read_only":
            meta_parts.append("本机锁死只读" if zh else "Local RO ceiling")
        n_meta_line = " · ".join(meta_parts)

        st_dot_cls = "ok" if online else ""
        status_html = (
            "<span class='status-dot ok'><span class='dot ok'></span>"
            f"{'在线' if zh else 'Online'}</span>"
            if online
            else "<span class='status-dot'><span class='dot'></span>"
            f"{'离线' if zh else 'Offline'}</span>"
        )

        lease_banner = ""
        if n.get("lease_active"):
            rem_m = max(1, round(int(n.get("lease_remaining_seconds") or 0) / 60))
            lease_txt = (
                f"临时读写解锁中 · 剩余 {rem_m} 分钟" if zh else f"Temporary unlock · {rem_m}m left"
            )
            lease_banner = (
                "<div class='lease-banner' style='margin:10px 0 0'>"
                f"<span>{_esc(lease_txt)}</span>"
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='clear_node_lease'>"
                "<input type='hidden' name='view' value='fleet'>"
                f"<input type='hidden' name='node_name' value='{_esc(nname)}'>"
                "<button type='submit' class='btn btn-sm'>"
                f"{'收回' if zh else 'Revoke'}</button></form></div>"
            )

        nmcp = str(n.get("mcp_url") or "")
        n_ep_disp = f".../nodes/{nname}/mcp"
        n_ep_copy = (
            f"<button type='button' class='btn btn-ghost btn-icon' "
            f"data-copy='{_esc(nmcp)}' title='{'复制专属 MCP 地址' if zh else 'Copy MCP URL'}'>"
            "⧉</button>"
            if nmcp
            else ""
        )

        menu_items: list[str] = []
        if not n.get("lease_active") and eff_m in ("locked", "read_only"):
            menu_items.append(
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='unlock_node_lease'>"
                "<input type='hidden' name='view' value='fleet'>"
                f"<input type='hidden' name='node_name' value='{_esc(nname)}'>"
                "<input type='hidden' name='lease_mode' value='normal'>"
                "<input type='hidden' name='ttl_seconds' value='900'>"
                "<button type='submit' class='menu-item'>"
                f"{'临时解锁读写 15 分钟' if zh else 'Unlock RW 15m'}</button></form>"
            )
        if has_ss and not software:
            menu_items.append(
                f"<button type='button' class='menu-item' data-open-add-node='{_esc(nname)}'>"
                f"{'重新获取接入命令' if zh else 'Re-issue Join Command'}</button>"
            )
        del_confirm = (
            f"确认从总控台移除节点 {nname}？移除后该机器需重新执行接入命令。"
            if zh
            else f"Remove node {nname} from Hub?"
        )
        menu_items.append(
            "<form method='post' action='' class='inline-form' "
            f"data-confirm='{_esc(del_confirm)}'>"
            "<input type='hidden' name='action' value='delete_node'>"
            "<input type='hidden' name='view' value='fleet'>"
            f"<input type='hidden' name='node_name' value='{_esc(nname)}'>"
            "<button type='submit' class='menu-item bad'>"
            f"{'移除该设备' if zh else 'Remove Device'}</button></form>"
        )

        cards.append(
            f"<article class='device-card' data-node='{_esc(nname)}'>"
            "<div class='dev-top'>"
            "<div class='dev-ident'>"
            "<div class='dev-name-row'>"
            f"<span class='dot {st_dot_cls}'></span>"
            f"<h2 class='dev-name'>{_esc(nname)}</h2>"
            f"<span class='mono-tag'>{_esc(software or ('节点' if zh else 'Worker'))}</span></div>"
            f"<div class='dev-meta'>{_esc(n_meta_line)}</div>"
            "</div>"
            f"{status_html}</div>"
            f"{lease_banner}"
            + _gui_session_html(nname, list(n.get("mount_details") or []), online)
            + "<div class='dev-mid'>"
            f"<span class='dev-mid-label'>{'节点权限' if zh else 'Access'}</span>"
            f"{_node_valve_html(nname, base_m, eff_m, bool(n.get('lease_active')))}"
            "</div>"
            "<div class='dev-foot'>"
            "<div class='endpoint-inline'>"
            f"<code title='{_esc(nmcp or n_ep_disp)}'>{_esc(n_ep_disp)}</code>"
            f"{n_ep_copy}</div>"
            "<div class='actions' style='gap:4px'>"
            f"<button type='button' class='btn btn-ghost btn-sm' data-goto-tools='{_esc(nname)}'>"
            f"{'工具 →' if zh else 'Tools →'}</button>"
            "<details class='more-menu'>"
            f"<summary class='btn btn-ghost btn-icon' aria-label='{'更多操作' if zh else 'More'}'>"
            "⋯</summary>"
            f"<div class='more-popover'>{''.join(menu_items)}</div>"
            "</details></div></div>"
            "</article>"
        )

    page_title = "设备节点" if zh else "Device Fleet"
    page_sub = (
        "统一管理所有接入机器的在线状态、读写权限边界与专属连接地址"
        if zh
        else "Manage connected machines, read/write guardrails, and isolated MCP endpoints"
    )
    return (
        "<section class='page-panel' data-page-panel='fleet'>"
        "<div class='page-header'>"
        f"<div><h2 class='page-title'>{_esc(page_title)}</h2>"
        f"<p class='page-sub'>{_esc(page_sub)}</p></div>"
        f"{header_actions}</div>"
        f"{status_strip}{uplink_html}"
        f"<div class='device-grid'>{''.join(cards)}</div>"
        "</section>"
    )


def _render_tools_page(snapshot: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    title = t(lang, "l02_title")
    sub = (
        "按能力域查看各接入设备暴露的 MCP 工具清单、读写属性与底层接入协议"
        if zh
        else "Inspect MCP tools, read/write capabilities, and protocol ingress across devices"
    )
    return (
        "<section class='page-panel hide' data-page-panel='tools'>"
        "<div class='page-header'>"
        f"<div><h2 class='page-title'>{_esc(title)}</h2>"
        f"<p class='page-sub'>{_esc(sub)}</p></div></div>"
        f"{_render_capabilities_layer(snapshot, lang)}"
        f"{_render_protocol_layer(snapshot, lang)}"
        "</section>"
    )


def _render_host_rules_section(snapshot: dict[str, Any], day: str, lang: str) -> str:
    zh = lang != "en"
    groups = list(snapshot.get("host_rules") or [])
    role_labels = {
        "hub": ("Hub 本机", "Hub host"),
        "local": ("本机", "This machine"),
        "worker": ("本机节点", "This worker"),
        "remote": ("虚拟远程节点", "Virtual remoteNode"),
    }
    cards: list[str] = []
    for grp in groups:
        node = str(grp.get("node") or "")
        role = str(grp.get("role") or "")
        editable = bool(grp.get("editable"))
        enabled = bool(grp.get("enabled", True))
        online = bool(grp.get("online"))
        sources = [s for s in (grp.get("sources") or []) if isinstance(s, dict)]
        lbl_zh, lbl_en = role_labels.get(role, (role, role))
        role_lbl = lbl_zh if zh else lbl_en

        badges = [f"<span class='mono-tag'>{_esc(role_lbl)}</span>"]
        online_tone = "ok" if online else "warn"
        online_lbl = ("在线" if online else "离线") if zh else ("online" if online else "offline")
        online_badge = (
            f"<span class='status-dot {online_tone}'>"
            f"<span class='dot {online_tone}'></span>{online_lbl}</span>"
        )
        if role == "remote":
            if not enabled:
                badges.append(f"<span class='mono-tag'>{'已禁用' if zh else 'disabled'}</span>")
            else:
                badges.append(online_badge)
            dev_model = str(grp.get("deviceModel") or "").strip()
            if dev_model:
                badges.append(f"<span class='muted xs'>{_esc(dev_model)}</span>")
        elif role == "worker":
            badges.append(online_badge)

        source_blocks: list[str] = []
        for src in sources:
            kind = str(src.get("source") or "file")
            if kind == "mcp-instructions":
                text = str(src.get("text") or "")
                sha_short = str(src.get("sha256") or "")[:12]
                meta_bits = [
                    f"{int(src.get('bytes') or 0)} {'字节' if zh else 'bytes'}",
                    f"sha256 {sha_short}…" if sha_short else "",
                ]
                meta_txt = " · ".join(b for b in meta_bits if b)
                inst_empty = (
                    "上游未返回 instructions 正文。"
                    if zh
                    else "Upstream returned no instruction text."
                )
                inst_tag = (
                    "上游 MCP instructions · 只读"
                    if zh
                    else "Upstream MCP instructions · read-only"
                )
                body_html = (
                    f"<pre class='host-rule-pre'>{_esc(text)}</pre>"
                    if text
                    else f"<div class='muted xs'>{_esc(inst_empty)}</div>"
                )
                source_blocks.append(
                    "<div class='host-rule-source' data-rule-source='mcp-instructions'>"
                    "<div class='host-rule-meta'>"
                    "<span class='mono host-rule-path'>mcp:instructions</span>"
                    f"<span class='mono-tag'>{_esc(inst_tag)}</span>"
                    f"<span class='muted xs'>{_esc(meta_txt)}</span>"
                    "</div>"
                    f"{body_html}"
                    "</div>"
                )
                continue

            configured = str(src.get("configured") or src.get("path") or "")
            raw_path = str(src.get("path") or configured)
            exists = bool(src.get("exists"))
            error = str(src.get("error") or "")
            sha_short = str(src.get("sha256") or "")[:12]
            if error:
                state_pill = (
                    f"<span class='status-dot bad'><span class='dot bad'></span>"
                    f"{_esc(error)}</span>"
                )
            elif exists:
                meta_bits = [
                    f"{int(src.get('bytes') or 0)} {'字节' if zh else 'bytes'}",
                    str(src.get("mtime") or ""),
                    f"sha256 {sha_short}…" if sha_short else "",
                ]
                state_pill = (
                    f"<span class='status-dot ok'><span class='dot ok'></span>"
                    f"{'已存在' if zh else 'exists'}</span>"
                    f"<span class='muted xs'>{_esc(' · '.join(b for b in meta_bits if b))}</span>"
                )
            else:
                state_pill = (
                    f"<span class='status-dot warn'><span class='dot warn'></span>"
                    f"{'文件不存在（保存时创建）' if zh else 'missing (created on save)'}</span>"
                )

            path_span = (
                f"<span class='mono host-rule-path' title='{_esc(raw_path)}'>"
                f"{_esc(configured)}</span>"
            )
            meta_row = f"<div class='host-rule-meta'>{path_span}{state_pill}</div>"
            if editable:
                text = str(src.get("text") or "")
                placeholder = (
                    "该规则文件尚不存在，输入内容并保存后将创建。"
                    if zh
                    else "Rule file does not exist yet; enter content and save to create it."
                )
                save_hint = (
                    "保存后 rules.read 立即生效，无需重启网关"
                    if zh
                    else "Saved rules take effect on the next rules.read, no restart needed"
                )
                editor = (
                    "<form method='post' action='' class='host-rule-form'>"
                    "<input type='hidden' name='action' value='save_host_rule'>"
                    "<input type='hidden' name='view' value='rules'>"
                    f"<input type='hidden' name='rule_node' value='{_esc(node)}'>"
                    f"<input type='hidden' name='rule_file' value='{_esc(configured)}'>"
                    f"<textarea class='host-rule-textarea' name='content' spellcheck='false' "
                    f"rows='14' placeholder='{_esc(placeholder)}'>{_esc(text)}</textarea>"
                    "<div class='host-rule-actions'>"
                    "<button type='submit' class='btn btn-primary btn-sm'>"
                    f"{'保存规则' if zh else 'Save rule'}</button>"
                    f"<span class='muted xs'>{_esc(save_hint)}</span>"
                    "</div></form>"
                )
            else:
                if zh:
                    readonly_note = (
                        "该规则文件位于节点本机，由节点自己维护；这里只读展示元数据。"
                        "请在该节点本机控制台或配置仓库中编辑。"
                    )
                else:
                    readonly_note = (
                        "This rule file lives on the worker machine and is shown read-only "
                        "here; edit it in the local console of that node or in its config repo."
                    )
                editor = f"<div class='host-rule-readonly-note'>{_esc(readonly_note)}</div>"
            source_blocks.append(
                f"<div class='host-rule-source' data-rule-source='file'>{meta_row}{editor}</div>"
            )

        if not sources:
            if zh:
                empty_msg = (
                    "尚未配置规则来源。可在 config.jsonc 为该节点配置 rulesFiles"
                    "（Hub 本机可读路径）；虚拟 remoteNode 也可由远端 MCP 的 "
                    "initialize instructions 自动提供。"
                )
            else:
                empty_msg = (
                    "No rule sources configured yet. Add rulesFiles for this node in "
                    "config.jsonc (Hub-local readable paths); virtual remoteNodes can also "
                    "receive rules from upstream MCP initialize instructions."
                )
            source_blocks.append(f"<div class='host-rule-empty muted'>{_esc(empty_msg)}</div>")

        cards.append(
            f"<div class='host-rules-card' data-rule-node='{_esc(node)}' "
            f"data-rule-role='{_esc(role)}'>"
            "<div class='host-rules-head'>"
            f"<div class='host-rules-title'><strong>{_esc(node)}</strong></div>"
            f"<div class='host-rules-badges'>{''.join(badges)}</div>"
            "</div>"
            f"{''.join(source_blocks)}"
            "</div>"
        )
    if zh:
        intro = (
            "节点规则文档（如 AGENTS.md）按被控节点隔离读取。Hub 本机与虚拟 remoteNode 的 "
            "Hub 侧规则文件可在这里直接编辑保存；Worker 节点的规则在各自机器上维护，"
            "这里只读展示。"
        )
    else:
        intro = (
            "Host rules (e.g. AGENTS.md) are read per controlled node. Hub-local and "
            "virtual remoteNode rule files can be edited here; worker-node rules are "
            "managed on those machines and shown read-only."
        )
    return (
        "<div class='host-rules-wrap'>"
        f"<div class='host-rules-hint'>{_esc(intro)}</div>"
        f"<div class='host-rules-stack'>{''.join(cards)}</div>"
        "</div>"
    )


def _render_access_page(snapshot: dict[str, Any], day: str, lang: str) -> str:
    zh = lang != "en"
    has_ss = isinstance(snapshot.get("self_service"), dict)
    grants = snapshot.get("oauth_grants") or []
    rules_n = len(snapshot.get("path_rules") or [])
    host_rules_n = len(snapshot.get("host_rules") or [])

    perm_cnt = f" <span class='nav-count'>{rules_n}</span>" if rules_n > 0 else ""
    host_rules_cnt = f" <span class='nav-count'>{host_rules_n}</span>" if host_rules_n > 0 else ""
    host_rules_label = "节点规则" if zh else "Host Rules"
    host_rules_tab = (
        "<button type='button' role='tab' aria-selected='false' class='tab' "
        "data-view='rules'>"
        f"{_esc(host_rules_label)}{host_rules_cnt}</button>"
    )
    if has_ss:
        tabs_html = (
            "<div class='view-tabs' role='tablist'>"
            "<button type='button' role='tab' aria-selected='true' class='tab active' "
            "data-view='security'>"
            f"{_esc(t(lang, 'view_security'))} "
            f"<span class='nav-count'>{len(grants)}</span></button>"
            f"{host_rules_tab}"
            "<button type='button' role='tab' aria-selected='false' class='tab' "
            "data-view='permissions'>"
            f"{_esc(t(lang, 'view_permissions'))}{perm_cnt}</button>"
            "</div>"
        )
        panels_html = (
            "<div data-view-panel='security'>"
            f"{_render_security_section(snapshot, day, lang)}</div>"
            "<div class='hide' data-view-panel='rules'>"
            f"{_render_host_rules_section(snapshot, day, lang)}</div>"
            "<div class='hide' data-view-panel='permissions'>"
            f"{_render_permissions_section(snapshot, day, lang)}</div>"
        )
        head_btn = (
            "<button type='button' class='btn btn-primary' data-open-connect-ai='1'>"
            f"{'接入 AI 客户端' if zh else 'Connect AI'}</button>"
        )
    else:
        tabs_html = (
            "<div class='view-tabs' role='tablist'>"
            "<button type='button' role='tab' aria-selected='true' class='tab active' "
            "data-view='permissions'>"
            f"{_esc(t(lang, 'view_permissions'))}{perm_cnt}</button>"
            f"{host_rules_tab}"
            "</div>"
        )
        panels_html = (
            "<div data-view-panel='permissions'>"
            f"{_render_permissions_section(snapshot, day, lang)}</div>"
            "<div class='hide' data-view-panel='rules'>"
            f"{_render_host_rules_section(snapshot, day, lang)}</div>"
        )
        head_btn = ""

    title = "授权与安全" if zh else "Access & Security"
    sub = (
        "管理已授权的 AI 客户端令牌、Owner 登录密码、节点规则与全舰队目录读写规则"
        if zh
        else (
            "Manage authorized OAuth client tokens, Owner password, host rules, "
            "and fleet directory rules"
        )
    )
    return (
        "<section class='page-panel hide' data-page-panel='access'>"
        "<div class='page-header'>"
        f"<div><h2 class='page-title'>{_esc(title)}</h2>"
        f"<p class='page-sub'>{_esc(sub)}</p></div>"
        f"<div class='actions'>{head_btn}</div></div>"
        f"<div class='sub-bar'>{tabs_html}</div>"
        f"{panels_html}"
        "</section>"
    )


def _render_activity_page(snapshot: dict[str, Any], day: str, lang: str) -> str:
    zh = lang != "en"
    entries = snapshot["audit_entries"]
    jobs = snapshot["day_jobs"] if "day_jobs" in snapshot else snapshot["jobs"]
    workflows = snapshot["day_workflows"] if "day_workflows" in snapshot else snapshot["workflows"]
    all_jobs = snapshot["jobs"]
    all_workflows = snapshot["workflows"]
    bg_total = len(all_jobs) + len(all_workflows)
    audit_total = snapshot.get("audit_total")
    display_total = audit_total if isinstance(audit_total, int) else len(entries)
    shell_logged = bool(
        (snapshot.get("protocol") or {}).get(
            "shell_commands_logged", snapshot.get("shell_commands_logged", False)
        )
    )
    viewer_local = bool(
        (snapshot.get("protocol") or {}).get("viewer_local", snapshot.get("viewer_local", True))
    )
    tz_lbl = _local_tz_label()

    sessions = build_sessions(entries, jobs, workflows, day=day, lang=lang)
    job_sid_map: dict[str, str] = {}
    for s in sessions:
        if s["kind"] == "job":
            for jid in s.get("all_job_ids") or []:
                job_sid_map[jid] = str(s["id"])

    restored_raw = snapshot.get("restored_snapshots") or ()
    restored_set = {str(s) for s in restored_raw}
    formatted_for_dims = [format_audit_entry(e, lang) for e in entries]
    failed_calls = sum(1 for it in formatted_for_dims if it.get("is_hard_fail"))
    fleet_nodes = snapshot.get("fleet_nodes") or []
    raw_nodes: list[str] = []
    if fleet_nodes:
        if hub_name := str(snapshot.get("hub_self_name") or "").strip():
            raw_nodes.append(hub_name)
        for fn in fleet_nodes:
            if nm := str(fn.get("name") or "").strip():
                raw_nodes.append(nm)
    for it in formatted_for_dims:
        if it.get("node"):
            raw_nodes.append(str(it["node"]))
    known_nodes = list(dict.fromkeys(raw_nodes))
    known_clients = list(
        dict.fromkeys(str(it["client"]) for it in formatted_for_dims if it.get("client"))
    )

    explorer_html = _render_session_explorer(
        sessions,
        job_sid_map,
        day,
        display_total,
        failed_calls,
        lang,
        restored_snapshots=restored_set,
        known_nodes=known_nodes,
        known_clients=known_clients,
    )
    audit_html = _render_audit_section(
        entries,
        day,
        snapshot["available_days"],
        lang,
        audit_total=audit_total,
        shell_commands_logged=shell_logged,
        viewer_local=viewer_local,
        show_date_nav=False,
        restored_snapshots=restored_set,
        job_sid_map=job_sid_map,
        known_nodes=known_nodes,
        known_clients=known_clients,
    )

    jobs_html = _render_jobs_section(all_jobs, day, lang, workflows=all_workflows)
    jobs_cnt = f" <span class='nav-count'>{bg_total}</span>" if bg_total > 0 else ""
    tabs = (
        "<div class='view-tabs' role='tablist'>"
        "<button type='button' role='tab' aria-selected='true' class='tab active' "
        "data-view='sessions'>"
        f"{_esc(t(lang, 'view_sessions'))} "
        f"<span class='nav-count'>{len(sessions)}</span></button>"
        "<button type='button' role='tab' aria-selected='false' class='tab' data-view='audit'>"
        f"{_esc(t(lang, 'view_audit'))} "
        f"<span class='nav-count'>{display_total}</span></button>"
        "<button type='button' role='tab' aria-selected='false' class='tab' data-view='jobs'>"
        f"{_esc(t(lang, 'view_jobs'))}{jobs_cnt}</button>"
        "</div>"
    )
    title = "活动与审计" if zh else "Activity & Audit"
    sub = (
        f"按会话上下文、完整时间线或后台异步作业回溯每一次调用（{tz_lbl}）"
        if zh
        else f"Trace MCP calls, background jobs, and file snapshots ({tz_lbl})"
    )
    return (
        "<section class='page-panel hide' data-page-panel='activity'>"
        "<section id='layer-sessions'>"
        "<div class='page-header'>"
        f"<div><h2 class='page-title'>{_esc(title)}</h2>"
        f"<p class='page-sub'>{_esc(sub)}</p></div>"
        "<div class='actions'>"
        f"{_render_date_nav(day, snapshot['available_days'], lang)}</div></div>"
        f"<div class='sub-bar'>{tabs}</div>"
        f"<div>{explorer_html}{audit_html}{jobs_html}</div>"
        "</section></section>"
    )


def render_audit_dashboard(
    snapshot: dict[str, Any],
    *,
    day: str,
    show_logout: bool,
    flash_ok: str = "",
    flash_err: str = "",
    lang: str = "zh",
    static_base: str = "",
    state_sig: str = "",
) -> str:
    """Render the clean multi-view DeviceGateway operations & fleet console."""
    zh = lang != "en"
    dev = snapshot["device"]
    safety_mode = str(snapshot.get("safety_mode") or dev.get("safetyMode") or "normal")
    flash_html = ""
    if safety_mode == "paused":
        msg = (
            "网关当前处于「紧急暂停」状态：所有远端 MCP 工具调用均已阻断。"
            if zh
            else "Gateway is PAUSED: all incoming MCP tool calls are blocked."
        )
        flash_html += (
            f"<div class='flash flash-bad flash-safety'><strong>{_esc(msg)}</strong></div>"
        )
    elif safety_mode == "read_only":
        msg = (
            "网关当前处于「全局只读」保护：所有写文件、终端执行与可写作业均已拦截。"
            if zh
            else "Gateway is in Global Read-Only mode: all mutating tool calls are blocked."
        )
        flash_html += (
            f"<div class='flash flash-warn flash-safety'><strong>{_esc(msg)}</strong></div>"
        )

    if flash_ok:
        flash_html += (
            f"<div class='flash flash-ok'><span>{_esc(flash_ok)}</span>"
            "<button type='button' class='flash-close' aria-label='Close'>&times;</button></div>"
        )
    if flash_err:
        flash_html += (
            f"<div class='flash flash-bad'><span>{_esc(flash_err)}</span>"
            "<button type='button' class='flash-close' aria-label='Close'>&times;</button></div>"
        )

    tunnel_health = snapshot.get("tunnel_health")
    if isinstance(tunnel_health, dict) and tunnel_health.get("enabled"):
        t_state = str(tunnel_health.get("state") or "unknown")
        if t_state in ("unhealthy", "recovering", "failed"):
            t_err = str(tunnel_health.get("lastError") or t_state)
            t_restarts = int(tunnel_health.get("restarts") or 0)
            t_last = str(tunnel_health.get("lastRestartAt") or "-")
            if zh:
                t_msg = (
                    f"公网隧道异常：{t_state}（{t_err}）· 自动重启 {t_restarts} 次 · "
                    f"最近重启 {t_last}"
                )
            else:
                t_msg = (
                    f"Public tunnel unhealthy: {t_state} ({t_err}) · auto-restarts "
                    f"{t_restarts} · last restart {t_last}"
                )
            t_tone = "flash-bad" if t_state in ("unhealthy", "failed") else "flash-warn"
            flash_html += (
                f"<div id='tunnel-health-banner' class='flash {t_tone} flash-tunnel'>"
                f"<strong>{_esc(t_msg)}</strong></div>"
            )

    logout_btn = (
        "<form method='post' action='' class='inline-form'>"
        "<input type='hidden' name='action' value='logout'>"
        f"<button type='submit' class='btn btn-ghost btn-sm'>{_esc(t(lang, 'lock_btn'))}"
        "</button></form>"
        if show_logout
        else ""
    )

    html_lang = "en" if lang == "en" else "zh-CN"
    raw_label = snapshot.get("device_label")
    dev_label = (
        str(raw_label).strip()
        if raw_label is not None
        else ("" if dev["deviceName"] == "device-gateway" else str(dev["deviceName"]))
    )
    fleet_nodes = snapshot.get("fleet_nodes") or []
    if fleet_nodes:
        page_title = "DeviceGateway 总控台" if zh else "DeviceGateway Console"
        brand_h1 = "DeviceGateway"
    else:
        page_title = (
            f"{_esc(t(lang, 'console_title'))} ({_esc(dev_label)})"
            if dev_label
            else _esc(t(lang, "console_title"))
        )
        brand_h1 = f"DeviceGateway — {_esc(dev_label)}" if dev_label else "DeviceGateway"

    if static_base:
        style_tag = (
            "<style>:root{color-scheme:light}:root[data-theme='dark']{color-scheme:dark}</style>"
            f"<link rel='stylesheet' href='{_esc(static_base)}/console.css?v={CSS_ETAG}'>"
        )
        script_tag = f"<script src='{_esc(static_base)}/console.js?v={JS_ETAG}' defer></script>"
    else:
        style_tag = f"<style>{_CSS_BYTES.decode('utf-8')}</style>"
        script_tag = f"<script>{_JS_BYTES.decode('utf-8')}</script>"

    device_total = 1 + len(fleet_nodes)
    tools_total = len(snapshot.get("tools") or [])
    audit_total = snapshot.get("audit_total")
    entries = snapshot.get("audit_entries") or []
    display_total = audit_total if isinstance(audit_total, int) else len(entries)
    has_ss = isinstance(snapshot.get("self_service"), dict)
    grants = snapshot.get("oauth_grants") or []
    tools_badge = f"<span class='nav-count'>{tools_total}</span>" if tools_total > 0 else ""
    act_badge = f"<span class='nav-count'>{display_total}</span>" if display_total > 0 else ""
    acc_badge = (
        f"<span class='nav-count'>{len(grants)}</span>" if (has_ss and len(grants) > 0) else ""
    )

    primary_nav = (
        "<nav class='primary-nav' aria-label='Workspace'>"
        "<button type='button' class='nav-tab active' data-nav-page='fleet' aria-current='page'>"
        f"{_esc(t(lang, 'nav_fleet'))}<span class='nav-count'>{device_total}</span></button>"
        "<button type='button' class='nav-tab' data-nav-page='tools'>"
        f"{_esc(t(lang, 'nav_tools'))}{tools_badge}</button>"
        "<button type='button' class='nav-tab' data-nav-page='activity'>"
        f"{_esc(t(lang, 'nav_activity'))}{act_badge}</button>"
        "<button type='button' id='open-security-view' class='nav-tab' data-nav-page='access'>"
        f"{_esc(t(lang, 'nav_access'))}{acc_badge}</button>"
        "</nav>"
    )

    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    sig_attr = f" data-state-sig='{_esc(state_sig)}'" if state_sig else ""
    return (
        f"<!doctype html><html lang='{html_lang}' data-today='{_esc(today)}'{sig_attr}>"
        "<head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{page_title}</title><script>{_THEME_HEAD_JS}</script>"
        f"{style_tag}</head><body>"
        "<header class='topbar'><div class='topbar-inner'>"
        "<div class='brand'><span class='brand-logo'>DG</span>"
        f"<h1>{brand_h1}</h1>"
        f"<span class='brand-ver'>v{_esc(snapshot['version'])}</span></div>"
        f"{primary_nav}"
        "<div class='top-right'>"
        f"<button type='button' id='auto-btn' class='btn btn-ghost btn-sm'>"
        f"{_esc(t(lang, 'auto_off'))}</button>"
        f"<button type='button' id='theme-btn' class='btn btn-ghost btn-sm'>"
        f"{_esc(t(lang, 'theme_light'))}</button>"
        f"{_lang_btn(lang)}"
        f"{logout_btn}</div></div></header>"
        "<main class='wrap'>"
        f"{flash_html}"
        f"{_render_fleet_page(snapshot, day, lang)}"
        f"{_render_tools_page(snapshot, lang)}"
        f"{_render_activity_page(snapshot, day, lang)}"
        f"{_render_access_page(snapshot, day, lang)}"
        f"{_render_self_service_modals(snapshot, lang)}"
        f"</main>{script_tag}</body></html>"
    )
