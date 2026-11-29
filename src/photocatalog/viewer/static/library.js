// The Library page: the thumbnail size slider and the tag search of the filter panel. No dependencies.
(function () {
  // ---- thumbnail size: remembered by the browser, applied to every grid -------------------------
  const KEY = 'photocatalog.cell';
  const root = document.documentElement;
  const read = () => { try { return localStorage.getItem(KEY); } catch (e) { return null; } };
  const write = (v) => { try { localStorage.setItem(KEY, v); } catch (e) { /* private mode: not remembered */ } };

  const saved = parseInt(read(), 10);
  if (saved >= 80 && saved <= 600) root.style.setProperty('--cell', saved + 'px');
  const range = document.getElementById('cell-size');
  if (range) {
    if (saved >= +range.min && saved <= +range.max) range.value = saved;
    range.addEventListener('input', () => {
      root.style.setProperty('--cell', range.value + 'px');
      write(range.value);
    });
  }

  // ---- tag search: type, see the tags that match (most used first), choose one to filter by -----
  const cfg = window.TAGS_CONFIG;
  const input = document.getElementById('tag-search');
  const list = document.getElementById('tag-results');
  const status = document.getElementById('tag-status');
  if (!cfg || !input || !list) return;

  let timer = null;
  let ticket = 0;

  const form = document.getElementById('filters');

  // The link carries what the form holds now (including edits not yet applied), plus the new tag.
  function hrefFor(name) {
    const params = new URLSearchParams();
    if (form) {
      for (const [key, value] of new FormData(form)) {
        if (value !== '' && key !== 'page') params.append(key, value);
      }
    } else {
      new URLSearchParams(location.search).forEach((value, key) => { if (key !== 'page') params.append(key, value); });
    }
    params.append('tags', name);
    return location.pathname + '?' + params.toString();
  }

  function show(items) {
    const chosen = new Set(cfg.selected);
    const shown = items.filter((item) => !chosen.has(item.name));
    list.textContent = '';
    for (const item of shown) {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.href = hrefFor(item.name);
      a.setAttribute('aria-label', cfg.add.replace('{name}', item.name));
      a.appendChild(Object.assign(document.createElement('span'), { textContent: item.name }));
      a.appendChild(Object.assign(document.createElement('span'), { className: 'tag-count', textContent: item.n }));
      li.appendChild(a);
      list.appendChild(li);
    }
    status.textContent = shown.length ? cfg.found.replace('{n}', shown.length) : cfg.none;
  }

  function search() {
    const mine = ++ticket;
    const q = input.value.trim();
    fetch(cfg.url + '?q=' + encodeURIComponent(q))
      .then((res) => res.json())
      .then((items) => { if (mine === ticket) show(items); })
      .catch(() => { /* offline or stopped: leave the list as it is */ });
  }

  input.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(search, 150);
  });
  input.addEventListener('focus', () => { if (!list.children.length) search(); }); // most used tags to start from
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') {
      const first = list.querySelector('a');
      if (first) { e.preventDefault(); first.focus(); }
    }
    if (e.key === 'Enter') e.preventDefault(); // Enter must not submit the filters with half a search typed
  });
  list.addEventListener('keydown', (e) => {
    const links = [...list.querySelectorAll('a')];
    const i = links.indexOf(document.activeElement);
    if (e.key === 'ArrowDown' && links[i + 1]) { e.preventDefault(); links[i + 1].focus(); }
    if (e.key === 'ArrowUp') { e.preventDefault(); (links[i - 1] || input).focus(); }
  });
})();
