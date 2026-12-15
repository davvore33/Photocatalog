// Selecting photos in the grid, to act on several at once (today: remove them from the catalog).
// Without a script the "Select" button stays hidden and the grid works as before.
(function () {
  const toggle = document.getElementById('select-toggle');
  const bar = document.getElementById('selection-bar');
  const grid = document.querySelector('.grid');
  if (!toggle || !bar || !grid) return;

  const total = parseInt(bar.dataset.total, 10) || 0;
  const count = document.getElementById('selection-count');
  const remove = document.getElementById('selection-remove');
  const addIds = document.getElementById('add-ids');
  const addScope = document.getElementById('add-scope');
  const addButton = document.getElementById('selection-add-button');
  const idsField = bar.querySelector('input[name="ids"]');
  const scopeField = bar.querySelector('input[name="scope"]');
  const boxes = () => [...grid.querySelectorAll('.card-check')];
  let selecting = false;
  let allResults = false; // every result of the filters, not only the ticked ones of this page

  function label(n) {
    if (allResults) return bar.dataset.all.replace('{n}', total);
    if (n === 0) return bar.dataset.none;
    return (n === 1 ? bar.dataset.one : bar.dataset.many).replace('{n}', n);
  }

  function refresh() {
    const picked = boxes().filter((b) => b.checked);
    boxes().forEach((b) => b.closest('.cell').classList.toggle('is-picked', b.checked));
    idsField.value = allResults ? '' : picked.map((b) => b.value).join(',');
    scopeField.value = allResults ? 'all' : '';
    count.textContent = label(picked.length);
    remove.disabled = !allResults && picked.length === 0;
    if (addIds) {  // adding to a selection takes the same ticks, in the order of the grid
      addIds.value = idsField.value;
      addScope.value = scopeField.value;
      addButton.disabled = remove.disabled;
    }
  }

  function setAll(checked) {
    boxes().forEach((b) => { b.checked = checked; });
  }

  function setSelecting(on) {
    selecting = on;
    toggle.setAttribute('aria-pressed', on ? 'true' : 'false');
    bar.hidden = !on;
    grid.classList.toggle('selecting', on);
    boxes().forEach((b) => { b.hidden = !on; });
    if (!on) { allResults = false; setAll(false); }
    refresh();
    if (on) { const first = boxes()[0]; if (first) first.focus(); }
  }

  toggle.hidden = false;
  toggle.addEventListener('click', () => setSelecting(!selecting));

  // While selecting, a click on a photo ticks it instead of opening it.
  grid.addEventListener('click', (event) => {
    if (!selecting) return;
    const card = event.target.closest('.card');
    if (!card) return;
    event.preventDefault();
    const box = card.closest('.cell').querySelector('.card-check');
    box.checked = !box.checked;
    allResults = false;
    refresh();
  });
  grid.addEventListener('change', (event) => {
    if (event.target.classList.contains('card-check')) { allResults = false; refresh(); }
  });

  bar.addEventListener('click', (event) => {
    const button = event.target.closest('button[data-act]');
    if (!button) return;
    const act = button.dataset.act;
    if (act === 'page') { allResults = false; setAll(true); }
    if (act === 'all') { allResults = true; setAll(true); }
    if (act === 'clear') { allResults = false; setAll(false); }
    refresh();
  });

  // Escape leaves the mode only from the grid or the bar: the same key closes the calendar and the
  // Activity panel, and one press must not also drop a selection of forty photos.
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !selecting || event.defaultPrevented) return;
    if (!grid.contains(document.activeElement) && !bar.contains(document.activeElement)) return;
    setSelecting(false);
    toggle.focus();
  });
})();
