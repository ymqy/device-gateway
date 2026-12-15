"""Server-rendered HTML UI for Owner approval and L1-L4 orchestration & audit console."""

from __future__ import annotations

import contextlib
import time
from datetime import datetime, timedelta
from html import escape
from typing import Any

from .audit_format import (
    build_capability_domains,
    build_sessions,
    clean_prompt_preview,
    format_audit_entry,
    format_duration_ms,
    summarize_audit_day,
)

_DASHBOARD_CSS = """
:root{
  --bg:#0a0b0e;--surface:#101216;--surface2:#161920;--hover:#1c202a;
  --border:rgba(255,255,255,.075);--border2:rgba(255,255,255,.14);
  --text:#f3f4f6;--text2:#b4bcc9;--muted:#6e7787;
  --accent:#3b82f6;--accent-soft:rgba(59,130,246,.14);
  --ok:#22c55e;--ok-bg:rgba(34,197,94,.12);
  --warn:#f59e0b;--warn-bg:rgba(245,158,11,.13);
  --bad:#ef4444;--bad-bg:rgba(239,68,68,.12);
  --info:#38bdf8;--info-bg:rgba(56,189,248,.12);
  --cat-gui:#a78bfa;--cat-fs:#2dd4bf;--cat-shell:#f59e0b;
  --cat-orch:#60a5fa;--cat-dev:#34d399;
  --term:#0c0e12;--mono:"SF Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
}
:root[data-theme="light"]{
  --bg:#ffffff;--surface:#ffffff;--surface2:#f7f8fa;--hover:#f0f2f5;
  --border:rgba(15,23,42,.08);--border2:rgba(15,23,42,.16);
  --text:#111827;--text2:#4b5563;--muted:#8a94a6;
  --accent:#2563eb;--accent-soft:rgba(37,99,235,.09);
  --ok:#16a34a;--ok-bg:rgba(22,163,74,.1);
  --warn:#d97706;--warn-bg:rgba(217,119,6,.11);
  --bad:#dc2626;--bad-bg:rgba(220,38,38,.09);
  --info:#0284c7;--info-bg:rgba(2,132,199,.1);
  --cat-gui:#7c3aed;--cat-fs:#0d9488;--cat-shell:#d97706;
  --cat-orch:#2563eb;--cat-dev:#16a34a;
  --term:#181b22;
}
*{box-sizing:border-box}
body{
  margin:0;background:var(--bg);color:var(--text);line-height:1.5;font-size:13px;
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",
    "Hiragino Sans GB",sans-serif;
  font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased;
}
a{color:var(--accent);text-decoration:none} a:hover{text-decoration:underline}
code,pre{font-family:var(--mono);font-size:11.5px}
.topbar{
  position:sticky;top:0;z-index:40;background:var(--bg);border-bottom:1px solid var(--border);
}
.topbar-inner{
  max-width:1360px;margin:0 auto;padding:0 20px;height:50px;
  display:flex;justify-content:space-between;align-items:center;gap:16px;
}
.top-left{display:flex;align-items:center;gap:12px;min-width:0}
.brand{display:flex;align-items:center;gap:8px;font-weight:600;font-size:14px;white-space:nowrap}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ok);display:inline-block;flex:none}
.pulse{box-shadow:0 0 0 0 rgba(34,197,94,.5);animation:pulse 2.4s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 6px transparent}100%{box-shadow:0 0 0 0 transparent}}
h1{font-size:14px;margin:0;font-weight:600;letter-spacing:-.01em}
h2{font-size:14.5px;margin:0;font-weight:600;letter-spacing:-.015em}
h3{font-size:13px;margin:0 0 6px;font-weight:600}
.muted{color:var(--muted)} .sm{font-size:12px} .xs{font-size:11px}
.wrap{max-width:1360px;margin:0 auto;padding:10px 20px 48px}
.card-wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}
.auth-card{
  width:380px;max-width:100%;background:var(--surface);border:1px solid var(--border);
  border-radius:12px;padding:28px 30px;
}
.brand-row{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:14px}
input[type=password],input[type=text],input[type=date],input[type=number],select,textarea{
  background:var(--surface2);color:var(--text);border:1px solid var(--border);
  border-radius:7px;padding:5px 10px;font-size:12.5px;outline:none;font-family:inherit;
}
textarea{width:100%;font-family:var(--mono);font-size:11.5px;min-height:118px;resize:vertical}
input:focus,select:focus,textarea:focus{border-color:var(--accent)}
.auth-card input[type=password]{width:100%;padding:9px 11px;font-size:13.5px}
.btn{
  display:inline-flex;align-items:center;gap:5px;padding:0 10px;height:28px;border-radius:6px;
  border:1px solid var(--border);background:transparent;color:var(--text2);
  font-size:12px;font-weight:500;cursor:pointer;white-space:nowrap;
  transition:background .12s,color .12s,border-color .12s;
}
.btn:hover{background:var(--hover);color:var(--text);border-color:var(--border2);text-decoration:none}
.btn-ghost{border-color:transparent;padding:0 8px}
.btn-sm{padding:0 8px;height:24px;font-size:11.5px}
.btn-primary{background:var(--accent);border-color:transparent;color:#fff;font-weight:550}
.btn-primary:hover{filter:brightness(1.08);background:var(--accent);color:#fff}
.btn-danger{background:var(--bad-bg);border-color:transparent;color:var(--bad)}
.btn-danger:hover{background:rgba(239,68,68,.2);color:var(--bad)}
.btn-full{width:100%;height:36px;justify-content:center;margin-top:14px;font-size:13px}
.actions{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.meta-pills{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:6px}
.pill{
  display:inline-flex;align-items:center;gap:4px;padding:1px 6px;border-radius:4px;
  font-size:11px;font-weight:550;color:var(--text2);background:var(--surface2);
}
.pill-muted{background:transparent;color:var(--muted);padding:0;font-weight:450}
.pill-btn{
  display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:5px;
  font-size:11.5px;font-weight:500;border:0;background:transparent;
  color:var(--muted);cursor:pointer;font-family:inherit;transition:background .1s,color .1s;
}
.pill-btn:hover{background:var(--hover);color:var(--text)}
.pill-btn.active{background:var(--accent-soft);color:var(--accent);font-weight:600}
.ok{background:var(--ok-bg);color:var(--ok)}
.bad{background:var(--bad-bg);color:var(--bad)}
.warn{background:var(--warn-bg);color:var(--warn)}
.info{background:var(--info-bg);color:var(--info)}
.acc{background:var(--accent-soft);color:var(--accent)}
.cat-gui,.cat-fs,.cat-shell,.cat-orch,.cat-device,.cat-other{
  background:transparent;padding:0;font-weight:550;font-size:11px;
}
.cat-gui{color:var(--cat-gui)} .cat-fs{color:var(--cat-fs)}
.cat-shell{color:var(--cat-shell)} .cat-orch{color:var(--cat-orch)}
.cat-device{color:var(--cat-dev)} .cat-other{color:var(--muted)}
.err-box{
  background:var(--bad-bg);color:var(--bad);border-radius:7px;
  padding:8px 11px;margin:8px 0 4px;font-size:12px;
}
.flash{
  margin-bottom:10px;padding:8px 12px;border-radius:7px;
  display:flex;justify-content:space-between;align-items:center;gap:12px;font-size:12.5px;
}
.flash-close{
  appearance:none;background:transparent;border:0;color:inherit;cursor:pointer;
  font-size:16px;line-height:1;padding:0 4px;opacity:.7;
}
.flash-close:hover{opacity:1}
.flash-ok{background:var(--ok-bg);color:var(--ok)}
.flash-bad{background:var(--bad-bg);color:var(--bad)}
.meter{height:3px;background:var(--surface2);border-radius:99px;overflow:hidden;margin-top:6px}
.meter>span{display:block;height:100%;background:var(--accent);border-radius:99px}
.meter.ok-meter>span{background:var(--ok)}
#launcher.panel{
  margin:0 0 14px;padding:14px 16px;border:1px solid var(--border);
  border-radius:10px;background:var(--surface2);
}
#launcher:not([open]){display:none}
.sys-strip{
  display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start;
  padding:2px 0 10px;margin-bottom:12px;border-bottom:1px solid var(--border);
  font-size:12px;color:var(--muted);
}
.layer-sec{margin-top:0}
.layer-fold{flex:0 1 auto}
.layer-fold[open]{
  flex:1 1 100%;background:var(--surface2);border:1px solid var(--border);
  border-radius:10px;margin-top:4px;
}
.layer-fold>summary.layer-head{
  list-style:none;cursor:pointer;padding:2px 0;margin:0;user-select:none;
  display:inline-flex;align-items:center;gap:8px;color:var(--muted);
}
.layer-fold>summary.layer-head::-webkit-details-marker{display:none}
.layer-fold>summary.layer-head:hover{color:var(--text)}
.layer-fold[open]>summary.layer-head{
  display:flex;padding:10px 14px;border-bottom:1px solid var(--border);color:var(--text);
}
.layer-caret{
  display:inline-block;transition:transform .15s ease;font-size:10px;opacity:.7;
}
.layer-fold[open] .layer-caret{transform:rotate(90deg)}
.layer-fold-body{padding:12px 14px 14px}
.layer-head{
  display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
}
.layer-title{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.layer-num{font-family:var(--mono);font-size:10.5px;font-weight:600;color:var(--muted)}
.view-tabs{display:inline-flex;gap:2px;align-items:center}
.tab{
  padding:5px 10px;border:0;background:transparent;
  color:var(--muted);font-size:13px;font-weight:500;cursor:pointer;border-radius:6px;
  transition:color .12s,background .12s;
}
.tab:hover{color:var(--text);background:var(--hover)}
.tab.active{color:var(--text);font-weight:600;background:var(--surface2)}
.panel{margin-top:8px;overflow-x:auto}
#audit-panel.panel{margin-top:0}
.panel-head{
  display:flex;justify-content:space-between;align-items:center;gap:10px;
  flex-wrap:wrap;margin-bottom:12px;
}
.stack-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:10px}
.layer-card{
  background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px;
}
.layer-tag{font-size:10.5px;font-weight:650;text-transform:uppercase;color:var(--accent)}
.item-list{display:flex;flex-direction:column;gap:6px;margin-top:8px}
.item-row{
  display:flex;justify-content:space-between;align-items:flex-start;gap:8px;
  padding:6px 8px;border-radius:6px;background:var(--surface2);
}
.split-2{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}
.form-row{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px;align-items:center}
.wf-card,.job-card{
  background:var(--surface);border:1px solid var(--border);border-left:2px solid var(--border2);
  border-radius:8px;padding:12px 14px;margin-top:10px;
}
.wf-card.state-done,.wf-card.state-completed,.job-card.state-done,.job-card.state-completed{
  border-left-color:var(--ok);
}
.wf-card.state-running,.job-card.state-running,.job-card.state-queued{
  border-left-color:var(--warn);
}
.wf-card.fail-card,.job-card.fail-card{border-left-color:var(--bad)}
.preview-line{margin-top:6px;font-size:12.5px;color:var(--text);word-break:break-word}
.preview-out{color:var(--muted);margin-top:4px}
.step-tree{
  margin-top:10px;padding-left:12px;border-left:1px solid var(--border2);
  display:flex;flex-direction:column;gap:6px;
}
.step-item{padding:6px 10px;border-radius:6px;background:var(--surface2)}
.step-top{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
pre.term{
  background:var(--term);color:#d7e2f1;border-radius:7px;padding:10px 12px;margin:6px 0 0;
  max-height:240px;overflow:auto;white-space:pre-wrap;word-break:break-word;
  border:1px solid var(--border);font-size:11.5px;
}
details summary{cursor:pointer;color:var(--muted);font-size:12px;font-weight:500;user-select:none}
details summary:hover{color:var(--text)}
.tool-grid{
  display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:8px;margin-top:8px;
}
.tool-chip{
  background:var(--surface);border:1px solid var(--border);border-radius:7px;padding:8px 10px;
}
.telem-grid{
  display:grid;grid-template-columns:minmax(250px,1fr) minmax(290px,1.35fr);
  gap:12px;margin-bottom:14px;
}
@media(max-width:860px){.telem-grid{grid-template-columns:1fr}}
.telem-card{background:var(--surface2);border-radius:8px;padding:11px 14px}
.telem-head{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px}
.hour-bars{
  display:grid;grid-template-columns:repeat(24,1fr);gap:3px;
  align-items:end;height:48px;padding:2px 0;
}
.hbar{
  appearance:none;border:0;background:transparent;padding:0;height:100%;cursor:pointer;
  display:flex;flex-direction:column;justify-content:flex-end;align-items:stretch;border-radius:3px;
}
.hbar:hover{background:var(--accent-soft)}
.hbar.active{outline:1px solid var(--accent);background:var(--accent-soft)}
.hbar-col{
  display:flex;flex-direction:column;justify-content:flex-end;
  width:100%;border-radius:2px;overflow:hidden;
}
.hbar-ok{background:var(--accent);opacity:.8;width:100%;min-height:2px}
.hbar-fail{background:var(--bad);width:100%;min-height:2px}
.hbar-empty{height:2px;background:var(--border2);border-radius:2px;opacity:.45}
.hour-ticks{
  display:flex;justify-content:space-between;font-size:10.5px;color:var(--muted);margin-top:3px;
}
.cat-bar{
  display:flex;height:5px;border-radius:99px;overflow:hidden;background:var(--surface);
  margin:6px 0 8px;
}
.cat-seg-gui{background:var(--cat-gui)} .cat-seg-shell{background:var(--cat-shell)}
.cat-seg-fs{background:var(--cat-fs)} .cat-seg-orch{background:var(--cat-orch)}
.cat-seg-device{background:var(--cat-dev)} .cat-seg-other{background:var(--muted)}
.alert-strip{
  display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;
  background:var(--bad-bg);border-radius:8px;padding:10px 14px;margin-bottom:14px;
}
.alert-list{display:flex;flex-direction:column;gap:4px;margin-top:5px}
.alert-item{font-size:12px;display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.filter-meta{
  display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;
  margin-bottom:8px;
}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--border);vertical-align:top}
thead th{
  color:var(--muted);font-weight:500;font-size:11px;
  background:var(--bg);position:sticky;top:50px;z-index:5;
}
tr.audit-row:hover td{background:var(--surface2)}
tr.fail td{background:rgba(239,68,68,.05)}
tr.fail td:first-child{box-shadow:inset 2px 0 0 var(--bad)}
tr.gap-row td{
  padding:4px 8px;color:var(--muted);font-size:11px;
  text-align:center;border-bottom:1px solid var(--border);
}
.col-time{width:92px;white-space:nowrap}
.col-dur{width:76px;text-align:right;white-space:nowrap}
th.col-dur{text-align:right}
.act-head{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.tool-code{color:var(--muted);font-size:11px}
.act-sum{margin-top:3px;color:var(--text2);font-size:12.5px;word-break:break-word}
.err-inline{
  margin-top:6px;padding:5px 9px;border-radius:6px;background:var(--bad-bg);
  font-size:12px;color:var(--bad);word-break:break-word;
}
.raw-drawer{margin-top:5px}
.raw-drawer summary{font-size:11.5px;color:var(--muted)}
.dur-meter{height:2px;background:var(--surface2);border-radius:99px;overflow:hidden;margin-top:5px}
.dur-meter>span{display:block;height:100%;background:var(--muted);opacity:.45;border-radius:99px}
.dur-meter.warn>span{background:var(--warn);opacity:1}
.dur-meter.bad>span{background:var(--bad);opacity:1}
.proto-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:10px}
.proto-card{
  background:var(--surface);border:1px solid var(--border);border-radius:8px;
  padding:10px 12px;display:flex;flex-direction:column;gap:4px;
}
.proto-label{font-size:10.5px;font-weight:600;text-transform:uppercase;color:var(--muted)}
.proto-val{font-size:13px;font-weight:600;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.cap-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(255px,1fr));gap:10px}
.cap-card{
  background:var(--surface);border:1px solid var(--border);border-radius:8px;
  padding:10px 12px;display:flex;flex-direction:column;gap:6px;
}
.cap-head{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.cap-proto{
  font-size:11px;color:var(--muted);display:flex;align-items:center;gap:6px;flex-wrap:wrap;
}
.cap-tools{display:flex;gap:4px;flex-wrap:wrap;margin-top:2px}
.cap-tool-tag{
  font-family:var(--mono);font-size:10.5px;padding:1px 5px;border-radius:4px;
  background:var(--surface2);color:var(--text2);
}
.stack-drawer{
  margin-top:10px;background:var(--surface);border:1px solid var(--border);
  border-radius:8px;padding:9px 12px;
}
.stack-drawer>.panel{margin-top:8px;padding:4px 0 0}
.sess-kpis{
  display:flex;gap:14px;flex-wrap:wrap;margin-bottom:12px;align-items:center;font-size:12px;
}
.sess-kpi{display:inline-flex;align-items:center;gap:5px;color:var(--muted)}
.sess-kpi strong{color:var(--text);font-weight:600}
.session-workspace{
  display:grid;grid-template-columns:286px minmax(0,1fr);gap:24px;align-items:start;
}
.session-list-pane{
  position:sticky;top:62px;max-height:calc(100vh - 80px);
  display:flex;flex-direction:column;gap:8px;
  padding-right:16px;border-right:1px solid var(--border);
}
@media(max-width:920px){
  .session-workspace{grid-template-columns:1fr;gap:16px}
  .session-list-pane{
    position:static;max-height:none;padding-right:0;padding-bottom:14px;
    border-right:0;border-bottom:1px solid var(--border);
  }
}
.session-scroll{display:flex;flex-direction:column;gap:2px;overflow-y:auto}
.sess-card{
  appearance:none;text-align:left;width:100%;font-family:inherit;color:var(--text);
  background:transparent;border:0;border-radius:7px;padding:9px 10px;cursor:pointer;
  display:flex;flex-direction:column;gap:3px;transition:background .1s;
}
.sess-card:hover{background:var(--hover)}
.sess-card.active{background:var(--surface2)}
.sess-card-top{display:flex;justify-content:space-between;align-items:center;gap:6px}
.sess-card-title{
  display:flex;align-items:center;gap:7px;font-weight:500;font-size:13px;min-width:0;
}
.sess-card.active .sess-card-title{font-weight:650;color:var(--text)}
.sess-card-title>span.name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sess-dot{width:7px;height:7px;border-radius:50%;flex:none;background:var(--muted)}
.sess-dot.active{
  background:var(--ok);box-shadow:0 0 0 0 rgba(34,197,94,.5);animation:pulse 2s infinite;
}
.sess-dot.done{background:var(--muted);opacity:.45}
.sess-dot.error{background:var(--bad)}
.sess-card-sum{
  font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  padding-left:14px;
}
.sess-card-meta{
  display:flex;justify-content:space-between;align-items:center;gap:6px;
  font-size:11px;color:var(--muted);padding-left:14px;
}
.session-detail-pane{min-width:0;padding:2px 0 24px}
.sess-detail-head{
  display:flex;justify-content:space-between;align-items:flex-start;gap:12px;
  flex-wrap:wrap;padding-bottom:14px;border-bottom:1px solid var(--border);
}
.sess-detail-head h3{font-size:16px;font-weight:650;margin:0;letter-spacing:-.015em}
.spotlight-box{
  margin-top:12px;padding:9px 12px;border-radius:7px;background:var(--surface2);
  border-left:2px solid var(--border2);
}
.spotlight-box.live{border-left-color:var(--ok)}
.spotlight-box.err{border-left-color:var(--bad);background:var(--bad-bg)}
.tl-head{
  display:flex;justify-content:space-between;align-items:center;gap:8px;
  flex-wrap:wrap;margin:18px 0 8px;
}
.step-timeline{
  position:relative;display:flex;flex-direction:column;padding-left:18px;margin-left:4px;
}
.step-timeline::before{
  content:"";position:absolute;left:4px;top:14px;bottom:14px;width:1px;
  background:var(--border2);
}
.tl-item{position:relative;padding:10px 4px;border-bottom:1px solid var(--border)}
.tl-item:last-child{border-bottom:0}
.tl-item::before{
  content:"";position:absolute;left:-17px;top:16px;width:7px;height:7px;border-radius:50%;
  background:var(--border2);border:2px solid var(--bg);
}
.tl-item.fail{
  background:rgba(239,68,68,.04);padding:10px 10px;border-radius:7px;
  margin:4px 0;border-bottom-color:transparent;
}
.tl-item.fail::before{
  background:var(--bad);box-shadow:0 0 0 2.5px rgba(239,68,68,.22);
}
.tl-item-top{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap}
.tl-num{font-family:var(--mono);font-size:11px;color:var(--muted)}
.term-wrap{position:relative;margin-top:6px}
.term-wrap>pre.term{margin-top:0;padding-right:58px}
.copy-btn{
  position:absolute;top:6px;right:8px;padding:2px 7px;border-radius:5px;
  border:1px solid rgba(148,163,184,.25);background:rgba(15,23,42,.82);color:#cbd5e1;
  font-size:11px;cursor:pointer;font-family:inherit;
}
.copy-btn:hover{border-color:var(--accent);color:#fff}
.empty-cell{text-align:center;padding:28px 12px!important;color:var(--muted)}
.live-dur{color:var(--warn);font-weight:600}
@keyframes jumpHl{0%{box-shadow:0 0 0 2px var(--accent)}100%{box-shadow:none}}
.jump-highlight{animation:jumpHl 1.6s ease}
@media(max-width:720px){
  .wrap{padding:10px 12px 36px}
  .topbar-inner{padding:0 12px}
  .col-time{width:80px}
  .col-dur{width:62px}
  th,td{padding:8px 4px;font-size:12px}
}
.hide{display:none!important}
.inline-form{display:inline}
"""

_THEME_HEAD_JS = (
    "(()=>{const s=matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';"
    "document.documentElement.setAttribute('data-theme',localStorage.getItem('dg_theme')||s);})();"
)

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
  const viewKey = 'dg_active_view';
  const sidKey = 'dg_active_sid';
  const reloadStateKey = 'dg_reload_state';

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

  // Clean one-time flash params from URL so reload won't replay old banners
  const curUrl = new URL(location.href);
  if (curUrl.searchParams.has('msg') || curUrl.searchParams.has('err')) {
    curUrl.searchParams.delete('msg');
    curUrl.searchParams.delete('err');
    history.replaceState(null, '', curUrl.toString());
  }
  document.querySelectorAll('.flash-close').forEach((btn) => {
    btn.addEventListener('click', () => btn.closest('.flash')?.remove());
  });

  // Persist 01/02 layer fold state (default collapsed to spotlight Layer 03)
  document.querySelectorAll('details.layer-fold[id]').forEach((el) => {
    const k = `dg_layer_open_${el.id}`;
    if (localStorage.getItem(k) === '1') el.open = true;
    el.addEventListener('toggle', () => {
      localStorage.setItem(k, el.open ? '1' : '0');
    });
  });

  // Destructive action confirmation
  document.querySelectorAll('form[data-confirm]').forEach((form) => {
    form.addEventListener('submit', (e) => {
      const msg = form.getAttribute('data-confirm');
      if (msg && !window.confirm(msg)) e.preventDefault();
    });
  });

  // Copy buttons for pre.term blocks
  document.querySelectorAll('pre.term').forEach((pre) => {
    if (pre.parentElement?.classList.contains('term-wrap')) return;
    const wrap = document.createElement('div');
    wrap.className = 'term-wrap';
    pre.parentNode?.insertBefore(wrap, pre);
    wrap.appendChild(pre);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'copy-btn';
    btn.textContent = isZh ? '复制' : 'Copy';
    btn.addEventListener('click', async () => {
      const txt = pre.textContent || '';
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(txt);
        } else {
          const ta = document.createElement('textarea');
          ta.value = txt;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          ta.remove();
        }
        btn.textContent = isZh ? '已复制' : 'Copied';
        setTimeout(() => { btn.textContent = isZh ? '复制' : 'Copy'; }, 1400);
      } catch {
        btn.textContent = isZh ? '复制失败' : 'Failed';
      }
    });
    wrap.appendChild(btn);
  });

  // Live elapsed timer for running jobs & workflows
  const fmtLive = (sec) => {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    const body = m >= 60
      ? `${Math.floor(m / 60)}h ${m % 60}m`
      : (m > 0 ? `${m}m ${r}s` : `${s}s`);
    return isZh ? `已运行 ${body}` : `running ${body}`;
  };
  const liveEls = Array.from(document.querySelectorAll('.live-dur[data-since]'));
  if (liveEls.length > 0) {
    const tickLive = () => {
      const nowS = Date.now() / 1000;
      liveEls.forEach((el) => {
        const since = parseFloat(el.getAttribute('data-since') || '0');
        if (since > 0) el.textContent = fmtLive(nowS - since);
      });
    };
    tickLive();
    setInterval(tickLive, 1000);
  }

  let activeView = 'sessions';
  const setView = (view) => {
    activeView = view;
    localStorage.setItem(viewKey, view);
    document.querySelectorAll('[data-view]').forEach((b) => {
      const on = b.getAttribute('data-view') === view;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll('[data-view-panel]').forEach((p) => {
      p.classList.toggle('hide', p.getAttribute('data-view-panel') !== view);
    });
  };
  document.querySelectorAll('[data-view]').forEach((b) => {
    b.addEventListener('click', () => setView(b.getAttribute('data-view') || 'sessions'));
  });
  const urlView = new URLSearchParams(location.search).get('view');
  const savedView = localStorage.getItem(viewKey);
  if (urlView && document.querySelector(`[data-view="${urlView}"]`)) {
    setView(urlView);
  } else if (savedView && document.querySelector(`[data-view="${savedView}"]`)) {
    setView(savedView);
  } else {
    setView('sessions');
  }

  const state = {
    cat: 'all', hour: null, tool: null, session: null, fold: false, sortDur: false,
  };
  const sessState = { filter: 'all', q: '' };
  const qInput = document.getElementById('audit-q');
  const sessSearch = document.getElementById('sess-q');
  const foldBtn = document.getElementById('collapse-polls-btn');
  const sortDurBtn = document.getElementById('sort-dur-btn');
  const countEl = document.getElementById('audit-count');
  const activeBox = document.getElementById('audit-active-filters');
  const emptyRow = document.getElementById('audit-empty-row');
  const auditTbody = document.getElementById('audit-tbody');
  const origTbodyNodes = auditTbody ? Array.from(auditTbody.children) : [];

  // Restore transient state after auto-refresh
  let pendingScrollY = null;
  try {
    const rawSaved = sessionStorage.getItem(reloadStateKey);
    if (rawSaved) {
      sessionStorage.removeItem(reloadStateKey);
      const parsed = JSON.parse(rawSaved);
      if (parsed && parsed.path === location.pathname + location.search) {
        if (parsed.audit) {
          Object.assign(state, parsed.audit);
          if (qInput && typeof parsed.auditQ === 'string') qInput.value = parsed.auditQ;
        }
        if (parsed.sess) {
          sessState.filter = parsed.sess.filter || 'all';
          if (sessSearch && typeof parsed.sess.q === 'string') sessSearch.value = parsed.sess.q;
        }
        if (typeof parsed.scrollY === 'number') pendingScrollY = parsed.scrollY;
      }
    }
  } catch {}

  const resetAuditFilters = () => {
    if (qInput) qInput.value = '';
    state.cat = 'all';
    state.hour = null;
    state.tool = null;
    state.session = null;
    state.fold = false;
    state.sortDur = false;
    filterRows();
  };

  const syncControlStates = () => {
    document.querySelectorAll('[data-af]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-af') === state.cat);
    });
    document.querySelectorAll('[data-ahour]').forEach((b) => {
      const match = state.hour !== null && b.getAttribute('data-ahour') === state.hour;
      b.classList.toggle('active', match);
    });
    document.querySelectorAll('[data-atool]').forEach((b) => {
      const match = state.tool !== null && b.getAttribute('data-atool') === state.tool;
      b.classList.toggle('active', match);
    });
    document.querySelectorAll('[data-asession]').forEach((b) => {
      const match = state.session !== null && b.getAttribute('data-asession') === state.session;
      b.classList.toggle('active', match);
    });
    if (foldBtn) foldBtn.classList.toggle('btn-primary', state.fold);
    if (sortDurBtn) sortDurBtn.classList.toggle('btn-primary', state.sortDur);
  };

  const renderActiveFilters = (hasFilter) => {
    if (!activeBox) return;
    activeBox.replaceChildren();
    const addPill = (label, onClear) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'pill-btn active';
      btn.textContent = `${label} ×`;
      btn.addEventListener('click', onClear);
      activeBox.appendChild(btn);
    };
    if (state.hour !== null) {
      const h = state.hour.padStart(2, '0');
      addPill(`${isZh ? '时段' : 'Hour'} ${h}:00`, () => { state.hour = null; filterRows(); });
    }
    if (state.tool !== null) {
      const lbl = `${isZh ? '工具' : 'Tool'}: ${state.tool}`;
      addPill(lbl, () => { state.tool = null; filterRows(); });
    }
    if (state.session !== null) {
      addPill(`session:${state.session}`, () => { state.session = null; filterRows(); });
    }
    if (state.sortDur) {
      const lbl = isZh ? '按耗时降序' : 'Slowest first';
      addPill(lbl, () => { state.sortDur = false; filterRows(); });
    }
    if (hasFilter) {
      const reset = document.createElement('button');
      reset.type = 'button';
      reset.className = 'btn btn-sm';
      reset.textContent = isZh ? '重置筛选' : 'Clear filters';
      reset.addEventListener('click', resetAuditFilters);
      activeBox.appendChild(reset);
    }
  };

  const applyAuditOrder = () => {
    if (!auditTbody) return;
    if (state.sortDur) {
      const rows = origTbodyNodes.filter((el) => el.classList.contains('audit-row'));
      rows.sort((a, b) => {
        const da = parseFloat(a.getAttribute('data-dur') || '0');
        const db = parseFloat(b.getAttribute('data-dur') || '0');
        return db - da;
      });
      rows.forEach((r) => auditTbody.appendChild(r));
      if (emptyRow) auditTbody.appendChild(emptyRow);
    } else {
      origTbodyNodes.forEach((n) => auditTbody.appendChild(n));
    }
  };

  const filterRows = () => {
    syncControlStates();
    applyAuditOrder();
    const q = (qInput?.value || '').trim().toLowerCase();
    const rows = Array.from(document.querySelectorAll('tr.audit-row'));
    let matchedCount = 0;
    let visibleCount = 0;
    let prevKey = '';
    let groupHead = null;
    let groupSize = 1;

    const flushGroup = () => {
      if (groupHead) {
        const badge = groupHead.querySelector('.fold-badge');
        if (badge) {
          if (groupSize > 1) {
            badge.textContent = `×${groupSize}`;
            badge.classList.remove('hide');
          } else {
            badge.textContent = '';
            badge.classList.add('hide');
          }
        }
      }
      groupHead = null;
      groupSize = 1;
    };

    rows.forEach((row) => {
      const badge = row.querySelector('.fold-badge');
      if (badge) { badge.textContent = ''; badge.classList.add('hide'); }

      const rawTool = row.getAttribute('data-tool') || '';
      const rowCat = row.getAttribute('data-cat') || '';
      const rowHour = row.getAttribute('data-hour') || '';
      const rowSess = row.getAttribute('data-session') || '';
      const ok = row.getAttribute('data-ok') === '1';
      const txt = row.textContent.toLowerCase();

      let matchCat = true;
      if (state.cat === 'fail') matchCat = !ok;
      else if (state.cat === 'orch') matchCat = rowCat === 'orch';
      else if (state.cat === 'gui') matchCat = rowCat === 'gui';
      else if (state.cat === 'fs') matchCat = rowCat === 'fs' || rowCat === 'shell';

      const matchHour = state.hour === null || rowHour === state.hour;
      const matchTool = state.tool === null || rawTool === state.tool;
      const matchSess = state.session === null || rowSess === state.session;
      const matchQ = !q || txt.includes(q);
      const show = matchCat && matchHour && matchTool && matchSess && matchQ;

      if (!show) {
        row.classList.add('hide');
        return;
      }
      matchedCount += 1;
      const ckey = row.getAttribute('data-ckey') || '';
      if (state.fold && !state.sortDur && ckey && ckey === prevKey && groupHead) {
        groupSize += 1;
        row.classList.add('hide');
      } else {
        flushGroup();
        row.classList.remove('hide');
        visibleCount += 1;
        if (state.fold && !state.sortDur && ckey) {
          prevKey = ckey;
          groupHead = row;
          groupSize = 1;
        } else {
          prevKey = '';
        }
      }
    });
    flushGroup();

    const hasFilter = Boolean(
      q || state.cat !== 'all' || state.hour !== null ||
      state.tool !== null || state.session !== null || state.fold || state.sortDur
    );
    document.querySelectorAll('tr.gap-row').forEach((g) => g.classList.toggle('hide', hasFilter));
    if (emptyRow) emptyRow.classList.toggle('hide', !(rows.length > 0 && visibleCount === 0));
    if (countEl) {
      const total = rows.length;
      if (state.fold && !state.sortDur && matchedCount !== visibleCount) {
        countEl.textContent = isZh
          ? `显示 ${visibleCount} 行 (命中 ${matchedCount} / ${total} 条)`
          : `Showing ${visibleCount} rows (${matchedCount} / ${total} matched)`;
      } else {
        countEl.textContent = isZh
          ? `显示 ${visibleCount} / ${total} 条`
          : `Showing ${visibleCount} / ${total}`;
      }
    }
    renderActiveFilters(hasFilter);
  };

  qInput?.addEventListener('input', filterRows);
  document.getElementById('audit-empty-reset')?.addEventListener('click', resetAuditFilters);
  document.querySelectorAll('[data-af]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.cat = btn.getAttribute('data-af') || 'all';
      filterRows();
    });
  });
  document.querySelectorAll('[data-ahour]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const h = btn.getAttribute('data-ahour');
      state.hour = state.hour === h ? null : h;
      filterRows();
    });
  });
  document.querySelectorAll('[data-atool]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const tl = btn.getAttribute('data-atool');
      state.tool = state.tool === tl ? null : tl;
      filterRows();
    });
  });
  document.querySelectorAll('[data-asession]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const s = btn.getAttribute('data-asession');
      state.session = state.session === s ? null : s;
      filterRows();
    });
  });
  foldBtn?.addEventListener('click', () => {
    state.fold = !state.fold;
    filterRows();
  });
  sortDurBtn?.addEventListener('click', () => {
    state.sortDur = !state.sortDur;
    filterRows();
  });

  document.querySelectorAll('[data-jump-fail]').forEach((el) => {
    el.addEventListener('click', (e) => {
      e.stopPropagation();
      setView('audit');
      state.cat = 'fail';
      filterRows();
      document.getElementById('audit-panel')?.scrollIntoView(
        { behavior: 'smooth', block: 'start' }
      );
    });
  });
  filterRows();

  // Smart 5s auto-refresh: preserves filters/scroll & pauses while user is typing or launcher open
  let timer = null;
  const autoBtn = document.getElementById('auto-btn');
  const isUserEditing = () => {
    const l = document.getElementById('launcher');
    if (l && l.open) return true;
    const tag = (document.activeElement?.tagName || '').toUpperCase();
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
  };
  const syncAuto = (on) => {
    if (timer) { clearInterval(timer); timer = null; }
    if (autoBtn) {
      autoBtn.classList.toggle('btn-primary', on);
      autoBtn.textContent = isZh
        ? (on ? '5秒刷新: 开' : '5秒刷新: 关')
        : (on ? 'Auto 5s: ON' : 'Auto 5s: OFF');
    }
    if (on) {
      timer = setInterval(() => {
        if (isUserEditing()) {
          if (autoBtn) {
            autoBtn.textContent = isZh ? '5秒刷新: 暂停中' : 'Auto 5s: PAUSED';
          }
          return;
        }
        try {
          sessionStorage.setItem(reloadStateKey, JSON.stringify({
            path: location.pathname + location.search,
            audit: state,
            auditQ: qInput?.value || '',
            sess: { filter: sessState.filter, q: sessSearch?.value || '' },
            scrollY: window.scrollY,
          }));
        } catch {}
        location.reload();
      }, 5000);
    }
  };
  syncAuto(localStorage.getItem(autoKey) === '1');
  autoBtn?.addEventListener('click', () => {
    const nxt = localStorage.getItem(autoKey) !== '1';
    localStorage.setItem(autoKey, nxt ? '1' : '0');
    syncAuto(nxt);
  });

  // Session Master-Detail Explorer
  const selectSession = (sid) => {
    if (!sid) return;
    sessionStorage.setItem(sidKey, sid);
    document.querySelectorAll('.sess-card[data-sid]').forEach((c) => {
      c.classList.toggle('active', c.getAttribute('data-sid') === sid);
    });
    document.querySelectorAll('.sess-detail[data-sid-panel]').forEach((p) => {
      p.classList.toggle('hide', p.getAttribute('data-sid-panel') !== sid);
    });
  };
  const filterSessions = () => {
    const q = (sessSearch?.value || '').trim().toLowerCase();
    document.querySelectorAll('[data-sf]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-sf') === sessState.filter);
    });
    let firstVisibleSid = null;
    let activeStillVisible = false;
    const curSid = sessionStorage.getItem(sidKey);
    document.querySelectorAll('.sess-card[data-sid]').forEach((card) => {
      const kind = card.getAttribute('data-skind') || '';
      const st = card.getAttribute('data-sstatus') || '';
      const txt = (card.getAttribute('data-stext') || card.textContent || '').toLowerCase();
      let okKind = true;
      if (sessState.filter === 'active') okKind = st === 'active';
      else if (sessState.filter === 'error') okKind = st === 'error';
      else if (sessState.filter !== 'all') okKind = kind === sessState.filter;
      const okQ = !q || txt.includes(q);
      const show = okKind && okQ;
      card.classList.toggle('hide', !show);
      if (show) {
        const sid = card.getAttribute('data-sid');
        if (!firstVisibleSid) firstVisibleSid = sid;
        if (sid === curSid) activeStillVisible = true;
      }
    });
    if (activeStillVisible && curSid) selectSession(curSid);
    else if (firstVisibleSid) selectSession(firstVisibleSid);
  };
  document.querySelectorAll('.sess-card[data-sid]').forEach((card) => {
    card.addEventListener('click', () => selectSession(card.getAttribute('data-sid')));
  });
  document.querySelectorAll('[data-sf]').forEach((btn) => {
    btn.addEventListener('click', () => {
      sessState.filter = btn.getAttribute('data-sf') || 'all';
      filterSessions();
    });
  });
  sessSearch?.addEventListener('input', filterSessions);

  document.querySelectorAll('[data-open-sid]').forEach((el) => {
    el.addEventListener('click', (e) => {
      const targetSid = el.getAttribute('data-open-sid');
      if (!targetSid) return;
      e.preventDefault();
      setView('sessions');
      sessState.filter = 'all';
      if (sessSearch) sessSearch.value = '';
      filterSessions();
      selectSession(targetSid);
      document.getElementById('layer-sessions')?.scrollIntoView(
        { behavior: 'smooth', block: 'start' }
      );
    });
  });
  document.querySelectorAll('[data-open-job]').forEach((el) => {
    el.addEventListener('click', (e) => {
      const jid = el.getAttribute('data-open-job');
      if (!jid) return;
      e.preventDefault();
      setView('jobs');
      const card = document.getElementById(`job-${jid}`);
      if (card) {
        card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        card.classList.remove('jump-highlight');
        void card.offsetWidth;
        card.classList.add('jump-highlight');
      }
    });
  });
  document.querySelectorAll('[data-jump-fail-sess]').forEach((el) => {
    el.addEventListener('click', () => {
      setView('sessions');
      sessState.filter = 'error';
      filterSessions();
    });
  });

  // Per-session timeline reverse order, poll folding & fail-only filter
  const applySessionTimelineFilters = (panel) => {
    const box = panel?.querySelector('.step-timeline');
    if (!box) return;
    const foldBtnEl = panel.querySelector('[data-tl-fold]');
    const failBtnEl = panel.querySelector('[data-tl-fail]');
    const foldOn = Boolean(foldBtnEl?.classList.contains('btn-primary'));
    const failOnly = Boolean(failBtnEl?.classList.contains('btn-primary'));
    const items = Array.from(box.querySelectorAll('.tl-item'));
    let prevKey = '';
    let head = null;
    let count = 1;
    const flush = () => {
      if (!head) return;
      const b = head.querySelector('.tl-fold-badge');
      if (b) {
        if (count > 1) {
          b.textContent = `×${count}`;
          b.classList.remove('hide');
        } else {
          b.textContent = '';
          b.classList.add('hide');
        }
      }
      head = null;
      count = 1;
    };
    items.forEach((it) => {
      const b = it.querySelector('.tl-fold-badge');
      if (b) { b.textContent = ''; b.classList.add('hide'); }
      if (failOnly && !it.classList.contains('fail')) {
        it.classList.add('hide');
        return;
      }
      const ckey = it.getAttribute('data-ckey') || '';
      if (foldOn && ckey && ckey === prevKey && head) {
        count += 1;
        it.classList.add('hide');
      } else {
        flush();
        it.classList.remove('hide');
        if (foldOn && ckey) {
          prevKey = ckey;
          head = it;
          count = 1;
        } else {
          prevKey = '';
        }
      }
    });
    flush();
  };
  document.querySelectorAll('[data-tl-order]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const panel = btn.closest('.sess-detail');
      const box = panel?.querySelector('.step-timeline');
      if (!box) return;
      const desc = btn.getAttribute('data-order') !== 'desc';
      btn.setAttribute('data-order', desc ? 'desc' : 'asc');
      btn.textContent = desc
        ? (isZh ? '倒序 #N → #1' : 'Order: #N → #1')
        : (isZh ? '正序 #1 → #N' : 'Order: #1 → #N');
      const items = Array.from(box.children);
      items.reverse().forEach((ch) => box.appendChild(ch));
      applySessionTimelineFilters(panel);
    });
  });
  document.querySelectorAll('[data-tl-fold]').forEach((btn) => {
    btn.addEventListener('click', () => {
      btn.classList.toggle('btn-primary');
      applySessionTimelineFilters(btn.closest('.sess-detail'));
    });
  });
  document.querySelectorAll('[data-tl-fail]').forEach((btn) => {
    btn.addEventListener('click', () => {
      btn.classList.toggle('btn-primary');
      applySessionTimelineFilters(btn.closest('.sess-detail'));
    });
  });

  filterSessions();
  const initialSid = sessionStorage.getItem(sidKey);
  if (initialSid && document.querySelector(`.sess-card[data-sid="${initialSid}"]:not(.hide)`)) {
    selectSession(initialSid);
  } else {
    const firstCard = document.querySelector('.sess-card[data-sid]:not(.hide)');
    if (firstCard) selectSession(firstCard.getAttribute('data-sid'));
  }
  if (pendingScrollY !== null) window.scrollTo(0, pendingScrollY);

  // Keyboard shortcuts: / focuses search, Esc clears, ArrowUp/Down switches sessions
  document.addEventListener('keydown', (e) => {
    const tag = (document.activeElement?.tagName || '').toUpperCase();
    const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
    if (e.key === '/' && !inInput && !e.metaKey && !e.ctrlKey) {
      const target = activeView === 'audit'
        ? qInput
        : (activeView === 'sessions' ? sessSearch : null);
      if (target) {
        e.preventDefault();
        target.focus();
        target.select();
      }
      return;
    }
    if (e.key === 'Escape' && inInput) {
      if (document.activeElement === qInput && qInput.value) {
        qInput.value = '';
        filterRows();
      } else if (document.activeElement === sessSearch && sessSearch.value) {
        sessSearch.value = '';
        filterSessions();
      } else {
        document.activeElement?.blur();
      }
      return;
    }
    if (!inInput && activeView === 'sessions' && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
      const visible = Array.from(document.querySelectorAll('.sess-card[data-sid]:not(.hide)'));
      if (visible.length < 2) return;
      const curIdx = visible.findIndex((c) => c.classList.contains('active'));
      const nxtIdx = e.key === 'ArrowDown'
        ? Math.min(visible.length - 1, curIdx + 1)
        : Math.max(0, curIdx - 1);
      if (nxtIdx !== curIdx && visible[nxtIdx]) {
        e.preventDefault();
        selectSession(visible[nxtIdx].getAttribute('data-sid'));
        visible[nxtIdx].scrollIntoView({ block: 'nearest' });
      }
    }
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

  const permForm = document.getElementById('perm-check-form');
  const permInput = document.getElementById('perm-check-input');
  const permOut = document.getElementById('perm-check-out');
  if (permForm && permInput && permOut) {
    const addBadge = (parent, label, ok) => {
      const span = document.createElement('span');
      span.className = `pill ${ok ? 'ok' : 'bad'}`;
      span.textContent = label;
      parent.appendChild(span);
    };
    permForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const raw = (permInput.value || '').trim();
      if (!raw) return;
      permOut.classList.remove('hide');
      permOut.textContent = isZh ? '正在检测...' : 'Checking...';
      try {
        const url = `${location.pathname}/check-path?path=${encodeURIComponent(raw)}`;
        const resp = await fetch(url, { credentials: 'same-origin' });
        const data = await resp.json();
        permOut.textContent = '';
        if (!resp.ok || !data.ok) {
          const errDiv = document.createElement('div');
          errDiv.className = 'err-inline';
          errDiv.textContent = data.error || `HTTP ${resp.status}`;
          permOut.appendChild(errDiv);
          return;
        }
        const top = document.createElement('div');
        top.className = 'act-head';
        top.style.gap = '8px';
        const codeEl = document.createElement('code');
        codeEl.textContent = data.resolved;
        top.appendChild(codeEl);
        const zonePill = document.createElement('span');
        zonePill.className = 'pill info';
        zonePill.textContent = `${isZh ? '基准区' : 'Zone'}: ${data.zone} (${data.zone_detail})`;
        top.appendChild(zonePill);
        if (data.matched_rule) {
          const rPill = document.createElement('span');
          rPill.className = 'pill acc';
          const mLbl = isZh ? '命中规则' : 'Matched';
          rPill.textContent = `${mLbl}: ${data.matched_rule.path} = ${data.matched_rule.access}`;
          top.appendChild(rPill);
        }
        permOut.appendChild(top);

        const row = document.createElement('div');
        row.className = 'meta-pills';
        row.style.marginTop = '8px';
        const allowTxt = isZh ? '允许' : 'Allow';
        const denyTxt = isZh ? '拒绝' : 'Deny';
        addBadge(row, `${isZh ? '读' : 'Read'}: ${data.read ? allowTxt : denyTxt}`, data.read);
        addBadge(row, `${isZh ? '写' : 'Write'}: ${data.write ? allowTxt : denyTxt}`, data.write);
        const delLbl = isZh ? '删(rm)' : 'Delete';
        addBadge(row, `${delLbl}: ${data.delete ? allowTxt : denyTxt}`, data.delete);
        permOut.appendChild(row);

        const reasons = [data.read_reason, data.write_reason, data.delete_reason].filter(Boolean);
        if (reasons.length) {
          const detail = document.createElement('div');
          detail.className = 'muted xs';
          detail.style.marginTop = '6px';
          detail.textContent = reasons.join(' · ');
          permOut.appendChild(detail);
        }
      } catch (err) {
        permOut.textContent = String(err);
      }
    });
  }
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
    "kpi_tools_unit": ("个工具", "tools"),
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
    "search_ph": (
        "按动作、路径、session、规则或错误信息检索...",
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
    "hourly_act": ("24 小时调用分布（点击柱条按小时筛选）", "24h Activity (click bar to filter)"),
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
    "l01_title": ("接入与协议 · Gateway & Protocol", "Gateway & Protocol"),
    "l02_title": ("对外能力 · Provided Capabilities", "Provided Capabilities"),
    "l03_title": ("会话与操作记录 · Sessions & History", "Sessions & Operation History"),
    "view_sessions": ("会话工作台", "Sessions"),
    "view_audit": ("审计时间线", "Audit Timeline"),
    "view_jobs": ("近期作业", "Recent Jobs"),
    "view_workflows": ("近期工作流", "Recent Workflows"),
    "view_permissions": ("目录权限", "Permissions"),
    "perm_title": (
        "目录读写权限管理（最长路径优先 · 保存即热生效）",
        "Directory Permissions (Longest-Prefix · Hot Reload)",
    ),
    "perm_scope_note": (
        "强拦截范围：fs.read/write/edit/list/search、rm 废纸篓守卫、"
        "以及 job/workflow 的工作目录与读写模式。"
        "注意：~/.ssh、~/.aws、~/.device-gateway 等密钥目录永久锁死不可放开；"
        "shell.exec 任意命令与 gui.js 桌面操作不经由本层拦截。",
        "Enforced across fs.* tools, rm trash guard, and job/workflow cwd+mode checks. "
        "Secret dirs (~/.ssh, ~/.device-gateway, etc.) are permanently locked. "
        "Arbitrary shell.exec commands and gui.js desktop actions are outside this guard.",
    ),
    "perm_add_btn": ("保存规则", "Save Rule"),
    "perm_path_ph": (
        "输入目录路径，例如 ~/dev/my-project 或 ~/Documents",
        "Directory path, e.g. ~/dev/my-project",
    ),
    "perm_note_ph": ("备注（可选）", "Note (optional)"),
    "perm_none": ("禁止", "Deny (none)"),
    "perm_read": ("只读", "Read-only"),
    "perm_rw": ("读写", "Read & Write"),
    "perm_del": ("删除", "Delete"),
    "perm_empty": (
        "尚未配置自定义目录规则，当前按 config.roots 与默认四区策略"
        "（~/.ssh 等密钥禁止，~/dev 等可写，~/Documents 等只读）运行。",
        "No custom directory rules yet. Falling back to config.roots and default 4-zone policy.",
    ),
    "perm_sim_title": (
        "路径权限试测（验证最长前缀命中与读/写/删实际结果）",
        "Path Access Simulator",
    ),
    "perm_sim_ph": (
        "输入任意文件或目录路径测试，如 ~/Documents/secret.txt",
        "Test any path, e.g. ~/Documents/secret.txt",
    ),
    "perm_sim_btn": ("试测", "Check"),
    "stack_drawer_p": ("展开 L1–L4 编排栈与全部", "Inspect L1–L4 Stack & All"),
    "stack_drawer_s": ("个工具详情", "Tools"),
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
        f"<title>{_esc(title)}</title><script>{_THEME_HEAD_JS}</script>"
        f"<style>{_DASHBOARD_CSS}</style></head>"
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
        pct = round(done_steps / total_steps * 100) if total_steps else 0
        fail_cls = " fail-card" if w["state"] in ("failed", "cancelled") else ""
        state_cls = f" state-{_esc(str(w['state']))}"

        ctrl = ""
        if w["state"] == "running":
            ctrl = (
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_wf'))}'>"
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
                f"<button type='button' class='pill-btn active' "
                f"data-open-job='{_esc(st['job_id'])}'>#{_esc(st['job_id'])}</button>"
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
        step_pill = _pill(f"{done_steps}/{total_steps} {t(lang, 'steps_lbl')}", "pill-muted")
        hit_pill = (
            _pill(f"{len(cache_hits)} {t(lang, 'cache_hit')}", "acc") if cache_hits else ""
        )
        meter_cls = "meter ok-meter" if w["state"] == "completed" else "meter"
        progress_bar = (
            f"<div class='{meter_cls}' style='margin-top:6px'>"
            f"<span style='width:{pct}%'></span></div>"
            if total_steps
            else ""
        )
        wf_dur = _fmt_elapsed(w.get("created_at"), w.get("finished_at"), str(w["state"]), lang)
        cards.append(
            f"<div class='wf-card{state_cls}{fail_cls}' id='wf-{_esc(w['id'])}'>"
            "<div class='panel-head' style='margin-bottom:6px'><div>"
            f"<code>{_esc(w['id'])}</code> "
            f"{'<strong>' + _esc(w['name']) + '</strong> ' if w.get('name') else ''}"
            f"{_state_pill(str(w['state']), lang)} {_pill(str(w['mode']), 'info')} "
            f"{step_pill} {hit_pill}"
            "</div><div class='actions'>"
            f"<span class='muted sm'>{_fmt_ts(w.get('created_at'))} · {wf_dur}</span>"
            f"{ctrl}</div></div>"
            f"{progress_bar}"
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
        "<div class='layer-card' style='margin-top:8px'>"
        "<div style='display:flex;justify-content:space-between;align-items:center;"
        "gap:12px;flex-wrap:wrap'>"
        f"<div><strong>{_esc(t(lang, 'empty_wf_t'))}</strong>"
        f"<div class='muted sm'>{_esc(t(lang, 'empty_wf_d'))}</div></div>"
        "<button type='button' class='btn btn-primary' onclick="
        "\"const l=document.getElementById('launcher');if(l){l.open=true;}\">"
        f"{_esc(t(lang, 'empty_wf_btn'))}</button></div></div>"
    )
    return (
        "<div class='panel' data-sec='workflows'>"
        f"<div class='panel-head'><h2>{_esc(t(lang, 'wf_h'))}</h2>"
        f"<span class='muted sm'>{len(workflows)}</span></div>{body}</div>"
    )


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
    zh = lang != "en"
    for j in jobs:
        fail_cls = " fail-card" if j["state"] in ("failed", "cancelled") else ""
        state_cls = f" state-{_esc(str(j['state']))}"
        lineage: list[str] = []
        if j.get("profile"):
            lineage.append(_pill(f"profile:{j['profile']}", "acc"))
        if j.get("skill"):
            lineage.append(_pill(f"skill:{j['skill']}", "info"))
        if j.get("parent_job_id"):
            pid = _esc(j["parent_job_id"])
            lineage.append(
                f"<button type='button' class='pill-btn active' data-open-job='{pid}'>"
                f"{_esc(t(lang, 'resumed_from'))} #{pid}</button>"
            )
        if j.get("session_id"):
            lineage.append(_pill(f"sid:{j['session_id']}", "pill-muted"))
        if j.get("branch"):
            lineage.append(_pill(f"branch:{j['branch']}", "pill-muted"))
        if j.get("request_id"):
            lineage.append(_pill(f"req:{j['request_id']}", "pill-muted"))
        if j.get("output_schema"):
            lineage.append(_pill("output_schema", "warn"))
        if j.get("model"):
            lineage.append(_pill(f"model:{j['model']}", "pill-muted"))
        if j.get("effort"):
            lineage.append(_pill(f"effort:{j['effort']}", "pill-muted"))

        btns: list[str] = []
        if j["state"] in ("running", "queued"):
            btns.append(
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_job'))}'>"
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
        prompt_preview = clean_prompt_preview(str(j.get("prompt") or ""), 170)
        result_snippet = (
            clean_prompt_preview(str(j.get("result") or ""), 150)
            if j.get("state") in ("done", "completed") and j.get("result")
            else ""
        )
        err_kind = (
            _pill(str(j["error_kind"]), "bad")
            if j.get("state") == "failed" and j.get("error_kind")
            else ""
        )
        err_line = _err_line(j)
        j_dur = _fmt_elapsed(
            j.get("started_at") or j.get("created_at"), j.get("finished_at"), str(j["state"]), lang
        )
        exit_pill = (
            _pill(f"exit {j['exit_code']}", "pill-muted")
            if j.get("exit_code") is not None
            else ""
        )
        cards.append(
            f"<div class='job-card{state_cls}{fail_cls}' id='job-{_esc(j['id'])}'>"
            "<div class='panel-head' style='margin-bottom:4px'><div>"
            f"<code>{_esc(j['id'])}</code> · <strong>{_esc(j['agent'])}</strong> "
            f"{_state_pill(str(j['state']), lang)} {err_kind} "
            f"{_pill(str(j.get('mode') or 'workspace_write'), 'info')} {exit_pill}"
            "</div><div class='actions'>"
            f"<span class='muted sm'>{_fmt_ts(j.get('created_at'))} · {j_dur}</span>"
            f"{''.join(btns)}</div></div>"
            + (f"<div class='meta-pills'>{''.join(lineage)}</div>" if lineage else "")
            + (
                f"<div class='preview-line'><span class='muted xs'>"
                f"{'任务' if zh else 'Task'}:</span> {_esc(prompt_preview)}</div>"
                if prompt_preview
                else ""
            )
            + (
                f"<div class='preview-line preview-out'><span class='muted xs'>"
                f"{'结果' if zh else 'Result'}:</span> {_esc(result_snippet)}</div>"
                if result_snippet
                else ""
            )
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
    return (
        "<div class='panel' data-sec='jobs'>"
        f"<div class='panel-head'><h2>{_esc(t(lang, 'jobs_h'))}</h2>"
        f"<span class='muted sm'>{len(jobs)}</span></div>{body}</div>"
    )


def _render_telemetry_strip(
    summary: dict[str, Any], lang: str
) -> str:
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
        tot_h = max(12, round(tot / max_h * 54))
        fail_h = round(fail_n / tot * tot_h) if fail_n else 0
        ok_h = max(0, tot_h - fail_h)
        title = (
            f"{hr:02d}:00–{hr:02d}:59 · {tot} {'次调用' if zh else 'calls'}"
            + (f" ({fail_n} {'异常' if zh else 'failed'})" if fail_n else "")
        )
        segs = (
            (f"<span class='hbar-fail' style='height:{fail_h}px'></span>" if fail_h else "")
            + (f"<span class='hbar-ok' style='height:{ok_h}px'></span>" if ok_h else "")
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
    _ = available_days
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    prev_day, next_day = _adjacent_day(day, -1), _adjacent_day(day, 1)
    today_btn = (
        f"<a class='btn btn-sm btn-ghost' href='?day={_esc(today)}'>{_esc(t(lang, 'today'))}</a>"
        if day != today
        else ""
    )
    return (
        "<div class='actions' style='gap:4px'>"
        f"<a class='btn btn-sm btn-ghost' href='?day={_esc(prev_day)}' "
        f"title='{_esc(t(lang, 'prev'))}'>&lsaquo;</a>"
        "<form method='get' action='' class='inline-form'>"
        f"<input type='date' name='day' value='{_esc(day)}' onchange='this.form.submit()' "
        "style='height:26px;padding:0 8px;font-size:12px'>"
        "</form>"
        f"<a class='btn btn-sm btn-ghost' href='?day={_esc(next_day)}' "
        f"title='{_esc(t(lang, 'next'))}'>&rsaquo;</a>"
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
                f"<a class='btn btn-sm' href='?day={_esc(day)}&limit={next_lim}'>"
                f"{'加载更多' if zh else 'Load more'}</a>"
            )
    if shell_commands_logged:
        redact_pill = _pill("Shell 命令明文" if zh else "Shell cmds logged", "warn")
    elif viewer_local:
        redact_pill = _pill(
            "本地审查 · 密钥脱敏" if zh else "Local view · secrets masked", "ok"
        )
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
        if (
            prev_epoch is not None
            and cur_epoch is not None
            and abs(prev_epoch - cur_epoch) >= 300
        ):
            gap_txt = _gap_label(abs(prev_epoch - cur_epoch), lang)
            rows.append(
                f"<tr class='gap-row'><td colspan='3'>── {_esc(gap_txt)} ──</td></tr>"
            )
        prev_epoch = cur_epoch

        ok_flag = item["ok"]
        cat = item["category"]
        tool = item["tool"]
        rule_html = _pill(f"rule: {item['rule']}", "bad") if item["rule"] else ""
        chips_html: list[str] = []
        for kind, lbl, fval in item["chips"]:
            if kind == "session":
                chips_html.append(
                    f"<button type='button' class='pill-btn' data-asession='{_esc(fval)}'>"
                    f"{_esc(lbl)}</button>"
                )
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
                if fval in (restored_snapshots or ()):
                    chips_html.append(_pill("已还原" if zh else "Restored", "ok"))
                else:
                    chips_html.append(
                        f"<form method='post' action='?day={_esc(day)}' class='inline-form' "
                        f"data-confirm='{_esc(t(lang, 'confirm_undo'))}'>"
                        "<input type='hidden' name='action' value='undo_snapshot'>"
                        f"<input type='hidden' name='snapshot_id' value='{_esc(fval)}'>"
                        "<button type='submit' class='btn btn-sm'>"
                        f"{'一键还原' if zh else 'Undo'}</button></form>"
                    )
            else:
                chips_html.append(_pill(lbl, "pill-muted"))

        err_box = ""
        if not ok_flag and (item["error_headline"] or rule_html):
            err_box = (
                "<div class='err-inline'>"
                f"{rule_html} {_esc(item['error_headline'])}</div>"
            )

        drawer_parts: list[str] = []
        if item["raw_args_json"]:
            drawer_parts.append(f"<pre class='term'>{_esc(item['raw_args_json'])}</pre>")
        if item["error_full"] and item["error_full"] != item["error_headline"]:
            drawer_parts.append(
                f"<pre class='term'># Error\n{_esc(item['error_full'])}</pre>"
            )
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
        status_html = (
            "" if ok_flag else f"<div style='margin-top:4px'>{_state_pill('False', lang)}</div>"
        )
        rows.append(
            f"<tr class='audit-row{'' if ok_flag else ' fail'}' "
            f"data-tool='{_esc(tool)}' data-ok='{'1' if ok_flag else '0'}' "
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
            f"<div class='act-sum'>{_esc(item['summary'])}</div>"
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
    empty_audit = f"<tr><td colspan='3' class='empty-cell'>{_esc(t(lang, 'no_audit'))}</td></tr>"
    tbody = ("".join(rows) + empty_filter_row) if rows else empty_audit
    cats = summary["categories"]
    nav_html = _render_date_nav(day, available_days, lang) if show_date_nav else ""

    return (
        "<div class='panel hide' id='audit-panel' data-view-panel='audit'>"
        "<div class='panel-head'>"
        "<div class='actions'>"
        f"<h2>{_esc(t(lang, 'audit_h'))} ({_esc(day)} {_esc(tz_lbl)})</h2>"
        f"{trunc_pill}{redact_pill}</div>"
        f"{nav_html}</div>"
        f"{telem_html}{alert_html}"
        "<div class='form-row' style='margin-bottom:8px'>"
        f"<input id='audit-q' type='text' placeholder='{_esc(t(lang, 'search_ph'))}' "
        "style='min-width:240px;flex:1'>"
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
        "<button type='button' id='collapse-polls-btn' class='btn'>"
        f"{_esc(t(lang, 'fold_polls'))}</button>"
        "<button type='button' id='sort-dur-btn' class='btn'>"
        f"{_esc(t(lang, 'sort_dur'))}</button>"
        "</div>"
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
        shell_pill = _pill(
            "本地审查 · 密钥脱敏" if zh else "Local view · secrets masked", "ok"
        )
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
    roots_title = ", ".join(roots) if roots else ("无" if zh else "none")
    roots_pill = _pill(
        f"{len(roots)} {'个文件根目录' if zh else 'FS roots'}",
        "ok" if roots else "warn",
    )

    dev = snapshot["device"]
    os_info, disk = dev["os"], dev["disk"]
    free_gb = round(disk["freeBytes"] / (1024**3), 1)
    host_meta = (
        f"{os_info['platform']} {os_info['productVersion']} ({os_info['arch']}) · "
        f"{t(lang, 'uptime')} {_fmt_uptime(int(dev['uptimeSeconds']), lang)} · "
        f"{t(lang, 'disk')} {disk['usedPercent']}% ({free_gb} GB {t(lang, 'free')})"
    )
    client_sum = (
        f"{len(clients)} {'客户端' if zh else 'clients'}"
        if clients
        else ("0 客户端" if zh else "0 clients")
    )
    return (
        "<details id='layer-protocol' class='layer-sec layer-fold'>"
        "<summary class='layer-head'>"
        "<div class='layer-title'>"
        "<span class='layer-caret'>▸</span>"
        f"<span>{_esc(t(lang, 'l01_title'))}</span>"
        f"<span class='xs'>· {_esc(client_sum)} · {_esc(local_listen or 'localhost')}</span>"
        "</div></summary>"
        "<div class='layer-fold-body'><div class='proto-grid'>"
        "<div class='proto-card'>"
        f"<div class='proto-label'>{'入口协议与宿主机' if zh else 'Ingress & Host'}</div>"
        f"<div class='proto-val'>{_pill(transport, 'info')}</div>"
        f"<div class='sm'><code>{_esc(public_url + mcp_path if public_url else mcp_path)}</code>"
        "</div>"
        f"<div class='muted xs'>{_esc(host_meta)}</div>"
        "</div>"
        "<div class='proto-card'>"
        f"<div class='proto-label'>{'认证协议与授权客户端' if zh else 'Auth & Clients'}</div>"
        f"<div class='proto-val'>{auth_badge}</div>"
        f"<div class='meta-pills' style='margin-top:2px'>{client_chips}</div>"
        f"<div class='muted xs'>{_esc(tok_summary)}</div>"
        "</div>"
        "<div class='proto-card'>"
        f"<div class='proto-label'>{'安全边界与策略护栏' if zh else 'Guardrails & Policy'}</div>"
        f"<div class='meta-pills' style='margin-top:2px' title='{_esc(roots_title)}'>"
        f"{roots_pill}"
        + (_pill("rm → ~/.Trash", "ok") if rm_trash else "")
        + _pill(f"{deny_n} {'条拒绝规则' if zh else 'deny rules'}", "info" if deny_n else "")
        + shell_pill
        + _pill("30d JSONL", "pill-muted")
        + "</div></div></div></div></details>"
    )


def _render_capabilities_layer(snapshot: dict[str, Any], lang: str) -> str:
    zh = lang != "en"
    tools = snapshot["tools"]
    domains = build_capability_domains(snapshot, lang)
    native_n = sum(1 for item in tools if item["native"])
    mount_n = len(tools) - native_n

    cards: list[str] = []
    for dom in domains:
        dom_tools = dom["tools"]
        st = str(dom["status"])
        if st in ("ready", "connected"):
            st_pill = _state_pill("READY" if st == "ready" else "connected", lang)
        elif st in ("limited", "restarting"):
            st_pill = _pill(
                ("受限/未配置" if zh else "Limited")
                if st == "limited"
                else _STATE_ZH.get(st, st) if zh else st,
                "warn",
            )
        else:
            st_pill = _state_pill(st, lang)

        tool_tags = "".join(
            f"<span class='cap-tool-tag'>{_esc(item['name'])}</span>"
            for item in dom_tools[:6]
        )
        if len(dom_tools) > 6:
            tool_tags += f"<span class='cap-tool-tag muted'>+{len(dom_tools) - 6}</span>"

        hl_pills = "".join(_pill(h, "") for h in dom["highlights"])
        ro_rw = (
            f"{len(dom_tools)} {'个工具' if zh else 'tools'} · "
            f"{dom['read_only_count']} {'只读' if zh else 'RO'} / "
            f"{dom['write_count']} {'可写' if zh else 'RW'}"
        )
        cards.append(
            "<div class='cap-card'>"
            "<div class='cap-head'>"
            f"<div><strong>{_esc(dom['title'])}</strong>"
            f"<div class='cap-proto'>{_pill(dom['protocol'], 'acc')}"
            f"<code>{_esc(dom['backend'])}</code></div></div>"
            f"{st_pill}</div>"
            f"<div class='muted xs'>{_esc(ro_rw)}</div>"
            + (f"<div class='meta-pills' style='margin-top:0'>{hl_pills}</div>" if hl_pills else "")
            + (f"<div class='cap-tools'>{tool_tags}</div>" if tool_tags else "")
            + "</div>"
        )

    stack_drawer = (
        "<details class='stack-drawer'>"
        f"<summary>{_esc(t(lang, 'stack_drawer_p'))} {len(tools)} "
        f"{_esc(t(lang, 'stack_drawer_s'))}</summary>"
        f"{_render_stack_section(snapshot, lang)}"
        "</details>"
    )
    cap_summary = (
        f"共 {len(tools)} 个工具 · {native_n} 原生 + {mount_n} 挂载"
        if zh
        else f"{len(tools)} tools · {native_n} native + {mount_n} mounted"
    )
    ready_n = sum(1 for d in domains if str(d["status"]) in ("ready", "connected"))
    dom_sum = f" · {ready_n}/{len(domains)} {'就绪' if zh else 'ready'}" if domains else ""
    return (
        "<details id='layer-capabilities' class='layer-sec layer-fold'>"
        "<summary class='layer-head'>"
        "<div class='layer-title'>"
        "<span class='layer-caret'>▸</span>"
        f"<span>{_esc(t(lang, 'l02_title'))}</span>"
        f"<span class='xs'>· {_esc(cap_summary)}{_esc(dom_sum)}</span>"
        "</div></summary>"
        f"<div class='layer-fold-body'><div class='cap-grid'>{''.join(cards)}</div>"
        f"{stack_drawer}</div></details>"
    )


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
    cat = item["category"]
    tool = item["tool"]
    sid_map = job_sid_map or {}
    rule_html = _pill(f"rule: {item['rule']}", "bad") if item["rule"] else ""
    chip_parts: list[str] = []
    for kind, lbl, fval in item["chips"]:
        if kind in ("session", "win", "pid"):
            continue
        if kind == "masked":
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
        elif kind == "snapshot":
            if fval in (restored_snapshots or ()):
                chip_parts.append(_pill("已还原" if zh else "Restored", "ok"))
            elif day:
                chip_parts.append(
                    f"<form method='post' action='?day={_esc(day)}' class='inline-form' "
                    f"data-confirm='{_esc(t(lang, 'confirm_undo'))}'>"
                    "<input type='hidden' name='action' value='undo_snapshot'>"
                    f"<input type='hidden' name='snapshot_id' value='{_esc(fval)}'>"
                    "<button type='submit' class='btn btn-sm'>"
                    f"{'一键还原' if zh else 'Undo'}</button></form>"
                )
    chips_html = "".join(chip_parts)
    err_box = (
        f"<div class='err-inline'>{rule_html} {_esc(item['error_headline'])}</div>"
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
    fail_pill = "" if ok_flag else _state_pill("False", lang)
    return (
        f"<div class='tl-item{'' if ok_flag else ' fail'}' "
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
        f"<div class='act-sum'>{_esc(item['summary'])}</div>"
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
    ctx_pills = "".join(_pill(c, "pill-muted") for c in s["context_chips"])

    # Action controls for active/failed jobs or workflows
    ctrl_btns: list[str] = []
    if s["kind"] == "job":
        latest_j = s["job_turns"][-1]
        if latest_j["state"] in ("running", "queued"):
            ctrl_btns.append(
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_job'))}'>"
                "<input type='hidden' name='action' value='cancel_job'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"<input type='hidden' name='job_id' value='{_esc(latest_j['id'])}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
        if latest_j.get("session_id"):
            ctrl_btns.append(
                f"<button type='button' class='btn btn-sm' "
                f"data-resume-job='{_esc(latest_j['id'])}'>"
                f"{_esc(t(lang, 'resume_job'))}</button>"
            )
    elif s["kind"] == "workflow" and s.get("workflow_data"):
        wf = s["workflow_data"]
        if wf["state"] == "running":
            ctrl_btns.append(
                "<form method='post' action='' class='inline-form' "
                f"data-confirm='{_esc(t(lang, 'confirm_cancel_wf'))}'>"
                "<input type='hidden' name='action' value='cancel_workflow'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"<input type='hidden' name='workflow_id' value='{_esc(wf['id'])}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>{_esc(t(lang, 'cancel'))}"
                "</button></form>"
            )
        elif wf["state"] in ("failed", "cancelled"):
            ctrl_btns.append(
                "<form method='post' action='' class='inline-form'>"
                "<input type='hidden' name='action' value='resume_workflow'>"
                f"<input type='hidden' name='day' value='{_esc(day)}'>"
                f"<input type='hidden' name='workflow_id' value='{_esc(wf['id'])}'>"
                f"<button type='submit' class='btn btn-primary btn-sm'>"
                f"{_esc(t(lang, 'resume_wf'))}</button></form>"
            )

    # Spotlight box
    spot = s["latest_step"]
    spot_cls = " err" if not spot["ok"] else (" live" if s["is_live"] else "")
    spot_lbl = t(lang, "spot_live") if s["is_live"] else t(lang, "spot_latest")
    spot_extra = ""
    if spot.get("error_headline"):
        spot_extra = f"<div class='err-inline'>{_esc(spot['error_headline'])}</div>"
    elif spot.get("result_snippet"):
        spot_extra = (
            f"<div class='muted sm' style='margin-top:4px'>{_esc(spot['result_snippet'])}</div>"
        )
    spotlight = (
        f"<div class='spotlight-box{spot_cls}'>"
        "<div class='act-head'>"
        f"{_pill(spot_lbl, 'ok' if s['is_live'] else ('bad' if not spot['ok'] else 'acc'))}"
        f"<code>{_esc(spot['time_str'])}</code>"
        f"<strong>{_esc(spot['action_label'])}</strong>"
        f"<code class='tool-code'>{_esc(spot['tool'])}</code></div>"
        f"<div class='act-sum'>{_esc(spot['summary'])}</div>"
        f"{spot_extra}</div>"
    )

    # History body by session kind
    history_html = ""
    if s["kind"] in ("gui_session", "direct_burst"):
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
            for i, item in enumerate(steps, start=1)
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
            "<button type='button' class='btn btn-sm' data-tl-order='1' data-order='asc'>"
            f"{_esc(t(lang, 'order_asc'))}</button>"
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
                + (
                    f"<pre class='term'># Output / Log\n{_esc(out_txt)}</pre>"
                    if out_txt
                    else ""
                )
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
    return (
        f"<div class='sess-detail{'' if visible else ' hide'}' data-sid-panel='{_esc(s['id'])}'>"
        "<div class='sess-detail-head'><div>"
        "<div class='act-head'>"
        f"{_pill(s['kind_label'], 'acc')}"
        f"<h3>{_esc(s['title'])}</h3>"
        f"{_pill(status_label, status_tone)}</div>"
        f"<div class='meta-pills'>{_pill(s['time_range'], 'pill-muted')}"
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
        return (
            "<div data-view-panel='sessions'>"
            f"{kpis}"
            "<div style='text-align:center;padding:36px 12px'>"
            f"<div class='muted'>{_esc(t(lang, 'no_sessions'))}</div></div></div>"
        )

    cards_html: list[str] = []
    details_html: list[str] = []
    for idx, s in enumerate(sessions):
        dur_lbl, _, _ = format_duration_ms(s["total_duration_ms"])
        tools_used = {
            *(st["tool"] for st in s.get("steps") or []),
            *(st["tool"] for st in s.get("audit_steps") or []),
        }
        search_blob = " ".join(
            [
                s["title"],
                s["summary"],
                s["kind_label"],
                *s["context_chips"],
                *tools_used,
            ]
        )
        fail_badge = (
            _pill(f"{s['failed_count']}!", "bad") if s["failed_count"] > 0 else ""
        )
        cards_html.append(
            f"<button type='button' class='sess-card st-{_esc(s['status'])}"
            f"{' active' if idx == 0 else ''}' "
            f"data-sid='{_esc(s['id'])}' data-skind='{_esc(s['kind'])}' "
            f"data-sstatus='{_esc(s['status'])}' data-stext='{_esc(search_blob)}'>"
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

    filter_pills = (
        "<div class='actions' style='gap:5px'>"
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
        f"<button type='button' class='pill-btn' data-sf='error'>"
        f"{_esc(t(lang, 'sf_err'))}</button>"
        "</div>"
    )

    return (
        "<div data-view-panel='sessions'>"
        f"{kpis}"
        "<div class='session-workspace'>"
        "<div class='session-list-pane'>"
        f"<input id='sess-q' type='text' placeholder='{_esc(t(lang, 'sess_search_ph'))}'>"
        f"{filter_pills}"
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

    datalist_opts = "".join(f"<option value='{_esc(p)}'>" for p in suggested)
    unset_lbl = "未设置（按四区基线）" if zh else "unset (4-zone baseline)"
    baseline = f"{'当前' if zh else 'Active'} config.roots: " + (
        ", ".join(roots) if roots else unset_lbl
    )

    add_form = (
        f"<form method='post' action='?day={_esc(day)}' class='row' "
        "style='gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap'>"
        "<input type='hidden' name='action' value='upsert_path_rule'>"
        "<input type='hidden' name='view' value='permissions'>"
        "<input type='text' name='path' list='dg-suggested-paths' required "
        f"placeholder='{_esc(t(lang, 'perm_path_ph'))}' "
        "style='flex:2;min-width:240px'>"
        f"<datalist id='dg-suggested-paths'>{datalist_opts}</datalist>"
        "<select name='access' style='min-width:120px'>"
        f"<option value='read_write'>{_esc(t(lang, 'perm_rw'))}</option>"
        f"<option value='read'>{_esc(t(lang, 'perm_read'))}</option>"
        f"<option value='none'>{_esc(t(lang, 'perm_none'))}</option>"
        "</select>"
        "<input type='text' name='note' maxlength='200' "
        f"placeholder='{_esc(t(lang, 'perm_note_ph'))}' style='flex:1;min-width:140px'>"
        f"<button type='submit' class='btn btn-primary'>{_esc(t(lang, 'perm_add_btn'))}</button>"
        "</form>"
    )

    def _access_pill(acc: str) -> str:
        if acc == "read_write":
            return _pill(t(lang, "perm_rw"), "ok")
        if acc == "read":
            return _pill(t(lang, "perm_read"), "warn")
        return _pill(t(lang, "perm_none"), "bad")

    def _switch_btn(path_val: str, target_acc: str, label: str, cur_acc: str) -> str:
        if target_acc == cur_acc:
            return ""
        return (
            f"<form method='post' action='?day={_esc(day)}' class='inline-form'>"
            "<input type='hidden' name='action' value='upsert_path_rule'>"
            "<input type='hidden' name='view' value='permissions'>"
            f"<input type='hidden' name='path' value='{_esc(path_val)}'>"
            f"<input type='hidden' name='access' value='{_esc(target_acc)}'>"
            f"<button type='submit' class='btn btn-sm'>{_esc(label)}</button></form>"
        )

    rows_html: list[str] = []
    for r in rules:
        p = str(r.get("path") or "")
        acc = str(r.get("access") or "none")
        note = str(r.get("note") or "")
        missing_badge = (
            "" if r.get("exists", True) else f" {_pill('不存在' if zh else 'missing', 'warn')}"
        )
        zone_badge = _pill(str(r.get("zone") or ""), "pill-muted")
        actions = "".join(
            [
                _switch_btn(p, "read_write", t(lang, "perm_rw"), acc),
                _switch_btn(p, "read", t(lang, "perm_read"), acc),
                _switch_btn(p, "none", t(lang, "perm_none"), acc),
                f"<form method='post' action='?day={_esc(day)}' class='inline-form'>"
                "<input type='hidden' name='action' value='delete_path_rule'>"
                "<input type='hidden' name='view' value='permissions'>"
                f"<input type='hidden' name='path' value='{_esc(p)}'>"
                f"<button type='submit' class='btn btn-danger btn-sm'>"
                f"{_esc(t(lang, 'perm_del'))}</button></form>",
            ]
        )
        rows_html.append(
            "<tr>"
            f"<td><code class='mono'>{_esc(p)}</code>{missing_badge} {zone_badge}</td>"
            f"<td>{_access_pill(acc)}</td>"
            f"<td class='muted xs'>{_esc(note or '-')}</td>"
            f"<td><div class='row' style='gap:6px;flex-wrap:wrap'>{actions}</div></td>"
            "</tr>"
        )

    table_html = (
        "<table><thead><tr>"
        f"<th>{'目录路径' if zh else 'Directory Path'}</th>"
        f"<th>{'权限' if zh else 'Access'}</th>"
        f"<th>{'备注' if zh else 'Note'}</th>"
        f"<th>{'快捷切换' if zh else 'Actions'}</th>"
        f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
        if rows_html
        else f"<div class='muted xs' style='padding:10px 0'>{_esc(t(lang, 'perm_empty'))}</div>"
    )

    sim_html = (
        "<div class='telem-card' style='margin-top:14px'>"
        f"<div class='telem-head'><strong>{_esc(t(lang, 'perm_sim_title'))}</strong></div>"
        "<form id='perm-check-form' class='row' style='gap:8px;align-items:center'>"
        f"<input type='text' id='perm-check-input' placeholder='{_esc(t(lang, 'perm_sim_ph'))}' "
        "style='flex:1;min-width:240px'>"
        f"<button type='submit' class='btn'>{_esc(t(lang, 'perm_sim_btn'))}</button>"
        "</form>"
        "<div id='perm-check-out' class='hide' style='margin-top:10px'></div>"
        "</div>"
    )

    return (
        "<div class='panel'>"
        "<div class='telem-head' style='margin-bottom:8px'>"
        f"<strong>{_esc(t(lang, 'perm_title'))}</strong>"
        f"<span class='muted xs'>{_esc(baseline)}</span>"
        "</div>"
        f"<div class='muted xs' style='margin-bottom:12px'>{_esc(t(lang, 'perm_scope_note'))}</div>"
        f"{add_form}"
        f"{table_html}"
        f"{sim_html}"
        "</div>"
    )


def _render_sessions_layer(snapshot: dict[str, Any], day: str, lang: str) -> str:
    entries = snapshot["audit_entries"]
    jobs = snapshot["jobs"]
    workflows = snapshot["workflows"]
    audit_total = snapshot.get("audit_total")
    display_total = audit_total if isinstance(audit_total, int) else len(entries)
    shell_logged = bool(
        (snapshot.get("protocol") or {}).get(
            "shell_commands_logged", snapshot.get("shell_commands_logged", False)
        )
    )
    viewer_local = bool(
        (snapshot.get("protocol") or {}).get(
            "viewer_local", snapshot.get("viewer_local", True)
        )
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
    failed_calls = sum(1 for e in entries if e.get("ok") is not True)
    explorer_html = _render_session_explorer(
        sessions,
        job_sid_map,
        day,
        display_total,
        failed_calls,
        lang,
        restored_snapshots=restored_set,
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
    )
    jobs_html = (
        f"<div data-view-panel='jobs' class='hide'>"
        f"{_render_jobs_section(jobs, day, lang)}</div>"
    )
    wfs_html = (
        f"<div data-view-panel='workflows' class='hide'>"
        f"{_render_workflows_section(workflows, day, lang)}</div>"
    )
    rules_n = len(snapshot.get("path_rules") or [])
    perms_html = (
        f"<div data-view-panel='permissions' class='hide'>"
        f"{_render_permissions_section(snapshot, day, lang)}</div>"
    )

    view_tabs = (
        "<div class='view-tabs' role='tablist'>"
        "<button type='button' role='tab' aria-selected='true' class='tab active' "
        "data-view='sessions'>"
        f"{_esc(t(lang, 'view_sessions'))} ({len(sessions)})</button>"
        "<button type='button' role='tab' aria-selected='false' class='tab' data-view='audit'>"
        f"{_esc(t(lang, 'view_audit'))} ({display_total})</button>"
        "<button type='button' role='tab' aria-selected='false' class='tab' data-view='jobs'>"
        f"{_esc(t(lang, 'view_jobs'))} ({len(jobs)})</button>"
        "<button type='button' role='tab' aria-selected='false' class='tab' "
        "data-view='workflows'>"
        f"{_esc(t(lang, 'view_workflows'))} ({len(workflows)})</button>"
        "<button type='button' role='tab' aria-selected='false' class='tab' "
        "data-view='permissions'>"
        f"{_esc(t(lang, 'view_permissions'))} ({rules_n})</button>"
        "</div>"
    )

    return (
        "<section id='layer-sessions' class='layer-sec'>"
        "<div class='layer-head' style='margin-bottom:14px'>"
        "<div class='layer-title'>"
        f"{view_tabs}"
        f"<span class='muted xs'>{_esc(tz_lbl)}</span>"
        "</div>"
        f"{_render_date_nav(day, snapshot['available_days'], lang)}</div>"
        f"{explorer_html}{audit_html}{jobs_html}{wfs_html}{perms_html}</section>"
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
    """Render the localized 3-layer top-down DeviceGateway operations & audit console."""
    dev = snapshot["device"]
    flash_html = ""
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

    logout_btn = (
        "<form method='post' action='' class='inline-form'>"
        "<input type='hidden' name='action' value='logout'>"
        f"<button type='submit' class='btn btn-ghost'>{_esc(t(lang, 'lock_btn'))}</button></form>"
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
    page_title = (
        f"{_esc(t(lang, 'console_title'))} ({_esc(dev_label)})"
        if dev_label
        else _esc(t(lang, "console_title"))
    )
    brand_h1 = f"DeviceGateway — {_esc(dev_label)}" if dev_label else "DeviceGateway"

    return (
        f"<!doctype html><html lang='{html_lang}'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{page_title}</title><script>{_THEME_HEAD_JS}</script>"
        f"<style>{_DASHBOARD_CSS}</style></head><body>"
        "<header class='topbar'><div class='topbar-inner'>"
        "<div class='top-left'>"
        "<div class='brand'><span class='dot pulse'></span>"
        f"<h1>{brand_h1}</h1>"
        f"<span class='muted xs'>v{_esc(snapshot['version'])}</span></div></div>"
        "<div class='actions'>"
        f"<button type='button' id='open-launcher' class='btn btn-primary'>"
        f"{_esc(t(lang, 'launch_btn'))}</button>"
        f"<button type='button' id='auto-btn' class='btn btn-ghost'>"
        f"{_esc(t(lang, 'auto_off'))}</button>"
        f"<button type='button' id='theme-btn' class='btn btn-ghost'>"
        f"{_esc(t(lang, 'theme_light'))}</button>"
        f"{_lang_btn(lang)}"
        f"{logout_btn}</div></div></header>"
        "<div class='wrap'>"
        f"{flash_html}"
        f"{_render_launcher(snapshot, day, lang)}"
        "<div class='sys-strip'>"
        f"{_render_protocol_layer(snapshot, lang)}"
        f"{_render_capabilities_layer(snapshot, lang)}"
        "</div>"
        f"{_render_sessions_layer(snapshot, day, lang)}"
        f"</div><script>{_DASHBOARD_JS}</script></body></html>"
    )
