"""Server-rendered HTML UI for Owner approval and L1-L4 orchestration & audit console."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta
from html import escape
from typing import Any

_DASHBOARD_CSS = """
:root{
  --bg:#0b0e14;--surface:#121722;--surface2:#171e2c;--border:#263042;
  --text:#e6edf7;--muted:#8d99ae;--accent:#5b8cff;--accent-soft:rgba(91,140,255,.14);
  --ok:#34d399;--ok-bg:rgba(52,211,153,.14);--warn:#fbbf24;--warn-bg:rgba(251,191,36,.15);
  --bad:#f87171;--bad-bg:rgba(248,113,113,.15);--info:#60a5fa;--info-bg:rgba(96,165,250,.14);
  --term:#090c12;--shadow:0 10px 30px rgba(0,0,0,.35);
  --mono:ui-monospace,SFMono-Regular,Menlo,Monaco,monospace;
}
:root[data-theme="light"]{
  --bg:#f4f6fa;--surface:#ffffff;--surface2:#f8fafc;--border:#e2e8f0;
  --text:#0f172a;--muted:#64748b;--accent:#2563eb;--accent-soft:rgba(37,99,235,.1);
  --ok:#059669;--ok-bg:#d1fae5;--warn:#b45309;--warn-bg:#fef3c7;
  --bad:#dc2626;--bad-bg:#fee2e2;--info:#0284c7;--info-bg:#e0f2fe;
  --term:#0f172a;--shadow:0 8px 24px rgba(15,23,42,.08);
}
*{box-sizing:border-box}
body{
  margin:0;background:var(--bg);color:var(--text);line-height:1.48;font-size:13px;
  font-family:"PingFang SC","Hiragino Sans GB",-apple-system,BlinkMacSystemFont,
    "SF Pro Text","Segoe UI",sans-serif;
  font-variant-numeric:tabular-nums;
}
a{color:var(--accent);text-decoration:none} a:hover{text-decoration:underline}
code,pre{font-family:var(--mono);font-size:11.5px}
.wrap{max-width:1280px;margin:0 auto;padding:20px 20px 48px}
.card-wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}
.auth-card{
  width:410px;max-width:100%;background:var(--surface);border:1px solid var(--border);
  border-radius:16px;padding:30px 32px;box-shadow:var(--shadow);
}
.brand-row{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:17px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--ok);display:inline-block}
.pulse{box-shadow:0 0 0 0 rgba(52,211,153,.55);animation:pulse 2.2s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 7px transparent}100%{box-shadow:0 0 0 0 transparent}}
h1{font-size:18px;margin:0;letter-spacing:-.01em}
h2{font-size:15px;margin:0;font-weight:650;letter-spacing:-.01em}
h3{font-size:13px;margin:0 0 8px;font-weight:650}
.muted{color:var(--muted)} .sm{font-size:12px}
input[type=password],input[type=text],input[type=date],input[type=number],select,textarea{
  background:var(--surface2);color:var(--text);border:1px solid var(--border);
  border-radius:8px;padding:8px 10px;font-size:12.5px;outline:none;font-family:inherit;
}
textarea{width:100%;font-family:var(--mono);font-size:11.5px;min-height:126px;resize:vertical}
input:focus,select:focus,textarea:focus{
  border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);
}
.auth-card input[type=password]{width:100%;padding:10px 12px;font-size:14px}
.btn{
  display:inline-flex;align-items:center;gap:6px;padding:7px 12px;border-radius:8px;
  border:1px solid var(--border);background:var(--surface2);color:var(--text);
  font-size:12px;font-weight:550;cursor:pointer;white-space:nowrap;
}
.btn:hover{border-color:var(--accent)}
.btn-primary{
  background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600;
}
.btn-primary:hover{filter:brightness(1.08)}
.btn-danger{background:var(--bad-bg);border-color:rgba(248,113,113,.35);color:var(--bad)}
.btn-full{width:100%;justify-content:center;padding:10px 14px;margin-top:14px;font-size:13.5px}
.topbar{
  display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;
  background:var(--surface);border:1px solid var(--border);border-radius:14px;
  padding:14px 18px;box-shadow:var(--shadow);
}
.meta-pills{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:6px}
.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pill{
  display:inline-flex;align-items:center;gap:5px;padding:2px 8px;border-radius:999px;
  font-size:11px;font-weight:600;border:1px solid var(--border);background:var(--surface2);
}
.ok{background:var(--ok-bg);color:var(--ok);border-color:transparent}
.bad{background:var(--bad-bg);color:var(--bad);border-color:transparent}
.warn{background:var(--warn-bg);color:var(--warn);border-color:transparent}
.info{background:var(--info-bg);color:var(--info);border-color:transparent}
.acc{background:var(--accent-soft);color:var(--accent);border-color:transparent}
.err-box{
  background:var(--bad-bg);color:var(--bad);border:1px solid rgba(248,113,113,.3);
  border-radius:9px;padding:9px 12px;margin:12px 0;font-size:12.5px;
}
.flash{
  margin-top:14px;padding:10px 14px;border-radius:10px;border:1px solid var(--border);
  display:flex;justify-content:space-between;align-items:center;font-size:12.5px;
}
.flash-ok{background:var(--ok-bg);color:var(--ok);border-color:rgba(52,211,153,.35)}
.flash-bad{background:var(--bad-bg);color:var(--bad);border-color:rgba(248,113,113,.35)}
.kpi-grid{
  display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:14px
}
.kpi{
  background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px 16px
}
.kpi-val{font-size:24px;font-weight:700;margin:4px 0;letter-spacing:-.02em}
.meter{height:5px;background:var(--surface2);border-radius:99px;overflow:hidden;margin-top:6px}
.meter>span{display:block;height:100%;background:var(--accent);border-radius:99px}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin-top:16px}
.tab{
  padding:6px 12px;border-radius:8px;border:1px solid var(--border);background:var(--surface);
  color:var(--muted);font-size:12px;font-weight:600;cursor:pointer;
}
.tab.active{background:var(--accent);border-color:var(--accent);color:#fff}
.panel{
  background:var(--surface);border:1px solid var(--border);border-radius:14px;
  padding:16px 18px;margin-top:14px;overflow-x:auto;
}
.panel-head{
  display:flex;justify-content:space-between;align-items:center;gap:10px;
  flex-wrap:wrap;margin-bottom:12px
}
.stack-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(265px,1fr));gap:12px}
.layer-card{
  background:var(--surface2);border:1px solid var(--border);border-radius:11px;padding:13px 14px
}
.layer-tag{font-size:10.5px;font-weight:700;text-transform:uppercase;color:var(--accent)}
.item-list{display:flex;flex-direction:column;gap:7px;margin-top:8px}
.item-row{
  display:flex;justify-content:space-between;align-items:flex-start;gap:8px;
  padding:6px 8px;border-radius:8px;background:var(--surface);border:1px solid var(--border)
}
.split-2{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:14px}
.form-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px;align-items:center}
.wf-card,.job-card{
  background:var(--surface2);border:1px solid var(--border);border-radius:11px;
  padding:12px 14px;margin-top:10px
}
.wf-card.fail-card,.job-card.fail-card{border-color:rgba(248,113,113,.45)}
.step-tree{
  margin-top:10px;padding-left:10px;border-left:2px solid var(--border);
  display:flex;flex-direction:column;gap:6px
}
.step-item{
  background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:7px 10px
}
.step-top{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
pre.term{
  background:var(--term);color:#d7e2f1;border-radius:8px;padding:10px 12px;margin:6px 0 0;
  max-height:240px;overflow:auto;white-space:pre-wrap;word-break:break-word;
  border:1px solid var(--border)
}
details summary{cursor:pointer;color:var(--muted);font-size:12px;font-weight:550;user-select:none}
details summary:hover{color:var(--text)}
.tool-grid{
  display:grid;grid-template-columns:repeat(auto-fill,minmax(255px,1fr));gap:8px;margin-top:10px
}
.tool-chip{
  background:var(--surface2);border:1px solid var(--border);border-radius:9px;padding:8px 10px
}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:8px;border-bottom:1px solid var(--border);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase}
tr.fail td{background:var(--bad-bg)}
.hide{display:none!important}
.inline-form{display:inline}
"""

_LANG_JS = """
(() => {
  const s = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', localStorage.getItem('dg_theme') || s);
  document.getElementById('lang-btn')?.addEventListener('click', (e) => {
    const nxt = e.currentTarget.getAttribute('data-next-lang') || 'zh';
    document.cookie = `dg_lang=${nxt}; path=/; max-age=31536000; SameSite=Lax`;
    const u = new URL(location.href);
    if (u.searchParams.has('lang')) {
      u.searchParams.set('lang', nxt);
      location.href = u.toString();
    } else {
      location.reload();
    }
  });
})();
"""

_DASHBOARD_JS = """
(() => {
  const root = document.documentElement;
  const isZh = (root.lang || '').startsWith('zh');
  const themeKey = 'dg_theme';
  const autoKey = 'dg_auto_refresh';
  const tabKey = 'dg_active_tab';
  const applyTheme = (t) => {
    root.setAttribute('data-theme', t);
    const btn = document.getElementById('theme-btn');
    if (btn) btn.textContent = isZh
      ? (t === 'light' ? '深色' : '浅色')
      : (t === 'light' ? 'Dark' : 'Light');
  };
  const sys = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  applyTheme(localStorage.getItem(themeKey) || sys);
  document.getElementById('theme-btn')?.addEventListener('click', () => {
    const nxt = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
    localStorage.setItem(themeKey, nxt);
    applyTheme(nxt);
  });

  const setTab = (tab) => {
    localStorage.setItem(tabKey, tab);
    document.querySelectorAll('[data-tab]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-tab') === tab);
    });
    document.querySelectorAll('[data-sec]').forEach((s) => {
      const show = tab === 'all' || s.getAttribute('data-sec') === tab;
      s.classList.toggle('hide', !show);
    });
  };
  document.querySelectorAll('[data-tab]').forEach((b) => {
    b.addEventListener('click', () => setTab(b.getAttribute('data-tab')));
  });
  const savedTab = localStorage.getItem(tabKey);
  if (savedTab && document.querySelector(`[data-tab="${savedTab}"]`)) setTab(savedTab);

  let timer = null;
  const autoBtn = document.getElementById('auto-btn');
  const syncAuto = (on) => {
    if (timer) { clearInterval(timer); timer = null; }
    if (autoBtn) {
      autoBtn.classList.toggle('btn-primary', on);
      autoBtn.textContent = isZh
        ? (on ? '5秒刷新: 开' : '5秒刷新: 关')
        : (on ? 'Auto 5s: ON' : 'Auto 5s: OFF');
    }
    if (on) timer = setInterval(() => location.reload(), 5000);
  };
  syncAuto(localStorage.getItem(autoKey) === '1');
  autoBtn?.addEventListener('click', () => {
    const nxt = localStorage.getItem(autoKey) !== '1';
    localStorage.setItem(autoKey, nxt ? '1' : '0');
    syncAuto(nxt);
  });

  const filterRows = () => {
    const q = (document.getElementById('audit-q')?.value || '').trim().toLowerCase();
    const cat = document.querySelector('[data-af].active')?.getAttribute('data-af') || 'all';
    document.querySelectorAll('tr[data-tool]').forEach((row) => {
      const tool = (row.getAttribute('data-tool') || '').toLowerCase();
      const ok = row.getAttribute('data-ok') === '1';
      const txt = row.textContent.toLowerCase();
      let matchCat = true;
      if (cat === 'fail') matchCat = !ok;
      else if (cat === 'orch') matchCat = /^(job|workflow|skill)\\./.test(tool);
      else if (cat === 'gui') matchCat = tool.startsWith('gui.');
      else if (cat === 'fs') matchCat = /^(fs|shell|device)\\./.test(tool);
      const matchQ = !q || txt.includes(q);
      row.classList.toggle('hide', !(matchCat && matchQ));
    });
  };
  document.getElementById('audit-q')?.addEventListener('input', filterRows);
  document.querySelectorAll('[data-af]').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('[data-af]').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      filterRows();
    });
  });

  document.querySelectorAll('[data-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const box = document.getElementById('wf-script');
      const mode = document.getElementById('wf-mode');
      if (box) box.value = btn.getAttribute('data-preset') || '';
      if (mode && btn.getAttribute('data-pmode')) mode.value = btn.getAttribute('data-pmode');
      const l = document.getElementById('launcher');
      if (l) l.open = true;
    });
  });

  document.querySelectorAll('[data-resume-job]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const inp = document.getElementById('job-resume-input');
      const l = document.getElementById('launcher');
      if (inp) inp.value = btn.getAttribute('data-resume-job') || '';
      if (l) { l.open = true; l.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
    });
  });

  document.getElementById('open-launcher')?.addEventListener('click', () => {
    const l = document.getElementById('launcher');
    if (l) { l.open = true; l.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
  });
})();
"""

_STRINGS: dict[str, tuple[str, str]] = {
    "pw_placeholder": ("请输入 Owner 密码", "Owner password"),
    "console_title": ("DeviceGateway - 控制台", "DeviceGateway - Console"),
    "uptime": ("运行", "uptime"),
    "disk": ("磁盘", "disk"),
    "free": ("可用", "free"),
    "theme_light": ("浅色", "Light"),
    "auto_off": ("5秒刷新: 关", "Auto 5s: OFF"),
    "launch_btn": ("+ 派发任务", "+ Launch"),
    "lock_btn": ("锁定退出", "Lock"),
    "kpi_surface": ("MCP 工具面与挂载", "MCP Surface & Mounts"),
    "kpi_tools_unit": ("个工具", "tools"),
    "kpi_native": ("原生", "native"),
    "kpi_mounted": ("挂载", "mounted"),
    "none_cfg": ("未配置", "none configured"),
    "kpi_wf": ("L4 可断点工作流", "L4 Resumable Workflows"),
    "kpi_jobs": ("L1–L3 Agent 作业", "L1–L3 Agent Jobs"),
    "kpi_audit": ("审计调用", "Audit"),
    "kpi_calls": ("次", "calls"),
    "kpi_ok": ("成功率", "success"),
    "kpi_fail": ("失败/拦截", "failed/denied"),
    "tab_all": ("全部视图", "All Panels"),
    "tab_stack": ("L1–L4 编排栈与工具", "L1–L4 Stack & Tools"),
    "tab_wf": ("工作流 (L4)", "Workflows (L4)"),
    "tab_jobs": ("作业与会话 (L1–L3)", "Jobs & Sessions (L1–L3)"),
    "tab_audit": ("审计时间线", "Audit Timeline"),
    "launcher_sum": (
        "Owner 任务派发台 — 手动发起 L4 工作流或 L1–L3 Agent 作业",
        "Owner Task Launcher — Dispatch L4 Workflow or L1–L3 Agent Job",
    ),
    "launcher_wf": ("执行 L4 AST 沙箱工作流", "Run L4 AST-Sandboxed Workflow"),
    "preset_schema": ("预设: Agent + JSON Schema", "Preset: Agent + JSON Schema"),
    "preset_par": ("预设: 并行 Shell 扇出", "Preset: Parallel Shell Fan-Out"),
    "preset_ast": ("预设: AST 沙箱拦截演示", "Preset: AST Sandbox Guard"),
    "wf_ph": (
        "编写支持 agent / parallel / pipeline / phase / shell / log 的 Python 异步脚本文体...",
        "Python async body using agent, parallel, pipeline, phase, shell, log...",
    ),
    "cwd_ph": ("可选 cwd（需在 roots 白名单内）", "Optional cwd inside roots"),
    "wait_s": ("等待(秒)", "wait(s)"),
    "run_wf": ("运行工作流", "Run Workflow"),
    "launcher_job": ("发起 L1–L3 Agent 作业", "Start L1–L3 Agent Job"),
    "def_mode": ("默认权限模式", "default mode"),
    "effort": ("推理 effort", "effort"),
    "effort_ph": ("可选 effort/variant", "Optional effort/variant"),
    "opt_model": (
        "可选 model（如 gpt-6-luna 或 provider/model#variant）",
        "Optional model (e.g. gpt-6-luna or provider/model#variant)",
    ),
    "builtin_shell": ("策略门控", "policy-gated"),
    "wt_label": ("worktree 隔离分支", "worktree"),
    "res_id_ph": ("可选 resume_job_id（续聊）", "Optional resume_job_id"),
    "opt_cwd": ("可选工作目录 cwd", "Optional cwd"),
    "prompt_ph": ("输入交给 codex / opencode / claude 或 Profile 的任务提示词...", "Prompt..."),
    "start_job": ("派发作业", "Dispatch Job"),
    "job_hint": (
        "后台独立进程组 + SQLite 状态机 + JSON 会话抽取",
        "Detached SQLite state machine + JSON session extraction",
    ),
    "stack_h": ("L1–L4 编排栈与能力总览", "L1–L4 Orchestration Stack & Capability Surface"),
    "l1_tag": ("L1 · 结构化 CLI 适配层", "L1 · Structured CLI Adapters"),
    "l2_tag": ("L2 · Profile 与 Skill 发现", "L2 · Profiles & Skills"),
    "l3_tag": ("L3 · 会话谱系与 Worktree 隔离", "L3 · Sessions & Worktrees"),
    "l4_tag": ("L4 · AST 沙箱与断点编排引擎", "L4 · AST Workflow Engine"),
    "no_prof": ("DG_HOME/agents/*.md 暂无 Profile", "No profiles in DG_HOME/agents/*.md"),
    "skills_sum": ("个已安装 SKILL.md 技能", "installed SKILL.md skills"),
    "no_wt": ("DG_HOME/worktrees/ 暂无活跃工作树", "No active worktrees in DG_HOME/worktrees/"),
    "no_saved_wf": (
        "暂无预置 .py（可直接通过 workflow.run 传入脚本执行）",
        "Ad-hoc inline scripts via workflow.run (no saved .py files)",
    ),
    "prims": ("原语", "Primitives"),
    "tools_drawer_prefix": ("查看全部", "Inspect full"),
    "tools_drawer_suffix": ("个 MCP 工具签名与只读/破坏性标注", "-tool MCP surface"),
    "wf_h": ("近期工作流", "Recent Workflows"),
    "empty_wf_t": ("暂无 L4 工作流运行记录。", "No L4 workflows recorded yet."),
    "empty_wf_d": (
        "点击上方“Owner 任务派发台”的一键预设，或让 Gemini 调用 workflow.run，"
        "即可在此查看多阶段步骤树、子作业关联与断点缓存命中。",
        "Use the Owner Task Launcher above (1-click presets) or call workflow.run "
        "from Gemini to inspect AST steps and checkpoint hits here.",
    ),
    "empty_wf_btn": ("一键运行预设工作流", "Launch Preset Workflow"),
    "jobs_h": ("近期作业", "Recent Jobs"),
    "no_jobs": ("暂无作业记录。", "No jobs recorded yet."),
    "cancel": ("取消", "Cancel"),
    "resume_wf": ("从断点续跑", "Resume Checkpoint"),
    "step_payload": ("步骤输出 / 详情", "step payload"),
    "res_err": ("终态结果 / 错误", "Result / Error"),
    "events": ("执行事件流", "Events"),
    "wf_script": ("工作流脚本源码", "Workflow Script"),
    "resume_job": ("基于此会话续聊", "Resume Session"),
    "prompt_out": ("提示词与输出日志", "Prompt & Output"),
    "audit_h": ("审计时间线", "Audit Timeline"),
    "prev": ("上一天", "Prev"),
    "next": ("下一天", "Next"),
    "today": ("今天", "Today"),
    "search_ph": ("按工具名、路径、规则、错误信息检索...", "Filter by tool, path, rule, error..."),
    "af_all": ("全部", "All"),
    "af_fail": ("仅失败/拦截", "Failed / Denied"),
    "af_orch": ("编排 (job/workflow/skill)", "Orchestration"),
    "af_gui": ("GUI 挂载", "GUI Mount"),
    "af_fs": ("文件与 Shell", "FS & Shell"),
    "th_time": ("时间", "Time"),
    "th_tool": ("工具", "Tool"),
    "th_ok": ("结果", "OK"),
    "th_dur": ("耗时", "Duration"),
    "th_args": ("参数摘要", "Args"),
    "th_err": ("策略 / 错误", "Policy / Error"),
    "no_audit": ("当日暂无 MCP 工具审计记录。", "No audit calls for this day."),
    "ro": ("只读", "read-only"),
    "rw": ("可写/敏感", "destructive"),
    "native_json": ("原生 JSON 流", "native JSON"),
    "tmpl": ("模板", "template"),
    "steps_lbl": ("步", "steps"),
    "cache_hit": ("缓存命中", "cache hit"),
    "resumed_from": ("续聊自", "resumed from"),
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


def _fmt_iso_time(raw: object) -> str:
    s = str(raw or "")
    with contextlib.suppress(ValueError):
        return datetime.fromisoformat(s).astimezone().strftime("%H:%M:%S")
    return s[11:19] or "-"


def _fmt_dur(start: float | None, end: float | None) -> str:
    if not start or not end or float(end) < float(start):
        return "-"
    sec = float(end) - float(start)
    return f"{sec * 1000:.0f}ms" if sec < 1 else f"{sec:.1f}s"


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
    return f"<button type='button' id='lang-btn' class='btn' data-next-lang='{nxt}'>{lbl}</button>"


def render_login_card(
    title: str,
    intro: str,
    *,
    button: str,
    hidden: str = "",
    error: str | None = None,
    badge: str = "",
    lang: str = "zh",
) -> str:
    """Render the localized Owner password gate for /approve and /audit."""
    err = f'<div class="err-box">{_esc(error)}</div>' if error else ""
    html_lang = "en" if lang == "en" else "zh-CN"
    badge_html = _pill(badge, "acc") if badge else ""
    return (
        f"<!doctype html><html lang='{html_lang}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_esc(title)}</title><style>{_DASHBOARD_CSS}</style></head>"
        "<body><div class='card-wrap'><div class='auth-card'>"
        f"<div class='brand-row'><div class='brand'><span class='dot pulse'></span>"
        f"{_esc(title)}</div><div class='actions'>{badge_html}{_lang_btn(lang)}</div></div>"
        f"<p class='muted'>{intro}</p>{err}"
        f"<form method='post' action=''>{hidden}"
        f"<input type='password' name='password' placeholder='{_esc(t(lang, 'pw_placeholder'))}' "
        "autofocus>"
        f"<button type='submit' class='btn btn-primary btn-full'>{_esc(button)}</button>"
        f"</form></div></div><script>{_LANG_JS}</script></body></html>"
    )


def _render_launcher(snapshot: dict[str, Any], day: str, lang: str) -> str:
    adapters = snapshot["adapters"]
    profiles = snapshot["profiles"]
    installed = [a["name"] for a in adapters if a["installed"]]
    default_target = (
        installed[0] if installed else (adapters[0]["name"] if adapters else "opencode")
    )

    preset_schema = (
        "async def inspect():\n"
        "    return await agent(\n"
        '        \'Return ONLY valid JSON: {"ok": true, "layer": "L4"}\',\n'
        f'        target="{default_target}",\n'
        '        mode="read_only",\n'
        '        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, '
        '"required": ["ok"]},\n'
        "    )\n\n"
        'res = await phase("inspect", inspect)\n'
        'log("schema validated", res)\n'
        "return res"
    )
    preset_parallel = (
        'items = ["alpha", "beta"]\n'
        "out = await phase(\n"
        '    "fan_out",\n'
        '    lambda: parallel(items, lambda x: shell(f"echo step-{x}"), concurrency=2),\n'
        ")\n"
        'log("parallel complete", len(out))\n'
        "return out"
    )
    preset_ast_deny = "import os\nreturn os.getcwd()"

    target_opts = "".join(
        f"<option value='{_esc(a['name'])}'>{_esc(a['name'])}</option>" for a in adapters
    )
    prof_opts = "".join(
        f"<option value='{_esc(p['name'])}'>profile:{_esc(p['name'])} "
        f"({_esc(p['agent'])})</option>"
        for p in profiles
    )
    effort_opts = "".join(
        f"<option value='{_esc(e)}'>" for e in snapshot.get("efforts") or []
    )
    effort_input = (
        "<input type='text' name='effort' list='effort-list' "
        f"placeholder='{_esc(t(lang, 'effort_ph'))}' style='width:155px'>"
        f"<datalist id='effort-list'>{effort_opts}</datalist>"
    )

    return (
        "<details id='launcher' class='panel'>"
        f"<summary>{_esc(t(lang, 'launcher_sum'))}</summary>"
        "<div class='split-2' style='margin-top:12px'>"
        f"<div><h3>{_esc(t(lang, 'launcher_wf'))}</h3>"
        "<div class='form-row'>"
        f"<button type='button' class='btn' data-pmode='read_only' "
        f"data-preset='{_esc(preset_schema)}'>{_esc(t(lang, 'preset_schema'))}</button>"
        f"<button type='button' class='btn' data-pmode='workspace_write' "
        f"data-preset='{_esc(preset_parallel)}'>{_esc(t(lang, 'preset_par'))}</button>"
        f"<button type='button' class='btn' data-pmode='read_only' "
        f"data-preset='{_esc(preset_ast_deny)}'>{_esc(t(lang, 'preset_ast'))}</button>"
        "</div><form method='post' action=''>"
        "<input type='hidden' name='action' value='run_workflow'>"
        f"<input type='hidden' name='day' value='{_esc(day)}'>"
        "<div style='margin-top:8px'>"
        f"<textarea id='wf-script' name='script' placeholder='{_esc(t(lang, 'wf_ph'))}'>"
        f"{_esc(preset_schema)}</textarea></div>"
        "<div class='form-row'>"
        "<select id='wf-mode' name='mode'><option value='read_only'>read_only</option>"
        "<option value='workspace_write'>workspace_write</option></select>"
        f"<input type='text' name='cwd' placeholder='{_esc(t(lang, 'cwd_ph'))}' style='flex:1'>"
        "<input type='number' name='wait_seconds' value='2' min='0' max='20' style='width:72px'>"
        f"<span class='muted sm'>{_esc(t(lang, 'wait_s'))}</span>"
        f"<button type='submit' class='btn btn-primary'>{_esc(t(lang, 'run_wf'))}</button>"
        "</div></form></div>"
        f"<div><h3>{_esc(t(lang, 'launcher_job'))}</h3>"
        "<form method='post' action=''>"
        "<input type='hidden' name='action' value='start_job'>"
        f"<input type='hidden' name='day' value='{_esc(day)}'>"
        "<div class='form-row'>"
        f"<select name='agent'>{target_opts}{prof_opts}</select>"
        f"<select name='mode'><option value=''>{_esc(t(lang, 'def_mode'))}</option>"
        "<option value='read_only'>read_only</option>"
        "<option value='workspace_write'>workspace_write</option></select>"
        + effort_input
        + "<label class='sm' style='display:flex;align-items:center;gap:4px'>"
        f"<input type='checkbox' name='worktree' value='1'> {_esc(t(lang, 'wt_label'))}"
        "</label></div><div class='form-row'>"
        f"<input type='text' name='model' placeholder='{_esc(t(lang, 'opt_model'))}' "
        "style='flex:1'>"
        "</div><div class='form-row'>"
        "<input id='job-resume-input' type='text' name='resume_job_id' "
        f"placeholder='{_esc(t(lang, 'res_id_ph'))}' style='flex:1'>"
        f"<input type='text' name='cwd' placeholder='{_esc(t(lang, 'opt_cwd'))}' style='flex:1'>"
        "</div><div style='margin-top:8px'><textarea name='prompt' style='min-height:86px' "
        f"placeholder='{_esc(t(lang, 'prompt_ph'))}'></textarea></div>"
        f"<div class='form-row'><button type='submit' class='btn btn-primary'>"
        f"{_esc(t(lang, 'start_job'))}</button>"
        f"<span class='muted sm'>{_esc(t(lang, 'job_hint'))}</span>"
        "</div></form></div></div></details>"
    )


def _adapter_kind_pill(a: dict[str, Any], lang: str) -> str:
    if a.get("native"):
        return _pill(t(lang, "native_json"), "info")
    if a.get("builtin"):
        return _pill(t(lang, "builtin_shell"), "ok")
    return _pill(t(lang, "tmpl"), "")


def _render_stack_section(snapshot: dict[str, Any], lang: str) -> str:
    adapters_html = "".join(
        "<div class='item-row'><div>"
        f"<code>{_esc(a['name'])}</code> {_adapter_kind_pill(a, lang)}"
        f"<div class='muted sm'>bin: <code>{_esc(a['binary'])}</code>"
        f"{' · session_id · schema' if a['native'] else ''}</div></div>"
        f"{_state_pill('READY' if a['installed'] else 'MISSING', lang)}</div>"
        for a in snapshot["adapters"]
    )

    profiles = snapshot["profiles"]
    skills = snapshot["skills"]
    prof_html = "".join(
        "<div class='item-row'><div>"
        f"<code>{_esc(p['name'])}</code> -> <code>{_esc(p['agent'])}</code> "
        f"<div class='muted sm'>{_esc(p['description'] or p['source'])}</div></div>"
        f"{_pill(p['mode'] or 'default', 'acc')}"
        f"{_pill('model:' + p['model'], 'info') if p.get('model') else ''}"
        f"{_pill('effort:' + p['effort'], 'info') if p.get('effort') else ''}"
        f"{_pill('args:' + ' '.join(p['args']), '') if p.get('args') else ''}</div>"
        for p in profiles
    ) or f"<div class='muted sm'>{_esc(t(lang, 'no_prof'))}</div>"

    skill_chips = "".join(
        f"<div class='tool-chip'><code>{_esc(s['name'])}</code>"
        f"<div class='muted sm'>{_esc(s['description'][:95])}</div></div>"
        for s in skills
    )

    wt_list = snapshot["worktrees"]
    wt_html = "".join(
        f"<div class='item-row'><code>{_esc(w['name'])}</code>"
        f"{_pill(w['branch'], 'info')}</div>"
        for w in wt_list
    ) or f"<div class='muted sm'>{_esc(t(lang, 'no_wt'))}</div>"

    saved_wfs = snapshot["saved_workflows"]
    wf_files_html = "".join(
        f"<div class='item-row'><code>{_esc(name)}</code>{_pill('workflow .py', 'acc')}</div>"
        for name in saved_wfs
    ) or f"<div class='muted sm'>{_esc(t(lang, 'no_saved_wf'))}</div>"

    tools = snapshot["tools"]
    tool_cards = "".join(
        "<div class='tool-chip'>"
        "<div style='display:flex;justify-content:space-between;gap:6px'>"
        f"<code>{_esc(t_item['name'])}</code>"
        f"{_pill(t(lang, 'ro'), 'ok') if t_item['read_only'] else _pill(t(lang, 'rw'), 'warn')}"
        f"</div><div class='muted sm' style='margin-top:4px'>{_esc(t_item['title'])}</div></div>"
        for t_item in tools
    )

    drawer_sum = f"{t(lang, 'tools_drawer_prefix')} {len(tools)} {t(lang, 'tools_drawer_suffix')}"
    return (
        "<div class='panel' data-sec='stack'>"
        f"<div class='panel-head'><h2>{_esc(t(lang, 'stack_h'))}</h2>"
        f"<span class='muted sm'>{len(tools)} MCP {t(lang, 'kpi_tools_unit')} · maxConcurrent="
        f"{int(snapshot['jobs_max'])}</span></div>"
        "<div class='stack-grid'>"
        f"<div class='layer-card'><div class='layer-tag'>{_esc(t(lang, 'l1_tag'))}</div>"
        f"<div class='item-list'>{adapters_html}</div></div>"
        f"<div class='layer-card'><div class='layer-tag'>{_esc(t(lang, 'l2_tag'))}</div>"
        f"<div class='item-list'>{prof_html}</div>"
        f"<details style='margin-top:8px'><summary>{len(skills)} {_esc(t(lang, 'skills_sum'))}"
        f"</summary><div class='tool-grid'>{skill_chips}</div></details></div>"
        f"<div class='layer-card'><div class='layer-tag'>{_esc(t(lang, 'l3_tag'))}</div>"
        "<div class='meta-pills'>"
        f"{_pill('resume_job_id', 'acc')}{_pill('request_id dedup', 'info')}"
        f"{_pill('job.wait <=45s', 'ok')}{_pill('output_schema', 'warn')}</div>"
        f"<div class='item-list'>{wt_html}</div></div>"
        f"<div class='layer-card'><div class='layer-tag'>{_esc(t(lang, 'l4_tag'))}</div>"
        "<div class='meta-pills'>"
        f"{_pill('AST (<=64)', 'acc')}{_pill('SQLite resume_id', 'ok')}"
        f"{_pill('1-shot repair', 'info')}</div>"
        f"<div class='muted sm' style='margin-top:6px'>{_esc(t(lang, 'prims'))}: "
        "<code>agent · parallel · pipeline · phase · shell · log</code></div>"
        f"<div class='item-list'>{wf_files_html}</div></div></div>"
        f"<details style='margin-top:12px'><summary>{_esc(drawer_sum)}</summary>"
        f"<div class='tool-grid'>{tool_cards}</div></details></div>"
    )


def _render_workflows_section(workflows: list[dict[str, Any]], day: str, lang: str) -> str:
    cards: list[str] = []
    for w in workflows:
        events = w.get("events") or []
        steps = w.get("steps") or []
        cache_hits = {e.get("message", "") for e in events if e.get("kind") == "cache_hit"}
        done_steps = sum(
            1 for s in steps if s["status"] == "completed" and s["kind"] != "workspace"
        )
        total_steps = sum(1 for s in steps if s["kind"] != "workspace")
        fail_cls = " fail-card" if w["state"] in ("failed", "cancelled") else ""

        ctrl = ""
        if w["state"] == "running":
            ctrl = (
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='cancel_workflow'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"<input type='hidden' name='workflow_id' value='{_esc(w['id'])}'>"
                f"<button type='submit' class='btn btn-danger'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
        elif w["state"] in ("failed", "cancelled"):
            ctrl = (
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='resume_workflow'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"<input type='hidden' name='workflow_id' value='{_esc(w['id'])}'>"
                f"<button type='submit' class='btn btn-primary'>{_esc(t(lang, 'resume_wf'))}"
                "</button></form>"
            )

        step_nodes: list[str] = []
        for st in steps:
            label, depth = _step_label(str(st["step_key"]))
            hit = (
                _pill(t(lang, "cache_hit").upper(), "acc")
                if st["step_key"] in cache_hits
                else ""
            )
            j_link = (
                f"<a href='#job-{_esc(st['job_id'])}'><code>#{_esc(st['job_id'])}</code></a>"
                if st.get("job_id")
                else ""
            )
            detail_txt = st.get("error") or st.get("output_json") or ""
            detail_box = (
                f"<details style='margin-top:4px'><summary>{_esc(t(lang, 'step_payload'))}"
                f"</summary><pre class='term'>{_esc(detail_txt[:1800])}</pre></details>"
                if detail_txt
                else ""
            )
            step_nodes.append(
                f"<div class='step-item' style='margin-left:{depth * 14}px'>"
                "<div class='step-top'><div>"
                f"{_pill(str(st['kind']), 'info')} <code>{_esc(label)}</code> {hit} {j_link}"
                f"</div><div>{_state_pill(str(st['status']), lang)}</div></div>"
                f"{detail_box}</div>"
            )

        ev_lines = "\n".join(
            f"[{e.get('seq')}] {e.get('kind')}: {e.get('message')}" for e in events
        )
        out_txt = w.get("error") or w.get("result_json") or ""
        step_pill = _pill(f"{done_steps}/{total_steps} {t(lang, 'steps_lbl')}", "")
        hit_pill = (
            _pill(f"{len(cache_hits)} {t(lang, 'cache_hit')}", "acc") if cache_hits else ""
        )
        cards.append(
            f"<div class='wf-card{fail_cls}' id='wf-{_esc(w['id'])}'>"
            "<div class='panel-head' style='margin-bottom:6px'><div>"
            f"<code>{_esc(w['id'])}</code> "
            f"{'<strong>' + _esc(w['name']) + '</strong> ' if w.get('name') else ''}"
            f"{_state_pill(str(w['state']), lang)} {_pill(str(w['mode']), 'info')} "
            f"{step_pill} {hit_pill}"
            "</div><div class='actions'>"
            f"<span class='muted sm'>{_fmt_ts(w.get('created_at'))} · "
            f"{_fmt_dur(w.get('created_at'), w.get('finished_at'))}</span>{ctrl}</div></div>"
            + (f"<div class='step-tree'>{''.join(step_nodes)}</div>" if step_nodes else "")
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
                f"</summary><pre class='term'>{_esc(w.get('script', ''))}</pre></details>"
            )
            + "</div>"
        )

    body = "".join(cards) or (
        "<div class='layer-card' style='margin-top:4px'>"
        "<div style='display:flex;justify-content:space-between;align-items:center;gap:12px'>"
        f"<div><strong>{_esc(t(lang, 'empty_wf_t'))}</strong>"
        f"<div class='muted sm'>{_esc(t(lang, 'empty_wf_d'))}</div></div>"
        "<button type='button' class='btn btn-primary' onclick="
        "\"const l=document.getElementById('launcher');if(l){l.open=true;}\">"
        f"{_esc(t(lang, 'empty_wf_btn'))}</button></div></div>"
    )
    return f"<div class='panel' data-sec='workflows'><h2>{_esc(t(lang, 'wf_h'))}</h2>{body}</div>"


def _err_line(j: dict[str, Any]) -> str:
    """Failed-job error box: `error`, then `hint` underneath when present."""
    failed = j.get("state") == "failed"
    if not j.get("error") and not (failed and j.get("hint")):
        return ""
    inner = _esc(j["error"]) if j.get("error") else ""
    if failed and j.get("hint"):
        inner += f"<div class='sm'>{_esc(j['hint'])}</div>"
    return f"<div class='err-box'>{inner}</div>"


def _render_jobs_section(jobs: list[dict[str, Any]], day: str, lang: str) -> str:
    cards: list[str] = []
    for j in jobs:
        fail_cls = " fail-card" if j["state"] in ("failed", "cancelled") else ""
        lineage: list[str] = []
        if j.get("profile"):
            lineage.append(_pill(f"profile:{j['profile']}", "acc"))
        if j.get("skill"):
            lineage.append(_pill(f"skill:{j['skill']}", "info"))
        if j.get("parent_job_id"):
            pid = _esc(j["parent_job_id"])
            lineage.append(
                f"<a href='#job-{pid}' class='pill acc'>"
                f"{_esc(t(lang, 'resumed_from'))} #{pid}</a>"
            )
        if j.get("session_id"):
            lineage.append(_pill(f"sid:{j['session_id']}", "ok"))
        if j.get("branch"):
            lineage.append(_pill(f"branch:{j['branch']}", "info"))
        if j.get("request_id"):
            lineage.append(_pill(f"req:{j['request_id']}", ""))
        if j.get("output_schema"):
            lineage.append(_pill("output_schema", "warn"))
        if j.get("model"):
            lineage.append(_pill(f"model:{j['model']}", "info"))
        if j.get("effort"):
            lineage.append(_pill(f"effort:{j['effort']}", "acc"))

        btns: list[str] = []
        if j["state"] in ("running", "queued"):
            btns.append(
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='cancel_job'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"<input type='hidden' name='job_id' value='{_esc(j['id'])}'>"
                f"<button type='submit' class='btn btn-danger'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
        if j.get("session_id"):
            btns.append(
                f"<button type='button' class='btn' data-resume-job='{_esc(j['id'])}'>"
                f"{_esc(t(lang, 'resume_job'))}</button>"
            )

        out_preview = str(j.get("result") or j.get("log_tail") or "")
        err_kind = (
            _pill(str(j["error_kind"]), "bad")
            if j.get("state") == "failed" and j.get("error_kind")
            else ""
        )
        err_line = _err_line(j)
        cards.append(
            f"<div class='job-card{fail_cls}' id='job-{_esc(j['id'])}'>"
            "<div class='panel-head' style='margin-bottom:4px'><div>"
            f"<code>{_esc(j['id'])}</code> · <strong>{_esc(j['agent'])}</strong> "
            f"{_state_pill(str(j['state']), lang)} {err_kind} "
            f"{_pill(str(j.get('mode') or 'workspace_write'), 'info')} "
            f"{_pill('exit ' + str(j['exit_code']), '') if j.get('exit_code') is not None else ''}"
            "</div><div class='actions'>"
            f"<span class='muted sm'>{_fmt_ts(j.get('created_at'))} · "
            f"{_fmt_dur(j.get('started_at') or j.get('created_at'), j.get('finished_at'))}</span>"
            f"{''.join(btns)}</div></div>"
            + (f"<div class='meta-pills'>{''.join(lineage)}</div>" if lineage else "")
            + err_line
            + f"<details style='margin-top:8px'><summary>{_esc(t(lang, 'prompt_out'))}</summary>"
            + f"<pre class='term'># Prompt\n{_esc(j.get('prompt', ''))}</pre>"
            + (
                f"<pre class='term'># Output / Log\n{_esc(out_preview)}</pre>"
                if out_preview
                else ""
            )
            + "</details></div>"
        )
    body = "".join(cards) or f"<div class='muted sm'>{_esc(t(lang, 'no_jobs'))}</div>"
    return f"<div class='panel' data-sec='jobs'><h2>{_esc(t(lang, 'jobs_h'))}</h2>{body}</div>"


def _render_audit_section(
    entries: list[dict[str, Any]], day: str, available_days: list[str], lang: str
) -> str:
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    tz_lbl = _local_tz_label()
    prev_day, next_day = _adjacent_day(day, -1), _adjacent_day(day, 1)
    day_opts = "".join(
        f"<option value='{_esc(d)}'{' selected' if d == day else ''}>{_esc(d)}</option>"
        for d in (available_days if day in available_days else [day, *available_days])
    )

    rows: list[str] = []
    for e in entries:
        ok_flag = e.get("ok") is True
        tool = str(e.get("tool", ""))
        rule = f"<div>{_pill('rule: ' + str(e['rule']), 'bad')}</div>" if e.get("rule") else ""
        err = (
            f"<div class='sm' style='color:var(--bad)'>{_esc(e['error'])}</div>"
            if e.get("error")
            else ""
        )
        args_s = json.dumps(e.get("args", {}), ensure_ascii=False)[:180]
        rows.append(
            f"<tr class='{'' if ok_flag else 'fail'}' "
            f"data-tool='{_esc(tool)}' data-ok='{'1' if ok_flag else '0'}'>"
            f"<td><code>{_esc(_fmt_iso_time(e.get('ts')))}</code></td>"
            f"<td><code>{_esc(tool)}</code></td>"
            f"<td>{_state_pill(str(ok_flag), lang)}</td>"
            f"<td>{_esc(e.get('duration_ms', '-'))} ms</td>"
            f"<td><code>{_esc(args_s)}</code></td>"
            f"<td>{rule}{err}</td></tr>"
        )
    empty_audit = f"<tr><td colspan='6' class='muted'>{_esc(t(lang, 'no_audit'))}</td></tr>"
    tbody = "".join(rows) or empty_audit

    return (
        "<div class='panel' data-sec='audit'>"
        "<div class='panel-head'>"
        f"<h2>{_esc(t(lang, 'audit_h'))} ({_esc(day)} {_esc(tz_lbl)})</h2>"
        "<div class='actions'>"
        f"<a class='btn' href='?day={_esc(prev_day)}'>&larr; {_esc(t(lang, 'prev'))}</a>"
        "<form method='get' action='' class='inline-form actions'>"
        f"<input type='date' name='day' value='{_esc(day)}' onchange='this.form.submit()'>"
        f"<select onchange='if(this.value)location.search=\"?day=\"+this.value'>{day_opts}</select>"
        "</form>"
        f"<a class='btn' href='?day={_esc(next_day)}'>{_esc(t(lang, 'next'))} &rarr;</a>"
        f"<a class='btn' href='?day={_esc(today)}'>{_esc(t(lang, 'today'))}</a>"
        "</div></div>"
        "<div class='form-row' style='margin-bottom:10px'>"
        f"<input id='audit-q' type='text' placeholder='{_esc(t(lang, 'search_ph'))}' "
        "style='min-width:240px;flex:1'>"
        f"<button type='button' class='tab active' data-af='all'>{_esc(t(lang, 'af_all'))}</button>"
        f"<button type='button' class='tab' data-af='fail'>{_esc(t(lang, 'af_fail'))}</button>"
        f"<button type='button' class='tab' data-af='orch'>{_esc(t(lang, 'af_orch'))}</button>"
        f"<button type='button' class='tab' data-af='gui'>{_esc(t(lang, 'af_gui'))}</button>"
        f"<button type='button' class='tab' data-af='fs'>{_esc(t(lang, 'af_fs'))}</button>"
        "</div><table><thead><tr>"
        f"<th>{_esc(t(lang, 'th_time'))}</th><th>{_esc(t(lang, 'th_tool'))}</th>"
        f"<th>{_esc(t(lang, 'th_ok'))}</th><th>{_esc(t(lang, 'th_dur'))}</th>"
        f"<th>{_esc(t(lang, 'th_args'))}</th><th>{_esc(t(lang, 'th_err'))}</th>"
        f"</tr></thead><tbody>{tbody}</tbody></table></div>"
    )


def render_audit_dashboard(
    snapshot: dict[str, Any],
    *,
    day: str,
    show_logout: bool,
    flash_ok: str = "",
    flash_err: str = "",
    lang: str = "zh",
) -> str:
    """Render the localized DeviceGateway L1-L4 orchestration & audit console."""
    dev = snapshot["device"]
    os_info = dev["os"]
    disk = dev["disk"]
    mounts = snapshot["mounts"]
    workflows = snapshot["workflows"]
    jobs = snapshot["jobs"]
    entries = snapshot["audit_entries"]
    tools = snapshot["tools"]
    wf_counts = snapshot["workflow_counts"]
    job_counts = snapshot["job_counts"]

    native_n = sum(1 for item in tools if item["native"])
    mount_n = len(tools) - native_n
    mount_pills = " ".join(
        f"{_state_pill(m['status'], lang)} <code>{_esc(m['name'])}</code> ({int(m['toolCount'])})"
        for m in mounts
    ) or f"<span class='muted sm'>{_esc(t(lang, 'none_cfg'))}</span>"

    denied_n = sum(1 for e in entries if e.get("ok") is not True)
    ok_rate = round((len(entries) - denied_n) / len(entries) * 100) if entries else 100
    free_gb = round(disk["freeBytes"] / (1024**3), 1)

    flash_html = ""
    if flash_ok:
        flash_html += f"<div class='flash flash-ok'>{_esc(flash_ok)}</div>"
    if flash_err:
        flash_html += f"<div class='flash flash-bad'>{_esc(flash_err)}</div>"

    logout_btn = (
        "<form method='post' action='' class='inline-form'>"
        "<input type='hidden' name='action' value='logout'>"
        f"<button type='submit' class='btn'>{_esc(t(lang, 'lock_btn'))}</button></form>"
        if show_logout
        else ""
    )

    run_lbl = "运行" if lang != "en" else "running"
    done_lbl = "完成" if lang != "en" else "done"
    fail_lbl = "失败" if lang != "en" else "failed"
    queue_lbl = "排队" if lang != "en" else "queued"
    ok_pill_lbl = f"{ok_rate}% {t(lang, 'kpi_ok')}"
    bad_pill_lbl = f"{denied_n} {t(lang, 'kpi_fail')}"

    wf_run_s = f"{wf_counts.get('running', 0)} {run_lbl}"
    wf_done_s = f"{wf_counts.get('completed', 0)} {done_lbl}"
    wf_fail_s = f"{wf_counts.get('failed', 0)} {fail_lbl}"
    job_run_s = f"{job_counts.get('running', 0)} {run_lbl}"
    job_q_s = f"{job_counts.get('queued', 0)} {queue_lbl}"
    wt_s = f"{len(snapshot['worktrees'])} worktree"

    kpis = (
        "<div class='kpi-grid'>"
        f"<div class='kpi'><div class='muted sm'>{_esc(t(lang, 'kpi_surface'))}</div>"
        f"<div class='kpi-val'>{len(tools)} {_esc(t(lang, 'kpi_tools_unit'))}</div>"
        f"<div class='sm muted'>{native_n} {_esc(t(lang, 'kpi_native'))} + "
        f"{mount_n} {_esc(t(lang, 'kpi_mounted'))}</div>"
        f"<div class='meta-pills'>{mount_pills}</div></div>"
        f"<div class='kpi'><div class='muted sm'>{_esc(t(lang, 'kpi_wf'))}</div>"
        f"<div class='kpi-val'>{sum(wf_counts.values())}</div>"
        "<div class='meta-pills'>"
        f"{_pill(wf_run_s, 'warn')}{_pill(wf_done_s, 'ok')}{_pill(wf_fail_s, 'bad')}"
        "</div></div>"
        f"<div class='kpi'><div class='muted sm'>{_esc(t(lang, 'kpi_jobs'))}</div>"
        f"<div class='kpi-val'>{sum(job_counts.values())}</div>"
        "<div class='meta-pills'>"
        f"{_pill(job_run_s, 'warn')}{_pill(job_q_s, 'info')}{_pill(wt_s, 'acc')}"
        "</div></div>"
        f"<div class='kpi'><div class='muted sm'>{_esc(t(lang, 'kpi_audit'))} "
        f"({_esc(day)} {_esc(_local_tz_label())})</div>"
        f"<div class='kpi-val'>{len(entries)} {_esc(t(lang, 'kpi_calls'))}</div>"
        "<div class='meta-pills'>"
        f"{_pill(ok_pill_lbl, 'ok')}"
        f"{_pill(bad_pill_lbl, 'bad' if denied_n else '')}"
        "</div></div></div>"
    )

    tabs = (
        "<div class='tabs'>"
        "<button type='button' class='tab active' data-tab='all'>"
        f"{_esc(t(lang, 'tab_all'))}</button>"
        f"<button type='button' class='tab' data-tab='stack'>{_esc(t(lang, 'tab_stack'))}</button>"
        f"<button type='button' class='tab' data-tab='workflows'>{_esc(t(lang, 'tab_wf'))}</button>"
        f"<button type='button' class='tab' data-tab='jobs'>{_esc(t(lang, 'tab_jobs'))}</button>"
        f"<button type='button' class='tab' data-tab='audit'>{_esc(t(lang, 'tab_audit'))}</button>"
        "</div>"
    )

    os_lbl = f"{os_info['platform']} {os_info['productVersion']} ({os_info['arch']})"
    disk_lbl = f"{t(lang, 'disk')} {disk['usedPercent']}% ({free_gb} GB {t(lang, 'free')})"
    up_lbl = f"{t(lang, 'uptime')} {_fmt_uptime(int(dev['uptimeSeconds']), lang)}"
    html_lang = "en" if lang == "en" else "zh-CN"
    raw_label = snapshot.get("device_label")
    dev_label = (
        str(raw_label).strip()
        if raw_label is not None
        else ("" if dev["deviceName"] == "device-gateway" else str(dev["deviceName"]))
    )
    page_title = (
        f"{_esc(t(lang, 'console_title'))} ({_esc(dev_label)})"
        if dev_label
        else _esc(t(lang, "console_title"))
    )
    brand_h1 = f"DeviceGateway — {_esc(dev_label)}" if dev_label else "DeviceGateway"

    return (
        f"<!doctype html><html lang='{html_lang}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{page_title}</title>"
        f"<style>{_DASHBOARD_CSS}</style></head><body><div class='wrap'>"
        "<div class='topbar'><div>"
        "<div class='brand'><span class='dot pulse'></span>"
        f"<h1>{brand_h1}</h1>"
        f"{_pill('v' + str(snapshot['version']), 'acc')}</div>"
        "<div class='meta-pills'>"
        f"{_pill(os_lbl, '')}{_pill(up_lbl, '')}{_pill(disk_lbl, '')}"
        "</div><div class='meter' style='max-width:220px'>"
        f"<span style='width:{min(100, float(disk['usedPercent']))}%'></span></div></div>"
        "<div class='actions'>"
        f"{_lang_btn(lang)}"
        f"<button type='button' id='theme-btn' class='btn'>{_esc(t(lang, 'theme_light'))}</button>"
        f"<button type='button' id='auto-btn' class='btn'>{_esc(t(lang, 'auto_off'))}</button>"
        f"<button type='button' id='open-launcher' class='btn btn-primary'>"
        f"{_esc(t(lang, 'launch_btn'))}</button>"
        f"{logout_btn}</div></div>"
        f"{flash_html}{kpis}{tabs}"
        f"{_render_launcher(snapshot, day, lang)}"
        f"{_render_stack_section(snapshot, lang)}"
        f"{_render_workflows_section(workflows, day, lang)}"
        f"{_render_jobs_section(jobs, day, lang)}"
        f"{_render_audit_section(entries, day, snapshot['available_days'], lang)}"
        f"</div><script>{_DASHBOARD_JS}</script></body></html>"
    )
