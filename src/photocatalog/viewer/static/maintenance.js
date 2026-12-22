// The notice after compacting or deleting copies comes in the address (?compacted=1&before=...). A reload or a
// bookmark must not bring it back (it would say something was just done when nothing ran), so the parameters
// leave the address as soon as the page is shown; the notice already on the screen stays.
(function () {
  'use strict';
  const names = ['compacted', 'before', 'after', 'slimmed', 'backup', 'deleted', 'freed'];
  const url = new URL(window.location.href);
  if (!names.some((n) => url.searchParams.has(n))) return;
  names.forEach((n) => url.searchParams.delete(n));
  window.history.replaceState(null, '', url.pathname + url.search + url.hash);
})();
