// Date pickers for the "from"/"to" filters: a popup calendar where every day that has photos
// carries a dot whose intensity grows with how many there are. No dependencies.
(function () {
  const cfg = window.CALENDAR_CONFIG;
  if (!cfg) return;

  const pad = (n) => String(n).padStart(2, '0');
  const key = (y, m, d) => y + '-' + pad(m + 1) + '-' + pad(d); // m is 0-based; never use toISOString (UTC shifts the day)
  const FULL_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
  const MONTH_RE = /^(\d{4})-(\d{2})/;

  let counts = null;
  let maxCount = 1;
  let loading = null;
  let openPicker = null;

  function loadCounts() {
    if (!loading) {
      // Same filters as the page, minus the dates themselves: the calendar shows what exists to pick.
      const params = new URLSearchParams(location.search);
      ['from', 'to', 'page'].forEach((name) => params.delete(name));
      loading = fetch(cfg.url + '?' + params)
        .then((res) => res.json())
        .then((data) => {
          counts = data;
          maxCount = Math.max(1, ...Object.values(data));
        })
        .catch(() => { counts = {}; });
    }
    return loading;
  }

  // Log scale: a few days with hundreds of photos must not flatten all the quiet ones.
  function intensity(n) {
    return 0.2 + 0.8 * (Math.log(n + 1) / Math.log(maxCount + 1));
  }

  function parseView(value) {
    const m = MONTH_RE.exec(value || '');
    return m ? { y: +m[1], m: +m[2] - 1 } : null;
  }

  const monthTitle = (view) => {
    const text = new Intl.DateTimeFormat(cfg.lang, { month: 'long', year: 'numeric' }).format(new Date(view.y, view.m, 1));
    return text.charAt(0).toUpperCase() + text.slice(1);
  };
  const weekdays = () => {
    const fmt = new Intl.DateTimeFormat(cfg.lang, { weekday: 'short' });
    return [0, 1, 2, 3, 4, 5, 6].map((i) => fmt.format(new Date(2024, 0, 1 + i))); // 2024-01-01 is a Monday
  };

  const dayName = (y, m, d) =>
    new Intl.DateTimeFormat(cfg.lang, { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' }).format(new Date(y, m, d));

  class Picker {
    constructor(input, other) {
      this.input = input;
      this.other = other;
      this.pop = null;
      this.view = null;
      this.userNavigated = false;
      this.skipOpen = false;
      input.addEventListener('focus', () => { if (!this.skipOpen) this.open(); });
      input.addEventListener('click', () => this.open());
      // Tabbing out of the input and its popup closes the popup; tabbing from the input into it keeps it.
      input.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown' && !this.pop) { e.preventDefault(); this.open(); }
      });
      // Shift+Tab (or any move to another control) closes it too; a click on the popup's own
      // padding has no target and is left to the outside-click handler.
      input.addEventListener('focusout', (e) => { if (e.relatedTarget) this.leave(e.relatedTarget); });
    }

    open() {
      if (openPicker === this) return;
      if (openPicker) openPicker.close();
      openPicker = this;
      this.userNavigated = false;
      this.view = parseView(this.input.value) || parseView(this.other.value);
      this.hadView = this.view !== null;
      if (!this.view) {
        const now = new Date();
        this.view = { y: now.getFullYear(), m: now.getMonth() };
      }
      this.pop = document.createElement('div');
      this.pop.className = 'cal-pop';
      this.pop.setAttribute('role', 'dialog');
      this.pop.setAttribute('aria-label', cfg.dialog);
      this.input.parentElement.appendChild(this.pop);
      this.pop.addEventListener('mousedown', (e) => e.stopPropagation());
      this.pop.addEventListener('focusout', (e) => this.leave(e.relatedTarget));
      this.pop.style.position = 'fixed';  // the filter panel scrolls and would clip a popup inside it
      this.render();
      loadCounts().then(() => {
        if (openPicker !== this) return;
        if (!this.hadView && !this.userNavigated && counts && Object.keys(counts).length) {
          this.view = parseView(Object.keys(counts).sort().pop()); // start on the newest photos
        }
        this.render();
      });
    }

    // Put the popup under its input (above it when there is no room), inside the window.
    place() {
      if (!this.pop) return;
      const box = this.input.getBoundingClientRect();
      const width = this.pop.offsetWidth;
      const height = this.pop.offsetHeight;
      const left = Math.max(8, Math.min(box.left, window.innerWidth - width - 8));
      const below = box.bottom + 4;
      const top = below + height > window.innerHeight ? Math.max(8, box.top - height - 4) : below;
      this.pop.style.left = left + 'px';
      this.pop.style.top = top + 'px';
    }

    // Focus moved to `target` (null when it left the page): close unless it is still ours.
    leave(target) {
      if (!this.pop || this.rendering) return;
      if (target && (this.pop.contains(target) || target === this.input)) return;
      this.close();
    }

    // Escape: close, and hand the focus back to the input so a keyboard user keeps their place.
    dismiss() {
      const input = this.input;
      this.close();
      this.skipOpen = true;
      input.focus();
      this.skipOpen = false;
    }

    close() {
      if (this.pop) this.pop.remove();
      this.pop = null;
      if (openPicker === this) openPicker = null;
    }

    shift(delta) {
      const d = new Date(this.view.y, this.view.m + delta, 1);
      this.view = { y: d.getFullYear(), m: d.getMonth() };
      this.userNavigated = true;
      this.render();
      // The button that was pressed was just replaced: give the focus to its successor.
      const again = this.pop.querySelector(delta < 0 ? '.cal-prev' : '.cal-next');
      if (again) again.focus();
    }

    pick(value) {
      this.input.value = value;
      this.input.dispatchEvent(new Event('change', { bubbles: true }));
      this.dismiss();
    }

    render() {
      this.rendering = true;
      const { y, m } = this.view;
      const selected = this.input.value;
      const lo = FULL_RE.test(this.input.name === 'from' ? selected : this.other.value) ? (this.input.name === 'from' ? selected : this.other.value) : null;
      const hi = FULL_RE.test(this.input.name === 'to' ? selected : this.other.value) ? (this.input.name === 'to' ? selected : this.other.value) : null;
      const today = new Date();
      const todayKey = key(today.getFullYear(), today.getMonth(), today.getDate());
      const lead = (new Date(y, m, 1).getDay() + 6) % 7; // Monday first
      const days = new Date(y, m + 1, 0).getDate();

      const pop = this.pop;
      pop.textContent = '';

      const head = document.createElement('div');
      head.className = 'cal-head';
      const prev = Object.assign(document.createElement('button'), { type: 'button', className: 'cal-prev', textContent: '‹', title: cfg.prev });
      const next = Object.assign(document.createElement('button'), { type: 'button', className: 'cal-next', textContent: '›', title: cfg.next });
      prev.setAttribute('aria-label', cfg.prev);
      next.setAttribute('aria-label', cfg.next);
      prev.addEventListener('click', () => this.shift(-1));
      next.addEventListener('click', () => this.shift(1));
      const title = Object.assign(document.createElement('span'), { className: 'cal-title', textContent: monthTitle(this.view) });
      head.append(prev, title, next);

      const week = document.createElement('div');
      week.className = 'cal-grid cal-week';
      weekdays().forEach((name) => week.appendChild(Object.assign(document.createElement('span'), { textContent: name })));

      const grid = document.createElement('div');
      grid.className = 'cal-grid';
      for (let i = 0; i < lead; i++) grid.appendChild(document.createElement('span'));
      for (let d = 1; d <= days; d++) {
        const k = key(y, m, d);
        const n = (counts && counts[k]) || 0;
        const btn = Object.assign(document.createElement('button'), { type: 'button' });
        btn.className = 'cal-day' + (n ? ' has-photos' : '') + (k === selected ? ' selected' : '') +
          (k === todayKey ? ' today' : '') + (lo && hi && k >= lo && k <= hi ? ' in-range' : '');
        btn.appendChild(Object.assign(document.createElement('span'), { textContent: d }));
        const count = n ? ', ' + (n === 1 ? cfg.photo_one : cfg.photo_many).replace('{n}', n) : '';
        btn.setAttribute('aria-label', dayName(y, m, d) + count);
        btn.setAttribute('aria-pressed', k === selected ? 'true' : 'false');
        if (n) {
          const dot = Object.assign(document.createElement('i'), { className: 'cal-dot' });
          dot.style.opacity = intensity(n).toFixed(2);
          btn.appendChild(dot);
          btn.title = (n === 1 ? cfg.photo_one : cfg.photo_many).replace('{n}', n);
        }
        btn.addEventListener('click', () => this.pick(k));
        grid.appendChild(btn);
      }
      // Arrow keys walk the days: left/right one day, up/down one week (inside the month shown).
      grid.addEventListener('keydown', (e) => {
        const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
        if (!step) return;
        const buttons = [...grid.querySelectorAll('button')];
        const target = buttons[buttons.indexOf(document.activeElement) + step];
        if (target) { e.preventDefault(); target.focus(); }
      });

      const foot = document.createElement('div');
      foot.className = 'cal-foot';
      const clear = Object.assign(document.createElement('button'), { type: 'button', className: 'cal-clear', textContent: cfg.clear });
      clear.addEventListener('click', () => this.pick(''));
      const legend = document.createElement('span');
      legend.className = 'cal-legend';
      legend.append(cfg.less + ' ');
      [0.25, 0.6, 1].forEach((o) => {
        const dot = Object.assign(document.createElement('i'), { className: 'cal-dot' });
        dot.style.opacity = o;
        legend.appendChild(dot);
      });
      legend.append(' ' + cfg.more);
      foot.append(clear, legend);

      pop.append(head, week, grid, foot);
      this.rendering = false;
      this.place();
    }
  }

  const from = document.querySelector('input[name="from"]');
  const to = document.querySelector('input[name="to"]');
  if (!from || !to) return;
  const pickers = [new Picker(from, to), new Picker(to, from)];

  const replace = () => { if (openPicker) openPicker.place(); };
  window.addEventListener('resize', replace);
  window.addEventListener('scroll', replace, true); // also the panel's own scrolling

  document.addEventListener('mousedown', (e) => {
    if (openPicker && !openPicker.pop.contains(e.target) && e.target !== openPicker.input) openPicker.close();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && openPicker) openPicker.dismiss();
  });
})();
