// "Export…" on the page of a selection: copying the files is asked in a window.
//
// The copy form of the page (the one inside the "Copy the files to a folder" section) is moved into the
// window, and that section and the plain CSV link give way to the "Export…" button. The form is sent
// with fetch, so a mistake (a folder that cannot be made, a disk that is not connected) is shown in the
// window with what to do about it, and the person can correct the path and send it again without
// losing anything. Without this script, or in a browser with no <dialog>, the section stays as it was
// and the form is sent the normal way.
(function () {
  const $ = (id) => document.getElementById(id);
  const dialog = $('export-dialog');
  const open = $('export-open');
  const form = $('copy-form');
  const slot = $('export-slot');
  if (!dialog || !open || !form || !slot || typeof dialog.showModal !== 'function') return;

  const LAST = 'photocatalog.copyDestination';
  const input = form.querySelector('input[name="dest"]');
  const submit = form.querySelector('button[type="submit"]');
  const busy = $('export-busy');
  const result = $('export-result');
  const close = $('export-close');
  let working = false;

  slot.appendChild(form);
  const section = $('copy-details');
  if (section) section.hidden = true;
  const csv = $('csv-link');
  if (csv) csv.hidden = true;
  open.hidden = false;

  try {
    const last = window.localStorage.getItem(LAST);
    if (last && input && !input.value) input.value = last;
  } catch (e) { /* storage may be off: the person types the path */ }

  // A notice built like templates/_notice.html (DOM calls only: the texts come from disk and the server).
  function notice(item) {
    const box = document.createElement('div');
    box.className = 'notice notice-' + item.kind;
    box.setAttribute('role', item.kind === 'error' ? 'alert' : 'status');
    const what = document.createElement('p');
    what.className = 'notice-what';
    what.textContent = item.what;
    box.appendChild(what);
    if (item.action) {
      const action = document.createElement('p');
      action.className = 'notice-action';
      action.textContent = item.action;
      box.appendChild(action);
    }
    if (item.detail) {
      const more = document.createElement('details');
      more.className = 'notice-detail';
      const summary = document.createElement('summary');
      summary.textContent = dialog.dataset.detailsLabel;
      const code = document.createElement('code');
      code.textContent = item.detail;
      more.appendChild(summary);
      more.appendChild(code);
      box.appendChild(more);
    }
    return box;
  }

  function show(items) {
    result.replaceChildren(...items.map(notice));
  }

  function setBusy(on) {
    working = on;
    form.setAttribute('aria-busy', on ? 'true' : 'false');
    if (input) input.disabled = on;
    if (submit) submit.disabled = on;
    close.disabled = on;
    busy.hidden = !on;
    busy.textContent = on ? dialog.dataset.busy : '';
  }

  open.addEventListener('click', () => {
    result.replaceChildren();
    form.hidden = false;
    dialog.showModal();
    if (input) input.focus();
  });
  close.addEventListener('click', () => { if (!working) dialog.close(); });
  // Escape must not close the window while the files are being copied (the copy goes on either way).
  dialog.addEventListener('cancel', (event) => { if (working) event.preventDefault(); });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (working) return;
    result.replaceChildren();
    const body = new FormData(form);  // before the field is disabled: a disabled field is not sent
    setBusy(true);
    fetch(form.action, { method: 'POST', body, headers: { Accept: 'application/json' } })
      .then((response) => response.json())
      .then((data) => {
        setBusy(false);
        if (!data || !Array.isArray(data.notices)) throw new Error('no notices');
        show(data.notices);
        if (data.ok) {
          try { window.localStorage.setItem(LAST, input.value); } catch (e) { /* not kept */ }
          form.hidden = true;  // done: only the result and "Close" are left
          close.focus();
        } else if (input) {
          input.focus();  // an error to put right: the path is still there to change
        }
      })
      .catch(() => {
        setBusy(false);
        show([{ kind: 'error', what: dialog.dataset.noAnswer, action: dialog.dataset.noAnswerAction }]);
      });
  });
})();
