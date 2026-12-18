// "Export…" on the page of a selection: copying the files is asked in a window.
//
// The window opens the operating system's own folder dialog (the viewer runs on the person's computer),
// so a path does not have to be typed; the folder chosen is shown in the box, and "Copy N files" sends
// it. The box stays as the way to change the path by hand, and is the whole way when the system has no
// dialog to show (the server says so and "Choose folder…" goes away).
//
// The copy form of the page (the one inside the "Copy the files to a folder" section) is moved into
// the window, and that section and the plain CSV link give way to the "Export…" button. The form is
// sent with fetch, so a mistake (a disk that is not connected, a folder that cannot be made) is shown in
// the window with what to do about it, and the person can choose again without losing anything. Without
// this script, or in a browser with no <dialog>, the section stays as it was and the form is sent the
// normal way.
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
  const browse = $('copy-browse');
  const busy = $('export-busy');
  const result = $('export-result');
  const close = $('export-close');
  const closePicker = $('export-close-picker');
  let working = false;  // the files are being copied: the window cannot be closed
  let picking = false;  // the system's folder dialog is open
  let unavailable = false;  // the system has no folder dialog: the box is the way

  slot.appendChild(form);
  const section = $('copy-details');
  if (section) section.hidden = true;
  const csv = $('csv-link');
  if (csv) csv.hidden = true;
  open.hidden = false;
  if (browse) browse.hidden = false;

  try {
    const last = window.localStorage.getItem(LAST);
    if (last && input && !input.value) input.value = last;
  } catch (e) { /* storage may be off: the person chooses the folder */ }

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

  function setBusy(on, text) {
    form.setAttribute('aria-busy', on ? 'true' : 'false');
    if (input) input.disabled = on;
    if (submit) submit.disabled = on;
    if (browse) browse.disabled = on;
    busy.hidden = !on;
    busy.textContent = on ? text : '';
  }

  // The system's folder dialog. While it is open the window cannot be closed (it would be left asking
  // for a folder nobody is waiting for), and the keyboard may well be in the browser and not in the
  // dialog, which opens in another program: so Escape here, or the button, closes the dialog itself.
  function pick() {
    if (picking || working || unavailable) return;
    picking = true;
    result.replaceChildren();
    close.disabled = true;
    if (closePicker) closePicker.hidden = false;
    const body = new FormData();
    body.set('start', input ? input.value : '');
    setBusy(true, dialog.dataset.picking);
    fetch(dialog.dataset.pickUrl, { method: 'POST', body, headers: { Accept: 'application/json' } })
      .then((response) => response.json())
      .then((data) => {
        if (data.ok && input) {
          input.value = data.path;
        } else if (data.unavailable) {
          unavailable = true;
          if (browse) browse.hidden = true;
        } else if (Array.isArray(data.notices)) {
          show(data.notices);
        }
      })
      .catch(() => { /* no answer: the box is still there */ })
      .then(() => {
        picking = false;
        close.disabled = false;
        if (closePicker) closePicker.hidden = true;
        if (working) return;
        setBusy(false);
        (input && input.value && !unavailable ? submit : input).focus();
      });
  }

  function closeThePicker() {
    if (!picking) return;
    fetch(dialog.dataset.cancelPickUrl, { method: 'POST', headers: { Accept: 'application/json' } })
      .catch(() => { /* the dialog is still there to answer */ });
  }

  open.addEventListener('click', () => {
    result.replaceChildren();
    form.hidden = false;
    dialog.showModal();
    if (unavailable || picking) {
      if (input) input.focus();
    } else {
      pick();
    }
  });
  if (browse) browse.addEventListener('click', pick);
  if (closePicker) closePicker.addEventListener('click', closeThePicker);
  close.addEventListener('click', () => { if (!working && !picking) dialog.close(); });
  // The window stays while the system's dialog is open or the files are being copied (the copy goes on
  // either way). Escape is taken before the browser acts on it, and a close that gets through anyway (a
  // browser closes a modal dialog on a second Escape even when the first was refused) puts it back.
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !dialog.open || !(working || picking)) return;
    event.preventDefault();
    closeThePicker();  // Escape in the dialog means "close it" to anyone who pressed it
  }, true);
  dialog.addEventListener('cancel', (event) => { if (working || picking) event.preventDefault(); });
  dialog.addEventListener('close', () => { if (working || picking) dialog.showModal(); });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (working || picking) return;
    result.replaceChildren();
    const body = new FormData(form);  // before the field is disabled: a disabled field is not sent
    working = true;
    close.disabled = true;
    setBusy(true, dialog.dataset.busy);
    fetch(form.action, { method: 'POST', body, headers: { Accept: 'application/json' } })
      .then((response) => {
        // A reply that is not JSON came from the server or a proxy, not from the copy: remember its status
        // to tell "refused, nothing copied" (4xx) from "failed, look in the folder" (5xx).
        if ((response.headers.get('content-type') || '').indexOf('application/json') === -1) {
          const error = new Error('not json');
          error.status = response.status;
          throw error;
        }
        return response.json();
      })
      .then((data) => {
        if (!data || !Array.isArray(data.notices)) throw new Error('no notices');
        show(data.notices);
        if (data.ok) {
          try { window.localStorage.setItem(LAST, input.value); } catch (e) { /* not kept */ }
          form.hidden = true;  // done: only the result and "Close" are left
        }
        return data.ok;
      })
      .catch((error) => {
        // The server answered and refused (403 from a foreign Origin, 404, 405...): nothing was copied.
        // No answer at all, or a 5xx while copying, is the case where the person has to look in the folder.
        const refused = error && error.status >= 400 && error.status < 500;
        show([refused
          ? { kind: 'error', what: dialog.dataset.refused, action: dialog.dataset.refusedAction }
          : { kind: 'error', what: dialog.dataset.noAnswer, action: dialog.dataset.noAnswerAction }]);
        return false;
      })
      .then((ok) => {
        working = false;
        close.disabled = false;
        setBusy(false);
        (ok ? close : (browse && !browse.hidden ? browse : input)).focus();  // on a mistake: choose again
      });
  });
})();
