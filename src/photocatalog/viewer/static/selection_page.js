// The page of one selection: "Take out" removes the photo on the spot, without reloading, so the
// scroll position (and the person's place in a long selection) is kept. Without this script, or if
// the request fails, the form is sent the normal way and the page reopens on the next photo.
(function () {
  const grid = document.getElementById('selection-grid');
  if (!grid) return;
  const countText = document.getElementById('selection-count');
  const copyButton = document.getElementById('selection-copy-button');

  function fill(template, n) {
    return template.replace('{n}', String(n));
  }

  // The places 1..n, the arrows at the two ends, and the numbers in the text.
  function refresh() {
    const cells = Array.from(grid.querySelectorAll('.cell'));
    cells.forEach((cell, index) => {
      const pos = cell.querySelector('.cell-pos');
      if (pos) pos.textContent = String(index + 1);
      const up = cell.querySelector('button[name="dir"][value="up"]');
      const down = cell.querySelector('button[name="dir"][value="down"]');
      if (up) up.disabled = index === 0;
      if (down) down.disabled = index === cells.length - 1;
    });
    if (countText) {
      countText.textContent = cells.length === 1 ? grid.dataset.countOne : fill(grid.dataset.countMany, cells.length);
    }
    if (copyButton && grid.dataset.copyButton) copyButton.textContent = fill(grid.dataset.copyButton, cells.length);
    return cells.length;
  }

  grid.addEventListener('submit', (event) => {
    const form = event.target;
    if (!form.matches || !form.matches('form[data-take-out]')) return;
    event.preventDefault();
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
      .then(() => {
        const next = cell.nextElementSibling || cell.previousElementSibling;
        cell.remove();
        if (refresh() === 0) {
          window.location.reload(); // the page for an empty selection
          return;
        }
        const again = next && next.querySelector('form[data-take-out] button'); // keyboard: carry on from here
        if (again) again.focus();
      })
      .catch(() => {
        if (button) button.disabled = false;
        form.submit(); // the normal way: the server answers with the page
      });
  });
})();
