// The Activity panel: the scan in progress (or the last one), reachable from every page. A button
// in the header opens it over whatever you are looking at; it follows the same status the scan
// page does. Strings and URLs come from T (base.html). No dependencies.
(function () {
  const button = document.getElementById('activity-button');
  const panel = document.getElementById('activity-panel');
  const body = document.getElementById('activity-body');
  const label = document.getElementById('activity-label');
  const dot = document.getElementById('activity-dot');
  if (!button || !panel || !body) return;

  let status = { status: 'idle' };
  let signature = null; // what the panel was built for; the numbers inside change without a rebuild
  let ui = {};
  let timer = null;

  const running = () => status.status === 'running';
  const seconds = (s) => (s === null || s === undefined ? '' : Math.round(s) + 's');

  function el(tag, props, ...kids) {
    const node = Object.assign(document.createElement(tag), props || {});
    node.append(...kids);
    return node;
  }

  // ---- the header button: a pulsing dot and the phase while a scan runs ----
  function paintButton() {
    window.photocatalogScanRunning = running();
    dot.hidden = !running();
    label.textContent = running()
      ? phaseLabel(status) + (status.elapsed_seconds != null ? ' · ' + seconds(status.elapsed_seconds) : '')
      : T.act_button;
  }

  // ---- the panel ----
  function build() {
    body.textContent = '';
    ui = {};
    if (status.status === 'idle') {
      body.append(
        el('p', { className: 'muted', textContent: T.act_idle }),
        el('a', { className: 'activity-link', href: T.scan_page_url, textContent: T.act_start }),
      );
      return;
    }

    ui.title = el('h2', { className: 'activity-title' });
    ui.folder = el('code', { className: 'activity-folder' });
    ui.model = el('span');
    ui.elapsed = el('span');
    ui.counts = el('ul', { className: 'scan-counts' });
    ui.note = el('div', { className: 'activity-note', role: 'status' });
    const meta = el('p', { className: 'activity-meta' }, ui.folder);
    const facts = el('p', { className: 'activity-facts' }, T.act_model + ': ', ui.model, ' · ', ui.elapsed);

    const actions = el('div', { className: 'activity-actions' });
    if (running()) {
      ui.stop = el('button', { type: 'button', className: 'danger', textContent: T.act_stop });
      ui.stop.addEventListener('click', stop);
      actions.append(ui.stop);
    } else {
      ui.again = el('button', {
        type: 'button',
        className: 'primary',
        textContent: status.status === 'cancelled' ? T.act_resume : T.act_again,
      });
      ui.again.addEventListener('click', again);
      actions.append(ui.again);
    }
    const params = new URLSearchParams({ path: status.folder || '', model: status.model || '' });
    actions.append(el('a', { className: 'activity-link', href: T.scan_page_url + '?' + params, textContent: T.act_open_scan }));

    body.append(ui.title, meta, facts, ui.counts, ui.note, actions);
  }

  function paintNumbers() {
    if (!ui.title) return;
    ui.title.textContent = phaseLabel(status);
    ui.folder.textContent = status.folder || '';
    ui.model.textContent = status.model || '';
    ui.elapsed.textContent = seconds(status.elapsed_seconds);
    const c = status.counts || {};
    ui.counts.textContent = '';
    [
      [T.files_seen, c.scanned],
      [T.count_added, c.added],
      [T.count_updated, c.updated],
      [T.count_tagged, c.tagged],
      [T.count_tag_errors, c.tag_errors],
    ].forEach(([name, n]) => ui.counts.append(el('li', { textContent: name + ': ' + (n || 0) })));
    if (ui.stop) {
      ui.stop.disabled = status.phase === 'stopping';
      ui.stop.textContent = status.phase === 'stopping' ? T.act_stopping : T.act_stop;
    }
    if (status.status === 'error' && !ui.note.dataset.shown) {
      ui.note.append(notice(T.scan_failed, T.scan_failed_action, status.error));
      ui.note.dataset.shown = '1';
    }
  }

  // The same markup as templates/_notice.html (text only: nothing from disk goes into innerHTML).
  function notice(what, action, detail) {
    const box = el('div', { className: 'notice notice-error', role: 'alert' }, el('p', { className: 'notice-what', textContent: what }));
    if (action) box.append(el('p', { className: 'notice-action', textContent: action }));
    if (detail) {
      box.append(el('details', { className: 'notice-detail' }, el('summary', { textContent: T.details }), el('code', { textContent: detail })));
    }
    return box;
  }

  function paint() {
    paintButton();
    if (panel.hidden) return;
    const sig = [status.status, status.folder, status.model, status.started_at].join('|');
    if (sig !== signature) { signature = sig; build(); }
    paintNumbers();
  }

  // ---- actions ----
  const post = (url, form) => fetch(url, {
    method: 'POST',
    headers: { Accept: 'application/json' },
    body: form ? new URLSearchParams(form) : undefined,
  }).then((res) => res.json().catch(() => ({})).then((data) => ({ ok: res.ok, data })));

  async function stop() {
    await post(T.scan_stop_url, { folder: status.folder || '' });
    refresh();
  }

  async function again() {
    const { ok, data } = await post(T.scan_start_url, { folder: status.folder, model: status.model });
    if (!ok) {
      ui.note.textContent = '';
      ui.note.append(notice({ notfound: T.err_notfound, remote: T.err_remote, busy: T.err_busy }[data.error] || T.scan_failed));
    }
    signature = null; // the next status starts a new job: build again
    refresh();
  }

  // ---- polling: quickly while something moves or the panel is open, slowly otherwise ----
  async function refresh() {
    clearTimeout(timer);
    try {
      status = await (await fetch(T.scan_status_url)).json();
    } catch (e) {
      // the viewer was stopped, or a hiccup: keep what we had, try again later
    }
    paint();
    // Another refresh may have started while this one waited for the server: keep one chain only.
    clearTimeout(timer);
    timer = setTimeout(refresh, running() || !panel.hidden ? 1500 : 5000);
  }

  function open() {
    panel.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    signature = null;
    paint();
    refresh();
  }
  function close() {
    panel.hidden = true;
    button.setAttribute('aria-expanded', 'false');
  }

  button.addEventListener('click', () => (panel.hidden ? open() : close()));
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !panel.hidden) { close(); button.focus(); }
  });
  document.addEventListener('mousedown', (e) => {
    if (!panel.hidden && !panel.contains(e.target) && !button.contains(e.target)) close();
  });

  refresh();
})();
