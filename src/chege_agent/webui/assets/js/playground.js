/* Chege Agent playground — REST + SSE client for /api/v1. */
(function () {
  const state = {
    project: null, session: null, sessionTitle: 'Thread', activeProvider: null, runId: null, es: null, lastSeq: 0,
    running: false,
    providers: [], tools: [], pending: [], pendingAttachments: [], toolSeq: 0,
    messages: [], todos: [], settings: null, activity: [],
    reasoning: '', reasoningStarted: false, reasoningFinished: false,
    reasoningSeq: 0, reasoningStartedAt: null, reasoningTimer: null,
    currentStep: 0, reasoningStepText: '', reasoningStepCount: 0,
    waitingTimer: null, waitingStartedAt: null,
    treeNodes: [], collapsedDirs: new Set(), activeFile: null,
    inlineContent: '', inspectorFile: null, inspectorContent: '', inspectorWrap: false, inspectorMdPreview: true,
    lastFailure: null, lastPrompt: ''
  };
  const RESUME_KEY = 'chege-run-resume';
  const $ = (id) => document.getElementById(id);
  const esc = (value) => Chege.escapeHtml(value);

  function isNearBottom(el, threshold = 40) {
    if (!el) return true;
    return (el.scrollHeight - el.scrollTop - el.clientHeight) <= threshold;
  }

  function setRunning(active) {
    state.running = !!active;
    const sendBtn = $('send-btn');
    const stopBtn = $('cancel-btn');
    if (sendBtn) sendBtn.classList.toggle('d-none', state.running);
    if (stopBtn) stopBtn.classList.toggle('d-none', !state.running);
    if (!state.running) hideWaitingBubble();
  }

  function showWaitingBubble(label) {
    hideWaitingBubble();
    const scroll = $('chat-scroll');
    if (!scroll) return;
    state.waitingStartedAt = Date.now();
    const el = document.createElement('div');
    el.id = 'waiting-live';
    el.className = 'chat-bubble waiting-bubble';
    el.innerHTML = `<i class="fas fa-spinner fa-spin"></i>
      <span class="waiting-label">${esc(label || 'Waiting for the model…')}</span>
      <span class="waiting-elapsed small text-muted ms-auto">0s</span>`;
    scroll.appendChild(el);
    scroll.scrollTop = scroll.scrollHeight;
    state.waitingTimer = setInterval(() => {
      const node = $('waiting-live');
      if (!node || !state.waitingStartedAt) return;
      const elapsed = node.querySelector('.waiting-elapsed');
      if (elapsed) elapsed.textContent = formatDuration(Date.now() - state.waitingStartedAt) || '0s';
    }, 1000);
  }

  function hideWaitingBubble() {
    if (state.waitingTimer) { clearInterval(state.waitingTimer); state.waitingTimer = null; }
    state.waitingStartedAt = null;
    $('waiting-live')?.remove();
  }

  async function ensureNoActiveRun(actionLabel) {
    if (!state.es) return true;
    // Verify with the server whether the run is actually still active (self-heal stale EventSource).
    if (state.runId) {
      try {
        const info = await Chege.api('/runs/' + encodeURIComponent(state.runId));
        const st = info.run && info.run.status;
        if (st && st !== 'running' && st !== 'awaiting_approval' && st !== 'awaiting_input') {
          closeStream();
          clearResume();
          return true;
        }
      } catch (_) {
        closeStream();
        clearResume();
        return true;
      }
    }
    const activeRunId = state.runId;
    Chege.alertBox(
      `A run is already active. Wait or cancel it before ${actionLabel || 'continuing'}.`,
      'warning',
      {
        title: 'Active run in progress',
        project_slug: state.project,
        session_id: state.session,
        run_id: activeRunId,
        action: activeRunId
          ? {
              label: 'Stop active run',
              variant: 'btn-danger',
              onClick: async (alertEl) => {
                try {
                  await Chege.api(`/runs/${encodeURIComponent(activeRunId)}/cancel`, { method: 'POST' });
                  finishRun('Cancelled', 'warn');
                  alertEl?.remove();
                } catch (e) {
                  closeStream();
                  clearResume();
                  alertEl?.remove();
                }
              },
            }
          : null,
      }
    );
    return false;
  }

  /* ------------------------------------------------------------------ */
  /* Status, chat and phase UI                                           */
  /* ------------------------------------------------------------------ */
  function setStatus(text, kind) {
    const badge = $('run-status');
    if (!badge) return;
    badge.innerHTML = `<span class="status-dot status-${kind || 'warn'}"></span>${esc(text)}`;
  }

  function setPhase(label, active) {
    const phase = $('run-phase');
    if (!phase) return;
    if (!active || !label) { phase.classList.add('d-none'); return; }
    phase.classList.remove('d-none');
    $('run-phase-label').textContent = label;
  }

  function updateReasoningView(forceScroll = false) {
    const view = $('reasoning-view');
    if (!view) return;
    const shouldStick = forceScroll || isNearBottom(view);
    view.textContent = state.reasoning || 'No reasoning yet.';
    if (shouldStick) view.scrollTop = view.scrollHeight;
  }

  function stopReasoningTimer() {
    if (state.reasoningTimer) {
      clearInterval(state.reasoningTimer);
      state.reasoningTimer = null;
    }
  }

  function resetReasoning() {
    stopReasoningTimer();
    state.reasoning = '';
    state.reasoningStarted = false;
    state.reasoningFinished = false;
    state.reasoningStartedAt = null;
    state.currentStep = 0;
    state.reasoningStepText = '';
    state.reasoningStepCount = 0;
    updateReasoningView();
  }

  function updateLiveReasoningDuration() {
    const el = $('reasoning-live');
    if (!el || !state.reasoningStartedAt) return;
    const duration = el.querySelector('.reasoning-duration');
    if (duration) duration.textContent = `Thinking ${formatDuration(Date.now() - state.reasoningStartedAt)}…`;
  }

  function reasoningAccordionId() {
    state.reasoningSeq += 1;
    return 'reasoning-' + state.reasoningSeq;
  }

  function reasoningAccordionMarkup(id, durationMs, expanded, metaLine, titleLabel, isLive) {
    let duration;
    if (isLive) {
      duration = durationMs ? `Thinking ${formatDuration(durationMs)}…` : 'Thinking…';
    } else {
      duration = durationMs ? `Thought for ${formatDuration(durationMs)}` : 'Thought';
    }
    const collapsedClass = expanded ? 'accordion-button' : 'accordion-button collapsed';
    const showClass = expanded ? ' show' : '';
    const title = titleLabel || 'Reasoning';
    return `<div class="accordion reasoning-accordion" id="reasoning-acc-${id}">
      <div class="accordion-item">
        <h2 class="accordion-header" id="reasoning-heading-${id}">
          <button class="${collapsedClass}" type="button" data-bs-toggle="collapse"
                  data-bs-target="#reasoning-collapse-${id}" aria-expanded="${expanded ? 'true' : 'false'}"
                  aria-controls="reasoning-collapse-${id}">
            <i class="fas fa-brain me-2"></i><span class="reasoning-title">${esc(title)}</span>
            <span class="reasoning-duration">${esc(duration)}</span>
          </button>
        </h2>
        <div id="reasoning-collapse-${id}" class="accordion-collapse collapse${showClass}"
             aria-labelledby="reasoning-heading-${id}" data-bs-parent="#reasoning-acc-${id}">
          <div class="accordion-body">
            <div class="reasoning-content"></div>
            <div class="reasoning-footer">
              <span class="message-meta">${esc(metaLine || '')}</span>
              <button type="button" class="btn btn-xs btn-outline-secondary reasoning-copy">
                <i class="far fa-copy"></i> Copy
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>`;
  }

  function wireReasoningCopy(bubble, getText) {
    const button = bubble.querySelector('.reasoning-copy');
    if (button) button.addEventListener('click', () => copyText(getText() || ''));
  }

  function reasoningBubble() {
    let el = $('reasoning-live');
    if (!el) {
      state.reasoningStepCount += 1;
      const stepNum = state.currentStep || state.reasoningStepCount;
      const titleLabel = state.reasoningStepCount > 1 ? `Reasoning · Step ${stepNum}` : 'Reasoning';
      el = document.createElement('div');
      el.className = 'reasoning-step';
      el.id = 'reasoning-live';
      const id = reasoningAccordionId();
      const started = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      el.innerHTML = reasoningAccordionMarkup(id, 0, true, started, titleLabel, true);
      wireReasoningCopy(el, () => (el.dataset.finalText !== undefined ? el.dataset.finalText : state.reasoningStepText));
      const bubble = liveBubble();
      const slot = bubble.querySelector('.turn-steps') || bubble;
      slot.appendChild(el);
    }
    return el;
  }

  function finishReasoning() {
    const bubble = $('reasoning-live');
    if (bubble) {
      bubble.dataset.finalText = state.reasoningStepText;
      if (state.reasoningStartedAt) {
        const elapsed = Date.now() - state.reasoningStartedAt;
        const duration = bubble.querySelector('.reasoning-duration');
        if (duration) duration.textContent = `Thought for ${formatDuration(elapsed)}`;
      }
      const collapseEl = bubble.querySelector('.accordion-collapse');
      if (collapseEl && window.bootstrap) {
        bootstrap.Collapse.getOrCreateInstance(collapseEl, { toggle: false }).hide();
      }
      bubble.removeAttribute('id');
    }
    stopReasoningTimer();
    state.reasoningStartedAt = null;
    state.reasoningStepText = '';
    state.reasoningFinished = true;
  }

  function appendReasoning(text) {
    if (!text) return;
    const isFreshStep = !$('reasoning-live');
    if (isFreshStep && state.reasoning) {
      const nextStep = state.currentStep || (state.reasoningStepCount + 1);
      state.reasoning += `\n\n--- Step ${nextStep} ---\n\n`;
    }
    state.reasoning += text;
    state.reasoningStepText += text;
    if (!state.reasoningStartedAt) {
      state.reasoningStartedAt = Date.now();
      state.reasoningTimer = setInterval(updateLiveReasoningDuration, 1000);
    }
    if (!state.reasoningStarted) {
      state.reasoningStarted = true;
      addActivity('thinking.delta', 'Reasoning stream started');
    }
    const chatScroll = $('chat-scroll');
    const stickChat = isNearBottom(chatScroll, 64);
    const bubble = reasoningBubble();
    const contentEl = bubble.querySelector('.reasoning-content');
    const stickInner = isNearBottom(contentEl, 36);
    contentEl.textContent += text;
    if (stickInner) contentEl.scrollTop = contentEl.scrollHeight;
    if (stickChat && chatScroll) chatScroll.scrollTop = chatScroll.scrollHeight;
    updateReasoningView();
    updateLiveReasoningDuration();
  }

  function parseDate(value) {
    if (!value) return null;
    const text = String(value);
    const normalized = /[zZ]|[+-]\d\d:?\d\d$/.test(text) ? text : text + 'Z';
    const date = new Date(normalized);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function formatDuration(ms) {
    if (ms == null || ms === 0) return '';
    if (ms < 1000) return `${ms} ms`;
    if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
    const minutes = Math.floor(ms / 60000);
    const seconds = Math.round((ms % 60000) / 1000);
    return `${minutes}m ${seconds}s`;
  }

  function formatNumber(value) {
    return Number(value || 0).toLocaleString();
  }

  function parseMetrics(meta) {
    if (!meta) return null;
    let value = meta.metrics_json ?? meta.metrics;
    if (!value) return null;
    if (typeof value === 'string') {
      try { value = JSON.parse(value); } catch (_) { return null; }
    }
    return value && typeof value === 'object' ? value : null;
  }

  function messageTimeLine(meta) {
    const created = parseDate(meta && meta.created_at);
    return created ? created.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '';
  }

  function messageMetaLine(meta) {
    const bits = [];
    const time = messageTimeLine(meta);
    if (time) bits.push(time);
    const metrics = parseMetrics(meta);
    if (metrics) {
      if (metrics.duration_ms) bits.push(formatDuration(metrics.duration_ms));
      if (metrics.total_tokens) {
        const detail = [];
        if (metrics.prompt_tokens) detail.push(`${formatNumber(metrics.prompt_tokens)} in`);
        if (metrics.completion_tokens) detail.push(`${formatNumber(metrics.completion_tokens)} out`);
        bits.push(`${formatNumber(metrics.total_tokens)} tokens${detail.length ? ` (${detail.join(' / ')})` : ''}`);
        if (metrics.duration_ms && metrics.completion_tokens) {
          const tokensPerSecond = metrics.completion_tokens / (metrics.duration_ms / 1000);
          if (Number.isFinite(tokensPerSecond) && tokensPerSecond > 0) {
            bits.push(`${tokensPerSecond.toFixed(2)} tok/s`);
          }
        }
      }
      if (metrics.model) bits.push(String(metrics.model).split('/').pop());
    }
    return bits.join(' · ');
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const area = document.createElement('textarea');
        area.value = text;
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        area.remove();
      }
      Chege.alertBox('Copied to clipboard.', 'success');
    } catch (_) {
      Chege.alertBox('Could not copy to clipboard.', 'danger');
    }
  }

  async function resendPrompt(text) {
    if (!state.session) { Chege.alertBox('Create or select a thread first.', 'warning'); return; }
    if (!(await ensureNoActiveRun('resending'))) return;
    $('prompt-input').value = text || '';
    $('prompt-input').focus();
    sendPrompt();
  }

  function addMessageActions(footer, role, content, getContent) {
    const actions = document.createElement('div');
    actions.className = 'message-actions';
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'btn btn-xs btn-outline-secondary';
    copy.innerHTML = '<i class="far fa-copy"></i> Copy';
    copy.addEventListener('click', () => copyText(getContent ? getContent() : (content || '')));
    actions.appendChild(copy);
    if (role === 'user') {
      const resend = document.createElement('button');
      resend.type = 'button';
      resend.className = 'btn btn-xs btn-outline-primary';
      resend.innerHTML = '<i class="fas fa-rotate-right"></i> Resend';
      resend.addEventListener('click', () => resendPrompt(content || ''));
      actions.appendChild(resend);
    }
    footer.appendChild(actions);
  }

  function mediaUrlFor(relPath) {
    if (!state.project || !relPath) return '';
    return `${Chege.API}/files/media?project_slug=${encodeURIComponent(state.project)}&path=${encodeURIComponent(relPath)}`;
  }

  function parseMessageMedia(meta) {
    if (!meta) return [];
    if (Array.isArray(meta.attachments)) return meta.attachments;
    if (!meta.media_json) return [];
    try {
      const parsed = typeof meta.media_json === 'string' ? JSON.parse(meta.media_json) : meta.media_json;
      return Array.isArray(parsed) ? parsed : [];
    } catch (_) {
      return [];
    }
  }

  function formatFileSize(bytes) {
    const n = Number(bytes || 0);
    if (!n || n < 0) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  function isImageAttachment(att) {
    if (!att) return false;
    if (att.kind === 'image') return true;
    const mime = String(att.mime_type || '').toLowerCase();
    if (mime.startsWith('image/')) return true;
    const path = String(att.path || att.name || '').toLowerCase();
    return /\.(png|jpe?g|webp|gif)$/.test(path);
  }

  function docBadgeInfo(att) {
    const name = String(att?.name || att?.path || 'file').toLowerCase();
    const ext = name.includes('.') ? name.split('.').pop() : 'doc';
    if (ext === 'pdf') return { cls: 'att-pdf', icon: 'fa-file-pdf', label: 'PDF' };
    if (ext === 'docx' || ext === 'doc') return { cls: 'att-word', icon: 'fa-file-word', label: 'DOCX' };
    if (['csv', 'tsv', 'json', 'jsonl', 'yaml', 'yml', 'xml', 'toml', 'sql'].includes(ext)) {
      return { cls: 'att-data', icon: 'fa-file-csv', label: ext.toUpperCase().slice(0, 4) };
    }
    if (['py', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'html', 'htm', 'css', 'scss', 'c', 'h', 'cpp', 'hpp', 'cc', 'java', 'kt', 'go', 'rs', 'rb', 'php', 'sh', 'bash', 'zsh', 'swift', 'dart'].includes(ext)) {
      return { cls: 'att-code', icon: 'fa-file-code', label: ext.toUpperCase().slice(0, 4) };
    }
    return { cls: 'att-text', icon: 'fa-file-lines', label: (ext || 'TXT').toUpperCase().slice(0, 4) };
  }

  function updateAttachBadge() {
    const badge = $('attach-count-badge');
    if (!badge) return;
    const count = state.pendingAttachments.length;
    if (count > 0) {
      badge.textContent = String(count);
      badge.classList.remove('d-none');
    } else {
      badge.textContent = '';
      badge.classList.add('d-none');
    }
  }

  async function openAttachmentPreview(att) {
    if (!att) return;
    const modalEl = $('attachment-preview-modal');
    if (!modalEl || !window.bootstrap) {
      if (isImageAttachment(att) && att.path) window.open(mediaUrlFor(att.path), '_blank', 'noopener');
      return;
    }
    const titleEl = $('att-preview-title');
    const metaEl = $('att-preview-meta');
    const iconEl = $('att-preview-icon');
    const pathEl = $('att-preview-path');
    const loadingEl = $('att-preview-loading');
    const imgWrap = $('att-preview-image-wrap');
    const imgEl = $('att-preview-img');
    const textEl = $('att-preview-text');
    const truncEl = $('att-preview-truncated');
    const openRawEl = $('att-preview-open-raw');

    const isImg = isImageAttachment(att);
    const badge = docBadgeInfo(att);
    if (titleEl) titleEl.textContent = att.name || att.path || 'Attachment';
    if (metaEl) metaEl.textContent = [isImg ? 'IMAGE' : badge.label, formatFileSize(att.size_bytes)].filter(Boolean).join(' · ');
    if (iconEl) iconEl.className = `fas ${isImg ? 'fa-image' : badge.icon} text-primary`;
    if (pathEl) pathEl.textContent = att.path || '';
    if (imgWrap) imgWrap.classList.add('d-none');
    if (textEl) { textEl.classList.add('d-none'); textEl.textContent = ''; }
    if (truncEl) truncEl.classList.add('d-none');
    if (openRawEl) openRawEl.classList.add('d-none');

    const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
    modal.show();

    if (isImg) {
      const url = att.previewUrl || mediaUrlFor(att.path);
      if (loadingEl) loadingEl.classList.add('d-none');
      if (imgEl) imgEl.src = url;
      if (imgWrap) imgWrap.classList.remove('d-none');
      if (openRawEl && att.path) {
        openRawEl.href = mediaUrlFor(att.path);
        openRawEl.classList.remove('d-none');
      }
      return;
    }

    if (loadingEl) loadingEl.classList.remove('d-none');
    try {
      const qs = new URLSearchParams({ project_slug: state.project || '', path: att.path || '' });
      const data = await Chege.api(`/files/preview?${qs.toString()}`);
      if (loadingEl) loadingEl.classList.add('d-none');
      if (textEl) {
        textEl.textContent = data.content || '(Empty document)';
        textEl.classList.remove('d-none');
      }
      if (truncEl && data.truncated) truncEl.classList.remove('d-none');
    } catch (e) {
      if (loadingEl) loadingEl.classList.add('d-none');
      if (textEl) {
        textEl.textContent = `Could not load preview: ${e.message}`;
        textEl.classList.remove('d-none');
      }
    }
  }

  function renderPendingAttachments() {
    const host = $('pending-attachments');
    updateAttachBadge();
    if (!host) return;
    if (!state.pendingAttachments.length) {
      host.innerHTML = '';
      host.classList.add('d-none');
      return;
    }
    host.classList.remove('d-none');
    host.innerHTML = state.pendingAttachments.map((att, idx) => {
      const isImg = isImageAttachment(att);
      const sizeStr = formatFileSize(att.size_bytes);
      const visual = isImg
        ? `<img class="pending-att-thumb" src="${esc(att.previewUrl || mediaUrlFor(att.path))}" alt="${esc(att.name)}">`
        : (() => {
            const b = docBadgeInfo(att);
            return `<span class="att-doc-badge ${b.cls}"><i class="fas ${b.icon}"></i><span>${esc(b.label)}</span></span>`;
          })();
      return `
        <div class="pending-att-chip" data-preview-att="${idx}" title="Click to preview ${esc(att.path || att.name)}">
          ${visual}
          <span class="pending-att-info">
            <span class="pending-att-name">${esc(att.name)}</span>
            ${sizeStr ? `<span class="pending-att-size">${esc(sizeStr)}</span>` : ''}
          </span>
          <button type="button" class="pending-att-remove" data-remove-att="${idx}" title="Remove attachment">&times;</button>
        </div>
      `;
    }).join('');
    host.querySelectorAll('[data-remove-att]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const i = Number(btn.dataset.removeAtt);
        if (!Number.isNaN(i)) {
          state.pendingAttachments.splice(i, 1);
          renderPendingAttachments();
        }
      });
    });
    host.querySelectorAll('[data-preview-att]').forEach((chip) => {
      chip.addEventListener('click', () => {
        const i = Number(chip.dataset.previewAtt);
        if (!Number.isNaN(i) && state.pendingAttachments[i]) {
          openAttachmentPreview(state.pendingAttachments[i]);
        }
      });
    });
  }

  function readFileAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('Could not read file'));
      reader.readAsDataURL(file);
    });
  }

  async function uploadAttachments(fileList) {
    if (!state.project) {
      Chege.alertBox('Select or create a project before attaching files.', 'warning');
      return;
    }
    const files = Array.from(fileList || []).filter(Boolean);
    if (!files.length) return;
    for (const file of files) {
      if (file.size > 10 * 1024 * 1024) {
        Chege.alertBox(`"${file.name}" exceeds the 10 MB file limit.`, 'warning');
        continue;
      }
      try {
        const dataUrl = await readFileAsDataUrl(file);
        const res = await Chege.api('/files/upload', {
          method: 'POST',
          body: {
            project_slug: state.project,
            filename: file.name || (file.type?.startsWith('image/') ? 'pasted-image.png' : 'document.txt'),
            mime_type: file.type || '',
            data_base64: dataUrl,
          },
        });
        if (res && res.attachment) {
          const att = { ...res.attachment };
          if (isImageAttachment(att)) att.previewUrl = dataUrl;
          state.pendingAttachments.push(att);
          renderPendingAttachments();
        }
      } catch (e) {
        Chege.alertBox(`Upload failed for "${file.name}": ${e.message}`, 'danger');
      }
    }
  }

  function pushMessage(role, content, thinking, meta) {
    const scroll = $('chat-scroll');
    const roleLabel = role === 'user' ? 'You' : role === 'tool' ? 'Tool' : 'Agent';
    const metrics = parseMetrics(meta);
    const failureData = metrics && metrics.failure ? metrics.failure : null;
    if (thinking) {
      const reasoning = document.createElement('div');
      reasoning.className = 'chat-bubble reasoning-bubble';
      const thinkingDuration = (meta && meta.thinking_ms)
        || (metrics && metrics.thinking_ms)
        || (failureData && failureData.reasoning_ms)
        || 0;
      const id = reasoningAccordionId();
      reasoning.innerHTML = reasoningAccordionMarkup(
        id,
        thinkingDuration,
        false,
        messageTimeLine(meta),
      );
      reasoning.querySelector('.reasoning-content').textContent = thinking;
      wireReasoningCopy(reasoning, () => thinking);
      scroll.appendChild(reasoning);
      state.reasoning = thinking;
      updateReasoningView();
    }
    if (role === 'tool') {
      const card = buildSavedToolCard((meta && meta.tool_name) || 'tool', content || '', messageTimeLine(meta));
      scroll.appendChild(card);
      scroll.scrollTop = scroll.scrollHeight;
      return card;
    }
    let bubble = null;
    const hasText = Boolean((content || '').trim());
    if (role !== 'assistant' || hasText || (!thinking && !failureData)) {
      bubble = document.createElement('div');
      bubble.className = 'chat-bubble ' + (role === 'user' ? 'user' : '');
      const metaLine = messageMetaLine(meta);
      const mediaItems = role === 'user' ? parseMessageMedia(meta) : [];
      const mediaHtml = mediaItems.length
        ? `<div class="message-media-grid">${mediaItems.map((att, idx) => {
            if (isImageAttachment(att)) {
              const url = att.previewUrl || mediaUrlFor(att.path);
              return `<button type="button" class="message-media-link" data-bubble-att="${idx}" title="Preview ${esc(att.name || att.path)}">
                <img class="message-media-thumb" src="${esc(url)}" alt="${esc(att.name || 'attached image')}">
              </button>`;
            }
            const b = docBadgeInfo(att);
            const sizeStr = formatFileSize(att.size_bytes);
            return `<button type="button" class="message-doc-card" data-bubble-att="${idx}" title="Preview ${esc(att.path || att.name)}">
              <span class="att-doc-badge ${b.cls}"><i class="fas ${b.icon}"></i><span>${esc(b.label)}</span></span>
              <span class="pending-att-info">
                <span class="pending-att-name">${esc(att.name || att.path)}</span>
                ${sizeStr ? `<span class="pending-att-size">${esc(sizeStr)}</span>` : ''}
              </span>
            </button>`;
          }).join('')}</div>`
        : '';
      bubble.innerHTML = `<div class="message-head"><span class="role">${esc(roleLabel)}</span></div>
        <div class="message-body">${Chege.markdown(content || '')}${mediaHtml}</div>`;
      if (mediaItems.length) {
        bubble.querySelectorAll('[data-bubble-att]').forEach((el) => {
          el.addEventListener('click', () => {
            const idx = Number(el.dataset.bubbleAtt);
            if (!Number.isNaN(idx) && mediaItems[idx]) openAttachmentPreview(mediaItems[idx]);
          });
        });
      }
      const footer = document.createElement('div');
      footer.className = 'message-footer';
      const metaEl = document.createElement('span');
      metaEl.className = 'message-meta';
      metaEl.textContent = metaLine;
      footer.appendChild(metaEl);
      addMessageActions(footer, role, content);
      bubble.appendChild(footer);
      scroll.appendChild(bubble);
    }
    if (failureData) {
      renderFailureCard(failureData, { appendOnly: true });
    }
    scroll.scrollTop = scroll.scrollHeight;
    return bubble;
  }

  function liveBubble() {
    let el = $('assistant-live');
    if (!el) {
      el = document.createElement('div');
      el.className = 'chat-bubble';
      el.id = 'assistant-live';
      const started = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      el.innerHTML = `<div class="message-head"><span class="role">Agent</span></div>
        <div class="turn-steps"></div>
        <div class="message-body"></div>
        <div class="message-footer">
          <span class="message-meta">${esc(started)} · streaming</span>
          <div class="message-actions">
            <button type="button" class="btn btn-xs btn-outline-secondary" id="assistant-live-copy">
              <i class="far fa-copy"></i> Copy
            </button>
          </div>
        </div>
        <span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>`;
      el.querySelector('#assistant-live-copy').addEventListener('click', () => {
        copyText(el.querySelector('.message-body').dataset.raw || el.querySelector('.message-body').textContent || '');
      });
      $('chat-scroll').appendChild(el);
    }
    return el;
  }

  function formatToolSummary(name, args) {
    const a = args && typeof args === 'object' ? args : {};
    if (name === 'run_command' && a.command) return `$ ${a.command}`;
    if (name === 'install_package') {
      const pkgs = Array.isArray(a.packages) ? a.packages.join(', ') : '';
      return `${a.manager || 'apt'}: ${pkgs}`;
    }
    if (a.path) return String(a.path);
    if (a.filepath) return String(a.filepath);
    if (a.pattern) return String(a.pattern);
    if (a.symbol) return String(a.symbol);
    if (a.query) return String(a.query);
    if (a.url) return String(a.url);
    const keys = Object.keys(a);
    return keys.length ? JSON.stringify(a).slice(0, 120) : '';
  }

  function toolIconFor(name) {
    if (name === 'run_command' || name === 'process_start') return 'fa-terminal';
    if (name === 'install_package') return 'fa-box-open';
    if (name === 'write_file' || name === 'edit_file') return 'fa-file-pen';
    if (name === 'read_file' || name === 'file_outline') return 'fa-file-code';
    if (name === 'inspect_image') return 'fa-image';
    if (name === 'delete_file') return 'fa-trash';
    if (name === 'grep' || name === 'find_symbol' || name === 'list_files') return 'fa-magnifying-glass';
    if (name === 'spawn_subagent') return 'fa-robot';
    if (name && name.startsWith('git_')) return 'fa-code-branch';
    return 'fa-wrench';
  }

  function detectToolExit(resultText, isErrorFlag) {
    const m = /^Exit code:\s*(-?\d+)/m.exec(resultText || '');
    if (m) {
      const code = Number(m[1]);
      return { failed: code !== 0, label: code === 0 ? 'Done' : `Exit ${code}` };
    }
    if (isErrorFlag) return { failed: true, label: 'Error' };
    return { failed: false, label: 'Done' };
  }

  function formatToolArgsInline(args) {
    if (args == null) return '';
    if (typeof args === 'string') {
      const trimmed = args.trim();
      return trimmed && trimmed !== '{}' ? trimmed : '';
    }
    if (typeof args === 'object') {
      const keys = Object.keys(args);
      if (!keys.length) return '';
      try { return JSON.stringify(args); } catch (_) { return ''; }
    }
    return String(args);
  }

  function parseToolCallsJson(raw) {
    if (!raw) return [];
    try {
      const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      return Array.isArray(parsed) ? parsed : [];
    } catch (_) {
      return [];
    }
  }

  function buildToolCardElement(name, args, resultText, opts) {
    const o = opts || {};
    const isRunning = !!o.running;
    const status = isRunning
      ? { failed: false, label: 'Running…' }
      : detectToolExit(resultText, !!o.isError);
    const card = document.createElement('details');
    card.className = `tool-card ${isRunning ? 'is-running' : (status.failed ? 'is-error' : 'is-ok')}`;
    if (o.id) card.id = o.id;
    card.dataset.tool = name;
    if (isRunning) card.dataset.startedAt = String(Date.now());
    // Expand errors by default; collapse completed OK calls by default (user can click to open).
    if (o.open != null ? o.open : status.failed) {
      card.open = true;
    }

    const inlineArgs = formatToolArgsInline(args);
    let argsPretty = '';
    if (args != null) {
      try {
        const obj = typeof args === 'string' ? JSON.parse(args) : args;
        if (obj && typeof obj === 'object' && Object.keys(obj).length) {
          argsPretty = JSON.stringify(obj, null, 2);
        }
      } catch (_) {
        if (typeof args === 'string' && args.trim()) argsPretty = args.trim();
      }
    }

    const badgeCls = isRunning
      ? 'bg-primary-subtle text-primary-emphasis'
      : (status.failed ? 'bg-danger-subtle text-danger-emphasis' : 'bg-success-subtle text-success-emphasis');
    const badgeIcon = isRunning
      ? 'fa-spinner fa-spin'
      : (status.failed ? 'fa-circle-xmark' : 'fa-circle-check');

    card.innerHTML = `<summary class="tool-card-header">
        <div class="d-flex align-items-center gap-2 min-w-0">
          <i class="fas fa-chevron-right tool-chevron"></i>
          <span class="tool-name"><i class="fas ${toolIconFor(name)} me-1"></i>${esc(name)}</span>
          ${inlineArgs ? `<code class="tool-summary" title="${esc(inlineArgs)}">${esc(inlineArgs)}</code>` : ''}
        </div>
        <div class="d-flex align-items-center gap-2 flex-shrink-0">
          <span class="tool-duration small text-muted">${esc(o.timeLabel || '')}</span>
          <span class="badge ${badgeCls} tool-status-badge"><i class="fas ${badgeIcon} me-1"></i>${esc(status.label)}</span>
          <button type="button" class="btn btn-xs btn-outline-secondary tool-copy-btn" title="Copy output"><i class="far fa-copy"></i></button>
        </div>
      </summary>
      <div class="tool-card-body">
        ${argsPretty ? `<div class="tool-args-wrap"><div class="small text-muted">Arguments</div><pre class="tool-args-pre">${esc(argsPretty)}</pre></div>` : ''}
        <div class="tool-result-wrap">
          <pre class="tool-result"></pre>
        </div>
      </div>`;

    card.querySelector('.tool-result').textContent = isRunning ? 'Running…' : (resultText || '(no output)');
    card.querySelector('.tool-copy-btn')?.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      copyText(card.querySelector('.tool-result')?.textContent || '');
    });
    return card;
  }

  function buildSavedToolCard(name, resultText, timeLabel, args) {
    const card = buildToolCardElement(name, args, resultText, {
      running: false,
      timeLabel: timeLabel || '',
    });
    card.classList.add('saved-tool-card');
    return card;
  }

  function addToolCard(name, args) {
    const id = 'tool-card-' + (++state.toolSeq);
    const card = buildToolCardElement(name, args, '', {
      id: id,
      running: true,
      open: false,
    });
    const chatScroll = $('chat-scroll');
    const stick = isNearBottom(chatScroll, 64);
    const bubble = liveBubble();
    const slot = bubble.querySelector('.turn-steps');
    if (slot) slot.appendChild(card);
    else {
      const footer = bubble.querySelector('.message-footer');
      if (footer) bubble.insertBefore(card, footer);
      else bubble.appendChild(card);
    }
    if (stick && chatScroll) chatScroll.scrollTop = chatScroll.scrollHeight;
    return card;
  }

  function renderSessionMessages(messages) {
    const scroll = $('chat-scroll');
    scroll.innerHTML = '';
    resetReasoning();

    let currentAgentBubble = null;
    let currentAgentBody = null;
    let currentAgentFooter = null;
    let currentAgentTextParts = [];
    let lastAgentMeta = null;
    const pendingArgsById = new Map();
    const pendingArgsByName = new Map();

    function ensureAgentBubble() {
      if (currentAgentBubble) return currentAgentBubble;
      const bubble = document.createElement('div');
      bubble.className = 'chat-bubble';
      bubble.innerHTML = `<div class="message-head"><span class="role">Agent</span></div>
        <div class="turn-steps"></div>
        <div class="message-body"></div>`;
      const footer = document.createElement('div');
      footer.className = 'message-footer';
      bubble.appendChild(footer);
      scroll.appendChild(bubble);
      currentAgentBubble = bubble;
      currentAgentBody = bubble.querySelector('.message-body');
      currentAgentFooter = footer;
      return bubble;
    }

    function finalizeAgentBubble() {
      if (!currentAgentBubble) return;
      const fullText = currentAgentTextParts.join('\n\n').trim();
      if (fullText) {
        currentAgentBody.innerHTML = Chege.markdown(fullText);
      } else {
        currentAgentBody.remove();
      }
      const metaEl = document.createElement('span');
      metaEl.className = 'message-meta';
      metaEl.textContent = messageMetaLine(lastAgentMeta);
      currentAgentFooter.appendChild(metaEl);
      addMessageActions(currentAgentFooter, 'assistant', fullText);
      currentAgentBubble = null;
      currentAgentBody = null;
      currentAgentFooter = null;
      currentAgentTextParts = [];
      lastAgentMeta = null;
    }

    function appendReasoningStep(thinking, meta) {
      const bubble = ensureAgentBubble();
      const slot = bubble.querySelector('.turn-steps');
      const metrics = parseMetrics(meta);
      const failureData = metrics && metrics.failure ? metrics.failure : null;
      const thinkingDuration = (meta && meta.thinking_ms)
        || (metrics && metrics.thinking_ms)
        || (failureData && failureData.reasoning_ms)
        || 0;
      const reasoning = document.createElement('div');
      reasoning.className = 'reasoning-step';
      const id = reasoningAccordionId();
      reasoning.innerHTML = reasoningAccordionMarkup(
        id,
        thinkingDuration,
        false,
        messageTimeLine(meta),
        null,
        false,
      );
      reasoning.querySelector('.reasoning-content').textContent = thinking;
      wireReasoningCopy(reasoning, () => thinking);
      slot.appendChild(reasoning);
      state.reasoning = state.reasoning ? (state.reasoning + '\n\n' + thinking) : thinking;
      updateReasoningView();
    }

    (messages || []).forEach((m) => {
      if (m.role === 'user') {
        finalizeAgentBubble();
        pushMessage('user', m.content, null, m);
        return;
      }

      if (m.role === 'assistant') {
        const toolCalls = parseToolCallsJson(m.tool_calls_json);
        toolCalls.forEach((tc) => {
          const fn = tc && tc.function ? tc.function : tc;
          const fnName = (fn && fn.name) || '';
          const fnArgs = fn ? fn.arguments : null;
          const callId = tc && tc.id ? String(tc.id) : '';
          if (callId) pendingArgsById.set(callId, { name: fnName, arguments: fnArgs });
          if (fnName) {
            if (!pendingArgsByName.has(fnName)) pendingArgsByName.set(fnName, []);
            pendingArgsByName.get(fnName).push(fnArgs);
          }
        });

        if (m.thinking) {
          if (currentAgentBubble && currentAgentTextParts.length) {
            finalizeAgentBubble();
          }
          appendReasoningStep(m.thinking, m);
          if (!lastAgentMeta) lastAgentMeta = m;
        }

        const metrics = parseMetrics(m);
        const failureData = metrics && metrics.failure ? metrics.failure : null;
        const hasText = Boolean((m.content || '').trim());

        if (hasText || toolCalls.length) {
          ensureAgentBubble();
          if (hasText) currentAgentTextParts.push(m.content);
          lastAgentMeta = m;
        } else if (!m.thinking && !failureData) {
          ensureAgentBubble();
          lastAgentMeta = m;
        }

        if (failureData) {
          finalizeAgentBubble();
          renderFailureCard(failureData, { appendOnly: true });
        }
        return;
      }

      if (m.role === 'tool') {
        const bubble = ensureAgentBubble();
        const slot = bubble.querySelector('.turn-steps');
        const toolName = m.tool_name || 'tool';
        let args = null;
        if (m.tool_call_id && pendingArgsById.has(String(m.tool_call_id))) {
          args = pendingArgsById.get(String(m.tool_call_id)).arguments;
          pendingArgsById.delete(String(m.tool_call_id));
        } else if (pendingArgsByName.has(toolName) && pendingArgsByName.get(toolName).length) {
          args = pendingArgsByName.get(toolName).shift();
        }
        const card = buildSavedToolCard(toolName, m.content || '', messageTimeLine(m), args);
        slot.appendChild(card);
        if (!lastAgentMeta) lastAgentMeta = m;
        return;
      }
    });

    finalizeAgentBubble();
    if (!messages || !messages.length) {
      scroll.innerHTML = '<div class="empty-state"><i class="fas fa-comments fa-3x mb-3"></i><p>Send a prompt to start the agent.</p></div>';
    }
    scroll.scrollTop = scroll.scrollHeight;
  }

  /* ------------------------------------------------------------------ */
  /* Activity tab                                                        */
  /* ------------------------------------------------------------------ */
  const ACTIVITY_META = {
    'run.phase': { icon: 'fa-arrows-rotate', cls: 'phase', label: 'Phase' },
    'run.started': { icon: 'fa-play', cls: 'start', label: 'Started' },
    'run.completed': { icon: 'fa-check', cls: 'ok', label: 'Completed' },
    'run.failed': { icon: 'fa-xmark', cls: 'bad', label: 'Failed' },
    'run.cancelled': { icon: 'fa-stop', cls: 'warn', label: 'Cancelled' },
    'tool.started': { icon: 'fa-wrench', cls: 'tool', label: 'Tool' },
    'tool.completed': { icon: 'fa-check', cls: 'tool', label: 'Tool done' },
    'tool.approval_required': { icon: 'fa-triangle-exclamation', cls: 'warn', label: 'Approval' },
    'tool.ask_user': { icon: 'fa-circle-question', cls: 'ask', label: 'Question' },
    'todo.updated': { icon: 'fa-list-check', cls: 'todo', label: 'Plan' },
    'message.delta': { icon: 'fa-message', cls: 'msg', label: 'Reply' },
    'thinking.delta': { icon: 'fa-brain', cls: 'msg', label: 'Thinking' },
  };

  function addActivity(type, text, detail) {
    state.activity.push({ type, text, detail, at: new Date() });
    const list = $('activity-list');
    if (!list) return;
    const placeholder = list.querySelector('.text-muted');
    if (placeholder && state.activity.length === 1) list.innerHTML = '';
    const meta = ACTIVITY_META[type] || { icon: 'fa-circle', cls: 'other', label: type };
    const item = document.createElement('div');
    item.className = 'activity-item activity-' + meta.cls;
    const time = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    item.innerHTML = `<span class="activity-time">${esc(time)}</span>
      <i class="fas ${meta.icon} activity-icon"></i>
      <span class="activity-label">${esc(meta.label)}</span>
      <span class="activity-text">${esc(text || '')}</span>`;
    if (detail) {
      const pre = document.createElement('pre');
      pre.className = 'activity-detail';
      pre.textContent = typeof detail === 'string' ? detail : JSON.stringify(detail, null, 2);
      item.appendChild(pre);
    }
    list.prepend(item);
    while (list.children.length > 200) list.removeChild(list.lastChild);
  }

  function clearActivity() {
    state.activity = [];
    const list = $('activity-list');
    if (list) list.innerHTML = '<span class="small text-muted">Run activity will appear here.</span>';
  }

  /* ------------------------------------------------------------------ */
  /* Todos + project context                                             */
  /* ------------------------------------------------------------------ */
  function renderTodos(todos) {
    state.todos = todos || [];
    const host = $('todo-list');
    if (!host) return;
    if (!state.todos.length) { host.innerHTML = '<span class="small text-muted">No tasks yet.</span>'; return; }
    const icons = { completed: 'fa-circle-check done', in_progress: 'fa-circle-dot active', pending: 'fa-circle' };
    host.innerHTML = state.todos.map((t) => `
      <div class="todo-item">
        <i class="fas ${icons[t.status] || 'fa-circle'}"></i>
        <span class="todo-title${t.status === 'completed' ? ' done' : ''}">${esc(t.title || t.id || '')}</span>
        <span class="badge bg-secondary">${esc(t.status || 'pending')}</span>
      </div>`).join('');
  }

  async function loadContext() {
    if (!state.project) return;
    try {
      const proj = await Chege.api('/projects/' + encodeURIComponent(state.project));
      const p = proj.project || {};
      const base = state.settings && (state.settings.projects_dir || state.settings.workdir);
      const workspace = base ? `${String(base).replace(/\/+$/, '')}/${esc(p.slug || state.project)}` : esc(state.project);
      const host = $('project-context');
      host.innerHTML = `
        <div class="context-heading"><i class="fas fa-folder-open"></i> ${esc(p.name || state.project)}</div>
        <div class="context-row"><span class="context-key">Goal</span><span class="context-val">${esc(p.brain_goal || '—')}</span></div>
        <div class="context-row"><span class="context-key">Stack</span><span class="context-val">${esc(p.brain_stack || '—')}</span></div>
        <div class="context-row"><span class="context-key">Notes</span><span class="context-val">${esc(p.brain_notes || '—')}</span></div>
        <div class="context-row"><span class="context-key">Workspace</span><span class="context-val"><code>${workspace}</code></span></div>
        <div class="context-row"><span class="context-key">Todos</span><span class="context-val" id="context-todo-count">${state.todos.length} task(s)</span></div>`;
    } catch (e) {
      $('project-context').innerHTML = '<p class="small text-danger">Could not load project context: ' + esc(e.message) + '</p>';
    }
  }

  /* ------------------------------------------------------------------ */
  /* IDE-style workspace tree & two-panel file inspector modal          */
  /* ------------------------------------------------------------------ */
  function formatBytes(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return '—';
    const n = Number(bytes);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function fileIconMeta(name, type) {
    if (type === 'directory') return { icon: 'fa-folder', cls: 'ft-dir' };
    if (type === 'symlink') return { icon: 'fa-link', cls: 'ft-link' };
    const lower = (name || '').toLowerCase();
    if (lower === 'dockerfile' || lower.endsWith('.dockerfile')) return { icon: 'fa-cubes', cls: 'ft-docker' };
    if (lower === 'makefile' || lower === 'cmakelists.txt') return { icon: 'fa-gears', cls: 'ft-config' };
    const ext = lower.includes('.') ? lower.slice(lower.lastIndexOf('.')) : '';
    const map = {
      '.c': { icon: 'fa-file-code', cls: 'ft-c' },
      '.h': { icon: 'fa-file-code', cls: 'ft-c' },
      '.cpp': { icon: 'fa-file-code', cls: 'ft-cpp' },
      '.cc': { icon: 'fa-file-code', cls: 'ft-cpp' },
      '.hpp': { icon: 'fa-file-code', cls: 'ft-cpp' },
      '.py': { icon: 'fa-file-code', cls: 'ft-py' },
      '.js': { icon: 'fa-file-code', cls: 'ft-js' },
      '.mjs': { icon: 'fa-file-code', cls: 'ft-js' },
      '.jsx': { icon: 'fa-file-code', cls: 'ft-js' },
      '.ts': { icon: 'fa-file-code', cls: 'ft-ts' },
      '.tsx': { icon: 'fa-file-code', cls: 'ft-ts' },
      '.php': { icon: 'fa-file-code', cls: 'ft-php' },
      '.html': { icon: 'fa-file-code', cls: 'ft-html' },
      '.htm': { icon: 'fa-file-code', cls: 'ft-html' },
      '.css': { icon: 'fa-file-code', cls: 'ft-css' },
      '.scss': { icon: 'fa-file-code', cls: 'ft-css' },
      '.json': { icon: 'fa-file-lines', cls: 'ft-json' },
      '.yaml': { icon: 'fa-file-lines', cls: 'ft-config' },
      '.yml': { icon: 'fa-file-lines', cls: 'ft-config' },
      '.toml': { icon: 'fa-file-lines', cls: 'ft-config' },
      '.md': { icon: 'fa-file-lines', cls: 'ft-md' },
      '.sh': { icon: 'fa-terminal', cls: 'ft-sh' },
      '.bash': { icon: 'fa-terminal', cls: 'ft-sh' },
      '.sql': { icon: 'fa-database', cls: 'ft-sql' },
      '.png': { icon: 'fa-file-image', cls: 'ft-media' },
      '.jpg': { icon: 'fa-file-image', cls: 'ft-media' },
      '.jpeg': { icon: 'fa-file-image', cls: 'ft-media' },
      '.gif': { icon: 'fa-file-image', cls: 'ft-media' },
      '.webp': { icon: 'fa-file-image', cls: 'ft-media' },
      '.svg': { icon: 'fa-file-image', cls: 'ft-media' },
      '.pdf': { icon: 'fa-file-pdf', cls: 'ft-media' },
      '.zip': { icon: 'fa-file-zipper', cls: 'ft-media' },
    };
    return map[ext] || { icon: 'fa-file-lines', cls: 'ft-plain' };
  }

  function countTreeNodes(nodes) {
    let files = 0, dirs = 0;
    (nodes || []).forEach((n) => {
      if (n.type === 'directory') {
        dirs += 1;
        const sub = countTreeNodes(n.children || []);
        files += sub.files;
        dirs += sub.dirs;
      } else {
        files += 1;
      }
    });
    return { files, dirs };
  }

  function collectDirPaths(nodes, out = []) {
    (nodes || []).forEach((n) => {
      if (n.type === 'directory') {
        out.push(n.path);
        collectDirPaths(n.children || [], out);
      }
    });
    return out;
  }

  function filterTreeNodes(nodes, query) {
    const q = (query || '').trim().toLowerCase();
    if (!q) return nodes || [];
    const res = [];
    (nodes || []).forEach((n) => {
      const nameMatch = (n.name || '').toLowerCase().includes(q) || (n.path || '').toLowerCase().includes(q);
      if (n.type === 'directory') {
        const filteredKids = filterTreeNodes(n.children || [], q);
        if (nameMatch || filteredKids.length) {
          res.push({ ...n, children: nameMatch ? (n.children || []) : filteredKids });
        }
      } else if (nameMatch) {
        res.push(n);
      }
    });
    return res;
  }

  function buildTreeNodeHtml(node, opts) {
    const isDir = node.type === 'directory';
    const kids = node.children || [];
    const collapsed = isDir && !opts.forceExpand && state.collapsedDirs.has(node.path);
    const activePath = opts.activePath || null;
    if (isDir) {
      const caret = collapsed ? 'fa-chevron-right' : 'fa-chevron-down';
      const folderIcon = collapsed ? 'fa-folder' : 'fa-folder-open';
      const countBadge = collapsed && kids.length ? `<span class="tree-count">${kids.length}</span>` : '';
      let html = `<li class="tree-node${collapsed ? ' is-collapsed' : ''}">`;
      html += `<div class="tree-row tree-dir" data-path="${esc(node.path)}" role="button" tabindex="0">`;
      html += `<i class="fas ${caret} tree-chevron"></i><i class="fas ${folderIcon} tree-icon ft-dir"></i>`;
      html += `<span class="tree-name">${esc(node.name)}</span>${countBadge}</div>`;
      if (kids.length && !collapsed) {
        html += '<ul class="tree-children">' + kids.map((c) => buildTreeNodeHtml(c, opts)).join('') + '</ul>';
      }
      html += '</li>';
      return html;
    }
    const meta = fileIconMeta(node.name, node.type);
    const isActive = activePath && activePath === node.path;
    const eyeBtn = opts.showEye
      ? `<button type="button" class="tree-eye-btn" data-path="${esc(node.path)}" title="Inspect in two-panel modal"><i class="fas fa-eye"></i></button>`
      : '';
    return `<li class="tree-node"><div class="tree-row tree-file${isActive ? ' active' : ''}" data-path="${esc(node.path)}" data-type="${esc(node.type)}" role="button" tabindex="0">`
      + `<span class="tree-chevron-spacer"></span><i class="fas ${meta.icon} tree-icon ${meta.cls}"></i>`
      + `<span class="tree-name" title="${esc(node.path)}">${esc(node.name)}</span>${eyeBtn}</div></li>`;
  }

  function renderTreeInto(container, nodes, opts) {
    if (!container) return;
    const query = (opts.filter || '').trim();
    const visible = filterTreeNodes(nodes, query);
    if (!nodes || !nodes.length) {
      container.innerHTML = `<div class="file-tree-empty">
        <i class="fas fa-folder-open"></i>
        <div class="fw-semibold">Workspace is empty</div>
        <div class="small text-muted">Ask the agent to create or scaffold files here.</div>
      </div>`;
      return;
    }
    if (!visible.length) {
      container.innerHTML = `<div class="file-tree-empty"><i class="fas fa-magnifying-glass"></i><div class="small text-muted">No files match "${esc(query)}"</div></div>`;
      return;
    }
    const renderOpts = { ...opts, forceExpand: !!query };
    container.innerHTML = `<div class="tree-root"><i class="fas fa-folder-tree me-1"></i>${esc(state.project)}/</div>`
      + `<ul class="tree-root-list">${visible.map((n) => buildTreeNodeHtml(n, renderOpts)).join('')}</ul>`;

    container.querySelectorAll('.tree-dir').forEach((row) => {
      const toggle = () => {
        const p = row.dataset.path;
        if (state.collapsedDirs.has(p)) state.collapsedDirs.delete(p);
        else state.collapsedDirs.add(p);
        renderSidebarTree();
        renderInspectorTree();
      };
      row.addEventListener('click', toggle);
      row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
    });

    container.querySelectorAll('.tree-file').forEach((row) => {
      const p = row.dataset.path;
      row.addEventListener('click', (e) => {
        if (e.target.closest('.tree-eye-btn')) return;
        opts.onSelectFile(p);
      });
      row.addEventListener('dblclick', (e) => {
        if (e.target.closest('.tree-eye-btn')) return;
        if (opts.onInspectFile) opts.onInspectFile(p);
      });
      row.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); opts.onSelectFile(p); }
      });
    });

    container.querySelectorAll('.tree-eye-btn').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (opts.onInspectFile) opts.onInspectFile(btn.dataset.path);
      });
    });
  }

  function renderSidebarTree() {
    const filter = $('file-tree-filter')?.value || '';
    renderTreeInto($('file-tree'), state.treeNodes, {
      filter,
      activePath: state.activeFile,
      showEye: true,
      onSelectFile: (p) => loadFile(p),
      onInspectFile: (p) => openFileInspector(p),
    });
    const emptyHint = $('inline-preview-empty');
    if (emptyHint) {
      emptyHint.classList.toggle('d-none', !state.treeNodes.length || !!state.activeFile);
    }
  }

  function renderInspectorTree() {
    const treeEl = $('inspector-tree');
    if (!treeEl) return;
    const filter = $('inspector-tree-filter')?.value || '';
    renderTreeInto(treeEl, state.treeNodes, {
      filter,
      activePath: state.inspectorFile,
      showEye: false,
      onSelectFile: (p) => loadInspectorFile(p),
    });
  }

  function closeInlinePreview() {
    state.activeFile = null;
    state.inlineContent = '';
    $('inline-preview-card')?.classList.add('d-none');
    if ($('code-view')) $('code-view').textContent = '';
    renderSidebarTree();
  }

  async function loadFiles() {
    if (!state.project) return;
    try {
      const data = await Chege.api(`/files/tree?project_slug=${encodeURIComponent(state.project)}&max_depth=12&max_nodes=1000`);
      state.treeNodes = data.nodes || [];
      const counts = countTreeNodes(state.treeNodes);
      const badge = $('file-tree-summary');
      if (badge) {
        if (counts.files || counts.dirs) {
          badge.textContent = `${counts.files} file${counts.files === 1 ? '' : 's'}` + (counts.dirs ? ` · ${counts.dirs} dir${counts.dirs === 1 ? '' : 's'}` : '');
          badge.classList.remove('d-none');
        } else {
          badge.classList.add('d-none');
        }
      }
      renderSidebarTree();
      renderInspectorTree();
      const trunc = $('tree-truncated');
      if (data.truncated) {
        trunc.classList.remove('d-none');
        trunc.textContent = `Showing first ${data.node_count} entries — tree was truncated.`;
      } else {
        trunc.classList.add('d-none');
      }
    } catch (e) {
      $('file-tree').innerHTML = '<span class="small text-danger">Could not load tree: ' + esc(e.message) + '</span>';
    }
  }

  function isMarkdownPath(path) {
    return /\.(md|markdown)$/i.test(String(path || ''));
  }

  function isRasterImagePath(path, mime) {
    const m = String(mime || '').toLowerCase();
    if (m.startsWith('image/') && !m.includes('svg')) return true;
    return /\.(png|jpe?g|webp|gif)$/i.test(String(path || ''));
  }

  function isExtractableDocPath(path) {
    return /\.(pdf|docx)$/i.test(String(path || ''));
  }

  function resolveRelativeWorkspacePath(baseFile, relRef) {
    const clean = String(relRef || '').trim();
    if (!clean || /^(https?:|data:|\/|#)/i.test(clean)) return null;
    const baseParts = String(baseFile || '').split('/').slice(0, -1);
    const parts = baseParts.concat(clean.split('/'));
    const out = [];
    for (const part of parts) {
      if (!part || part === '.') continue;
      if (part === '..') { if (out.length) out.pop(); }
      else out.push(part);
    }
    return out.join('/');
  }

  function renderInspectorMarkdown(container, content, filePath) {
    if (!container) return;
    container.innerHTML = Chege.markdown(content || '');
    container.querySelectorAll('img').forEach((img) => {
      const rawSrc = img.getAttribute('src') || '';
      const resolved = resolveRelativeWorkspacePath(filePath, rawSrc);
      if (resolved && isRasterImagePath(resolved, '')) {
        img.src = mediaUrlFor(resolved);
      }
    });
    container.querySelectorAll('pre code').forEach((el) => Chege.highlight(el));
  }

  async function loadFile(path) {
    try {
      const data = await Chege.api(`/files/content?project_slug=${encodeURIComponent(state.project)}&filepath=${encodeURIComponent(path)}`);
      state.activeFile = path;
      state.inlineContent = data.content || '';
      $('inline-preview-empty')?.classList.add('d-none');
      $('inline-preview-card')?.classList.remove('d-none');
      $('code-path').textContent = path;
      const metaEl = $('code-meta');
      if (metaEl) {
        const lang = (data.language || data.kind || 'text').toUpperCase();
        const extra = data.kind === 'text' && data.line_count != null ? `${lang} · ${data.line_count}L` : `${lang} · ${formatBytes(data.size_bytes)}`;
        metaEl.textContent = extra;
      }
      const preEl = $('code-pre');
      const binNote = $('inline-binary-note');
      if (data.kind === 'text') {
        preEl?.classList.remove('d-none');
        binNote?.classList.add('d-none');
        const codeEl = $('code-view');
        codeEl.className = data.language && data.language !== 'plaintext' ? `language-${data.language}` : '';
        codeEl.textContent = data.content || '';
        Chege.highlight(codeEl);
      } else if (isRasterImagePath(path, data.mime_type)) {
        preEl?.classList.add('d-none');
        if (binNote) {
          const url = mediaUrlFor(path);
          binNote.classList.remove('d-none');
          binNote.innerHTML = `<img class="inline-image-preview" src="${esc(url)}" alt="${esc(path)}">
            <div class="text-center small text-muted">${esc(data.mime_type || 'image')} · ${esc(formatBytes(data.size_bytes))}</div>`;
        }
      } else if (isExtractableDocPath(path)) {
        preEl?.classList.remove('d-none');
        binNote?.classList.add('d-none');
        try {
          const qs = new URLSearchParams({ project_slug: state.project, path });
          const prev = await Chege.api('/files/preview?' + qs.toString());
          state.inlineContent = prev.content || '';
          const codeEl = $('code-view');
          codeEl.className = '';
          codeEl.textContent = prev.content || '(No extractable text)';
        } catch (err) {
          preEl?.classList.add('d-none');
          if (binNote) {
            binNote.classList.remove('d-none');
            binNote.textContent = `Could not extract preview: ${err.message}`;
          }
        }
      } else {
        preEl?.classList.add('d-none');
        if (binNote) {
          binNote.classList.remove('d-none');
          binNote.innerHTML = `<i class="fas fa-box-archive me-1"></i> ${data.kind === 'too_large' ? 'File exceeds 5 MB inline limit' : 'Binary / Blob file'} (${esc(data.mime_type || 'application/octet-stream')}, ${esc(formatBytes(data.size_bytes))}).`;
        }
      }
      renderSidebarTree();
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  function renderCodeWithLineNumbers(container, content, language) {
    if (!container) return;
    let highlightedHtml = '';
    if (window.hljs) {
      try {
        if (language && language !== 'plaintext' && window.hljs.getLanguage(language)) {
          highlightedHtml = window.hljs.highlight(content, { language, ignoreIllegals: true }).value;
        } else {
          highlightedHtml = window.hljs.highlightAuto(content).value;
        }
      } catch (_) {
        highlightedHtml = esc(content);
      }
    } else {
      highlightedHtml = esc(content);
    }
    const rawLines = content.split('\n');
    const hlLines = highlightedHtml.split('\n');
    const count = Math.max(rawLines.length, hlLines.length);
    const rows = [];
    for (let i = 0; i < count; i += 1) {
      const lineHtml = hlLines[i] !== undefined ? hlLines[i] : '';
      rows.push(`<div class="code-line"><span class="code-ln">${i + 1}</span><span class="code-txt">${lineHtml || ' '}</span></div>`);
    }
    container.innerHTML = rows.join('');
    container.classList.toggle('is-wrapped', !!state.inspectorWrap);
  }

  async function loadInspectorFile(path) {
    if (!state.project || !path) return;
    try {
      const data = await Chege.api(`/files/content?project_slug=${encodeURIComponent(state.project)}&filepath=${encodeURIComponent(path)}`);
      state.inspectorFile = path;
      state.inspectorContent = data.content || '';
      $('inspector-empty')?.classList.add('d-none');
      $('inspector-viewer')?.classList.remove('d-none');
      $('inspector-filepath').textContent = path;

      const kindLabel = data.kind === 'text' ? 'Text' : data.kind === 'too_large' ? 'Large File (>5 MB)' : 'Binary / Blob';
      const langLabel = (data.language || 'plaintext').toUpperCase();
      const chips = [
        `<span class="inspector-chip chip-kind"><i class="fas ${data.kind === 'text' ? 'fa-align-left' : 'fa-box-archive'}"></i> ${esc(kindLabel)}</span>`,
        `<span class="inspector-chip chip-lang"><i class="fas fa-code"></i> ${esc(langLabel)}</span>`,
        `<span class="inspector-chip"><i class="fas fa-weight-hanging"></i> ${esc(formatBytes(data.size_bytes))}</span>`,
      ];
      if (data.kind === 'text' && data.line_count != null) {
        chips.push(`<span class="inspector-chip"><i class="fas fa-list-ol"></i> ${data.line_count} line${data.line_count === 1 ? '' : 's'}</span>`);
      }
      if (data.mime_type) {
        chips.push(`<span class="inspector-chip" title="MIME type"><i class="fas fa-tag"></i> ${esc(data.mime_type)}</span>`);
      }
      if (data.modified_at) {
        const d = parseDate(data.modified_at);
        if (d) chips.push(`<span class="inspector-chip" title="Last modified"><i class="far fa-clock"></i> ${esc(d.toLocaleString())}</span>`);
      }
      $('inspector-chips').innerHTML = chips.join('');

      const mdWrap = $('inspector-markdown-wrap');
      const mdToggle = $('inspector-md-toggle');
      const codeWrap = $('inspector-code-wrap');
      const binWrap = $('inspector-binary-wrap');
      const copyBtn = $('inspector-copy-btn');
      const wrapBtn = $('inspector-wrap-btn');

      mdWrap?.classList.add('d-none');
      mdToggle?.classList.add('d-none');

      if (data.kind === 'text') {
        binWrap?.classList.add('d-none');
        if (copyBtn) copyBtn.disabled = false;
        if (wrapBtn) wrapBtn.disabled = false;
        renderCodeWithLineNumbers($('inspector-code-lines'), data.content || '', data.language || 'plaintext');

        if (isMarkdownPath(path) && mdWrap && mdToggle) {
          state.inspectorMdPreview = true;
          renderInspectorMarkdown(mdWrap, data.content || '', path);
          mdWrap.classList.remove('d-none');
          codeWrap?.classList.add('d-none');
          mdToggle.classList.remove('d-none');
          mdToggle.innerHTML = '<i class="fas fa-code"></i> Source';
        } else {
          codeWrap?.classList.remove('d-none');
        }
      } else if (isRasterImagePath(path, data.mime_type)) {
        codeWrap?.classList.add('d-none');
        if (copyBtn) copyBtn.disabled = true;
        if (wrapBtn) wrapBtn.disabled = true;
        if (binWrap) {
          const url = mediaUrlFor(path);
          binWrap.classList.remove('d-none');
          binWrap.innerHTML = `<div class="inspector-image-stage">
            <div class="inspector-image-frame">
              <img id="inspector-rendered-img" src="${esc(url)}" alt="${esc(path)}">
            </div>
            <div class="small text-muted d-flex flex-wrap align-items-center justify-content-center gap-2">
              <span id="inspector-img-dims"></span>
              <span>MIME: <code>${esc(data.mime_type || 'image')}</code></span>
              <span>Size: <strong>${esc(formatBytes(data.size_bytes))}</strong></span>
              <a class="btn btn-xs btn-outline-primary" href="${esc(url)}" target="_blank" rel="noopener"><i class="fas fa-up-right-from-square me-1"></i>Open raw</a>
            </div>
          </div>`;
          const imgEl = $('inspector-rendered-img');
          if (imgEl) {
            imgEl.addEventListener('load', () => {
              const dimEl = $('inspector-img-dims');
              if (dimEl && imgEl.naturalWidth) {
                dimEl.innerHTML = `Dimensions: <strong>${imgEl.naturalWidth} × ${imgEl.naturalHeight}px</strong>`;
              }
            });
          }
        }
      } else if (isExtractableDocPath(path)) {
        binWrap?.classList.add('d-none');
        codeWrap?.classList.remove('d-none');
        if (copyBtn) copyBtn.disabled = false;
        if (wrapBtn) wrapBtn.disabled = false;
        try {
          const qs = new URLSearchParams({ project_slug: state.project, path });
          const prev = await Chege.api('/files/preview?' + qs.toString());
          state.inspectorContent = prev.content || '';
          renderCodeWithLineNumbers($('inspector-code-lines'), prev.content || '(No extractable text)', 'plaintext');
        } catch (err) {
          codeWrap?.classList.add('d-none');
          if (binWrap) {
            binWrap.classList.remove('d-none');
            binWrap.innerHTML = `<div class="binary-info-card">
              <i class="fas fa-file-circle-exclamation fa-2x mb-2 text-warning"></i>
              <div class="fw-bold mb-1">Could not extract document preview</div>
              <div class="small text-muted">${esc(err.message)}</div>
            </div>`;
          }
        }
      } else {
        codeWrap?.classList.add('d-none');
        if (copyBtn) copyBtn.disabled = true;
        if (wrapBtn) wrapBtn.disabled = true;
        if (binWrap) {
          binWrap.classList.remove('d-none');
          binWrap.innerHTML = `<div class="binary-info-card">
            <i class="fas ${data.kind === 'too_large' ? 'fa-file-circle-exclamation' : 'fa-box-archive'} fa-2x mb-2 text-warning"></i>
            <div class="fw-bold mb-1">${esc(kindLabel)}</div>
            <div class="small text-muted mb-2">${esc(path)}</div>
            <div class="small">MIME: <code>${esc(data.mime_type || 'application/octet-stream')}</code> · Size: <strong>${esc(formatBytes(data.size_bytes))}</strong></div>
          </div>`;
        }
      }
      renderInspectorTree();
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  function openFileInspector(path) {
    const badge = $('inspector-project-badge');
    if (badge) badge.textContent = state.project || '';
    renderInspectorTree();
    const modalEl = $('file-inspector-modal');
    if (modalEl && window.bootstrap) {
      bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }
    const target = path || state.activeFile;
    if (target) {
      loadInspectorFile(target);
    } else {
      $('inspector-empty')?.classList.remove('d-none');
      $('inspector-viewer')?.classList.add('d-none');
    }
  }

  async function loadDiff() {
    if (!state.project) return;
    try {
      const data = await Chege.api(`/files/diff?project_slug=${encodeURIComponent(state.project)}`);
      $('diff-view').textContent = data.diff || 'No uncommitted changes.';

      const changed = data.changed_files || [];
      const badgeEl = $('actions-changes-badge');
      if (badgeEl) badgeEl.textContent = String(changed.length);
      const pendingHost = $('actions-pending-changes');
      if (pendingHost) {
        if (!changed.length) {
          pendingHost.innerHTML = '<span class="text-muted">Working tree clean.</span>';
        } else {
          pendingHost.innerHTML = changed.map((c) => {
            const cls = c.status === 'deleted' ? 'bg-danger' : (c.status === 'added' || c.status === 'untracked') ? 'bg-success' : 'bg-warning text-dark';
            const lbl = c.status === 'untracked' ? 'NEW' : c.status.toUpperCase();
            return `<div class="d-flex align-items-center gap-2 py-1 border-bottom">
              <span class="badge ${cls}" style="min-width:52px;">${esc(lbl)}</span>
              <code class="text-truncate flex-grow-1">${esc(c.path)}</code>
            </div>`;
          }).join('');
        }
      }

      const commitsHost = $('actions-recent-commits');
      const commits = data.recent_commits || [];
      if (commitsHost) {
        if (!commits.length) {
          commitsHost.innerHTML = '<span class="text-muted">No commits yet.</span>';
        } else {
          commitsHost.innerHTML = commits.map((cm) => {
            const d = cm.date ? parseDate(cm.date) : null;
            const when = d ? d.toLocaleString() : '';
            return `<div class="py-1 border-bottom">
              <div class="d-flex align-items-center justify-content-between gap-2">
                <code class="text-primary">${esc(cm.hash)}</code>
                <span class="text-muted" style="font-size:.72rem;">${esc(when)}</span>
              </div>
              <div class="text-truncate" title="${esc(cm.message)}">${esc(cm.message)}</div>
            </div>`;
          }).join('');
        }
      }
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  /* ------------------------------------------------------------------ */
  /* Approvals + ask-user                                                */
  /* ------------------------------------------------------------------ */
  function renderApprovals(pending) {
    state.pending = pending || [];
    const zone = $('approval-zone');
    zone.innerHTML = '';
    if (!state.pending.length) { zone.classList.add('d-none'); return; }
    zone.classList.remove('d-none');
    // Render strictly ONE approval card at a time so popups never collide.
    const item = state.pending[0];
    const queueTotal = Math.max(Number(item.queue_total || state.pending.length || 1), 1);
    const queueIdx = Math.max(Number(item.queue_index || 1), 1);
    const queueBadge = queueTotal > 1 ? `Approval ${queueIdx} of ${queueTotal}` : 'Action confirmation';
    const toolName = item.tool_name || item.tool || 'tool';
    const card = document.createElement('div');
    card.className = 'approval-card';
    card.dataset.id = item.id;
    const argText = JSON.stringify(item.arguments || {}, null, 2);
    const lineCount = Math.min(12, Math.max(4, argText.split('\n').length + 1));
    card.innerHTML = `
      <div class="approval-card-header">
        <span class="approval-title"><i class="fas fa-shield-halved me-1"></i>Approval required: <code>${esc(toolName)}</code></span>
        <span class="badge bg-info-subtle text-info-emphasis border border-info-subtle">${esc(queueBadge)}</span>
      </div>
      <div class="small text-muted mb-2">Reason: ${esc(item.reason || 'high-risk action')}</div>
      <textarea class="form-control approval-args-input mb-2" rows="${lineCount}" spellcheck="false">${esc(argText)}</textarea>
      <div class="d-flex flex-wrap align-items-center gap-2">
        <button type="button" class="btn btn-sm btn-success approve"><i class="fas fa-check me-1"></i>Approve once</button>
        ${state.project ? `<button type="button" class="btn btn-sm btn-primary always-allow" title="Always allow ${esc(toolName)} in this project without asking again"><i class="fas fa-unlock-keyhole me-1"></i>Always allow (this project)</button>` : ''}
        <button type="button" class="btn btn-sm btn-outline-danger reject"><i class="fas fa-xmark me-1"></i>Reject</button>
      </div>`;
    card.querySelector('.approve').addEventListener('click', () => submitDecision(card, 'approve'));
    card.querySelector('.reject').addEventListener('click', () => submitDecision(card, 'reject'));
    card.querySelector('.always-allow')?.addEventListener('click', async () => {
      if (!state.project) return;
      card.querySelectorAll('button').forEach((b) => { b.disabled = true; });
      try {
        await Chege.api(`/projects/${encodeURIComponent(state.project)}/policies/${encodeURIComponent(toolName)}`, {
          method: 'PUT',
          body: { action: 'allow' },
        });
        Chege.alertBox(`Always allowed "${toolName}" for project "${state.project}".`, 'success');
        loadTools();
        await submitDecision(card, 'approve');
      } catch (e) {
        card.querySelectorAll('button').forEach((b) => { b.disabled = false; });
        Chege.alertBox('Could not save Always allow policy: ' + e.message, 'danger');
      }
    });
    zone.appendChild(card);
  }

  function renderAskUser(data) {
    const zone = $('ask-zone');
    if (!zone) return;
    zone.classList.remove('d-none');
    const callId = data.id || null;
    const card = document.createElement('div');
    card.className = 'approval-card ask-card';
    card.innerHTML = `<div class="font-weight-bold mb-1"><i class="fas fa-circle-question"></i> Agent question</div>
      <div class="mb-2">${esc(data.question || '')}</div>
      <div class="ask-options"></div>
      <div class="input-group input-group-sm mt-2">
        <input class="form-control ask-custom" placeholder="Type your answer…">
        <button type="button" class="btn btn-primary ask-send"><i class="fas fa-paper-plane"></i> Reply</button>
      </div>`;
    const options = card.querySelector('.ask-options');
    (data.options || []).forEach((opt) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-sm btn-outline-primary me-1 mb-1';
      btn.textContent = opt;
      btn.addEventListener('click', () => answerQuestion(opt, callId, card));
      options.appendChild(btn);
    });
    const input = card.querySelector('.ask-custom');
    const sendBtn = card.querySelector('.ask-send');
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); answerQuestion(input.value, callId, card); }
    });
    sendBtn.addEventListener('click', () => answerQuestion(input.value, callId, card));
    zone.innerHTML = '';
    zone.appendChild(card);
    setStatus('Waiting for reply', 'warn');
    setPhase('Waiting for your reply', false);
  }

  async function answerQuestion(answer, callId, card) {
    const text = (answer || '').trim();
    if (!text) return;
    if (!state.runId) {
      $('ask-zone').classList.add('d-none');
      $('prompt-input').value = text;
      $('prompt-input').focus();
      return;
    }
    card?.querySelectorAll('button, input').forEach((el) => { el.disabled = true; });
    try {
      const body = { reply: text };
      if (callId) body.call_id = callId;
      await Chege.api(`/runs/${encodeURIComponent(state.runId)}/reply`, { method: 'POST', body });
      $('ask-zone').classList.add('d-none');
      $('ask-zone').innerHTML = '';
      setStatus('Running', 'warn');
      setPhase('Resuming with your reply', true);
      openStream(state.lastSeq);
    } catch (e) {
      card?.querySelectorAll('button, input').forEach((el) => { el.disabled = false; });
      Chege.alertBox('Could not send reply: ' + e.message, 'danger');
    }
  }

  async function submitDecision(card, action) {
    if (!state.runId || card.dataset.submitting === '1') return;
    let args = {};
    try { args = JSON.parse(card.querySelector('textarea').value || '{}'); }
    catch (e) { Chege.alertBox('Arguments are not valid JSON', 'warning'); return; }
    card.dataset.submitting = '1';
    card.querySelectorAll('button').forEach((b) => { b.disabled = true; });
    const payload = {
      approvals: [{ id: card.dataset.id, action: action, arguments: args }],
      model: $('model-select').value || 'qwen2.5-coder:latest'
    };
    try {
      await Chege.api(`/runs/${state.runId}/approvals`, { method: 'POST', body: payload });
      renderApprovals([]);
      setStatus('Running', 'warn');
      setPhase(action === 'approve' ? 'Executing approved action…' : 'Resuming after rejection…', true);
      openStream(state.lastSeq);
    } catch (e) {
      delete card.dataset.submitting;
      card.querySelectorAll('button').forEach((b) => { b.disabled = false; });
      Chege.alertBox(e.message, 'danger');
    }
  }

  /* ------------------------------------------------------------------ */
  /* SSE stream                                                          */
  /* ------------------------------------------------------------------ */
  function saveResume() {
    if (!state.runId) return;
    try {
      sessionStorage.setItem(RESUME_KEY, JSON.stringify({
        runId: state.runId, lastSeq: state.lastSeq,
        sessionId: state.session, projectSlug: state.project
      }));
    } catch (_) {}
  }

  function clearResume() {
    try { sessionStorage.removeItem(RESUME_KEY); } catch (_) {}
  }

  function closeStream() {
    if (state.es) { state.es.close(); state.es = null; }
    setRunning(false);
  }

  function renderResumeBanner(latestRun) {
    const zone = $('resume-zone');
    if (!zone) return;
    if (
      !latestRun ||
      state.running ||
      !['cancelled', 'failed', 'interrupted'].includes(latestRun.status)
    ) {
      zone.innerHTML = '';
      zone.classList.add('d-none');
      return;
    }
    const labelMap = {
      cancelled: 'Previous run was cancelled',
      failed: 'Previous run failed or timed out',
      interrupted: 'Previous run was interrupted by a restart',
    };
    const label = labelMap[latestRun.status] || 'Previous run stopped early';
    zone.classList.remove('d-none');
    zone.innerHTML = `<div class="resume-banner">
      <div class="d-flex align-items-center gap-2 min-w-0">
        <i class="fas fa-circle-play text-primary"></i>
        <span class="small"><strong>${esc(label)}</strong>${latestRun.model ? ` (${esc(latestRun.model)})` : ''}. Resume with the selected provider &amp; model?</span>
      </div>
      <div class="d-flex align-items-center gap-1 flex-shrink-0">
        <button type="button" class="btn btn-xs btn-primary resume-run-btn"><i class="fas fa-play me-1"></i>Resume</button>
        <button type="button" class="btn btn-xs btn-outline-secondary resume-dismiss-btn" title="Dismiss"><i class="fas fa-xmark"></i></button>
      </div>
    </div>`;
    zone.querySelector('.resume-run-btn')?.addEventListener('click', () => resumeRun(latestRun.id));
    zone.querySelector('.resume-dismiss-btn')?.addEventListener('click', () => {
      zone.innerHTML = '';
      zone.classList.add('d-none');
    });
  }

  async function resumeRun(runId) {
    if (!runId) return;
    if (!(await ensureNoActiveRun('resuming'))) return;
    state.lastFailure = null;
    renderResumeBanner(null);
    $('chat-scroll')?.querySelectorAll('.failure-card').forEach((n) => n.remove());
    resetReasoning();
    setRunning(true);
    const modelLabel = $('model-select')?.value || 'model';
    showWaitingBubble(`Resuming with ${modelLabel}…`);
    setStatus('Resuming run…', 'warn');
    setPhase('Resuming previous run…', true);
    try {
      const data = await Chege.api(`/runs/${encodeURIComponent(runId)}/resume`, {
        method: 'POST',
        body: {
          provider: $('provider-select')?.value || state.activeProvider || null,
          model: $('model-select')?.value || null,
          policy_mode: $('policy-select')?.value || null,
        },
      });
      state.runId = data.run_id;
      state.lastSeq = 0;
      saveResume();
      clearActivity();
      openStream(0);
    } catch (e) {
      setRunning(false);
      setStatus('Resume failed', 'bad');
      setPhase('', false);
      Chege.alertBox('Could not resume run: ' + e.message, 'danger');
    }
  }

  function renderFailureCard(d, opts = {}) {
    if (!d) return;
    const scroll = $('chat-scroll');
    if (!scroll) return;
    if (!opts.appendOnly) {
      scroll.querySelectorAll('.failure-card').forEach((n) => n.remove());
    }

    const kind = d.failure_kind || 'provider_error';
    const isTimeout = kind === 'provider_timeout' || kind === 'run_timeout';
    const badgeText = kind === 'provider_timeout'
      ? 'Provider Timeout'
      : kind === 'run_timeout'
        ? 'Run Timeout'
        : 'Provider Error';
    const badgeCls = isTimeout ? 'bg-warning-subtle text-warning-emphasis border border-warning' : 'bg-danger-subtle text-danger-emphasis border border-danger';

    const elapsedMs = Number(d.elapsed_ms || d.step_elapsed_ms || 0);
    const limitMs = d.timeout_limit_ms != null ? Number(d.timeout_limit_ms) : null;
    const waitMs = Number(d.first_token_wait_ms || 0);
    const reasonMs = Number(d.reasoning_ms || 0);
    const genMs = Number(d.generation_ms || 0);
    const fmt = (ms) => (ms > 0 ? formatDuration(ms) : '0.0 s');

    let timeoutBarHtml = '';
    if (limitMs && limitMs > 0) {
      const pct = Math.min(100, Math.round((elapsedMs / limitMs) * 100));
      const settingName = d.timeout_setting || (kind === 'run_timeout' ? 'run_timeout_seconds' : 'provider_timeout_seconds');
      timeoutBarHtml = `<div class="failure-metric-block">
        <div class="d-flex justify-content-between small mb-1">
          <span class="fw-semibold">Time used vs. timeout limit</span>
          <span><strong>${esc(fmt(elapsedMs))}</strong> / ${esc(fmt(limitMs))} (${pct}% of <code>${esc(settingName)}</code>)</span>
        </div>
        <div class="progress failure-progress">
          <div class="progress-bar ${pct >= 95 ? 'bg-danger' : 'bg-warning'}" style="width:${pct}%"></div>
        </div>
      </div>`;
    }

    const totalParts = Math.max(1, waitMs + reasonMs + genMs);
    const waitPct = Math.round((waitMs / totalParts) * 100);
    const reasonPct = Math.round((reasonMs / totalParts) * 100);
    const genPct = Math.max(0, 100 - waitPct - reasonPct);
    const breakdownHtml = `<div class="failure-metric-block">
      <div class="d-flex justify-content-between small mb-1">
        <span class="fw-semibold">Time breakdown</span>
        <span class="text-muted">Total: <strong>${esc(fmt(elapsedMs))}</strong></span>
      </div>
      <div class="timing-breakdown-bar" title="First-token wait · Reasoning · Output/Tools">
        ${waitMs > 0 ? `<div class="tb-seg tb-wait" style="width:${waitPct}%"></div>` : ''}
        ${reasonMs > 0 ? `<div class="tb-seg tb-reason" style="width:${reasonPct}%"></div>` : ''}
        ${genMs > 0 ? `<div class="tb-seg tb-gen" style="width:${genPct}%"></div>` : ''}
      </div>
      <div class="timing-legend">
        <span><i class="tb-dot tb-wait"></i>First-token wait: <strong>${esc(fmt(waitMs))}</strong></span>
        <span><i class="tb-dot tb-reason"></i>Reasoning: <strong>${esc(fmt(reasonMs))}</strong></span>
        <span><i class="tb-dot tb-gen"></i>Output / Tools: <strong>${esc(fmt(genMs))}</strong></span>
      </div>
    </div>`;

    const metaBits = [];
    if (d.provider || d.model) metaBits.push(`${d.provider || 'provider'}${d.model ? ' / ' + d.model : ''}`);
    if (d.step && d.max_steps) metaBits.push(`Step ${d.step} of ${d.max_steps}`);
    if (d.last_phase) metaBits.push(d.last_phase);

    const failRunId = d.run_id || d.runId || null;
    const card = document.createElement('div');
    card.className = 'chat-bubble failure-card';
    card.innerHTML = `<div class="failure-card-header">
        <span class="badge ${badgeCls}"><i class="fas ${isTimeout ? 'fa-hourglass-end' : 'fa-triangle-exclamation'} me-1"></i>${esc(badgeText)}</span>
        <span class="small text-muted">${esc(metaBits.join(' · '))}</span>
      </div>
      <div class="failure-card-error">${esc(d.error || 'Run failed')}</div>
      ${timeoutBarHtml}
      ${breakdownHtml}
      <div class="failure-card-actions">
        ${failRunId ? '<button type="button" class="btn btn-xs btn-success failure-resume-btn"><i class="fas fa-play me-1"></i>Resume</button>' : ''}
        ${state.lastPrompt ? '<button type="button" class="btn btn-xs btn-primary failure-retry-btn"><i class="fas fa-rotate-right me-1"></i>Retry</button>' : ''}
        <a href="/settings" class="btn btn-xs btn-outline-secondary"><i class="fas fa-sliders me-1"></i>Adjust timeout in Settings</a>
      </div>`;

    card.querySelector('.failure-resume-btn')?.addEventListener('click', () => resumeRun(failRunId));
    card.querySelector('.failure-retry-btn')?.addEventListener('click', () => {
      if (!state.lastPrompt) return;
      $('prompt-input').value = state.lastPrompt;
      sendPrompt();
    });
    scroll.appendChild(card);
    scroll.scrollTop = scroll.scrollHeight;
  }

  function openStream(after) {
    if (!state.runId) return;
    closeStream();
    setRunning(true);
    const es = new EventSource(`${Chege.API}/runs/${state.runId}/events?after=${after || 0}`);
    state.es = es;
    const handlers = {
      'run.started': (d) => { setStatus('Running', 'warn'); addActivity('run.started', d.model || ''); },
      'run.phase': (d) => {
        if (d.step) state.currentStep = d.step;
        const label = d.label || d.phase || 'Working…';
        setPhase(label, true);
        addActivity('run.phase', label, d.step ? `Step ${d.step} of ${d.max_steps}` : null);
      },
      'message.delta': (d) => {
        hideWaitingBubble();
        if (state.reasoningStartedAt) finishReasoning();
        const chatScroll = $('chat-scroll');
        const stick = isNearBottom(chatScroll, 64);
        const bubble = liveBubble();
        const body = bubble.querySelector('.message-body');
        body.dataset.raw = (body.dataset.raw || '') + (d.content || '');
        body.innerHTML = Chege.markdown(body.dataset.raw);
        bubble.querySelectorAll('.typing-dot').forEach((n) => n.remove());
        if (stick && chatScroll) chatScroll.scrollTop = chatScroll.scrollHeight;
      },
      'thinking.delta': (d) => { hideWaitingBubble(); appendReasoning(d.thinking || ''); },
      'tool.started': (d) => {
        hideWaitingBubble();
        if (state.reasoningStartedAt) finishReasoning();
        addToolCard(d.tool, d.arguments);
        addActivity('tool.started', d.tool || '', d.arguments);
      },
      'tool.completed': (d) => {
        const cards = document.querySelectorAll('.tool-card[data-tool="' + CSS.escape(d.tool || '') + '"]');
        const card = cards[cards.length - 1];
        if (card) {
          const resultText = d.result || '(no output)';
          card.querySelector('.tool-result').textContent = resultText;
          const status = detectToolExit(resultText, !!d.is_error);
          card.classList.remove('is-running');
          card.classList.add(status.failed ? 'is-error' : 'is-ok');
          if (status.failed) card.open = true;
          const badge = card.querySelector('.tool-status-badge');
          if (badge) {
            badge.className = `badge tool-status-badge ${status.failed ? 'bg-danger-subtle text-danger-emphasis' : 'bg-success-subtle text-success-emphasis'}`;
            badge.innerHTML = `<i class="fas ${status.failed ? 'fa-circle-xmark' : 'fa-circle-check'} me-1"></i>${esc(status.label)}`;
          }
          const durEl = card.querySelector('.tool-duration');
          if (durEl) {
            const ms = d.duration_ms != null ? Number(d.duration_ms) : (Date.now() - Number(card.dataset.startedAt || Date.now()));
            if (ms > 0) durEl.textContent = formatDuration(ms);
          }
        }
        addActivity('tool.completed', d.tool || '', d.result);
      },
      'tool.approval_required': (d) => { renderApprovals(d.pending); addActivity('tool.approval_required', (d.pending || []).map((p) => p.tool_name || p.tool).join(', ')); },
      'tool.ask_user': (d) => { renderAskUser(d); addActivity('tool.ask_user', d.question || ''); },
      'run.verified': (d) => {
        const msg = d.passed ? `Verification passed: ${d.command || ''}` : `Verification failed (exit ${d.exit_code}): ${d.command || ''}`;
        addActivity('run.phase', msg);
      },
      'todo.updated': (d) => { renderTodos(d.todos || []); addActivity('todo.updated', `${(d.todos || []).length} task(s)`, (d.todos || []).map((t) => `${t.status}: ${t.title}`).join('\n')); loadContext(); },
      'run.completed': () => { state.lastFailure = null; finishRun('Completed', 'ok'); },
      'run.failed': (d) => {
        state.lastFailure = { ...d, sessionId: state.session, runId: state.runId };
        addActivity('run.failed', d.error || 'Run failed');
        finishRun('Failed', 'bad');
        Chege.refreshNotifications();
      },
      'run.cancelled': () => { state.lastFailure = null; finishRun('Cancelled', 'warn'); }
    };
    Object.keys(handlers).forEach((type) => {
      es.addEventListener(type, (event) => {
        state.reconnectAttempts = 0;
        if (event.lastEventId) {
          state.lastSeq = Number(event.lastEventId);
          saveResume();
        }
        let data = {};
        try { data = JSON.parse(event.data || '{}'); } catch (_) {}
        handlers[type](data);
      });
    });
    es.onerror = () => {
      state.reconnectAttempts = (state.reconnectAttempts || 0) + 1;
      if (state.reconnectAttempts > 5) {
        closeStream();
        setStatus('Stream disconnected', 'bad');
        Chege.alertBox('Stream connection lost after multiple retry attempts. Check server status.', 'warning');
      } else {
        setStatus(`Stream interrupted — reconnecting (${state.reconnectAttempts}/5)…`, 'warn');
      }
    };
  }

  function finishRun(label, kind) {
    finishReasoning();
    closeStream();
    clearResume();
    const live = $('assistant-live');
    if (live) live.removeAttribute('id');
    const reasoning = $('reasoning-live');
    if (reasoning) reasoning.removeAttribute('id');
    renderApprovals([]);
    setPhase('', false);
    setStatus(label, kind);
    addActivity(label === 'Completed' ? 'run.completed' : label === 'Failed' ? 'run.failed' : 'run.cancelled', label);
    refreshSideEffects();
  }

  function refreshSideEffects() {
    loadFiles();
    loadDiff();
    if (state.session) loadSession(state.session);
  }

  async function tryResume() {
    let saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(RESUME_KEY) || 'null'); } catch (_) {}
    if (!saved || !saved.runId) return false;
    try {
      const info = await Chege.api('/runs/' + encodeURIComponent(saved.runId));
      const status = info.run && info.run.status;
      if (status !== 'running' && status !== 'awaiting_approval') { clearResume(); return false; }
      // Restore the project/thread if needed.
      if (saved.projectSlug && $('project-select').querySelector(`option[value="${CSS.escape(saved.projectSlug)}"]`)) {
        await selectProject(saved.projectSlug);
      }
      if (saved.sessionId && $('session-select').querySelector(`option[value="${CSS.escape(saved.sessionId)}"]`)) {
        await loadSession(saved.sessionId);
      }
      state.runId = saved.runId;
      state.lastSeq = saved.lastSeq || 0;
      setStatus(status === 'awaiting_approval' ? 'Awaiting approval' : 'Running (resumed)', 'warn');
      setPhase('Reconnecting to live run…', true);
      showWaitingBubble('Reconnecting to active run…');
      // Replay from 0 only on Step 1 when no tool outputs or reasoning are already rendered.
      const hasSavedTools = state.messages.some((m) => m.role === 'tool');
      const replayFrom = (!state.reasoning && !hasSavedTools) ? 0 : state.lastSeq;
      openStream(replayFrom);
      return true;
    } catch (_) { clearResume(); return false; }
  }

  /* ------------------------------------------------------------------ */
  /* Chat URL routing & persistence                                      */
  /* ------------------------------------------------------------------ */
  const LAST_CHAT_KEY = 'chege:last-chat';
  const THINK_MODE_KEY = 'chege:think-mode';

  function parseRouteFromUrl() {
    const path = window.location.pathname || '/app';
    const chatMatch = /^\/app\/c\/([^/]+)\/?$/.exec(path);
    if (chatMatch) return { sessionId: decodeURIComponent(chatMatch[1]), projectSlug: null };
    const projMatch = /^\/app\/p\/([^/]+)\/?$/.exec(path);
    if (projMatch) return { sessionId: null, projectSlug: decodeURIComponent(projMatch[1]) };
    const params = new URLSearchParams(window.location.search || '');
    return {
      sessionId: params.get('session') || params.get('c') || null,
      projectSlug: params.get('project') || params.get('p') || null,
    };
  }

  function readLastChat() {
    try { return JSON.parse(localStorage.getItem(LAST_CHAT_KEY) || 'null'); } catch (_) { return null; }
  }

  function saveLastChat(projectSlug, sessionId) {
    try {
      localStorage.setItem(LAST_CHAT_KEY, JSON.stringify({ projectSlug: projectSlug || null, sessionId: sessionId || null }));
    } catch (_) {}
  }

  function syncChatUrl(sessionId, opts) {
    const o = opts || {};
    if (o.skipUrl) return;
    let targetPath = '/app';
    if (sessionId) targetPath = '/app/c/' + encodeURIComponent(sessionId);
    else if (state.project) targetPath = '/app/p/' + encodeURIComponent(state.project);
    if (window.location.pathname !== targetPath || window.location.search) {
      const fn = o.replace ? 'replaceState' : 'pushState';
      try {
        window.history[fn]({ projectSlug: state.project, sessionId: sessionId || null }, '', targetPath);
      } catch (_) {}
    }
    saveLastChat(state.project, sessionId || null);
  }

  function selectedThinkOverride() {
    const val = $('think-select')?.value || 'auto';
    if (val === 'on') return true;
    if (val === 'off') return false;
    return null;
  }

  /* ------------------------------------------------------------------ */
  /* Projects, sessions and modals                                       */
  /* ------------------------------------------------------------------ */
  async function loadProjects(routeHint) {
    try {
      const data = await Chege.api('/projects');
      state.projects = data.projects || [];
      const select = $('project-select');
      select.innerHTML = state.projects.length
        ? state.projects.map((p) => `<option value="${esc(p.slug)}">${esc(p.name)}</option>`).join('')
        : '<option value="">No projects yet</option>';
      if (!state.projects.length) {
        $('chat-scroll').innerHTML = '<div class="empty-state"><i class="fas fa-folder-open fa-3x mb-3"></i><p>Create a project to begin.</p></div>';
        return;
      }

      const route = routeHint || parseRouteFromUrl();
      const last = readLastChat();
      let targetProject = route.projectSlug || null;
      let targetSession = route.sessionId || null;

      // If URL specifies /app/c/<session_id>, resolve its parent project first.
      if (targetSession && !targetProject) {
        try {
          const sData = await Chege.api(`/sessions/${encodeURIComponent(targetSession)}`);
          if (sData && sData.project_slug) targetProject = sData.project_slug;
        } catch (_) {
          Chege.alertBox('That chat link was not found — opening your latest thread instead.', 'warning');
          targetSession = null;
        }
      }

      if (!targetProject && last && last.projectSlug) {
        targetProject = last.projectSlug;
        if (!targetSession && last.sessionId) targetSession = last.sessionId;
      }

      const validProject = state.projects.some((p) => p.slug === targetProject)
        ? targetProject
        : state.projects[0].slug;
      select.value = validProject;
      await selectProject(validProject, { targetSessionId: targetSession, replaceUrl: true });
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  async function selectProject(slug, opts) {
    const o = opts || {};
    state.project = slug;
    if ($('project-select') && $('project-select').value !== slug) {
      $('project-select').value = slug;
    }
    state.activeFile = null;
    state.inspectorFile = null;
    state.collapsedDirs = new Set();
    state.lastFailure = null;
    state.pendingAttachments = [];
    renderPendingAttachments();
    $('inline-preview-card')?.classList.add('d-none');
    try {
      const data = await Chege.api(`/sessions/by-project/${encodeURIComponent(slug)}`);
      state.sessions = data.sessions || [];
      const select = $('session-select');
      select.innerHTML = state.sessions.map((s) => `<option value="${esc(s.id)}">${esc(s.title)}</option>`).join('');
      if (state.sessions.length) {
        const chosen = (o.targetSessionId && state.sessions.some((s) => s.id === o.targetSessionId))
          ? o.targetSessionId
          : state.sessions[0].id;
        select.value = chosen;
        await loadSession(chosen, { replaceUrl: !!o.replaceUrl, skipUrl: !!o.skipUrl });
      } else {
        state.session = null;
        syncChatUrl(null, { replace: !!o.replaceUrl, skipUrl: !!o.skipUrl });
        renderTodos([]);
        $('chat-scroll').innerHTML = '<div class="empty-state"><i class="fas fa-comments fa-3x mb-3"></i><p>Create a thread to start chatting.</p></div>';
        $('project-context').innerHTML = '<p class="small text-muted">No threads yet — create one to start chatting.</p>';
      }
      loadFiles(); loadDiff(); loadTools(); loadProjectVerifyCommand();
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  async function loadSession(id, opts) {
    const o = opts || {};
    state.session = id;
    if ($('session-select') && $('session-select').value !== id) {
      $('session-select').value = id;
    }
    try {
      const data = await Chege.api(`/sessions/${encodeURIComponent(id)}`);
      state.messages = data.messages || [];
      state.sessionTitle = data.session.title || 'Thread';
      if ($('session-title')) $('session-title').textContent = state.sessionTitle;
      renderSessionMessages(state.messages);
      renderResumeBanner(data.latest_run || null);
      renderTodos(data.todos || []);
      loadContext();
      syncChatUrl(id, { replace: !!o.replaceUrl, skipUrl: !!o.skipUrl });
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  function openProjectModal() {
    $('new-project-name').value = '';
    $('new-project-goal').value = '';
    $('new-project-stack').value = '';
    if ($('new-project-sandbox-image')) $('new-project-sandbox-image').value = '';
    $('new-project-notes').value = '';
    $('project-modal-error').classList.add('d-none');
    new bootstrap.Modal($('project-modal')).show();
    $('new-project-name').focus();
  }

  async function createProject() {
    const name = $('new-project-name').value.trim();
    const error = $('project-modal-error');
    if (!name) {
      error.textContent = 'Enter a project name.';
      error.classList.remove('d-none');
      return;
    }
    try {
      const baseImage = $('new-project-sandbox-image')?.value?.trim() || null;
      const data = await Chege.api('/projects', {
        method: 'POST',
        body: {
          name: name,
          goal: $('new-project-goal').value.trim(),
          stack: $('new-project-stack').value.trim(),
          notes: $('new-project-notes').value.trim(),
          sandbox_base_image: baseImage,
        }
      });
      bootstrap.Modal.getInstance($('project-modal')).hide();
      await loadProjects();
      $('project-select').value = data.project.slug;
      await selectProject(data.project.slug);
    } catch (e) {
      const msg = /already exists/i.test(e.message)
        ? `A project with that name already exists (${e.message}). Choose a different name.`
        : e.message;
      error.textContent = msg;
      error.classList.remove('d-none');
    }
  }

  function openSessionModal() {
    if (!state.project) { Chege.alertBox('Create a project first', 'warning'); return; }
    $('new-session-title').value = '';
    new bootstrap.Modal($('session-modal')).show();
  }

  async function createSession() {
    if (!state.project) return;
    try {
      const data = await Chege.api('/sessions', {
        method: 'POST', body: { project_slug: state.project, title: $('new-session-title').value.trim() || 'New Thread' }
      });
      bootstrap.Modal.getInstance($('session-modal')).hide();
      await selectProject(state.project, { targetSessionId: data.session.id });
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  function openForkModal() {
    if (!state.session) { Chege.alertBox('Select a thread to fork', 'warning'); return; }
    $('fork-title').value = '';
    $('fork-up-to').innerHTML = '<option value="">All messages</option>' +
      state.messages.map((m) => `<option value="${esc(m.id)}">${esc((m.content || m.role).slice(0, 60))}</option>`).join('');
    new bootstrap.Modal($('fork-modal')).show();
  }

  async function forkSession() {
    if (!state.session) return;
    try {
      const data = await Chege.api(`/sessions/${encodeURIComponent(state.session)}/fork`, {
        method: 'POST',
        body: { new_title: $('fork-title').value.trim() || 'Forked Thread', up_to_message_id: $('fork-up-to').value || null }
      });
      bootstrap.Modal.getInstance($('fork-modal')).hide();
      await selectProject(state.project, { targetSessionId: data.forked_session.id });
      Chege.alertBox(`Forked thread (${data.messages_copied} messages copied).`, 'success');
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  async function sendPrompt() {
    if (!state.session) { Chege.alertBox('Create a project and thread first', 'warning'); return; }
    if (!(await ensureNoActiveRun('sending'))) return;
    const input = $('prompt-input');
    const rawPrompt = input.value.trim();
    const attachments = state.pendingAttachments.slice();
    if (!rawPrompt && !attachments.length) return;
    let fallbackPrompt = 'Inspect the attached file(s) and help with their contents.';
    if (attachments.length) {
      const imgCount = attachments.filter((a) => isImageAttachment(a)).length;
      if (imgCount === attachments.length) {
        fallbackPrompt = 'Inspect the attached image(s) and describe their contents.';
      } else if (imgCount === 0) {
        fallbackPrompt = 'Read the attached document(s) and summarize or help with their contents.';
      }
    }
    const prompt = rawPrompt || fallbackPrompt;
    input.value = '';
    state.pendingAttachments = [];
    renderPendingAttachments();
    state.lastPrompt = prompt;
    state.lastFailure = null;
    $('chat-scroll').querySelector('.empty-state')?.remove();
    $('chat-scroll').querySelectorAll('.failure-card').forEach((n) => n.remove());
    resetReasoning();
    pushMessage('user', prompt, null, { created_at: new Date().toISOString(), attachments });
    setRunning(true);
    const modelLabel = $('model-select')?.value || 'model';
    showWaitingBubble(`Waiting for ${modelLabel}…`);
    setStatus('Starting run…', 'warn');
    setPhase('Starting run…', true);
    try {
      const cleanAttachments = attachments.map((a) => ({
        path: a.path,
        name: a.name,
        mime_type: a.mime_type,
        kind: a.kind || (isImageAttachment(a) ? 'image' : 'document'),
        size_bytes: a.size_bytes || 0,
      }));
      const data = await Chege.api('/runs', {
        method: 'POST',
        body: {
          session_id: state.session,
          prompt: prompt,
          model: $('model-select').value || 'qwen2.5-coder:latest',
          provider: $('provider-select').value || state.activeProvider || null,
          policy_mode: $('policy-select').value,
          think: selectedThinkOverride(),
          attachments: cleanAttachments.length ? cleanAttachments : null,
        }
      });
      state.runId = data.run_id;
      state.lastSeq = 0;
      saveResume();
      clearActivity();
      openStream(0);
    } catch (e) { setRunning(false); Chege.alertBox(e.message, 'danger'); setStatus('Failed to start', 'bad'); setPhase('', false); }
  }

  async function loadProviders() {
    try {
      const data = await Chege.api('/providers');
      state.providers = data.providers || [];
      state.activeProvider = data.active_provider || null;
      const activeEntry = state.providers.find((p) => p.name === data.active_provider);
      $('provider-select').innerHTML = '<option value="">Default (' + esc(activeEntry?.label || data.active_provider || '') + ')</option>'
        + state.providers.map((p) => `<option value="${esc(p.name)}">${esc(p.label || p.name)}</option>`).join('');
      if ($('provider-health')) {
        $('provider-health').textContent = state.providers.map((p) =>
          `${p.label || p.name}${p.kind === 'cloud' && !p.api_key_set ? ' (no token)' : ''}`).join(' · ');
      }
      await loadModelsForProvider();
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  async function loadModelsForProvider() {
    const select = $('model-select');
    if (!select) return;
    const previous = select.value;
    try {
      const data = await Chege.api('/models/overview');
      const provider = $('provider-select').value || data.active_provider || 'llama_cpp';
      state.activeProvider = data.active_provider || state.activeProvider;
      const selected = (data.selected || {})[provider];
      let names = [];
      if (provider === 'ollama') {
        names = (data.ollama?.models || []).map((m) => m.name);
      } else if (provider === 'llama_cpp') {
        names = (data.llamacpp?.models || []).map((m) => m.path || m.name);
      } else {
        const entry = state.providers.find((p) => p.name === provider);
        names = entry?.model ? [entry.model] : [];
        try {
          const live = await Chege.api('/providers/' + encodeURIComponent(provider) + '/models');
          names = (live.models || []).map((m) => m.id || m.name).filter(Boolean);
        } catch (_) {}
        if (!names.length && entry?.default_model) names = [entry.default_model];
        const prevLooksLocal = !previous || previous.includes(':') || previous.endsWith('.gguf') || previous.includes('/');
        if (!names.length) names = [prevLooksLocal ? 'gpt-4o-mini' : previous];
      }
      if (selected && !names.includes(selected)) names.unshift(selected);
      if (!names.length) names = [previous || 'qwen2.5-coder:latest'];
      select.innerHTML = names.map((name) =>
        `<option value="${esc(name)}">${esc(name.split('/').pop())}</option>`).join('');
      if (selected && names.includes(selected)) select.value = selected;
      else if (names.includes(previous)) select.value = previous;
    } catch (_) {}
  }

  async function loadTools() {
    try {
      const data = await Chege.api('/tools');
      state.tools = data.tools || [];
      let policyMap = {};
      if (state.project) {
        try {
          const pData = await Chege.api(`/projects/${encodeURIComponent(state.project)}/policies`);
          (pData.policies || []).forEach((p) => { policyMap[p.tool_name] = p.action; });
        } catch (_) {}
      }
      const host = $('tool-list');
      host.innerHTML = state.tools.map((t) => {
        const cur = policyMap[t.name] || '';
        const policyControl = state.project
          ? `<select class="form-select form-select-sm project-policy-select ms-2" style="width:auto;font-size:0.75rem;padding:0.1rem 1.4rem 0.1rem 0.4rem" data-tool="${esc(t.name)}" title="Per-project approval policy">
              <option value=""${cur === '' ? ' selected' : ''}>Default</option>
              <option value="allow"${cur === 'allow' ? ' selected' : ''}>Allow</option>
              <option value="ask"${cur === 'ask' ? ' selected' : ''}>Ask</option>
              <option value="deny"${cur === 'deny' ? ' selected' : ''}>Deny</option>
            </select>`
          : '';
        return `<div class="d-flex justify-content-between align-items-center border-bottom py-1 small">
          <span class="text-truncate me-2">${esc(t.name)}${t.enabled ? '' : ' <span class="badge bg-secondary">off</span>'}</span>
          <span class="d-flex align-items-center flex-shrink-0">
            <span class="badge bg-secondary">${esc(t.risk)}</span>
            ${policyControl}
          </span>
        </div>`;
      }).join('');

      host.querySelectorAll('.project-policy-select').forEach((sel) => {
        sel.addEventListener('change', async () => {
          if (!state.project) return;
          const toolName = sel.dataset.tool;
          const action = sel.value;
          sel.disabled = true;
          try {
            if (!action) {
              await Chege.api(`/projects/${encodeURIComponent(state.project)}/policies/${encodeURIComponent(toolName)}`, { method: 'DELETE' });
              Chege.alertBox(`Reset project policy for ${toolName} to default.`, 'info');
            } else {
              await Chege.api(`/projects/${encodeURIComponent(state.project)}/policies/${encodeURIComponent(toolName)}`, {
                method: 'PUT', body: { action }
              });
              Chege.alertBox(`Project policy for ${toolName} set to '${action}'.`, 'success');
            }
          } catch (e) {
            Chege.alertBox('Could not update policy: ' + e.message, 'danger');
            loadTools();
          } finally {
            sel.disabled = false;
          }
        });
      });
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  async function loadProjectVerifyCommand() {
    const input = $('verify-command-input');
    if (!input || !state.project) return;
    try {
      const data = await Chege.api(`/projects/${encodeURIComponent(state.project)}`);
      const cfg = JSON.parse((data.project && data.project.settings_json) || '{}');
      input.value = cfg.verify_command || '';
    } catch (_) { input.value = ''; }
  }

  async function saveVerifyCommand() {
    if (!state.project) return;
    const input = $('verify-command-input');
    const cmd = (input ? input.value : '').trim();
    try {
      await Chege.api(`/projects/${encodeURIComponent(state.project)}/settings`, {
        method: 'PUT', body: { verify_command: cmd }
      });
      Chege.alertBox(cmd ? `Auto-verify enabled: ${cmd}` : 'Auto-verify disabled.', 'success');
    } catch (e) { Chege.alertBox('Could not save verify command: ' + e.message, 'danger'); }
  }

  async function commit() {
    if (!state.project) return;
    try {
      const data = await Chege.api('/files/commit', {
        method: 'POST', body: { project_slug: state.project, message: $('commit-message').value || 'Agent update' }
      });
      $('commit-message').value = '';
      Chege.alertBox((data.output || 'Committed').slice(0, 200), 'success');
      loadDiff();
    } catch (e) { Chege.alertBox(e.message, 'danger'); }
  }

  function confirmDialog({ title, message, confirmText, inputLabel, requireText }) {
    return new Promise((resolve) => {
      const modalEl = $('confirm-modal');
      const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
      $('confirm-modal-label').textContent = title || 'Confirm';
      $('confirm-message').textContent = message || '';
      $('confirm-ok').textContent = confirmText || 'Delete';
      $('confirm-input-wrap').classList.toggle('d-none', !requireText);
      $('confirm-input-label').textContent = inputLabel || 'Type to confirm';
      $('confirm-input').value = '';
      $('confirm-error').classList.add('d-none');

      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        modal.hide();
        resolve(value);
      };
      const ok = () => {
        if (requireText && $('confirm-input').value !== requireText) {
          $('confirm-error').classList.remove('d-none');
          $('confirm-input').focus();
          return;
        }
        finish(true);
      };
      const cancel = () => finish(false);
      const onHidden = () => {
        if (!settled) { settled = true; resolve(false); }
      };

      $('confirm-ok').onclick = ok;
      $('confirm-cancel').onclick = cancel;
      modalEl.addEventListener('hidden.bs.modal', onHidden, { once: true });
      modal.show();
      if (requireText) {
        setTimeout(() => $('confirm-input').focus(), 180);
      }
    });
  }

  async function deleteThread() {
    if (!state.session) { Chege.alertBox('Select a thread first.', 'warning'); return; }
    const title = state.sessionTitle || $('session-title')?.textContent || state.session;
    const confirmed = await confirmDialog({
      title: 'Delete thread',
      message: `Delete thread "${title}"?\n\nThis removes its messages and runs. The project workspace is kept. This cannot be undone.`,
      confirmText: 'Delete thread',
    });
    if (!confirmed) return;
    try {
      await Chege.api(`/sessions/${encodeURIComponent(state.session)}?confirm=${encodeURIComponent(state.session)}`, { method: 'DELETE' });
      Chege.alertBox('Thread deleted.', 'success');
      await selectProject(state.project);
      if (!state.sessions || !state.sessions.length) {
        state.sessionTitle = 'Thread';
        if ($('session-title')) $('session-title').textContent = 'Thread';
        $('chat-scroll').innerHTML = '<div class="empty-state"><i class="fas fa-comments fa-3x mb-3"></i><p>Create a thread to start chatting.</p></div>';
      }
    } catch (e) { Chege.alertBox('Could not delete thread: ' + e.message, 'danger'); }
  }

  async function deleteProject() {
    if (!state.project) { Chege.alertBox('Select a project first.', 'warning'); return; }
    const confirmed = await confirmDialog({
      title: 'Delete project',
      message: `This permanently deletes project "${state.project}", all its threads, runs and the workspace directory.\n\nThis cannot be undone.`,
      confirmText: 'Delete project',
      inputLabel: 'Type the exact project slug to confirm',
      requireText: state.project,
    });
    if (!confirmed) return;
    try {
      await Chege.api(`/projects/${encodeURIComponent(state.project)}?confirm=${encodeURIComponent(state.project)}`, { method: 'DELETE' });
      Chege.alertBox('Project deleted.', 'success');
      state.project = null;
      state.session = null;
      state.runId = null;
      closeStream();
      clearResume();
      clearActivity();
      resetReasoning();
      await loadProjects();
    } catch (e) { Chege.alertBox('Could not delete project: ' + e.message, 'danger'); }
  }

  function bind() {
    $('project-select').addEventListener('change', (e) => selectProject(e.target.value));
    $('session-select').addEventListener('change', (e) => loadSession(e.target.value));
    $('new-project-btn').addEventListener('click', openProjectModal);
    $('create-project-confirm').addEventListener('click', createProject);
    $('new-session-btn').addEventListener('click', openSessionModal);
    $('create-session-confirm').addEventListener('click', createSession);
    $('fork-session-btn').addEventListener('click', openForkModal);
    $('fork-confirm').addEventListener('click', forkSession);
    $('copy-chat-url-btn')?.addEventListener('click', () => {
      if (!state.session) return;
      const url = `${window.location.origin}/app/c/${encodeURIComponent(state.session)}`;
      copyText(url);
      const btn = $('copy-chat-url-btn');
      if (btn) {
        const orig = btn.innerHTML;
        btn.innerHTML = '<i class="fas fa-check text-success"></i>';
        setTimeout(() => { btn.innerHTML = orig; }, 1200);
      }
    });
    const thinkSelect = $('think-select');
    if (thinkSelect) {
      try {
        const savedThink = localStorage.getItem(THINK_MODE_KEY);
        if (savedThink && ['auto', 'on', 'off'].includes(savedThink)) thinkSelect.value = savedThink;
      } catch (_) {}
      thinkSelect.addEventListener('change', () => {
        try { localStorage.setItem(THINK_MODE_KEY, thinkSelect.value); } catch (_) {}
      });
    }
    window.addEventListener('popstate', async () => {
      const route = parseRouteFromUrl();
      if (route.sessionId) {
        if (state.sessions.some((s) => s.id === route.sessionId)) {
          await loadSession(route.sessionId, { skipUrl: true });
        } else {
          await loadProjects(route);
        }
      } else if (route.projectSlug && state.projects.some((p) => p.slug === route.projectSlug)) {
        await selectProject(route.projectSlug, { skipUrl: true });
      }
    });
    $('provider-select').addEventListener('change', loadModelsForProvider);
    $('attach-image-btn')?.addEventListener('click', () => $('image-upload-input')?.click());
    $('image-upload-input')?.addEventListener('change', async (e) => {
      await uploadAttachments(e.target.files);
      e.target.value = '';
    });
    $('prompt-input').addEventListener('paste', async (e) => {
      const items = e.clipboardData && e.clipboardData.items ? Array.from(e.clipboardData.items) : [];
      const pastedFiles = items
        .filter((item) => item.kind === 'file')
        .map((item) => item.getAsFile())
        .filter(Boolean);
      if (pastedFiles.length) {
        e.preventDefault();
        await uploadAttachments(pastedFiles);
      }
    });
    const composerBox = $('composer-box');
    const dropOverlay = $('composer-drop-overlay');
    if (composerBox && dropOverlay) {
      let dragDepth = 0;
      const hasFiles = (ev) => Boolean(ev.dataTransfer && Array.from(ev.dataTransfer.types || []).includes('Files'));
      composerBox.addEventListener('dragenter', (ev) => {
        if (!hasFiles(ev)) return;
        ev.preventDefault();
        dragDepth += 1;
        dropOverlay.classList.remove('d-none');
      });
      composerBox.addEventListener('dragover', (ev) => {
        if (!hasFiles(ev)) return;
        ev.preventDefault();
      });
      composerBox.addEventListener('dragleave', (ev) => {
        if (!hasFiles(ev)) return;
        dragDepth = Math.max(0, dragDepth - 1);
        if (dragDepth === 0) dropOverlay.classList.add('d-none');
      });
      composerBox.addEventListener('drop', async (ev) => {
        if (!hasFiles(ev)) return;
        ev.preventDefault();
        dragDepth = 0;
        dropOverlay.classList.add('d-none');
        if (ev.dataTransfer.files && ev.dataTransfer.files.length) {
          await uploadAttachments(ev.dataTransfer.files);
        }
      });
    }
    $('send-btn').addEventListener('click', sendPrompt);
    $('prompt-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); sendPrompt(); }
    });
    $('cancel-btn').addEventListener('click', async () => {
      if (!state.runId) return;
      try { await Chege.api(`/runs/${state.runId}/cancel`, { method: 'POST' }); finishRun('Cancelled', 'warn'); }
      catch (e) { Chege.alertBox(e.message, 'danger'); }
    });
    $('revert-btn').addEventListener('click', async () => {
      if (!state.runId) return;
      try {
        const d = await Chege.api(`/runs/${state.runId}/revert`, { method: 'POST' });
        Chege.alertBox('Workspace reverted to ' + d.git_ref.slice(0, 8), 'success');
        refreshSideEffects();
      } catch (e) { Chege.alertBox(e.message, 'warning'); }
    });
    $('commit-btn').addEventListener('click', commit);
    $('refresh-git-status-btn')?.addEventListener('click', loadDiff);
    $('save-verify-btn')?.addEventListener('click', saveVerifyCommand);
    $('delete-thread-btn').addEventListener('click', deleteThread);
    $('delete-project-btn').addEventListener('click', deleteProject);
    $('refresh-files').addEventListener('click', () => { loadFiles(); loadDiff(); });
    $('file-tree-filter')?.addEventListener('input', () => renderSidebarTree());
    $('tree-expand-all')?.addEventListener('click', () => {
      state.collapsedDirs.clear();
      renderSidebarTree();
      renderInspectorTree();
    });
    $('tree-collapse-all')?.addEventListener('click', () => {
      state.collapsedDirs = new Set(collectDirPaths(state.treeNodes));
      renderSidebarTree();
      renderInspectorTree();
    });
    $('open-inspector-btn')?.addEventListener('click', () => openFileInspector(state.activeFile));
    $('inline-expand-btn')?.addEventListener('click', () => openFileInspector(state.activeFile));
    $('inline-copy-btn')?.addEventListener('click', () => copyText(state.inlineContent || ''));
    $('inline-close-btn')?.addEventListener('click', closeInlinePreview);

    $('inspector-tree-filter')?.addEventListener('input', () => renderInspectorTree());
    $('inspector-expand-all')?.addEventListener('click', () => {
      state.collapsedDirs.clear();
      renderSidebarTree();
      renderInspectorTree();
    });
    $('inspector-collapse-all')?.addEventListener('click', () => {
      state.collapsedDirs = new Set(collectDirPaths(state.treeNodes));
      renderSidebarTree();
      renderInspectorTree();
    });
    $('inspector-copy-btn')?.addEventListener('click', () => {
      copyText(state.inspectorContent || '');
      const btn = $('inspector-copy-btn');
      if (btn) {
        const orig = btn.innerHTML;
        btn.innerHTML = '<i class="fas fa-check"></i> Copied';
        setTimeout(() => { btn.innerHTML = orig; }, 1200);
      }
    });
    $('inspector-md-toggle')?.addEventListener('click', () => {
      state.inspectorMdPreview = !state.inspectorMdPreview;
      const mdWrap = $('inspector-markdown-wrap');
      const codeWrap = $('inspector-code-wrap');
      const toggle = $('inspector-md-toggle');
      if (state.inspectorMdPreview) {
        mdWrap?.classList.remove('d-none');
        codeWrap?.classList.add('d-none');
        if (toggle) toggle.innerHTML = '<i class="fas fa-code"></i> Source';
      } else {
        mdWrap?.classList.add('d-none');
        codeWrap?.classList.remove('d-none');
        if (toggle) toggle.innerHTML = '<i class="fas fa-eye"></i> Preview';
      }
    });
    $('inspector-wrap-btn')?.addEventListener('click', () => {
      state.inspectorWrap = !state.inspectorWrap;
      $('inspector-wrap-btn')?.classList.toggle('active', state.inspectorWrap);
      $('inspector-code-lines')?.classList.toggle('is-wrapped', state.inspectorWrap);
    });
    $('reasoning-tab')?.addEventListener('shown.bs.tab', () => {
      if (state.running || state.reasoningStartedAt) updateReasoningView(true);
    });

    $('refresh-context').addEventListener('click', () => { loadContext(); if (state.session) loadSession(state.session); });
    $('clear-activity').addEventListener('click', clearActivity);
    $('clear-reasoning').addEventListener('click', resetReasoning);
  }

  document.addEventListener('DOMContentLoaded', async () => {
    Chege.shell('/app');
    bind();
    try { state.settings = await Chege.api('/settings'); } catch (_) {}
    await loadProviders();
    loadTools();
    await loadProjects();
    await tryResume();
  });
})();
