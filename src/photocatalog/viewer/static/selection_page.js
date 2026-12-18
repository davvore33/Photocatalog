// The page of one selection, without losing the person's place in a long list.
//
//  - "Take out" removes the photo on the spot (no reload).
//  - "Undo" / "Redo" (the buttons, or Cmd/Ctrl+Z and Shift+Cmd/Ctrl+Z) change the list on the server and
//    then take the server's version of the photos, the count and the history into the page, so the scroll
//    position stays; the photo that changed is scrolled into view and outlined for a moment.
//
// Without this script, or if a request does not get through, the forms are sent the normal way and the
// server answers with the page (opened on the photo concerned).
(function () {
  const $ = (id) => document.getElementById(id);
  if (!$('selection-grid')) return;

  function fill(template, n) {
    return template.replace('{n}', String(n));
  }

  // The notice after "Sort" says what was just done. A reload must not bring it back, so `?sorted=` leaves the
  // address as soon as the page is shown; and once the list changes again (Take out, Undo, Redo) the notice
  // itself is out of date and goes too.
  (function dropSortParam() {
    const url = new URL(window.location.href);
    if (!url.searchParams.has('sorted')) return;
    url.searchParams.delete('sorted');
    window.history.replaceState(null, '', url.pathname + url.search + url.hash);
  })();

  function forgetSortNotice() {
    const note = $('sorted-note');
    if (note) note.remove();
  }

  // The places 1..n, the arrows at the two ends, and the numbers in the text.
  function refreshPlaces() {
    const grid = $('selection-grid');
    if (!grid) return 0;
    const cells = Array.from(grid.querySelectorAll('.cell'));
    cells.forEach((cell, index) => {
      const pos = cell.querySelector('.cell-pos');
      if (pos) pos.textContent = String(index + 1);
      const up = cell.querySelector('button[name="dir"][value="up"]');
      const down = cell.querySelector('button[name="dir"][value="down"]');
      if (up) up.disabled = index === 0;
      if (down) down.disabled = index === cells.length - 1;
    });
    const count = $('selection-count');
    if (count) count.textContent = cells.length === 1 ? grid.dataset.countOne : fill(grid.dataset.countMany, cells.length);
    const copy = $('selection-copy-button');
    if (copy && grid.dataset.copyButton) copy.textContent = fill(grid.dataset.copyButton, cells.length);
    return cells.length;
  }

  // Replace parts of the page with the server's version of them. Resolves false if the page had to be
  // loaded again instead (a part is missing on one side: the selection became empty, or stopped being).
  function syncFromServer(parts) {
    return fetch(window.location.pathname, { credentials: 'same-origin', headers: { Accept: 'text/html' } })
      .then((response) => {
        if (!response.ok) throw new Error('status ' + response.status);
        return response.text();
      })
      .then((html) => {
        const doc = new DOMParser().parseFromString(html, 'text/html');
        for (const id of parts) {
          const current = $(id);
          const next = doc.getElementById(id);
          if (!current && !next) continue;
          if (!current || !next) {
            window.location.reload();
            return false;
          }
          // Replacing an element loses what the person had done to it: which button had the focus and
          // whether the History list was open. Put both back on the new one.
          const focused = current.contains(document.activeElement) ? document.activeElement : null;
          const kind = focused && focused.closest('form[data-history]') ? focused.closest('form[data-history]').dataset.history : null;
          const wasOpen = current.querySelector('details') ? current.querySelector('details').open : null;
          current.replaceWith(next);
          const details = next.querySelector('details');
          if (details && wasOpen !== null) details.open = wasOpen;
          if (focused) {
            const same = kind && next.querySelector('form[data-history="' + kind + '"] button:not(:disabled)');
            const other = next.querySelector('form[data-history] button:not(:disabled)'); // the one that did it is off now
            (same || other || next.querySelector('summary')).focus();
          }
        }
        return true;
      });
  }

  // The words of a refusal ("the selection changed in the meantime"), where everyone can see them; a
  // success hides them again.
  function say(message) {
    const box = $('history-message');
    if (!box) return;
    const line = box.querySelector('.notice-what');
    if (line) line.textContent = message || '';
    box.hidden = !message;
  }

  function announce(which, what) {
    const status = $('history-status');
    if (!status) return;
    const template = which === 'undo' ? status.dataset.undid : status.dataset.redid;
    status.textContent = template ? template.replace('{what}', what) : what;
  }

  function show(imageId) {
    const cell = imageId ? $('photo-' + imageId) : null;
    if (!cell) return;
    cell.scrollIntoView({ block: 'nearest' });
    cell.classList.add('just-changed');
    window.setTimeout(() => cell.classList.remove('just-changed'), 1600);
  }

  // ---- take out -----------------------------------------------------------------------------------------

  function takeOut(form) {
    const cell = form.closest('.cell');
    const button = form.querySelector('button');
    if (button) button.disabled = true; // a second click must not send it twice
    fetch(form.action, {
      method: 'POST',
      body: new URLSearchParams(new FormData(form)),
      headers: { Accept: 'application/json' },
    })
      .then((response) => {
        if (!response.ok) throw new Error('status ' + response.status);
        return response.json();
      })
      .then(
        (answer) => {
          const next = cell.nextElementSibling || cell.previousElementSibling;
          cell.remove();
          const shown = refreshPlaces();
          // The server's count is the truth: if it is not what the page shows (the selection changed in
          // another tab) or the selection is now empty, load the page again instead of showing wrong places.
          if (shown === 0 || (typeof answer.remaining === 'number' && answer.remaining !== shown)) {
            window.location.reload();
            return;
          }
          forgetSortNotice();
          const again = next && next.querySelector('form[data-take-out] button'); // keyboard: carry on from here
          if (again) again.focus();
          syncFromServer(['selection-history']).catch(() => {}); // the new step, and what Undo would take back
        },
        // Only a request that did not get through falls back to the normal form. An error in the code above
        // is not caught here: the photo is already out on the server.
        () => {
          if (button) button.disabled = false;
          form.submit();
        }
      );
  }

  // ---- undo and redo ------------------------------------------------------------------------------------

  let stepping = false;

  function step(form) {
    const button = form.querySelector('button');
    if (stepping || !button || button.disabled) return;
    stepping = true;
    const which = form.dataset.history;
    fetch(form.action, {
      method: 'POST',
      body: new URLSearchParams(new FormData(form)),
      headers: { Accept: 'application/json' },
    })
      .then((response) => response.json().then((data) => ({ ok: response.ok, data })))
      .then(
        ({ ok, data }) =>
          // done, or refused because the list is not what the page showed (another tab): either way the
          // page now takes what the server has
          syncFromServer(['selection-history', 'selection-grid', 'selection-count', 'selection-copy-button']).then((synced) => {
            stepping = false;
            if (!synced) return;
            refreshPlaces();
            if (ok) {
              forgetSortNotice();
              say('');
              announce(which, data.label);
              show(data.focus);
            } else {
              say(data.message || '');
            }
          }),
        () => {
          stepping = false;
          form.submit();
        }
      )
      .catch(() => {
        stepping = false;
      });
  }

  // ---- events (on the document: the parts above are replaced, their listeners would be lost) --------------

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form.matches) return;
    if (form.matches('form[data-take-out]')) {
      event.preventDefault();
      takeOut(form);
    } else if (form.matches('form[data-history]')) {
      event.preventDefault();
      step(form);
    }
  });

  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented || event.altKey || event.repeat) return;
    if (!(event.metaKey || event.ctrlKey)) return;
    const key = event.key.toLowerCase();
    const undo = key === 'z' && !event.shiftKey;
    const redo = (key === 'z' && event.shiftKey) || (key === 'y' && event.ctrlKey && !event.metaKey);
    if (!undo && !redo) return;
    // In a field Cmd/Ctrl+Z undoes the typing: leave it be.
    const target = event.target;
    if (target && target.closest && target.closest('input, textarea, select, [contenteditable="true"]')) return;
    const form = document.querySelector('form[data-history="' + (undo ? 'undo' : 'redo') + '"]');
    if (!form) return;
    event.preventDefault();
    step(form);
  });
})();
