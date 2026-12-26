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

  const curUrl = new URL(location.href);
  if (curUrl.searchParams.has('msg') || curUrl.searchParams.has('err')) {
    curUrl.searchParams.delete('msg');
    curUrl.searchParams.delete('err');
    history.replaceState(null, '', curUrl.toString());
  }
  document.querySelectorAll('.flash-close').forEach((btn) => {
    btn.addEventListener('click', () => btn.closest('.flash')?.remove());
  });

  document.querySelectorAll('details.layer-fold[id]').forEach((el) => {
    const k = `dg_layer_open_${el.id}`;
    if (localStorage.getItem(k) === '1') el.open = true;
    el.addEventListener('toggle', () => {
      localStorage.setItem(k, el.open ? '1' : '0');
    });
  });

  document.querySelectorAll('form[data-confirm]').forEach((form) => {
    form.addEventListener('submit', (e) => {
      const msg = form.getAttribute('data-confirm');
      if (msg && !window.confirm(msg)) e.preventDefault();
    });
  });

  const copyText = async (txt) => {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(txt);
      return;
    }
    const ta = document.createElement('textarea');
    ta.value = txt;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  };

  document.addEventListener('click', async (e) => {
    const btn = e.target.closest?.('[data-copy]');
    if (!btn) return;
    const val = btn.getAttribute('data-copy') || '';
    const orig = btn.getAttribute('data-orig-label') || btn.textContent || '';
    if (!btn.hasAttribute('data-orig-label')) btn.setAttribute('data-orig-label', orig);
    try {
      await copyText(val);
      btn.textContent = isZh ? '✓ 已复制' : '✓ Copied';
      setTimeout(() => { btn.textContent = orig; }, 1500);
    } catch {
      btn.textContent = isZh ? '复制失败' : 'Failed';
      setTimeout(() => { btn.textContent = orig; }, 1500);
    }
  });

  const attachCopyBtn = (pre) => {
    if (!pre || pre.parentElement?.classList.contains('term-wrap')) return;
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
  };
  document.querySelectorAll('pre.term').forEach(attachCopyBtn);

  // Inline Snapshot Diff preview before Undo
  document.querySelectorAll('[data-diff-snap]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sid = btn.getAttribute('data-diff-snap');
      if (!sid) return;
      const container = btn.closest('td, .tl-item') || btn.parentElement;
      if (!container) return;
      let box = container.querySelector(`.diff-box[data-for="${sid}"]`);
      if (box) {
        box.classList.toggle('hide');
        return;
      }
      box = document.createElement('div');
      box.className = 'diff-box';
      box.setAttribute('data-for', sid);
      const pre = document.createElement('pre');
      pre.className = 'term';
      pre.textContent = isZh ? '正在加载快照 Diff...' : 'Loading snapshot diff...';
      box.appendChild(pre);
      container.appendChild(box);
      attachCopyBtn(pre);
      try {
        const basePath = location.pathname.replace(/\/+$/, '');
        const resp = await fetch(
          `${basePath}/diff?snapshot_id=${encodeURIComponent(sid)}`,
          { credentials: 'same-origin' }
        );
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          pre.textContent = data.error || `HTTP ${resp.status}`;
          return;
        }
        pre.textContent = data.diff || (isZh ? '(与快照内容完全一致，无差异)' : '(No changes vs snapshot)');
      } catch (err) {
        pre.textContent = String(err);
      }
    });
  });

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

  // Smart 5s auto-refresh via lightweight /api/state delta check before reloading HTML
  let timer = null;
  let baselineSig = root.getAttribute('data-state-sig') || '';
  const autoBtn = document.getElementById('auto-btn');
  const isUserEditing = () => {
    for (const id of ['launcher', 'add-node-drawer', 'connect-ai-drawer']) {
      const el = document.getElementById(id);
      if (el && el.open) return true;
    }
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
      timer = setInterval(async () => {
        if (isUserEditing()) {
          if (autoBtn) {
            autoBtn.textContent = isZh ? '5秒刷新: 暂停中' : 'Auto 5s: PAUSED';
          }
          return;
        }
        try {
          const basePath = location.pathname.replace(/\/+$/, '');
          const dayParam = new URLSearchParams(location.search).get('day') || '';
          const q = dayParam ? `?day=${encodeURIComponent(dayParam)}` : '';
          const resp = await fetch(`${basePath}/api/state${q}`, { credentials: 'same-origin' });
          if (resp.ok) {
            const st = await resp.json();
            if (st.sig && baselineSig && st.sig === baselineSig) {
              return;
            }
          }
        } catch {}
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
    if (l) { l.open = !l.open; if (l.open) l.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
  });

  const addNodeDrawer = document.getElementById('add-node-drawer');
  const connectAiDrawer = document.getElementById('connect-ai-drawer');
  document.getElementById('open-add-node')?.addEventListener('click', () => {
    if (!addNodeDrawer) return;
    addNodeDrawer.open = !addNodeDrawer.open;
    if (addNodeDrawer.open) {
      addNodeDrawer.scrollIntoView({ behavior: 'smooth', block: 'center' });
      document.getElementById('add-node-name')?.focus();
    }
  });
  document.querySelectorAll('[data-open-add-node]').forEach((b) => {
    b.addEventListener('click', () => {
      if (!addNodeDrawer) return;
      const prefill = b.getAttribute('data-open-add-node') || '';
      addNodeDrawer.open = true;
      const inp = document.getElementById('add-node-name');
      if (inp && prefill) inp.value = prefill;
      addNodeDrawer.scrollIntoView({ behavior: 'smooth', block: 'center' });
      (prefill ? document.getElementById('add-node-submit') : inp)?.focus();
    });
  });
  document.getElementById('open-connect-ai')?.addEventListener('click', () => {
    if (!connectAiDrawer) return;
    connectAiDrawer.open = !connectAiDrawer.open;
    if (connectAiDrawer.open) {
      connectAiDrawer.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  });
  document.getElementById('open-security-view')?.addEventListener('click', () => {
    if (document.querySelector('[data-view="security"]')) {
      setView('security');
      document.getElementById('layer-sessions')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  });

  const apiBase = () => location.pathname.replace(/\/+$/, '');

  // Self-service 1: Add Machine Wizard
  let nodeWatchTimer = null;
  const addNodeForm = document.getElementById('add-node-form');
  const addNodeOut = document.getElementById('add-node-out');
  if (addNodeForm && addNodeOut) {
    const mkCmdRow = (title, cmdTxt) => {
      const box = document.createElement('div');
      box.style.marginTop = '8px';
      const lbl = document.createElement('div');
      lbl.className = 'muted xs';
      lbl.textContent = title;
      const row = document.createElement('div');
      row.className = 'cmd-block';
      const c = document.createElement('code');
      c.textContent = cmdTxt;
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'btn btn-sm btn-primary';
      b.setAttribute('data-copy', cmdTxt);
      b.textContent = isZh ? '一键复制' : 'Copy';
      row.appendChild(c);
      row.appendChild(b);
      box.appendChild(lbl);
      box.appendChild(row);
      return box;
    };

    addNodeForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (nodeWatchTimer) { clearInterval(nodeWatchTimer); nodeWatchTimer = null; }
      const fd = new FormData(addNodeForm);
      const nodeName = String(fd.get('node_name') || '').trim();
      if (!nodeName) return;
      addNodeOut.classList.remove('hide');
      addNodeOut.textContent = isZh ? '正在签发一次性接入码...' : 'Issuing enrollment code...';
      try {
        const resp = await fetch(`${apiBase()}/api/self-service`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            action: 'issue_node_enroll',
            node_name: nodeName,
            hub_mode: fd.get('hub_mode') || 'read_only',
            max_mode: fd.get('max_mode') || 'normal',
            ttl_seconds: Number(fd.get('ttl_seconds') || 600),
          }),
        });
        const data = await resp.json();
        addNodeOut.textContent = '';
        if (!resp.ok || !data.ok) {
          const err = document.createElement('div');
          err.className = 'err-inline';
          err.textContent = data.error || `HTTP ${resp.status}`;
          addNodeOut.appendChild(err);
          return;
        }
        const liveBar = document.createElement('div');
        liveBar.className = 'flash flash-warn';
        liveBar.style.marginTop = '8px';
        liveBar.textContent = isZh
          ? `⏳ 已为节点 ${data.node_name} 生成单次接入码（有效期 ${Math.round(data.ttl_seconds / 60)} 分钟），正在等待目标机器执行命令连入...`
          : `⏳ Waiting for ${data.node_name} to run command and connect...`;
        addNodeOut.appendChild(liveBar);

        addNodeOut.appendChild(mkCmdRow(
          isZh ? '方式 A · 新机器一行全自动安装并接入（已装 mise 的 Mac / Linux 推荐）' : 'Option A · 1-line install + join + start (mise)',
          data.mise_install_cmd
        ));
        addNodeOut.appendChild(mkCmdRow(
          isZh ? '方式 B · 新机器一行安装并接入（使用 uv tool，适合普通 Linux 云服务器）' : 'Option B · 1-line install + join + start (uv tool)',
          data.uv_install_cmd
        ));
        addNodeOut.appendChild(mkCmdRow(
          isZh ? '方式 C · 已安装 dg 的机器仅注册并启动' : 'Option C · Existing dg binary (join + up)',
          data.join_only_cmd
        ));
        addNodeOut.appendChild(mkCmdRow(
          isZh ? '该节点专属物理隔离 MCP 地址（连入后可粘贴至 Gemini / Claude）' : 'Isolated Per-Node MCP URL',
          data.isolated_mcp_url
        ));

        nodeWatchTimer = setInterval(async () => {
          try {
            const sr = await fetch(`${apiBase()}/api/state`, { credentials: 'same-origin' });
            if (!sr.ok) return;
            const st = await sr.json();
            if (Array.isArray(st.onlineNodes) && st.onlineNodes.includes(data.node_name)) {
              clearInterval(nodeWatchTimer);
              nodeWatchTimer = null;
              liveBar.className = 'flash flash-ok';
              liveBar.textContent = isZh
                ? `✓ 节点 ${data.node_name} 已成功建立反向连接上线！刷新页面即可在节点列表中管理。`
                : `✓ Node ${data.node_name} is now ONLINE!`;
            }
          } catch {}
        }, 2500);
      } catch (err) {
        addNodeOut.textContent = String(err);
      }
    });
  }

  // Self-service 2: 1-Click 90s Pairing Code Generator
  let pairTick = null;
  const pairBtn = document.getElementById('issue-pair-btn');
  const pairOut = document.getElementById('pair-code-out');
  if (pairBtn && pairOut) {
    pairBtn.addEventListener('click', async () => {
      if (pairTick) { clearInterval(pairTick); pairTick = null; }
      pairOut.classList.remove('hide');
      pairOut.textContent = isZh ? '正在生成...' : 'Generating...';
      try {
        const resp = await fetch(`${apiBase()}/api/self-service`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: 'issue_pair_code', ttl_seconds: 90 }),
        });
        const data = await resp.json();
        pairOut.textContent = '';
        if (!resp.ok || !data.ok) {
          pairOut.textContent = data.error || `HTTP ${resp.status}`;
          return;
        }
        const badge = document.createElement('span');
        badge.className = 'pair-display';
        badge.textContent = data.code;
        const cpBtn = document.createElement('button');
        cpBtn.type = 'button';
        cpBtn.className = 'btn btn-sm btn-primary';
        cpBtn.setAttribute('data-copy', data.code);
        cpBtn.textContent = isZh ? '复制配对码' : 'Copy Code';
        const remSpan = document.createElement('span');
        remSpan.className = 'muted xs';
        pairOut.appendChild(badge);
        pairOut.appendChild(cpBtn);
        pairOut.appendChild(remSpan);
        try { await copyText(data.code); } catch {}
        let left = Number(data.ttl_seconds || 90);
        const renderRem = () => {
          remSpan.textContent = left > 0
            ? (isZh ? `单次有效 · ${left}s 后过期（已自动复制）` : `Single-use · expires in ${left}s`)
            : (isZh ? '已过期，请重新生成' : 'Expired');
        };
        renderRem();
        pairTick = setInterval(() => {
          left -= 1;
          renderRem();
          if (left <= 0 && pairTick) { clearInterval(pairTick); pairTick = null; }
        }, 1000);
      } catch (err) {
        pairOut.textContent = String(err);
      }
    });
  }

  // Self-service 3: Owner Password Rotation & Cryptographic Generator
  const pwForm = document.getElementById('pw-change-form');
  const genPwBtn = document.getElementById('gen-pw-btn');
  const newPwInput = document.getElementById('new-pw-input');
  const pwOut = document.getElementById('pw-change-out');
  if (genPwBtn && newPwInput) {
    genPwBtn.addEventListener('click', async () => {
      const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789-_';
      const arr = new Uint8Array(24);
      crypto.getRandomValues(arr);
      const generated = Array.from(arr, (b) => alphabet[b % alphabet.length]).join('');
      newPwInput.type = 'text';
      newPwInput.value = generated;
      try {
        await copyText(generated);
        if (pwOut) {
          pwOut.classList.remove('hide');
          pwOut.className = 'flash flash-warn';
          pwOut.textContent = isZh
            ? '已随机生成 24 位强密码并复制到剪贴板，请先存入密码库，再输入当前密码点击「保存新密码」。'
            : 'Generated 24-char password & copied to clipboard. Enter current password and click Save.';
        }
      } catch {}
    });
  }
  if (pwForm && pwOut) {
    pwForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const fd = new FormData(pwForm);
      const curPw = String(fd.get('current_password') || '');
      const nxtPw = String(fd.get('new_password') || '').trim();
      pwOut.classList.remove('hide');
      try {
        const resp = await fetch(`${apiBase()}/api/self-service`, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            action: 'change_owner_password',
            current_password: curPw,
            new_password: nxtPw,
          }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          pwOut.className = 'flash flash-bad';
          pwOut.textContent = data.error || `HTTP ${resp.status}`;
          return;
        }
        pwOut.className = 'flash flash-ok';
        pwOut.textContent = isZh
          ? '✓ Owner 密码已热更新生效（其余旧登录会话已自动失效）。'
          : '✓ Owner password updated immediately.';
        pwForm.reset();
        if (newPwInput) newPwInput.type = 'password';
      } catch (err) {
        pwOut.className = 'flash flash-bad';
        pwOut.textContent = String(err);
      }
    });
  }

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
        const basePath = location.pathname.replace(/\/+$/, '');
        const url = `${basePath}/check-path?path=${encodeURIComponent(raw)}`;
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
