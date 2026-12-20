// The first-run page: download the suggested model with a progress bar, and ask an Ollama on another
// computer whether it answers. Without the script the form still saves the choice.
(function () {
  const form = document.getElementById('setup-form');
  if (!form) return;
  const $ = (id) => document.getElementById(id);

  function say(el, text) { if (el) el.textContent = text; }

  // ---- download the model ------------------------------------------------------------------------------
  const pullButton = $('setup-pull');
  const pullStatus = $('setup-pull-status');
  const bar = $('setup-pull-bar');
  let timer = null;

  function poll() {
    fetch(form.dataset.statusUrl, { headers: { Accept: 'application/json' } })
      .then((r) => r.json())
      .then((s) => {
        if (s.status === 'running') {
          const pct = s.total ? Math.floor((100 * s.completed) / s.total) : 0;
          bar.hidden = false;
          bar.value = pct;
          say(pullStatus, form.dataset.msgDownloading.replace('{pct}', String(pct)) + (s.message ? ' (' + s.message + ')' : ''));
          return;
        }
        window.clearInterval(timer);
        timer = null;
        pullButton.disabled = false;
        if (s.status === 'done') {
          bar.value = 100;
          say(pullStatus, form.dataset.msgDone);
        } else {
          bar.hidden = true;
          say(pullStatus, form.dataset.msgError + (s.error ? ' ' + s.error : ''));
        }
      })
      .catch(() => {});
  }

  if (pullButton) {
    pullButton.addEventListener('click', () => {
      pullButton.disabled = true;
      const body = new URLSearchParams({ model: pullButton.dataset.model });
      const url = $('setup-url');
      const picked = form.querySelector('input[name="mode"]:checked');
      if (url && url.value && picked && picked.value === 'network') body.set('url', url.value);
      fetch(form.dataset.pullUrl, { method: 'POST', body, headers: { Accept: 'application/json' } })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          if (!ok && d.error === 'busy') say(pullStatus, form.dataset.msgBusy);
          else if (!ok) { pullButton.disabled = false; say(pullStatus, form.dataset.msgError); return; }
          poll();
          timer = window.setInterval(poll, 1000);
        })
        .catch(() => { pullButton.disabled = false; say(pullStatus, form.dataset.msgError); });
    });
    // a download that was already running when the page opened
    fetch(form.dataset.statusUrl).then((r) => r.json()).then((s) => {
      if (s.status === 'running') { pullButton.disabled = true; poll(); timer = window.setInterval(poll, 1000); }
    }).catch(() => {});
  }

  // ---- another computer's Ollama -----------------------------------------------------------------------
  const check = $('setup-check');
  if (check) {
    check.addEventListener('click', () => {
      const out = $('setup-check-status');
      const url = $('setup-url').value.trim();
      if (!url) { say(out, form.dataset.msgBad); return; }
      check.disabled = true;
      fetch(form.dataset.checkUrl, { method: 'POST', body: new URLSearchParams({ url }), headers: { Accept: 'application/json' } })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          if (!ok) say(out, form.dataset.msgBad);
          else if (d.reachable) say(out, form.dataset.msgUp.replace('{models}', d.models.join(', ') || '-'));
          else say(out, form.dataset.msgDown);
        })
        .catch(() => say(out, form.dataset.msgDown))
        .then(() => { check.disabled = false; });
    });
  }
})();
