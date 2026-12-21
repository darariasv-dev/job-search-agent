// Feed keyboard navigation: j/k move, o or Enter opens, a is reserved for Release 2.
(function () {
  var index = -1;

  function cards() { return Array.prototype.slice.call(document.querySelectorAll('#cards .card')); }

  function highlight(i) {
    var list = cards();
    if (!list.length) return;
    index = Math.max(0, Math.min(i, list.length - 1));
    list.forEach(function (el, n) {
      var active = n === index;
      el.classList.toggle('is-active', active);
      if (active) { el.setAttribute('data-active', 'true'); } else { el.removeAttribute('data-active'); }
    });
    list[index].scrollIntoView({ block: 'nearest' });
  }

  function toast(text) {
    var el = document.createElement('div');
    el.textContent = text;
    el.className = 'fixed bottom-4 right-4 bg-slate-800 text-white text-xs px-3 py-2 rounded shadow';
    document.body.appendChild(el);
    setTimeout(function () { el.remove(); }, 1800);
  }

  document.addEventListener('keydown', function (e) {
    var tag = (e.target && e.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'j') { highlight(index + 1); e.preventDefault(); }
    else if (e.key === 'k') { highlight(index - 1); e.preventDefault(); }
    else if (e.key === 'o' || e.key === 'Enter') {
      var list = cards();
      if (index >= 0 && list[index]) { list[index].click(); e.preventDefault(); }
    }
    else if (e.key === 'a') { toast('Assess arrives in Release 2'); e.preventDefault(); }
  });

  // Keep the highlight valid after HTMX swaps the list (hide/save/filter changes).
  document.body.addEventListener('htmx:afterSwap', function (e) {
    if (e.target && e.target.id === 'rows') { index = -1; }
  });
})();
