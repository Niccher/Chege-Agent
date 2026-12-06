/* Tool governance console — reads and patches /api/v1/tools. */
(function () {
  const $ = (id) => document.getElementById(id);
  let tools = [];
  let activityRows = [];
  let riskFilter = 'all';

  const RISK_LABEL = {
    read: { text: 'Read', cls: 'bg-info', tip: 'Read-only inspection inside the project workspace' },
    write: { text: 'Write', cls: 'bg-primary', tip: 'Creates, modifies, or removes workspace files' },
    exec: { text: 'Exec', cls: 'bg-warning', tip: 'Runs shell commands, processes, or package installs in the isolated sandbox' },
  };

  function badge(risk) {
    const meta = RISK_LABEL[risk] || { text: risk || 'read', cls: 'bg-secondary', tip: 'Tool risk category' };
    return `<span class="badge ${meta.cls}" title="${Chege.escapeHtml(meta.tip)}">${Chege.escapeHtml(meta.text)}</span>`;
  }

  function render() {
    const grid = $('tool-grid');
    const query = ($('tool-search').value || '').toLowerCase().trim();
    const visible = tools.filter((t) => {
      const riskOk = riskFilter === 'all' || t.risk === riskFilter;
      const text = (t.name + ' ' + (t.purpose || '') + ' ' + (t.description || '')).toLowerCase();
      return riskOk && (!query || text.includes(query));
    });

    if (!visible.length) {
      grid.innerHTML = '<div class="col-12"><div class="empty-state"><i class="fas fa-magnifying-glass fa-3x mb-3"></i><p>No tools match this filter.</p></div></div>';
      return;
    }

    grid.innerHTML = visible.map((t) => `
      <div class="col-md-6 col-xl-4">
        <div class="chege-tool-card${t.enabled ? '' : ' is-disabled'}" data-tool="${Chege.escapeHtml(t.name)}">
          <div class="chege-tool-head">
            <span class="chege-tool-name"><i class="fas fa-wrench"></i> ${Chege.escapeHtml(t.name)}</span>
            ${badge(t.risk)}
          </div>
          <div class="chege-tool-purpose">${Chege.escapeHtml(t.purpose || t.description || '')}</div>
          <div class="chege-tool-desc">${Chege.escapeHtml(t.description || '')}</div>
          <div class="chege-tool-controls">
            <label title="Activate or deactivate this tool">
              <input type="checkbox" class="tool-enabled" ${t.enabled ? 'checked' : ''}> Enabled
            </label>
            <label title="Ask for permission before the agent uses this tool in a run">
              Grant
              <select class="form-select form-select-sm tool-grant">
                <option value="none"${t.grant_mode === 'none' ? ' selected' : ''}>No grant</option>
                <option value="prompt_once"${t.grant_mode === 'prompt_once' ? ' selected' : ''}>Prompt once</option>
              </select>
            </label>
            <button type="button" class="btn btn-sm btn-outline-primary chege-tool-save">
              <i class="fas fa-floppy-disk"></i> Save
            </button>
          </div>
        </div>
      </div>`).join('');

    grid.querySelectorAll('.chege-tool-card').forEach((card) => {
      const name = card.dataset.tool;
      const enabled = card.querySelector('.tool-enabled');
      const grant = card.querySelector('.tool-grant');
      const save = card.querySelector('.chege-tool-save');
      [enabled, grant].forEach((el) => el.addEventListener('change', () => card.classList.add('is-dirty')));
      save.addEventListener('click', () => saveTool(card, name, enabled.checked, grant.value));
    });
  }

  async function saveTool(card, name, enabled, grantMode) {
    const original = tools.find((t) => t.name === name);
    if (!original) return;
    const btn = card.querySelector('.chege-tool-save');
    btn.disabled = true;
    try {
      const result = await Chege.api('/tools/' + encodeURIComponent(name), {
        method: 'PATCH',
        body: { enabled: enabled, grant_mode: grantMode },
      });
      const index = tools.findIndex((t) => t.name === name);
      tools[index] = result.tool;
      card.classList.remove('is-dirty');
      card.classList.add('is-saved');
      card.classList.toggle('is-disabled', !result.tool.enabled);
      setTimeout(() => card.classList.remove('is-saved'), 1200);
      updateSummary();
      Chege.alertBox(`${name} updated.`, 'success');
    } catch (e) {
      card.querySelector('.tool-enabled').checked = original.enabled;
      card.querySelector('.tool-grant').value = original.grant_mode;
      Chege.alertBox('Could not update ' + name + ': ' + e.message, 'danger');
    } finally {
      btn.disabled = false;
    }
  }

  function updateSummary() {
    const enabled = tools.filter((t) => t.enabled).length;
    const gated = tools.filter((t) => t.enabled && t.grant_mode === 'prompt_once').length;
    $('tools-summary').textContent =
      `${enabled} of ${tools.length} tools active · ${gated} require a grant prompt · restarts not needed`;
  }

  function formatTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  function formatDuration(ms) {
    if (ms == null) return '';
    if (ms < 1000) return `${ms} ms`;
    return `${(ms / 1000).toFixed(ms < 10000 ? 1 : 0)} s`;
  }

  function statusBadge(status) {
    const st = String(status || '').toLowerCase();
    const meta = st === 'completed'
      ? { cls: 'bg-success', label: 'Completed' }
      : (st === 'error' || st === 'failed')
        ? { cls: 'bg-danger', label: st === 'failed' ? 'Failed' : 'Error' }
        : st === 'rejected'
          ? { cls: 'bg-warning text-dark', label: 'Rejected' }
          : { cls: 'bg-secondary', label: status || 'Running' };
    return `<span class="badge ${meta.cls}">${Chege.escapeHtml(meta.label)}</span>`;
  }

  function populateActivityFilterOptions(rows) {
    const projSel = $('activity-filter-project');
    const toolSel = $('activity-filter-tool');
    if (projSel) {
      const cur = projSel.value;
      const projects = Array.from(new Set(rows.map((r) => r.project_slug || r.project_name || '').filter(Boolean))).sort();
      projSel.innerHTML = '<option value="">All projects</option>' +
        projects.map((p) => `<option value="${Chege.escapeHtml(p)}">${Chege.escapeHtml(p)}</option>`).join('');
      if (projects.includes(cur)) projSel.value = cur;
    }
    if (toolSel) {
      const cur = toolSel.value;
      const toolNames = Array.from(new Set(rows.map((r) => r.tool || '').filter(Boolean))).sort();
      toolSel.innerHTML = '<option value="">All tools</option>' +
        toolNames.map((t) => `<option value="${Chege.escapeHtml(t)}">${Chege.escapeHtml(t)}</option>`).join('');
      if (toolNames.includes(cur)) toolSel.value = cur;
    }
  }

  function renderFilteredActivity() {
    const body = $('tool-activity-body');
    const summary = $('activity-summary');
    if (!activityRows.length) {
      summary.textContent = 'No tool calls recorded yet.';
      body.innerHTML = '<tr><td colspan="5" class="text-muted small">Run the agent and its tool calls will appear here automatically.</td></tr>';
      return;
    }

    const fProject = ($('activity-filter-project')?.value || '').trim();
    const fTool = ($('activity-filter-tool')?.value || '').trim();
    const fThread = ($('activity-filter-thread')?.value || '').toLowerCase().trim();
    const fResult = ($('activity-filter-result')?.value || '').trim().toLowerCase();

    const filtered = activityRows.filter((row) => {
      if (fProject && (row.project_slug || row.project_name || '') !== fProject) return false;
      if (fTool && (row.tool || '') !== fTool) return false;
      if (fThread) {
        const hay = `${row.session_title || ''} ${row.session_id || ''}`.toLowerCase();
        if (!hay.includes(fThread)) return false;
      }
      if (fResult) {
        const st = String(row.status || '').toLowerCase();
        if (fResult === 'error') {
          if (st !== 'error' && st !== 'failed') return false;
        } else if (st !== fResult) {
          return false;
        }
      }
      return true;
    });

    summary.textContent = filtered.length === activityRows.length
      ? `${activityRows.length} recent tool call${activityRows.length === 1 ? '' : 's'} · newest first`
      : `Showing ${filtered.length} of ${activityRows.length} recent tool calls · newest first`;

    if (!filtered.length) {
      body.innerHTML = '<tr><td colspan="5" class="text-muted small">No tool calls match the current filters.</td></tr>';
      return;
    }

    body.innerHTML = filtered.map((row) => {
      const project = `${Chege.escapeHtml(row.project_name || row.project_slug || '—')} / ${Chege.escapeHtml(row.session_title || '—')}`;
      const result = row.result_preview
        ? `<div class="small text-muted mt-1">${Chege.escapeHtml(row.result_preview)}</div>`
        : '';
      return `<tr>
        <td class="text-nowrap"><div>${Chege.escapeHtml(formatTime(row.started_at))}</div>
          <div class="small text-muted">${Chege.escapeHtml(formatDuration(row.duration_ms))}</div></td>
        <td class="small">${project}</td>
        <td><code>${Chege.escapeHtml(row.tool || '—')}</code></td>
        <td>${Chege.escapeHtml(row.summary || '—')}</td>
        <td>${statusBadge(row.status)}${result}</td>
      </tr>`;
    }).join('');
  }

  function renderActivity(data) {
    activityRows = data.activity || [];
    populateActivityFilterOptions(activityRows);
    renderFilteredActivity();
  }

  async function loadActivity() {
    try {
      const data = await Chege.api('/activity/tools?limit=200');
      renderActivity(data);
    } catch (e) {
      $('activity-summary').textContent = 'Could not load tool activity: ' + e.message;
      $('tool-activity-body').innerHTML = '<tr><td colspan="5" class="text-danger small">Activity unavailable.</td></tr>';
    }
  }

  async function load() {
    try {
      const data = await Chege.api('/tools');
      tools = data.tools || [];
      updateSummary();
      render();
    } catch (e) {
      Chege.alertBox('Could not load tools: ' + e.message, 'danger');
    }
  }

  async function loadMcpServers() {
    const host = $('mcp-list');
    if (!host) return;
    try {
      const data = await Chege.api('/mcp');
      const servers = data.servers || [];
      if (!servers.length) {
        host.innerHTML = '<div class="text-muted small">No MCP servers configured yet.</div>';
        return;
      }
      host.innerHTML = `<div class="table-responsive"><table class="table table-sm align-middle mb-0">
        <thead><tr><th>Server</th><th>Transport</th><th>Target</th><th>Status</th><th>Tools</th><th class="text-end">Actions</th></tr></thead>
        <tbody>${servers.map((s) => {
          const target = s.transport === 'stdio'
            ? [s.command || '', ...(s.args || [])].join(' ').trim()
            : (s.url || '');
          const st = s.connected
            ? '<span class="badge bg-success">Connected</span>'
            : `<span class="badge bg-secondary">Disconnected</span>${s.error ? `<div class="small text-danger mt-1">${Chege.escapeHtml(s.error)}</div>` : ''}`;
          return `<tr data-mcp="${Chege.escapeHtml(s.name)}">
            <td><code>${Chege.escapeHtml(s.name)}</code></td>
            <td class="small">${Chege.escapeHtml(s.transport)}</td>
            <td class="small"><code>${Chege.escapeHtml(target)}</code></td>
            <td>${st}</td>
            <td class="small">${s.tool_count || 0}</td>
            <td class="text-end text-nowrap">
              <button type="button" class="btn btn-xs btn-outline-primary mcp-reload" title="Reconnect & refresh tools"><i class="fas fa-rotate"></i></button>
              <button type="button" class="btn btn-xs btn-outline-danger mcp-delete" title="Remove server"><i class="fas fa-trash"></i></button>
            </td>
          </tr>`;
        }).join('')}</tbody></table></div>`;

      host.querySelectorAll('.mcp-reload').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const name = btn.closest('tr').dataset.mcp;
          btn.disabled = true;
          try {
            const res = await Chege.api('/mcp/' + encodeURIComponent(name) + '/reload', { method: 'POST' });
            Chege.alertBox(
              res.server.connected
                ? `MCP server '${name}' connected (${res.server.tool_count} tool(s)).`
                : `MCP server '${name}' failed to connect: ${res.server.error || 'unknown error'}`,
              res.server.connected ? 'success' : 'warning'
            );
            await Promise.all([loadMcpServers(), load()]);
          } catch (e) {
            Chege.alertBox('Reload failed: ' + e.message, 'danger');
          } finally {
            btn.disabled = false;
          }
        });
      });

      host.querySelectorAll('.mcp-delete').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const name = btn.closest('tr').dataset.mcp;
          if (!confirm(`Remove MCP server '${name}' and unregister its tools?`)) return;
          btn.disabled = true;
          try {
            await Chege.api('/mcp/' + encodeURIComponent(name), { method: 'DELETE' });
            Chege.alertBox(`Removed MCP server '${name}'.`, 'success');
            await Promise.all([loadMcpServers(), load()]);
          } catch (e) {
            Chege.alertBox('Remove failed: ' + e.message, 'danger');
          } finally {
            btn.disabled = false;
          }
        });
      });
    } catch (e) {
      host.innerHTML = `<div class="text-danger small">Could not load MCP servers: ${Chege.escapeHtml(e.message)}</div>`;
    }
  }

  function syncMcpTransportFields() {
    const transport = $('mcp-transport')?.value || 'stdio';
    const isStdio = transport === 'stdio';
    $('mcp-cmd-group')?.classList.toggle('d-none', !isStdio);
    $('mcp-args-group')?.classList.toggle('d-none', !isStdio);
    $('mcp-url-group')?.classList.toggle('d-none', isStdio);
  }

  async function onAddMcpServer(e) {
    e.preventDefault();
    const btn = $('mcp-add-btn');
    const transport = $('mcp-transport').value;
    const payload = {
      name: $('mcp-name').value.trim(),
      transport: transport,
      enabled: true,
    };
    if (transport === 'stdio') {
      payload.command = $('mcp-command').value.trim();
      const rawArgs = $('mcp-args').value.trim();
      payload.args = rawArgs ? rawArgs.split(/\s+/) : [];
    } else {
      payload.url = $('mcp-url').value.trim();
    }
    btn.disabled = true;
    try {
      const res = await Chege.api('/mcp', { method: 'POST', body: payload });
      const s = res.server || {};
      Chege.alertBox(
        s.connected
          ? `Connected MCP server '${s.name}' (${s.tool_count} tool(s) registered).`
          : `Saved MCP server '${s.name}', but connection failed: ${s.error || 'check settings'}.`,
        s.connected ? 'success' : 'warning'
      );
      $('mcp-add-form').reset();
      syncMcpTransportFields();
      await Promise.all([loadMcpServers(), load()]);
    } catch (err) {
      Chege.alertBox('Could not save MCP server: ' + err.message, 'danger');
    } finally {
      btn.disabled = false;
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    Chege.shell('/tools');
    $('tool-search').addEventListener('input', render);
    $('risk-filter').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-risk]');
      if (!btn) return;
      riskFilter = btn.dataset.risk;
      $('risk-filter').querySelectorAll('[data-risk]').forEach((b) => b.classList.toggle('active', b === btn));
      render();
    });
    $('refresh-activity').addEventListener('click', loadActivity);
    $('activity-filter-project')?.addEventListener('change', renderFilteredActivity);
    $('activity-filter-tool')?.addEventListener('change', renderFilteredActivity);
    $('activity-filter-thread')?.addEventListener('input', renderFilteredActivity);
    $('activity-filter-result')?.addEventListener('change', renderFilteredActivity);
    $('activity-filter-clear')?.addEventListener('click', () => {
      if ($('activity-filter-project')) $('activity-filter-project').value = '';
      if ($('activity-filter-tool')) $('activity-filter-tool').value = '';
      if ($('activity-filter-thread')) $('activity-filter-thread').value = '';
      if ($('activity-filter-result')) $('activity-filter-result').value = '';
      renderFilteredActivity();
    });
    $('refresh-mcp')?.addEventListener('click', loadMcpServers);
    $('mcp-transport')?.addEventListener('change', syncMcpTransportFields);
    $('mcp-add-form')?.addEventListener('submit', onAddMcpServer);
    syncMcpTransportFields();
    load();
    loadMcpServers();
    loadActivity();
  });
})();
