/* Chege Agent — shared shell, theme, API helper and markdown rendering.
   Theme state uses AdminLTE 4's ColorMode (localStorage key `lte-theme`) so
   every page and every Bootstrap/AdminLTE component switches together. */
(function () {
  const API = '/api/v1';
  const THEME_KEY = 'lte-theme';
  const THEME_ORDER = ['light', 'dark', 'auto'];

  function colorMode() {
    return window.adminlte && window.adminlte.ColorMode
      ? new window.adminlte.ColorMode()
      : null;
  }

  function storedTheme() {
    try {
      const value = localStorage.getItem(THEME_KEY);
      return THEME_ORDER.includes(value) ? value : null;
    } catch (_) {
      return null;
    }
  }

  function themePreference() {
    const mode = colorMode();
    if (mode) return mode.getStoredTheme() || mode.getMarkupTheme() || 'light';
    return storedTheme() || 'light';
  }

  function resolveTheme(preference) {
    if (preference === 'auto') {
      return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches
        ? 'dark' : 'light';
    }
    return preference === 'dark' ? 'dark' : 'light';
  }

  function syncTheme(preference) {
    const pref = THEME_ORDER.includes(preference) ? preference : 'light';
    const resolved = resolveTheme(pref);
    const root = document.documentElement;

    root.setAttribute('data-bs-theme', resolved);
    root.style.colorScheme = resolved;
    document.body.classList.toggle('dark-mode', resolved === 'dark');
    document.body.dataset.chegeTheme = pref;

    document.querySelectorAll('[data-bs-theme-value]').forEach(function (btn) {
      const active = btn.getAttribute('data-bs-theme-value') === pref;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', String(active));
    });

    document.querySelectorAll('[data-chege-theme-toggle]').forEach(function (btn) {
      const icon = resolved === 'dark' ? 'fa-moon' : resolved === 'light' ? 'fa-sun' : 'fa-circle-half-stroke';
      const next = THEME_ORDER[(THEME_ORDER.indexOf(pref) + 1) % THEME_ORDER.length];
      btn.innerHTML = '<i class="fas ' + icon + '"></i>';
      btn.setAttribute('aria-label', 'Theme: ' + pref + ' — switch to ' + next);
      btn.title = 'Theme: ' + pref + ' (click for ' + next + ')';
    });
  }

  function setTheme(preference) {
    const pref = THEME_ORDER.includes(preference) ? preference : 'light';
    const mode = colorMode();
    if (mode) {
      mode.setTheme(pref); // fires changed.lte.color-mode → syncTheme()
    } else {
      try { localStorage.setItem(THEME_KEY, pref); } catch (_) {}
      syncTheme(pref);
    }
  }

  function cycleTheme() {
    const pref = themePreference();
    setTheme(THEME_ORDER[(THEME_ORDER.indexOf(pref) + 1) % THEME_ORDER.length]);
  }

  document.addEventListener('changed.lte.color-mode', function (event) {
    syncTheme(event.detail && event.detail.theme ? event.detail.theme : themePreference());
  });

  document.addEventListener('click', function (event) {
    if (event.target.closest('[data-chege-theme-toggle]')) cycleTheme();
  });

  if (window.matchMedia) {
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () {
      if (themePreference() === 'auto') syncTheme('auto');
    });
  }

  syncTheme(themePreference());

  async function api(path, options = {}) {
    const opts = Object.assign({}, options);
    if (opts.body && typeof opts.body !== 'string') {
      opts.body = JSON.stringify(opts.body);
      opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
    }
    const res = await fetch(API + path, opts);
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok) {
      const detail = data && (data.detail || data.message) ? (data.detail || data.message) : res.statusText;
      throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    }
    return data;
  }

  function escapeHtml(value) {
    const el = document.createElement('div');
    el.textContent = value == null ? '' : String(value);
    return el.innerHTML;
  }

  function markdown(text) {
    if (typeof marked === 'undefined') return escapeHtml(text);
    const raw = marked.parse(text || '', { breaks: true, gfm: true });
    return typeof DOMPurify !== 'undefined' ? DOMPurify.sanitize(raw) : raw;
  }

  function highlight(element) {
    if (typeof hljs !== 'undefined' && element) {
      element.querySelectorAll('pre code').forEach((block) => hljs.highlightElement(block));
    }
  }

  function navItem(href, icon, label, active, external) {
    const cls = 'nav-link' + (active === href ? ' active' : '');
    return `<li class="nav-item"><a href="${href}" class="${cls}"${external ? ' target="_blank" rel="noopener"' : ''}>
      <i class="nav-icon ${icon}"></i><span>${label}</span></a></li>`;
  }

  const DOCS_LINKS = [
    ['/guide', 'fas fa-book', 'How it works'],
    ['/api', 'fas fa-plug', 'API reference'],
    ['/security', 'fas fa-shield-halved', 'Safety model'],
    ['/setup', 'fas fa-download', 'Setup guide'],
  ];

  function formatClockTime(isoOrDate) {
    const d = isoOrDate instanceof Date ? isoOrDate : new Date(isoOrDate);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function relativeTime(isoOrDate) {
    const d = isoOrDate instanceof Date ? isoOrDate : new Date(isoOrDate);
    if (Number.isNaN(d.getTime())) return '';
    const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
    if (diffSec < 10) return 'just now';
    if (diffSec < 60) return `${diffSec}s ago`;
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return `${hrs}h ago`;
    const days = Math.floor(hrs / 24);
    return `${days}d ago`;
  }

  function notifIconFor(kind) {
    if (kind === 'success') return 'fa-circle-check text-success';
    if (kind === 'warning') return 'fa-triangle-exclamation text-warning';
    if (kind === 'danger') return 'fa-circle-xmark text-danger';
    return 'fa-circle-info text-primary';
  }

  const notifState = { filter: 'all', items: [], unread: 0, read: 0, total: 0 };

  function updateNotifBadges() {
    const bellBadge = document.getElementById('chege-notif-badge');
    const sideBadge = document.getElementById('chege-sidebar-notif-badge');
    [bellBadge, sideBadge].forEach((el) => {
      if (!el) return;
      if (notifState.unread > 0) {
        el.textContent = notifState.unread > 99 ? '99+' : String(notifState.unread);
        el.classList.remove('d-none');
      } else {
        el.classList.add('d-none');
      }
    });
    const countsEl = document.getElementById('chege-notif-counts');
    if (countsEl) {
      countsEl.textContent = `${notifState.unread} unread · ${notifState.read} read`;
    }
    const allPill = document.getElementById('chege-nf-all');
    const unreadPill = document.getElementById('chege-nf-unread');
    const readPill = document.getElementById('chege-nf-read');
    if (allPill) allPill.textContent = `All (${notifState.total})`;
    if (unreadPill) unreadPill.textContent = `Unread (${notifState.unread})`;
    if (readPill) readPill.textContent = `Read (${notifState.read})`;
  }

  function renderNotifDropdown() {
    updateNotifBadges();
    const listEl = document.getElementById('chege-notif-list');
    if (!listEl) return;
    if (!notifState.items.length) {
      listEl.innerHTML = `<div class="chege-notif-empty small text-muted">
        <i class="far fa-bell-slash mb-1"></i>
        <div>No ${notifState.filter === 'all' ? '' : notifState.filter + ' '}notifications.</div>
      </div>`;
      return;
    }
    listEl.innerHTML = notifState.items.map((n) => {
      const ts = n.created_at ? `${formatClockTime(n.created_at)} · ${relativeTime(n.created_at)}` : '';
      return `<div class="chege-notif-item${n.is_read ? '' : ' is-unread'}" data-nid="${escapeHtml(n.id)}" data-read="${n.is_read ? '1' : '0'}">
        <div class="chege-notif-icon"><i class="fas ${notifIconFor(n.kind)}"></i></div>
        <div class="chege-notif-body min-w-0">
          <div class="chege-notif-msg">${n.title ? `<strong>${escapeHtml(n.title)}:</strong> ` : ''}${escapeHtml(n.message)}</div>
          <div class="chege-notif-meta">
            <span>${escapeHtml(ts)}</span>
            ${n.source ? `<span>· ${escapeHtml(n.source)}</span>` : ''}
            ${n.page ? `<span>· <code>${escapeHtml(n.page)}</code></span>` : ''}
          </div>
        </div>
        <div class="chege-notif-row-actions">
          ${!n.is_read ? '<span class="chege-unread-dot" title="Unread"></span>' : ''}
          <button type="button" class="chege-notif-del" data-del-nid="${escapeHtml(n.id)}" title="Dismiss"><i class="fas fa-xmark"></i></button>
        </div>
      </div>`;
    }).join('');

    listEl.querySelectorAll('.chege-notif-item').forEach((row) => {
      row.addEventListener('click', async (ev) => {
        if (ev.target.closest('.chege-notif-del')) return;
        const id = row.dataset.nid;
        const currentlyRead = row.dataset.read === '1';
        try {
          await api(`/notifications/${encodeURIComponent(id)}`, {
            method: 'PATCH',
            body: { is_read: !currentlyRead },
          });
          await refreshNotifications();
        } catch (_) {}
      });
    });

    listEl.querySelectorAll('.chege-notif-del').forEach((btn) => {
      btn.addEventListener('click', async (ev) => {
        ev.stopPropagation();
        try {
          await api(`/notifications/${encodeURIComponent(btn.dataset.delNid)}`, { method: 'DELETE' });
          await refreshNotifications();
        } catch (_) {}
      });
    });
  }

  async function refreshNotifications() {
    try {
      const data = await api(`/notifications?status=${encodeURIComponent(notifState.filter)}&limit=10`);
      notifState.items = data.notifications || [];
      notifState.unread = Number(data.unread_count || 0);
      notifState.read = Number(data.read_count || 0);
      notifState.total = Number(data.total_count || 0);
      renderNotifDropdown();
    } catch (_) {}
  }

  function shell(active) {
    const nav = document.getElementById('chege-navbar');
    const side = document.getElementById('chege-sidebar');
    const foot = document.getElementById('chege-footer');

    // AdminLTE 4 assigns grid areas by class, so the placeholders themselves
    // must carry the app-* classes (a nested <header> would break the layout).
    if (nav) {
      nav.className = 'app-header navbar navbar-expand bg-body';
      nav.innerHTML = `
        <div class="container-fluid">
          <ul class="navbar-nav align-items-center">
            <li class="nav-item">
              <button class="nav-link px-2" type="button" data-lte-toggle="sidebar" aria-label="Toggle sidebar">
                <i class="fas fa-bars"></i>
              </button>
            </li>
            <li class="nav-item d-none d-sm-flex align-items-center">
              <a href="/" class="navbar-brand chege-brand ms-2 mb-0">
                <span class="chege-brand-mark"><i class="fas fa-robot"></i></span>Chege Agent
              </a>
            </li>
          </ul>
          <ul class="navbar-nav ms-auto align-items-center chege-top-nav gap-2">
            <li class="nav-item dropdown">
              <button class="btn btn-sm btn-outline-secondary dropdown-toggle" type="button"
                      data-bs-toggle="dropdown" aria-expanded="false">
                <i class="fas fa-book-open me-1"></i>Docs
              </button>
              <ul class="dropdown-menu dropdown-menu-end">
                ${DOCS_LINKS.map(([href, icon, label]) => `<li><a class="dropdown-item${active === href ? ' active' : ''}" href="${href}">
                  <i class="${icon} me-2"></i>${label}</a></li>`).join('')}
              </ul>
            </li>
            <li class="nav-item dropdown">
              <button class="btn btn-sm btn-outline-secondary position-relative chege-notif-btn" id="chege-notif-btn"
                      type="button" data-bs-toggle="dropdown" data-bs-auto-close="outside" aria-expanded="false"
                      title="Notifications">
                <i class="fas fa-bell"></i>
                <span id="chege-notif-badge" class="chege-notif-badge d-none">0</span>
              </button>
              <div class="dropdown-menu dropdown-menu-end chege-notif-menu p-0" id="chege-notif-menu">
                <div class="chege-notif-header">
                  <div>
                    <div class="fw-bold small">Notifications</div>
                    <div class="chege-notif-counts" id="chege-notif-counts">0 unread · 0 read</div>
                  </div>
                  <button type="button" class="btn btn-xs btn-outline-primary" id="chege-notif-read-all">Mark all read</button>
                </div>
                <div class="chege-notif-filters">
                  <button type="button" class="chege-nf-pill active" data-nf="all" id="chege-nf-all">All (0)</button>
                  <button type="button" class="chege-nf-pill" data-nf="unread" id="chege-nf-unread">Unread (0)</button>
                  <button type="button" class="chege-nf-pill" data-nf="read" id="chege-nf-read">Read (0)</button>
                </div>
                <div class="chege-notif-list" id="chege-notif-list">
                  <div class="chege-notif-empty small text-muted">Loading…</div>
                </div>
                <div class="chege-notif-footer">
                  <a href="/notifications" class="small fw-semibold">View all notifications →</a>
                </div>
              </div>
            </li>
            <li class="nav-item">
              <button class="btn btn-sm btn-outline-secondary chege-theme-btn" id="chege-theme"
                      type="button" data-chege-theme-toggle title="Toggle theme"><i class="fas fa-sun"></i></button>
            </li>
            ${active === '/app' ? '' : `<li class="nav-item"><a class="btn btn-sm btn-primary" href="/app">
              <i class="fas fa-play"></i> Open Playground</a></li>`}
          </ul>
        </div>`;

      document.getElementById('chege-notif-btn')?.addEventListener('click', () => refreshNotifications());
      document.getElementById('chege-notif-read-all')?.addEventListener('click', async () => {
        try {
          await api('/notifications/read-all', { method: 'POST' });
          await refreshNotifications();
        } catch (_) {}
      });
      document.querySelectorAll('.chege-nf-pill').forEach((pill) => {
        pill.addEventListener('click', () => {
          notifState.filter = pill.dataset.nf || 'all';
          document.querySelectorAll('.chege-nf-pill').forEach((p) => p.classList.toggle('active', p === pill));
          refreshNotifications();
        });
      });
    }

    if (side) {
      side.className = 'app-sidebar bg-dark';
      side.setAttribute('data-bs-theme', 'dark');
      const notifActive = active === '/notifications' ? ' active' : '';
      side.innerHTML = `
        <div class="sidebar-brand">
          <a href="/" class="brand-link">
            <span class="chege-brand-mark"><i class="fas fa-robot"></i></span>
            <span class="brand-text chege-brand">Chege Agent</span>
          </a>
        </div>
        <div class="sidebar-wrapper">
          <nav class="mt-2">
            <ul class="nav nav-pills flex-column chege-sidebar-nav" role="menu">
              ${navItem('/', 'fas fa-house', 'Overview', active)}
              ${navItem('/guide', 'fas fa-book', 'How it works', active)}
              ${navItem('/app', 'fas fa-terminal', 'Playground', active)}
              ${navItem('/tools', 'fas fa-wrench', 'Tools & activity', active)}
              <li class="nav-item"><a href="/notifications" class="nav-link${notifActive} d-flex align-items-center justify-content-between gap-2 text-nowrap">
                <span class="d-inline-flex align-items-center"><i class="nav-icon fas fa-bell"></i><span>Alerts</span></span>
                <span id="chege-sidebar-notif-badge" class="badge bg-danger rounded-pill d-none">0</span>
              </a></li>
              ${navItem('/api', 'fas fa-plug', 'API reference', active)}
              ${navItem('/settings', 'fas fa-sliders', 'Settings console', active)}
              ${navItem('/models', 'fas fa-brain', 'Models', active)}
              ${navItem('/status', 'fas fa-heart-pulse', 'System status', active)}
              ${navItem('/security', 'fas fa-shield-halved', 'Safety model', active)}
              <li class="nav-header">REFERENCE</li>
              ${navItem('/setup', 'fas fa-download', 'Setup guide', active)}
              ${navItem('/docs', 'fas fa-code', 'Swagger UI', active, true)}
            </ul>
          </nav>
          <div class="mt-auto p-3 small chege-sidebar-note">Personal, local-only agent.<br>No login. Loopback only.</div>
        </div>`;
    }

    if (foot) {
      foot.className = 'app-footer chege-footer';
      foot.innerHTML = `
        <div class="container-fluid d-flex flex-wrap justify-content-between align-items-center gap-2">
          <span><strong>Chege Agent</strong> <span class="chege-build-meta" data-chege-build-meta></span> · personal, local-only · no login, no telemetry</span>
          <span class="chege-footer-links">
            <a href="/guide">Guide</a> · <a href="/setup">Setup</a> · <a href="/settings">Settings</a> ·
            <a href="/tools">Tools</a> · <a href="/notifications">Notifications</a> · <a href="/models">Models</a> · <a href="/api">API</a> · <a href="/security">Safety</a> · <a href="/status">Status</a> ·
            <a href="/docs" target="_blank" rel="noopener">Swagger</a> · <a href="/healthz">Health</a>
          </span>
        </div>`;
    }

    syncTheme(themePreference());
    populateBuildInfo();
    refreshNotifications();
  }

  function formatCommitTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString([], { year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }

  let buildInfoPromise = null;
  function populateBuildInfo() {
    if (!buildInfoPromise) {
      buildInfoPromise = fetch('/healthz', { cache: 'no-store' })
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null);
    }
    buildInfoPromise.then((info) => {
      if (!info) return;
      const ver = info.version ? `v${info.version}` : '';
      const sha = info.git_commit_short && info.git_commit_short !== 'dev' ? info.git_commit_short : '';
      const when = formatCommitTime(info.git_commit_time);
      const label = [ver, sha, when].filter(Boolean).join(' · ');
      const tip = [
        info.version ? `Version: v${info.version}` : '',
        info.git_commit && info.git_commit !== 'unknown' ? `Commit: ${info.git_commit}` : '',
        info.git_commit_time ? `Committed: ${info.git_commit_time}` : '',
        info.build_time ? `Built: ${info.build_time}` : '',
      ].filter(Boolean).join('\n');
      document.querySelectorAll('[data-chege-build-meta]').forEach((el) => {
        el.textContent = label ? `(${label})` : '';
        if (tip) el.title = tip;
      });
      const statusFoot = document.getElementById('health-build-foot');
      if (statusFoot && label) {
        statusFoot.textContent = label;
        if (tip) statusFoot.title = tip;
      }
    });
  }

  document.addEventListener('DOMContentLoaded', populateBuildInfo);

  function alertBox(message, kind, opts = {}) {
    const host = document.getElementById('chege-alerts');
    const now = new Date();
    const normKind = kind || 'info';
    if (host) {
      const timeStr = formatClockTime(now);
      const wrap = document.createElement('div');
      wrap.className = `alert alert-${normKind} alert-dismissible fade show d-flex flex-wrap align-items-center justify-content-between gap-2 chege-live-alert`;
      wrap.setAttribute('role', 'alert');
      const left = document.createElement('div');
      left.className = 'd-flex flex-wrap align-items-center gap-2';
      left.innerHTML = `<span>${escapeHtml(message)}</span>
        <span class="chege-alert-time" data-ts="${now.toISOString()}" title="${escapeHtml(now.toLocaleString())}">${escapeHtml(timeStr)} · just now</span>`;
      wrap.appendChild(left);
      if (opts && opts.action && typeof opts.action.onClick === 'function') {
        const actBtn = document.createElement('button');
        actBtn.type = 'button';
        actBtn.className = `btn btn-xs ${opts.action.variant || 'btn-danger'} ms-auto me-2`;
        actBtn.textContent = opts.action.label || 'Action';
        actBtn.addEventListener('click', () => opts.action.onClick(wrap));
        wrap.appendChild(actBtn);
      }
      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'btn-close';
      closeBtn.setAttribute('data-bs-dismiss', 'alert');
      closeBtn.setAttribute('aria-label', 'Close');
      wrap.appendChild(closeBtn);
      host.innerHTML = '';
      host.appendChild(wrap);
    }
    if (opts.persist !== false) {
      const pagePath = window.location.pathname || '/';
      const source = opts.source || (pagePath === '/app' ? 'playground' : pagePath.replace(/^\//, '') || 'ui');
      api('/notifications', {
        method: 'POST',
        body: {
          title: opts.title || '',
          message: String(message || ''),
          kind: normKind,
          source: source,
          page: pagePath,
          project_slug: opts.project_slug || null,
          session_id: opts.session_id || null,
          run_id: opts.run_id || null,
          details: opts.details || null,
        },
      }).then(() => refreshNotifications()).catch(() => {});
    }
  }

  setInterval(() => {
    document.querySelectorAll('.chege-alert-time[data-ts]').forEach((el) => {
      const ts = el.getAttribute('data-ts');
      if (ts) el.textContent = `${formatClockTime(ts)} · ${relativeTime(ts)}`;
    });
  }, 15000);

  function setHostLabels() {
    const host = window.location.host || '127.0.0.1';
    document.querySelectorAll('.chege-host').forEach(function (el) { el.textContent = host; });
  }
  setHostLabels();

  window.Chege = {
    API, api, escapeHtml, markdown, highlight, shell, alertBox, setHostLabels,
    setTheme, cycleTheme, themePreference, syncTheme,
    refreshNotifications, relativeTime, formatClockTime
  };
})();
