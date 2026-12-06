/* Dedicated /notifications detail page. */
(function () {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => Chege.escapeHtml(v);

  function kindBadge(kind) {
    const map = {
      danger: ['bg-danger-subtle text-danger-emphasis', 'fa-circle-xmark', 'Error'],
      warning: ['bg-warning-subtle text-warning-emphasis', 'fa-triangle-exclamation', 'Warning'],
      success: ['bg-success-subtle text-success-emphasis', 'fa-circle-check', 'Success'],
      info: ['bg-primary-subtle text-primary-emphasis', 'fa-circle-info', 'Info'],
    };
    const [cls, icon, label] = map[kind] || map.info;
    return `<span class="badge ${cls}"><i class="fas ${icon} me-1"></i>${label}</span>`;
  }

  async function loadPage() {
    const status = $('np-status').value;
    const kind = $('np-kind').value;
    const source = $('np-source').value;
    const q = $('np-search').value.trim();
    const params = new URLSearchParams({ status, limit: '200' });
    if (kind) params.set('kind', kind);
    if (source) params.set('source', source);
    if (q) params.set('q', q);

    try {
      const data = await Chege.api(`/notifications?${params.toString()}`);
      $('np-total').textContent = String(data.total_count || 0);
      $('np-unread').textContent = String(data.unread_count || 0);
      $('np-read').textContent = String(data.read_count || 0);
      const items = data.notifications || [];
      $('np-showing').textContent = String(items.length);

      const host = $('np-list');
      if (!items.length) {
        host.innerHTML = `<div class="card"><div class="card-body text-center text-muted py-5">
          <i class="far fa-bell-slash fa-2x mb-2"></i>
          <div>No notifications match the current filters.</div>
        </div></div>`;
        return;
      }

      host.innerHTML = items.map((n) => {
        const created = n.created_at ? new Date(n.created_at) : null;
        const tsLabel = created && !Number.isNaN(created.getTime())
          ? `${created.toLocaleString()} (${Chege.relativeTime(created)})`
          : '';
        const readLabel = n.read_at ? `Read ${Chege.relativeTime(n.read_at)}` : '';
        const originBadges = [
          n.source ? `<span class="badge bg-secondary-subtle text-secondary-emphasis"><i class="fas fa-cube me-1"></i>${esc(n.source)}</span>` : '',
          n.page ? `<a href="${esc(n.page)}" class="badge bg-light text-dark border text-decoration-none"><i class="fas fa-link me-1"></i>${esc(n.page)}</a>` : '',
          n.project_slug ? `<span class="badge bg-info-subtle text-info-emphasis"><i class="fas fa-folder me-1"></i>${esc(n.project_slug)}</span>` : '',
          n.run_id ? `<span class="badge bg-light text-muted border font-monospace">run:${esc(n.run_id.slice(0, 8))}</span>` : '',
        ].filter(Boolean).join(' ');

        const detailsHtml = n.details
          ? `<details class="mt-2">
              <summary class="small text-muted" style="cursor:pointer">What happened / Technical details</summary>
              <pre class="notif-details-pre">${esc(JSON.stringify(n.details, null, 2))}</pre>
            </details>`
          : '';

        return `<div class="notif-page-card kind-${esc(n.kind)}${n.is_read ? '' : ' is-unread'}" data-nid="${esc(n.id)}">
          <div class="d-flex flex-wrap justify-content-between align-items-start gap-2">
            <div class="d-flex flex-wrap align-items-center gap-2">
              ${!n.is_read ? '<span class="chege-unread-dot" title="Unread"></span>' : ''}
              ${kindBadge(n.kind)}
              ${n.title ? `<strong class="small">${esc(n.title)}</strong>` : ''}
              <span class="small text-muted"><i class="far fa-clock me-1"></i>${esc(tsLabel)}</span>
              ${readLabel ? `<span class="small text-success">· ${esc(readLabel)}</span>` : ''}
            </div>
            <div class="d-flex align-items-center gap-1 flex-shrink-0">
              <button type="button" class="btn btn-xs btn-outline-primary np-toggle-read" data-nid="${esc(n.id)}" data-read="${n.is_read ? '1' : '0'}">
                <i class="fas ${n.is_read ? 'fa-envelope' : 'fa-envelope-open'} me-1"></i>${n.is_read ? 'Mark unread' : 'Mark read'}
              </button>
              <button type="button" class="btn btn-xs btn-outline-danger np-delete" data-nid="${esc(n.id)}" title="Delete">
                <i class="fas fa-trash"></i>
              </button>
            </div>
          </div>
          <div class="mt-2">${esc(n.message)}</div>
          ${originBadges ? `<div class="d-flex flex-wrap gap-1 mt-2">${originBadges}</div>` : ''}
          ${detailsHtml}
        </div>`;
      }).join('');

      host.querySelectorAll('.np-toggle-read').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const isRead = btn.dataset.read === '1';
          try {
            await Chege.api(`/notifications/${encodeURIComponent(btn.dataset.nid)}`, {
              method: 'PATCH',
              body: { is_read: !isRead },
            });
            await Promise.all([loadPage(), Chege.refreshNotifications()]);
          } catch (e) { Chege.alertBox(e.message, 'danger', { persist: false }); }
        });
      });

      host.querySelectorAll('.np-delete').forEach((btn) => {
        btn.addEventListener('click', async () => {
          try {
            await Chege.api(`/notifications/${encodeURIComponent(btn.dataset.nid)}`, { method: 'DELETE' });
            await Promise.all([loadPage(), Chege.refreshNotifications()]);
          } catch (e) { Chege.alertBox(e.message, 'danger', { persist: false }); }
        });
      });
    } catch (e) {
      $('np-list').innerHTML = `<div class="alert alert-danger">${esc(e.message)}</div>`;
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    Chege.shell('/notifications');
    ['np-status', 'np-kind', 'np-source'].forEach((id) => $(id).addEventListener('change', loadPage));
    $('np-search').addEventListener('input', loadPage);
    $('notif-refresh-btn').addEventListener('click', () => { loadPage(); Chege.refreshNotifications(); });
    $('notif-read-all-btn').addEventListener('click', async () => {
      await Chege.api('/notifications/read-all', { method: 'POST' });
      await Promise.all([loadPage(), Chege.refreshNotifications()]);
    });
    $('notif-clear-read-btn').addEventListener('click', async () => {
      await Chege.api('/notifications?scope=read', { method: 'DELETE' });
      await Promise.all([loadPage(), Chege.refreshNotifications()]);
    });
    $('notif-clear-all-btn').addEventListener('click', async () => {
      await Chege.api('/notifications?scope=all', { method: 'DELETE' });
      await Promise.all([loadPage(), Chege.refreshNotifications()]);
    });
    loadPage();
  });
})();
