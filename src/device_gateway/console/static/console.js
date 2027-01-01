(() => {
  let cleanup = () => {};
  let rendered = new Map();
  const panelHTML = (doc) => new Map(Array.from(doc.querySelectorAll("[data-page-panel]"),
    el => [el.getAttribute("data-page-panel"), el.outerHTML]));
  rendered = panelHTML(document);
  const init = (saved = null) => {
  const controller = new AbortController();
  const intervals = new Set();
  const on = (el, type, handler) => el?.addEventListener(type, handler, { signal: controller.signal });
  const every = (fn, ms) => { const id = setInterval(fn, ms); intervals.add(id); return id; };
  cleanup = () => { controller.abort(); intervals.forEach(clearInterval); };
  const root = document.documentElement;
  const isZh = (root.lang || '').startsWith('zh');
  const themeKey = 'dg_theme';
  const autoKey = 'dg_auto_refresh';
  const pageKey = 'dg_active_page_s';
  const viewKey = 'dg_active_view_s';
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
  on(document.getElementById('theme-btn'), 'click', () => {
    const nxt = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
    localStorage.setItem(themeKey, nxt);
    applyTheme(nxt);
  });

  on(document.getElementById('lang-btn'), 'click', (e) => {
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
  const urlView = curUrl.searchParams.get('view');
  const todayStr = root.getAttribute('data-today') || '';
  const rawDay = curUrl.searchParams.get('day') || '';
  const hasExplicitDay = Boolean(rawDay && rawDay !== todayStr);
  let urlDirty = false;
  if (rawDay && rawDay === todayStr) {
    curUrl.searchParams.delete('day');
    urlDirty = true;
  }
  if (curUrl.searchParams.has('msg') || curUrl.searchParams.has('err')) {
    curUrl.searchParams.delete('msg');
    curUrl.searchParams.delete('err');
    urlDirty = true;
  }
  if (urlDirty) {
    history.replaceState(null, '', curUrl.toString());
  }
  document.querySelectorAll('.flash-close').forEach((btn) => {
    on(btn, 'click', () => btn.closest('.flash')?.remove());
  });

  document.querySelectorAll('details.layer-fold[id]').forEach((el) => {
    const k = `dg_layer_open_${el.id}`;
    if (!saved && localStorage.getItem(k) === '1') el.open = true;
    on(el, 'toggle', () => {
      localStorage.setItem(k, el.open ? '1' : '0');
    });
  });

  document.querySelectorAll('form[data-confirm]').forEach((form) => {
    on(form, 'submit', (e) => {
      const msg = form.getAttribute('data-confirm');
      if (msg && !window.confirm(msg)) e.preventDefault();
    });
  });

  // Auto-close card overflow `<details class="more-menu">` on outside click
  on(document, 'click', (e) => {
    document.querySelectorAll('details.more-menu[open]').forEach((menu) => {
      if (!menu.contains(e.target)) menu.open = false;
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

  on(document, 'click', async (e) => {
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
    on(btn, 'click', async () => {
      const txt = pre.textContent || '';
      try {
        await copyText(txt);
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
    on(btn, 'click', async () => {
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
    every(tickLive, 1000);
  }

  // 2-Level Workspace Navigation: Top Primary Pages (fleet | tools | activity | access)
  // + Sub-tabs inside secondary pages
  const viewToPage = {
    fleet: 'fleet',
    tools: 'tools',
    sessions: 'activity',
    audit: 'activity',
    jobs: 'activity',
    workflows: 'activity',
    security: 'access',
    permissions: 'access',
    rules: 'access',
  };
  const pageDefaultView = () => ({
    fleet: null,
    tools: null,
    activity: 'sessions',
    access: document.querySelector('[data-view="security"]') ? 'security' : 'permissions',
  });
  const lastSubViewByPage = { ...(saved?.subViews || {}) };
  let activePage = 'fleet';
  let activeView = 'sessions';

  const syncSubTabsInPage = (page, view) => {
    const panel = document.querySelector(`[data-page-panel="${page}"]`);
    if (!panel || !view) return;
    activeView = view;
    lastSubViewByPage[page] = view;
    sessionStorage.setItem(viewKey, view);
    panel.querySelectorAll('[data-view]').forEach((b) => {
      const on = b.getAttribute('data-view') === view;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    panel.querySelectorAll('[data-view-panel]').forEach((p) => {
      p.classList.toggle('hide', p.getAttribute('data-view-panel') !== view);
    });
  };

  const setPage = (page, subView = null) => {
    const targetPage = document.querySelector(`[data-page-panel="${page}"]`) ? page : 'fleet';
    activePage = targetPage;
    sessionStorage.setItem(pageKey, targetPage);
    document.querySelectorAll('[data-nav-page]').forEach((b) => {
      const on = b.getAttribute('data-nav-page') === targetPage;
      b.classList.toggle('active', on);
      b.setAttribute('aria-current', on ? 'page' : 'false');
    });
    document.querySelectorAll('[data-page-panel]').forEach((p) => {
      p.classList.toggle('hide', p.getAttribute('data-page-panel') !== targetPage);
    });
    const chosenSub = subView || lastSubViewByPage[targetPage] || pageDefaultView()[targetPage];
    if (chosenSub) syncSubTabsInPage(targetPage, chosenSub);
  };

  const setView = (view) => {
    if (view === 'fleet') {
      setPage('fleet');
      return;
    }
    const norm = view === 'workflows' ? 'jobs' : view;
    const parent = viewToPage[norm];
    if (parent) {
      setPage(parent, norm);
    }
  };

  document.querySelectorAll('[data-nav-page]').forEach((b) => {
    on(b, 'click', () => setPage(b.getAttribute('data-nav-page') || 'fleet'));
  });
  document.querySelectorAll('[data-goto-page]').forEach((b) => {
    on(b, 'click', () => {
      setPage(b.getAttribute('data-goto-page') || 'fleet');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  });
  document.querySelectorAll('[data-goto-view]').forEach((b) => {
    on(b, 'click', () => {
      setView(b.getAttribute('data-goto-view') || 'fleet');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  });
  document.querySelectorAll('[data-goto-tools]').forEach((b) => {
    on(b, 'click', () => {
      const targetNode = b.getAttribute('data-goto-tools') || 'all';
      setPage('tools');
      const fBtn = document.querySelector(`[data-cap-filter="${targetNode}"]`);
      if (fBtn) fBtn.click();
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  });
  document.querySelectorAll('[data-view]').forEach((b) => {
    on(b, 'click', () => setView(b.getAttribute('data-view') || 'sessions'));
  });

  // Initial route resolution: explicit ?view= wins; else session tab memory; else clean Fleet home
  const savedPage = sessionStorage.getItem(pageKey);
  const savedView = sessionStorage.getItem(viewKey);
  if (urlView && (urlView === 'fleet' || document.querySelector(`[data-view="${urlView}"]`))) {
    setView(urlView);
  } else if (savedPage) {
    setPage(savedPage, (savedView && viewToPage[savedView] === savedPage) ? savedView : null);
  } else if (hasExplicitDay && !urlView) {
    setPage('activity', 'sessions');
  } else {
    setPage('fleet');
  }

  // Modal Dialog Controller (`#add-node-modal` & `#connect-ai-modal`)
  const openModal = (id) => {
    const el = document.getElementById(id);
    if (!el) return;
    document.querySelectorAll('details.more-menu[open]').forEach((m) => { m.open = false; });
    el.classList.remove('hide');
  };
  const closeModal = (id) => {
    const el = document.getElementById(id);
    if (el) el.classList.add('hide');
  };
  const closeAllModals = () => {
    document.querySelectorAll('.modal-backdrop:not(.hide)').forEach((el) => el.classList.add('hide'));
  };

  on(document.getElementById('open-add-node'), 'click', () => {
    openModal('add-node-modal');
    setTimeout(() => document.getElementById('add-node-name')?.focus(), 30);
  });
  document.querySelectorAll('[data-open-add-node]').forEach((b) => {
    on(b, 'click', () => {
      const prefill = b.getAttribute('data-open-add-node') || '';
      openModal('add-node-modal');
      const inp = document.getElementById('add-node-name');
      if (inp) inp.value = prefill;
      setTimeout(() => {
        (prefill ? document.getElementById('add-node-submit') : inp)?.focus();
      }, 30);
    });
  });
  on(document.getElementById('open-connect-ai'), 'click', () => {
    openModal('connect-ai-modal');
  });
  document.querySelectorAll('[data-open-connect-ai]').forEach((b) => {
    on(b, 'click', () => openModal('connect-ai-modal'));
  });
  document.querySelectorAll('[data-close-modal]').forEach((b) => {
    on(b, 'click', () => closeModal(b.getAttribute('data-close-modal') || ''));
  });
  document.querySelectorAll('.modal-backdrop').forEach((backdrop) => {
    on(backdrop, 'click', (e) => {
      if (e.target === backdrop) backdrop.classList.add('hide');
    });
  });

  // Audit & Session Filtering
  const state = {
    cat: 'all', hour: null, tool: null, session: null, node: null, client: null,
    fold: false, sortDur: false,
  };
  const sessState = { filter: 'all', node: 'all', client: 'all', q: '' };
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
    const rawSaved = saved ? JSON.stringify(saved) : sessionStorage.getItem(reloadStateKey);
    if (rawSaved) {
      sessionStorage.removeItem(reloadStateKey);
      const parsed = JSON.parse(rawSaved);
      if (parsed && parsed.path === location.pathname + location.search) {
        if (parsed.page) setPage(parsed.page, parsed.view || null);
        if (parsed.audit) {
          Object.assign(state, parsed.audit);
          if (qInput && typeof parsed.auditQ === 'string') qInput.value = parsed.auditQ;
        }
        if (parsed.sess) {
          sessState.filter = parsed.sess.filter || 'all';
          sessState.node = parsed.sess.node || 'all';
          sessState.client = parsed.sess.client || 'all';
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
    state.node = null;
    state.client = null;
    state.fold = false;
    state.sortDur = false;
    filterRows();
  };

  const syncControlStates = () => {
    document.querySelectorAll('[data-af]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-af') === state.cat);
    });
    document.querySelectorAll('[data-anode-filter]').forEach((b) => {
      const v = b.getAttribute('data-anode-filter') || 'all';
      b.classList.toggle('active', (state.node === null && v === 'all') || v === state.node);
    });
    document.querySelectorAll('[data-aclient-filter]').forEach((b) => {
      const v = b.getAttribute('data-aclient-filter') || 'all';
      b.classList.toggle('active', (state.client === null && v === 'all') || v === state.client);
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
      on(btn, 'click', onClear);
      activeBox.appendChild(btn);
    };
    if (state.node !== null) {
      addPill(`${isZh ? '设备' : 'Device'}: ${state.node}`, () => { state.node = null; filterRows(); });
    }
    if (state.client !== null) {
      addPill(`${isZh ? '来源' : 'Caller'}: ${state.client}`, () => { state.client = null; filterRows(); });
    }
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
      on(reset, 'click', resetAuditFilters);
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
      const rowNode = row.getAttribute('data-node') || '';
      const rowClient = row.getAttribute('data-client') || '';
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
      const matchNode = state.node === null || rowNode === state.node;
      const matchClient = state.client === null || rowClient === state.client;
      const matchQ = !q || txt.includes(q);
      const show = matchCat && matchHour && matchTool && matchSess && matchNode && matchClient && matchQ;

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
      state.tool !== null || state.session !== null ||
      state.node !== null || state.client !== null ||
      state.fold || state.sortDur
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

  on(qInput, 'input', filterRows);
  on(document.getElementById('audit-empty-reset'), 'click', resetAuditFilters);
  document.querySelectorAll('[data-af]').forEach((btn) => {
    on(btn, 'click', () => {
      state.cat = btn.getAttribute('data-af') || 'all';
      filterRows();
    });
  });
  document.querySelectorAll('[data-ahour]').forEach((btn) => {
    on(btn, 'click', () => {
      const h = btn.getAttribute('data-ahour');
      state.hour = state.hour === h ? null : h;
      filterRows();
    });
  });
  document.querySelectorAll('[data-atool]').forEach((btn) => {
    on(btn, 'click', () => {
      const tl = btn.getAttribute('data-atool');
      state.tool = state.tool === tl ? null : tl;
      filterRows();
    });
  });
  document.querySelectorAll('[data-asession]').forEach((btn) => {
    on(btn, 'click', () => {
      const s = btn.getAttribute('data-asession');
      state.session = state.session === s ? null : s;
      filterRows();
    });
  });
  document.querySelectorAll('[data-anode]').forEach((btn) => {
    on(btn, 'click', () => {
      const n = btn.getAttribute('data-anode');
      state.node = state.node === n ? null : n;
      filterRows();
    });
  });
  document.querySelectorAll('[data-anode-filter]').forEach((btn) => {
    on(btn, 'click', () => {
      const v = btn.getAttribute('data-anode-filter') || 'all';
      state.node = v === 'all' ? null : v;
      filterRows();
    });
  });
  document.querySelectorAll('[data-aclient]').forEach((btn) => {
    on(btn, 'click', () => {
      const c = btn.getAttribute('data-aclient');
      state.client = state.client === c ? null : c;
      filterRows();
    });
  });
  document.querySelectorAll('[data-aclient-filter]').forEach((btn) => {
    on(btn, 'click', () => {
      const v = btn.getAttribute('data-aclient-filter') || 'all';
      state.client = v === 'all' ? null : v;
      filterRows();
    });
  });
  on(foldBtn, 'click', () => {
    state.fold = !state.fold;
    filterRows();
  });
  on(sortDurBtn, 'click', () => {
    state.sortDur = !state.sortDur;
    filterRows();
  });

  document.querySelectorAll('[data-jump-fail]').forEach((el) => {
    on(el, 'click', (e) => {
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

  // Poll lightweight state; replace only server-rendered panels that changed.
  let timer = null;
  let baselineSig = root.getAttribute('data-state-sig') || '';
  let refreshing = false;
  const autoBtn = document.getElementById('auto-btn');
  const isUserEditing = () => {
    if (document.querySelector('.modal-backdrop:not(.hide), details.more-menu[open]')) return true;
    const active = document.activeElement;
    if (active?.matches('input, textarea, select, [contenteditable=true]')) return true;
    if (pairTick !== null || nodeWatchTimer !== null) return true;
    // Avoid overwriting an unsaved form or a pending sensitive operation.
    return Array.from(document.querySelectorAll('form input:not([type=hidden]), form textarea, form select'))
      .some(el => el.tagName === 'SELECT'
        ? el.selectedIndex !== Math.max(0, Array.from(el.options).findIndex(o => o.defaultSelected))
        : ['checkbox', 'radio'].includes(el.type)
          ? el.checked !== el.defaultChecked
          : el.value !== el.defaultValue);
  };
  const syncAuto = (enabled) => {
    if (timer) { clearInterval(timer); timer = null; }
    if (autoBtn) {
      autoBtn.classList.toggle('active', enabled);
      autoBtn.replaceChildren();
      if (enabled) {
        const dot = document.createElement('span');
        dot.className = 'dot ok pulse';
        autoBtn.appendChild(dot);
        autoBtn.appendChild(document.createTextNode(' Live'));
      } else autoBtn.textContent = isZh ? '自动刷新' : 'Auto Refresh';
    }
    if (!enabled) return;
    timer = every(async () => {
      if (controller.signal.aborted || refreshing || isUserEditing() || document.hidden) return;
      refreshing = true;
      try {
        const url = new URL(location.href);
        const basePath = url.pathname.replace(/\/+$/, '');
        const dayParam = url.searchParams.get('day') || '';
        const q = dayParam ? `?day=${encodeURIComponent(dayParam)}` : '';
        const options = { credentials: 'same-origin', cache: 'no-store', signal: controller.signal };
        const resp = await fetch(`${basePath}/api/state${q}`, options);
        if (!resp.ok) return;
        const st = await resp.json();
        if (!st.sig || st.sig === baselineSig || isUserEditing()) return;
        const html = await fetch(url.toString(), options);
        if (!html.ok) return;
        const next = new DOMParser().parseFromString(await html.text(), 'text/html');
        if (controller.signal.aborted || localStorage.getItem(autoKey) !== '1' ||
            isUserEditing() || location.href !== url.toString()) return;
        const nextSig = next.documentElement.getAttribute('data-state-sig');
        const panels = panelHTML(next);
        if (!nextSig || !panels.size) return; // login page or invalid response, retain current view
        const changed = Array.from(next.querySelectorAll('[data-page-panel]')).filter(el =>
          rendered.get(el.getAttribute('data-page-panel')) !== el.outerHTML);
        // Preserve the currently selected panel, filters, expanded detail and scroll offsets.
        const scroll = Array.from(document.querySelectorAll('.session-scroll, .session-detail-pane'))
          .map(el => el.scrollTop);
        const timeline = Array.from(document.querySelectorAll('.sess-detail[data-sid-panel]')).map(panel => ({
          sid: panel.getAttribute('data-sid-panel'),
          asc: panel.querySelector('[data-tl-order]')?.getAttribute('data-order') === 'asc',
          fold: panel.querySelector('[data-tl-fold]')?.classList.contains('btn-primary'),
          fail: panel.querySelector('[data-tl-fail]')?.classList.contains('btn-primary'),
        }));
        const cap = document.querySelector('[data-cap-filter].active')?.getAttribute('data-cap-filter');
        const savedState = {
          path: location.pathname + location.search, page: activePage, view: activeView,
          audit: state, auditQ: qInput?.value || '',
          sess: { ...sessState, q: sessSearch?.value || '' }, scrollY: window.scrollY,
          timeline, scroll, cap, subViews: lastSubViewByPage,
        };
        const updateNavigation = () => {
          for (const badge of next.querySelectorAll('[data-nav-page]')) {
            const key = badge.getAttribute('data-nav-page');
            const target = document.querySelector(`[data-nav-page="${CSS.escape(key)}"]`);
            if (target && target.innerHTML !== badge.innerHTML) target.innerHTML = badge.innerHTML;
          }
          const warning = next.querySelector('main > .flash-safety');
          const oldWarning = document.querySelector('main > .flash-safety');
          if (warning) {
            if (oldWarning) oldWarning.replaceWith(document.importNode(warning, true));
            else document.querySelector('main')?.prepend(document.importNode(warning, true));
          } else oldWarning?.remove();
          root.setAttribute('data-state-sig', nextSig);
          root.setAttribute('data-today', next.documentElement.getAttribute('data-today') || todayStr);
          rendered = panels;
          baselineSig = nextSig;
        };
        if (!changed.length) { updateNavigation(); return; }
        cleanup();
        for (const el of changed) {
          const name = el.getAttribute('data-page-panel');
          const target = document.querySelector(`[data-page-panel="${CSS.escape(name)}"]`);
          if (!target) continue;
          // Preserve details open state by an id or stable item identity where available.
          const openKeys = new Set(Array.from(target.querySelectorAll('details[open]')).map(detailKey));
          for (const detail of el.querySelectorAll('details')) {
            if (openKeys.has(detailKey(detail))) detail.open = true;
          }
          target.replaceWith(document.importNode(el, true));
        }
        updateNavigation();
        init(savedState);
      } catch {
        // Network failure is not a reason to navigate/reload or discard UI state.
      } finally { refreshing = false; }
    }, 5000);
  };
  const detailKey = (el) => {
    if (el.id) return el.id;
    const panel = el.closest('[data-sid-panel]');
    const row = el.closest('.tl-item, tr.audit-row, .job-card');
    return [panel?.getAttribute('data-sid-panel'), row?.querySelector('.tl-num')?.textContent,
      row?.getAttribute('data-ckey'), el.querySelector('summary')?.textContent].join('|');
  };
  syncAuto(localStorage.getItem(autoKey) === '1');
  on(autoBtn, 'click', () => {
    const enabled = localStorage.getItem(autoKey) !== '1';
    localStorage.setItem(autoKey, enabled ? '1' : '0');
    syncAuto(enabled);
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
    document.querySelectorAll('[data-snode-filter]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-snode-filter') === sessState.node);
    });
    document.querySelectorAll('[data-sclient-filter]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-sclient-filter') === sessState.client);
    });
    let firstVisibleSid = null;
    let activeStillVisible = false;
    const curSid = sessionStorage.getItem(sidKey);
    document.querySelectorAll('.sess-card[data-sid]').forEach((card) => {
      const kind = card.getAttribute('data-skind') || '';
      const st = card.getAttribute('data-sstatus') || '';
      const snodes = card.getAttribute('data-snodes') || '';
      const sclients = card.getAttribute('data-sclients') || '';
      const txt = (card.getAttribute('data-stext') || card.textContent || '').toLowerCase();
      let okKind = true;
      if (sessState.filter === 'active') okKind = st === 'active';
      else if (sessState.filter === 'error') okKind = st === 'error';
      else if (sessState.filter !== 'all') okKind = kind === sessState.filter;
      const okNode = sessState.node === 'all' || snodes.includes(`|${sessState.node}|`);
      const okClient = sessState.client === 'all' || sclients.includes(`|${sessState.client}|`);
      const okQ = !q || txt.includes(q);
      const show = okKind && okNode && okClient && okQ;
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
    on(card, 'click', () => selectSession(card.getAttribute('data-sid')));
  });
  document.querySelectorAll('[data-sf]').forEach((btn) => {
    on(btn, 'click', () => {
      sessState.filter = btn.getAttribute('data-sf') || 'all';
      filterSessions();
    });
  });
  document.querySelectorAll('[data-snode-filter]').forEach((btn) => {
    on(btn, 'click', () => {
      sessState.node = btn.getAttribute('data-snode-filter') || 'all';
      filterSessions();
    });
  });
  document.querySelectorAll('[data-sclient-filter]').forEach((btn) => {
    on(btn, 'click', () => {
      sessState.client = btn.getAttribute('data-sclient-filter') || 'all';
      filterSessions();
    });
  });
  on(sessSearch, 'input', filterSessions);

  document.querySelectorAll('[data-open-sid]').forEach((el) => {
    on(el, 'click', (e) => {
      const targetSid = el.getAttribute('data-open-sid');
      if (!targetSid) return;
      e.preventDefault();
      setView('sessions');
      sessState.filter = 'all';
      sessState.node = 'all';
      sessState.client = 'all';
      if (sessSearch) sessSearch.value = '';
      filterSessions();
      selectSession(targetSid);
      document.getElementById('layer-sessions')?.scrollIntoView(
        { behavior: 'smooth', block: 'start' }
      );
    });
  });
  document.querySelectorAll('[data-open-job]').forEach((el) => {
    on(el, 'click', (e) => {
      const jid = el.getAttribute('data-open-job');
      if (!jid) return;
      e.preventDefault();
      setView('jobs');
      const card = document.getElementById(`job-${jid}`);
      if (card) {
        if (card.tagName === 'DETAILS') card.open = true;
        card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        card.classList.remove('jump-highlight');
        void card.offsetWidth;
        card.classList.add('jump-highlight');
      }
    });
  });
  document.querySelectorAll('[data-jump-fail-sess]').forEach((el) => {
    on(el, 'click', () => {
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
    on(btn, 'click', () => {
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
    on(btn, 'click', () => {
      btn.classList.toggle('btn-primary');
      applySessionTimelineFilters(btn.closest('.sess-detail'));
    });
  });
  document.querySelectorAll('[data-tl-fail]').forEach((btn) => {
    on(btn, 'click', () => {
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
  if (saved?.timeline) {
    for (const item of saved.timeline) {
      const panel = document.querySelector(`[data-sid-panel="${CSS.escape(item.sid)}"]`);
      if (!panel) continue;
      const order = panel.querySelector('[data-tl-order]');
      if (order && item.asc !== (order.getAttribute('data-order') === 'asc')) order.click();
      panel.querySelector('[data-tl-fold]')?.classList.toggle('btn-primary', Boolean(item.fold));
      panel.querySelector('[data-tl-fail]')?.classList.toggle('btn-primary', Boolean(item.fail));
      applySessionTimelineFilters(panel);
    }
  }
  if (pendingScrollY !== null) window.scrollTo(0, pendingScrollY);
  if (saved?.scroll) document.querySelectorAll('.session-scroll, .session-detail-pane')
    .forEach((el, index) => { el.scrollTop = saved.scroll[index] || 0; });

  on(document, 'keydown', (e) => {
    if (e.key === 'Escape') {
      const openBackdrop = document.querySelector('.modal-backdrop:not(.hide)');
      if (openBackdrop) {
        closeAllModals();
        return;
      }
      const openMenus = document.querySelectorAll('details.more-menu[open]');
      if (openMenus.length > 0) {
        openMenus.forEach((m) => { m.open = false; });
        return;
      }
    }
    const tag = (document.activeElement?.tagName || '').toUpperCase();
    const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
    if (e.key === '/' && !inInput && !e.metaKey && !e.ctrlKey && activePage === 'activity') {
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
    if (
      !inInput &&
      activePage === 'activity' &&
      activeView === 'sessions' &&
      (e.key === 'ArrowDown' || e.key === 'ArrowUp')
    ) {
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

  const apiBase = () => location.pathname.replace(/\/+$/, '');

  // Self-service 1: Add Machine Modal Wizard (with clean tabbed 1-block command switcher)
  let nodeWatchTimer = null;
  const addNodeForm = document.getElementById('add-node-form');
  const addNodeOut = document.getElementById('add-node-out');
  if (addNodeForm && addNodeOut) {
    on(addNodeForm, 'submit', async (e) => {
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
        liveBar.style.marginBottom = '10px';
        liveBar.textContent = isZh
          ? `等待 ${data.node_name} 执行下方命令连入（接入码 ${Math.round(data.ttl_seconds / 60)} 分钟内单次有效）`
          : `Waiting for ${data.node_name} to run command and connect...`;
        addNodeOut.appendChild(liveBar);

        const variants = [
          {
            key: 'mise',
            tab: isZh ? 'mise 推荐' : 'mise (Recommended)',
            hint: isZh ? '适合已装 mise 的 Mac / Linux 机器，自动安装并启动后台服务' : 'Installs via mise, joins Hub, and starts daemon',
            cmd: data.mise_install_cmd,
          },
          {
            key: 'uv',
            tab: isZh ? 'uv 通用' : 'uv tool',
            hint: isZh ? '适合普通 Linux 云服务器，自动拉取 uv 并注册连入' : 'Installs via uv tool, joins Hub, and starts daemon',
            cmd: data.uv_install_cmd,
          },
          {
            key: 'join',
            tab: isZh ? '已装 dg 仅接入' : 'Existing dg',
            hint: isZh ? '目标机器已安装 dg 时，直接执行反向绑定与启动' : 'Joins Hub using an existing dg installation',
            cmd: data.join_only_cmd,
          },
        ];

        const tabsRow = document.createElement('div');
        tabsRow.className = 'cmd-tabs';
        const hintLine = document.createElement('div');
        hintLine.className = 'muted xs';
        hintLine.style.marginTop = '8px';
        const cmdRow = document.createElement('div');
        cmdRow.className = 'cmd-block';
        const cmdCode = document.createElement('code');
        const cmdCopy = document.createElement('button');
        cmdCopy.type = 'button';
        cmdCopy.className = 'btn btn-sm btn-primary';
        cmdCopy.textContent = isZh ? '复制命令' : 'Copy';
        cmdRow.appendChild(cmdCode);
        cmdRow.appendChild(cmdCopy);

        const selectVariant = (idx) => {
          const v = variants[idx];
          Array.from(tabsRow.children).forEach((b, i) => b.classList.toggle('active', i === idx));
          hintLine.textContent = v.hint;
          cmdCode.textContent = v.cmd;
          cmdCopy.setAttribute('data-copy', v.cmd);
          cmdCopy.setAttribute('data-orig-label', isZh ? '复制命令' : 'Copy');
          cmdCopy.textContent = isZh ? '复制命令' : 'Copy';
        };

        variants.forEach((v, idx) => {
          const tb = document.createElement('button');
          tb.type = 'button';
          tb.className = `cmd-tab${idx === 0 ? ' active' : ''}`;
          tb.textContent = v.tab;
          on(tb, 'click', () => selectVariant(idx));
          tabsRow.appendChild(tb);
        });
        selectVariant(0);

        addNodeOut.appendChild(tabsRow);
        addNodeOut.appendChild(hintLine);
        addNodeOut.appendChild(cmdRow);

        if (data.isolated_mcp_url) {
          const mcpBox = document.createElement('div');
          mcpBox.className = 'endpoint-item';
          mcpBox.style.marginTop = '12px';
          const meta = document.createElement('div');
          meta.className = 'endpoint-meta';
          const nm = document.createElement('div');
          nm.className = 'endpoint-name';
          nm.textContent = isZh ? `${data.node_name} 专属 MCP 地址` : `${data.node_name} Isolated MCP URL`;
          const u = document.createElement('div');
          u.className = 'endpoint-url';
          u.textContent = data.isolated_mcp_url;
          meta.appendChild(nm);
          meta.appendChild(u);
          const cp = document.createElement('button');
          cp.type = 'button';
          cp.className = 'btn btn-sm';
          cp.setAttribute('data-copy', data.isolated_mcp_url);
          cp.textContent = isZh ? '复制地址' : 'Copy URL';
          mcpBox.appendChild(meta);
          mcpBox.appendChild(cp);
          addNodeOut.appendChild(mcpBox);
        }

        nodeWatchTimer = every(async () => {
          try {
            const sr = await fetch(`${apiBase()}/api/state`, { credentials: 'same-origin' });
            if (!sr.ok) return;
            const st = await sr.json();
            if (Array.isArray(st.onlineNodes) && st.onlineNodes.includes(data.node_name)) {
              clearInterval(nodeWatchTimer);
              nodeWatchTimer = null;
              liveBar.className = 'flash flash-ok';
              liveBar.textContent = isZh
                ? `✓ ${data.node_name} 已成功连入上线！关闭弹窗或刷新页面即可在设备卡片中管理。`
                : `✓ ${data.node_name} is now ONLINE!`;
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
    on(pairBtn, 'click', async () => {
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
            ? (isZh ? `${left}s 后过期 · 已自动复制` : `Expires in ${left}s`)
            : (isZh ? '已过期，请重新生成' : 'Expired');
        };
        renderRem();
        pairTick = every(() => {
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
    on(genPwBtn, 'click', async () => {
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
    on(pwForm, 'submit', async (e) => {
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
  const permNode = document.getElementById('perm-check-node');
  const permOut = document.getElementById('perm-check-out');
  if (permForm && permInput && permOut) {
    const addBadge = (parent, label, ok) => {
      const span = document.createElement('span');
      span.className = `pill ${ok ? 'ok' : 'bad'}`;
      span.textContent = label;
      parent.appendChild(span);
    };
    const renderOnePathResult = (parent, item) => {
      if (!item || !item.ok) {
        const errDiv = document.createElement('div');
        errDiv.className = 'err-inline';
        errDiv.textContent = (item && item.error) || 'Error';
        parent.appendChild(errDiv);
        return;
      }
      const top = document.createElement('div');
      top.className = 'act-head';
      top.style.gap = '8px';
      if (item.node) {
        const nPill = document.createElement('span');
        nPill.className = 'pill acc';
        nPill.textContent = item.node;
        top.appendChild(nPill);
        if (item.offline_estimate) {
          const offPill = document.createElement('span');
          offPill.className = 'pill warn';
          offPill.textContent = isZh ? '离线 · 静态估算' : 'Offline · Static Estimate';
          top.appendChild(offPill);
        } else if (permNode) {
          const livePill = document.createElement('span');
          livePill.className = 'pill ok';
          livePill.textContent = isZh ? '实时检测' : 'Live';
          top.appendChild(livePill);
        }
      }
      const codeEl = document.createElement('code');
      codeEl.textContent = item.resolved;
      top.appendChild(codeEl);
      const zonePill = document.createElement('span');
      zonePill.className = 'pill info';
      zonePill.textContent = `${isZh ? '基准区' : 'Zone'}: ${item.zone} (${item.zone_detail})`;
      top.appendChild(zonePill);
      if (item.matched_rule) {
        const rPill = document.createElement('span');
        rPill.className = 'pill acc';
        const mLbl = isZh ? '命中规则' : 'Matched';
        const sc = item.matched_rule.scope ? ` [${item.matched_rule.scope}]` : '';
        rPill.textContent = `${mLbl}${sc}: ${item.matched_rule.path} = ${item.matched_rule.access}`;
        top.appendChild(rPill);
      }
      parent.appendChild(top);

      const row = document.createElement('div');
      row.className = 'meta-pills';
      row.style.marginTop = '8px';
      const allowTxt = isZh ? '允许' : 'Allow';
      const denyTxt = isZh ? '拒绝' : 'Deny';
      addBadge(row, `${isZh ? '读' : 'Read'}: ${item.read ? allowTxt : denyTxt}`, item.read);
      addBadge(row, `${isZh ? '写' : 'Write'}: ${item.write ? allowTxt : denyTxt}`, item.write);
      const delLbl = isZh ? '删(rm)' : 'Delete';
      addBadge(row, `${delLbl}: ${item.delete ? allowTxt : denyTxt}`, item.delete);
      parent.appendChild(row);

      const reasons = [item.read_reason, item.write_reason, item.delete_reason].filter(Boolean);
      if (reasons.length) {
        const detail = document.createElement('div');
        detail.className = 'muted xs';
        detail.style.marginTop = '6px';
        detail.textContent = reasons.join(' · ');
        parent.appendChild(detail);
      }
    };

    on(permForm, 'submit', async (e) => {
      e.preventDefault();
      const raw = (permInput.value || '').trim();
      if (!raw) return;
      permOut.classList.remove('hide');
      permOut.textContent = isZh ? '正在检测...' : 'Checking...';
      try {
        const basePath = location.pathname.replace(/\/+$/, '');
        const qs = new URLSearchParams({ path: raw });
        if (permNode && permNode.value) qs.set('node', permNode.value);
        const url = `${basePath}/check-path?${qs.toString()}`;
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
        if (data.multi && Array.isArray(data.results)) {
          data.results.forEach((item) => {
            const box = document.createElement('div');
            box.className = 'perm-multi-row';
            renderOnePathResult(box, item);
            permOut.appendChild(box);
          });
        } else {
          renderOnePathResult(permOut, data);
        }
      } catch (err) {
        permOut.textContent = String(err);
      }
    });
  }

  // Unified vs per-device capability scope switcher inside #layer-capabilities
  const capSummaryEl = document.getElementById('cap-summary-text');
  document.querySelectorAll('[data-cap-filter]').forEach((btn) => {
    on(btn, 'click', () => {
      const target = btn.getAttribute('data-cap-filter') || 'all';
      document.querySelectorAll('[data-cap-filter]').forEach((b) => {
        b.classList.toggle('active', b.getAttribute('data-cap-filter') === target);
      });
      document.querySelectorAll('[data-cap-pane]').forEach((pane) => {
        const match = pane.getAttribute('data-cap-pane') === target;
        pane.classList.toggle('hide', !match);
      if (match && capSummaryEl) {
        const sum = pane.getAttribute('data-cap-sum') || '';
        if (sum) capSummaryEl.textContent = sum;
      }
      });
    });
  });

  if (saved?.cap) document.querySelector(`[data-cap-filter="${CSS.escape(saved.cap)}"]`)?.click();

  on(document, 'click', (e) => {
    const btn = e.target.closest('[data-prefill-rule]');
    if (!btn) return;
    const pathVal = btn.getAttribute('data-prefill-rule') || '';
    const drawer = document.getElementById('rule-add-drawer');
    if (drawer && drawer.tagName === 'DETAILS') drawer.open = true;
    const pathInput = document.getElementById('perm-rule-path');
    const ruleForm = document.getElementById('perm-rule-form');
    if (!pathInput) return;
    pathInput.value = pathVal;
    if (ruleForm) ruleForm.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    pathInput.focus();
    try {
      const n = pathInput.value.length;
      pathInput.setSelectionRange(n, n);
    } catch (_) {}
  });
  };
  init();
})();
