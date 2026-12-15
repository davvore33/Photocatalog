// Left and right arrow keys step to the previous and next photo on the detail page (the same
// links as the buttons: without this script the buttons still work).
(function () {
  const prev = document.getElementById('photo-prev');
  const next = document.getElementById('photo-next');
  if (!prev && !next) return;

  document.addEventListener('keydown', (event) => {
    if (event.defaultPrevented) return;
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return; // browser shortcuts (Alt+Left is "back")
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    const target = event.target;
    // Arrow keys move the cursor in a field, pick an option in a menu or a radio: leave them be.
    if (target && target.closest && target.closest('input, textarea, select, [contenteditable="true"], [role="slider"]')) return;
    const link = event.key === 'ArrowLeft' ? prev : next;
    if (!link) return;
    event.preventDefault();
    // A held key repeats before the next page has loaded: one step per press, or several
    // navigations pile up and the page skips photos.
    if (event.repeat) return;
    window.location.href = link.href;
  });
})();
